"""Async MPEG-DASH (MPD) manifest, ABR Representation, and segment checker."""

from __future__ import annotations

import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urljoin

import httpx

from stream_probe.config import GlobalConfig, StreamTarget
from stream_probe.models import ProbeResult, SegmentCheckResult

logger = logging.getLogger(__name__)

_ISO_DURATION_RE = re.compile(
    r"^P"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T"
    r"(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?"
    r")?$"
)

_TEMPLATE_VAR_RE = re.compile(r"\$(RepresentationID|Number|Time|Bandwidth)(%0?\d+d)?\$")


def _local_name(tag: str) -> str:
    """Strip XML namespace from an ElementTree tag."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local_name(child.tag) == name]


def _find_child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if _local_name(child.tag) == name:
            return child
    return None


def parse_iso8601_duration(value: str | None) -> float | None:
    """Parse an ISO-8601 duration string (e.g. 'PT2.006S', 'PT10M') into seconds."""
    if not value:
        return None
    match = _ISO_DURATION_RE.match(value.strip())
    if not match:
        return None
    parts = {k: float(v) for k, v in match.groupdict().items() if v is not None}
    if not parts:
        return None
    return (
        parts.get("days", 0.0) * 86400.0
        + parts.get("hours", 0.0) * 3600.0
        + parts.get("minutes", 0.0) * 60.0
        + parts.get("seconds", 0.0)
    )


def parse_iso8601_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp from MPD attributes."""
    if not value:
        return None
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def render_dash_template(
    template: str,
    *,
    representation_id: str,
    bandwidth: int,
    number: int | None = None,
    time_value: int | None = None,
) -> str:
    """Expand MPEG-DASH SegmentTemplate identifiers ($RepresentationID$, $Number$, $Time$, etc.)."""
    sentinel = "\x00DOLLAR\x00"
    working = template.replace("$$", sentinel)

    def _replace(match: re.Match[str]) -> str:
        identifier = match.group(1)
        fmt = match.group(2)

        if identifier == "RepresentationID":
            return representation_id
        if identifier == "Bandwidth":
            val: int | None = bandwidth
        elif identifier == "Number":
            val = number
        elif identifier == "Time":
            val = time_value
        else:
            return match.group(0)

        if val is None:
            return match.group(0)
        if fmt:
            width_digits = fmt.lstrip("%").rstrip("d")
            width = int(width_digits) if width_digits else 0
            return f"{val:0{width}d}" if fmt.startswith("%0") else f"{val:{width}d}"
        return str(val)

    rendered = _TEMPLATE_VAR_RE.sub(_replace, working)
    return rendered.replace(sentinel, "$")


def _resolve_base_url(parent_url: str, element: ET.Element) -> str:
    base_el = _find_child(element, "BaseURL")
    if base_el is not None and base_el.text and base_el.text.strip():
        return urljoin(parent_url, base_el.text.strip())
    return parent_url


@dataclass(slots=True)
class DashRepresentationRef:
    """Normalized reference to a single DASH Representation and its resolving context."""

    rep_id: str
    bandwidth: int
    content_type: str
    base_url: str
    segment_template: ET.Element | None
    segment_list: ET.Element | None
    representation_el: ET.Element


@dataclass(slots=True)
class ResolvedDashSegment:
    """Resolved media segment URL, optional init URL, and sequence/timing info."""

    media_url: str
    init_url: str | None
    segment_number: int | None
    segment_time: int | None
    segment_duration_seconds: float | None
    last_segment_id: str


def _classify_adaptation_set(aset: ET.Element) -> str:
    content_type = (aset.attrib.get("contentType") or "").lower()
    mime = (aset.attrib.get("mimeType") or "").lower()
    if content_type in {"video", "audio"}:
        return content_type
    if content_type in {"image", "text"}:
        return content_type
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith(("image/", "text/", "application/")):
        return "other"

    for prop in _find_children(aset, "EssentialProperty"):
        if "trickmode" in (prop.attrib.get("schemeIdUri") or "").lower():
            return "other"

    for rep in _find_children(aset, "Representation"):
        rep_mime = (rep.attrib.get("mimeType") or "").lower()
        if rep_mime.startswith("video/"):
            return "video"
        if rep_mime.startswith("audio/"):
            return "audio"
        if rep_mime.startswith(("image/", "text/", "application/")):
            return "other"
        if rep.attrib.get("width") or rep.attrib.get("height"):
            return "video"
        if rep.attrib.get("audioSamplingRate"):
            return "audio"
    return "other"


def _select_representation(
    reps: list[DashRepresentationRef],
    strategy: Literal["lowest", "middle", "highest", "first"],
) -> DashRepresentationRef:
    if strategy == "first":
        return reps[0]
    ordered = sorted(reps, key=lambda r: r.bandwidth)
    if strategy == "lowest":
        return ordered[0]
    if strategy == "highest":
        return ordered[-1]
    return ordered[len(ordered) // 2]


def _resolve_segment_for_rep(
    rep: DashRepresentationRef,
    *,
    is_live: bool,
    availability_start: datetime | None,
    period_start_seconds: float,
    publish_time: str | None,
    now_utc: datetime,
) -> ResolvedDashSegment | None:
    """Resolve a playable segment URL (+ optional init URL) for a DASH Representation."""
    tmpl = rep.segment_template
    if tmpl is not None:
        media_tmpl = tmpl.attrib.get("media")
        init_tmpl = tmpl.attrib.get("initialization")
        timescale = int(tmpl.attrib.get("timescale", "1") or "1")
        start_number = int(tmpl.attrib.get("startNumber", "1") or "1")

        init_url: str | None = None
        if init_tmpl:
            rendered_init = render_dash_template(
                init_tmpl,
                representation_id=rep.rep_id,
                bandwidth=rep.bandwidth,
            )
            init_url = urljoin(rep.base_url, rendered_init)

        # Case 1: SegmentTimeline ($Time$ or $Number$)
        timeline = _find_child(tmpl, "SegmentTimeline")
        if timeline is not None and media_tmpl:
            s_elements = _find_children(timeline, "S")
            if s_elements:
                current_time = 0
                seg_count = 0
                last_seg_start = 0
                last_seg_dur = 0

                for idx, s_el in enumerate(s_elements):
                    if "t" in s_el.attrib:
                        current_time = int(s_el.attrib["t"])
                    dur = int(s_el.attrib.get("d", "0") or "0")
                    repeat = int(s_el.attrib.get("r", "0") or "0")
                    if repeat < 0:
                        # Open-ended repeat; treat as single entry unless followed by another S with t
                        repeat = 0
                    entries = repeat + 1
                    if idx == 0 and not is_live:
                        # For VOD we can inspect the first segment immediately
                        first_seg_start = current_time
                        first_seg_dur = dur
                    last_seg_start = current_time + repeat * dur
                    last_seg_dur = dur
                    current_time += entries * dur
                    seg_count += entries

                has_explicit_start = "startNumber" in tmpl.attrib
                if is_live:
                    chosen_time = last_seg_start
                    if not has_explicit_start and "$Time$" in media_tmpl and last_seg_dur > 0:
                        chosen_number = chosen_time // last_seg_dur
                    else:
                        chosen_number = start_number + max(seg_count - 1, 0)
                    chosen_dur_sec = (
                        (last_seg_dur / timescale) if timescale > 0 and last_seg_dur > 0 else None
                    )
                else:
                    chosen_time = first_seg_start
                    chosen_number = start_number
                    chosen_dur_sec = (
                        (first_seg_dur / timescale) if timescale > 0 and first_seg_dur > 0 else None
                    )

                rendered_media = render_dash_template(
                    media_tmpl,
                    representation_id=rep.rep_id,
                    bandwidth=rep.bandwidth,
                    number=chosen_number,
                    time_value=chosen_time,
                )
                return ResolvedDashSegment(
                    media_url=urljoin(rep.base_url, rendered_media),
                    init_url=init_url,
                    segment_number=chosen_number,
                    segment_time=chosen_time,
                    segment_duration_seconds=chosen_dur_sec,
                    last_segment_id=f"timeline:{chosen_time}|num:{chosen_number}|pub:{publish_time or ''}",
                )

        # Case 2: Duration-based SegmentTemplate ($Number$)
        raw_duration = tmpl.attrib.get("duration")
        if media_tmpl and raw_duration:
            seg_dur_sec = float(raw_duration) / max(timescale, 1)
            if is_live and availability_start is not None and seg_dur_sec > 0:
                elapsed = (
                    now_utc.timestamp() - availability_start.timestamp() - period_start_seconds
                )
                # Step back by 1 segment so we request the latest fully-available segment
                live_index = math.floor(elapsed / seg_dur_sec) - 1
                chosen_number = max(start_number, start_number + live_index)
            else:
                chosen_number = start_number

            rendered_media = render_dash_template(
                media_tmpl,
                representation_id=rep.rep_id,
                bandwidth=rep.bandwidth,
                number=chosen_number,
            )
            return ResolvedDashSegment(
                media_url=urljoin(rep.base_url, rendered_media),
                init_url=init_url,
                segment_number=chosen_number,
                segment_time=None,
                segment_duration_seconds=seg_dur_sec,
                last_segment_id=f"num:{chosen_number}",
            )

    # Case 3: SegmentList
    if rep.segment_list is not None:
        seg_urls = _find_children(rep.segment_list, "SegmentURL")
        init_el = _find_child(rep.segment_list, "Initialization")
        init_url = (
            urljoin(rep.base_url, init_el.attrib["sourceURL"])
            if init_el is not None and init_el.attrib.get("sourceURL")
            else None
        )
        if seg_urls:
            chosen_el = seg_urls[-1] if is_live else seg_urls[0]
            media_attr = chosen_el.attrib.get("media")
            if media_attr:
                return ResolvedDashSegment(
                    media_url=urljoin(rep.base_url, media_attr),
                    init_url=init_url,
                    segment_number=len(seg_urls),
                    segment_time=None,
                    segment_duration_seconds=None,
                    last_segment_id=f"list:{media_attr}",
                )

    # Case 4: Single-file Representation with direct BaseURL
    rep_base_el = _find_child(rep.representation_el, "BaseURL")
    if rep_base_el is not None and rep_base_el.text and rep_base_el.text.strip():
        return ResolvedDashSegment(
            media_url=rep.base_url,
            init_url=None,
            segment_number=1,
            segment_time=None,
            segment_duration_seconds=None,
            last_segment_id=f"base:{rep.base_url}",
        )

    return None


async def check_dash_stream(
    client: httpx.AsyncClient,
    target: StreamTarget,
    global_cfg: GlobalConfig,
    *,
    capture_media_bytes: bool = False,
) -> ProbeResult:
    """Probe an MPEG-DASH MPD manifest, inspect ABR tracks, and fetch a sample segment."""
    now = time.time()
    now_utc = datetime.fromtimestamp(now, tz=UTC)
    timeout = target.effective_timeout(global_cfg)
    headers = {"User-Agent": global_cfg.user_agent, **target.headers}

    # 1. Fetch MPD
    t0 = time.perf_counter()
    try:
        resp = await client.get(target.url, timeout=timeout, headers=headers, follow_redirects=True)
        manifest_latency = time.perf_counter() - t0
    except httpx.TimeoutException as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_latency_seconds=time.perf_counter() - t0,
            error=f"MPD request timed out: {exc}",
            error_type="timeout",
            tags=dict(target.tags),
        )
    except httpx.HTTPError as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_latency_seconds=time.perf_counter() - t0,
            error=f"MPD request error: {exc}",
            error_type="network_error",
            tags=dict(target.tags),
        )

    if resp.status_code != 200:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error=f"MPD returned HTTP {resp.status_code}",
            error_type="http_error",
            tags=dict(target.tags),
        )

    # 2. Parse MPD XML
    try:
        root = ET.fromstring(resp.text)
    except ET.ParseError as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error=f"Invalid MPD XML: {exc}",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    if _local_name(root.tag) != "MPD":
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error=f"Unexpected XML root tag '<{_local_name(root.tag)}>'; expected '<MPD>'",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    mpd_type = (root.attrib.get("type") or "static").lower()
    if target.stream_type == "live":
        is_live = True
    elif target.stream_type == "vod":
        is_live = False
    else:
        is_live = mpd_type == "dynamic"

    resolved_stream_type = "live" if is_live else "vod"
    availability_start = parse_iso8601_timestamp(root.attrib.get("availabilityStartTime"))
    publish_time = root.attrib.get("publishTime")
    max_seg_dur = parse_iso8601_duration(root.attrib.get("maxSegmentDuration"))

    mpd_base_url = _resolve_base_url(str(resp.url), root)
    periods = _find_children(root, "Period")
    if not periods:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=resolved_stream_type,
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            is_live=is_live,
            error="MPD contains zero <Period> elements",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    active_period = periods[-1] if is_live else periods[0]
    period_start_sec = parse_iso8601_duration(active_period.attrib.get("start")) or 0.0
    period_base_url = _resolve_base_url(mpd_base_url, active_period)
    period_seg_tmpl = _find_child(active_period, "SegmentTemplate")

    video_reps: list[DashRepresentationRef] = []
    audio_reps: list[DashRepresentationRef] = []

    for aset in _find_children(active_period, "AdaptationSet"):
        content_type = _classify_adaptation_set(aset)
        aset_base_url = _resolve_base_url(period_base_url, aset)
        found_aset_tmpl = _find_child(aset, "SegmentTemplate")
        aset_seg_tmpl = found_aset_tmpl if found_aset_tmpl is not None else period_seg_tmpl
        aset_seg_list = _find_child(aset, "SegmentList")

        for rep in _find_children(aset, "Representation"):
            rep_id = rep.attrib.get("id", "0")
            bandwidth = int(rep.attrib.get("bandwidth", "0") or "0")
            rep_base_url = _resolve_base_url(aset_base_url, rep)
            found_rep_tmpl = _find_child(rep, "SegmentTemplate")
            rep_seg_tmpl = found_rep_tmpl if found_rep_tmpl is not None else aset_seg_tmpl
            found_rep_list = _find_child(rep, "SegmentList")
            rep_seg_list = found_rep_list if found_rep_list is not None else aset_seg_list

            ref = DashRepresentationRef(
                rep_id=rep_id,
                bandwidth=bandwidth,
                content_type=content_type,
                base_url=rep_base_url,
                segment_template=rep_seg_tmpl,
                segment_list=rep_seg_list,
                representation_el=rep,
            )
            if content_type == "video":
                video_reps.append(ref)
            elif content_type == "audio":
                audio_reps.append(ref)

    abr_variants_count = len(video_reps)
    audio_tracks_count = len(audio_reps)

    if not video_reps and not audio_reps:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=resolved_stream_type,
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            is_live=is_live,
            error="MPD contains no video or audio Representations",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    primary_reps = video_reps if video_reps else audio_reps
    chosen_rep = _select_representation(primary_reps, target.variant_selection)
    resolved_seg = _resolve_segment_for_rep(
        chosen_rep,
        is_live=is_live,
        availability_start=availability_start,
        period_start_seconds=period_start_sec,
        publish_time=publish_time,
        now_utc=now_utc,
    )

    if resolved_seg is None:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="dash",
            stream_type=resolved_stream_type,
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            abr_variants_count=abr_variants_count,
            audio_tracks_count=audio_tracks_count,
            is_live=is_live,
            error=f"Unable to resolve media segment URL for Representation '{chosen_rep.rep_id}'",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    # 3. Fetch primary media segment (+ optional init & audio segment when ffprobe is due)
    segment_result = await _fetch_dash_segment(
        client,
        media_url=resolved_seg.media_url,
        timeout=timeout,
        headers=headers,
        capture_bytes=capture_media_bytes,
    )

    if capture_media_bytes and segment_result.ok:
        if resolved_seg.init_url:
            segment_result.init_content = await _fetch_optional_bytes(
                client, resolved_seg.init_url, timeout=timeout, headers=headers
            )

        if video_reps and audio_reps:
            chosen_audio = _select_representation(audio_reps, "lowest")
            resolved_audio = _resolve_segment_for_rep(
                chosen_audio,
                is_live=is_live,
                availability_start=availability_start,
                period_start_seconds=period_start_sec,
                publish_time=publish_time,
                now_utc=now_utc,
            )
            if resolved_audio:
                if resolved_audio.init_url:
                    segment_result.audio_init_content = await _fetch_optional_bytes(
                        client, resolved_audio.init_url, timeout=timeout, headers=headers
                    )
                segment_result.audio_content = await _fetch_optional_bytes(
                    client, resolved_audio.media_url, timeout=timeout, headers=headers
                )

    target_duration = resolved_seg.segment_duration_seconds or max_seg_dur
    healthy = segment_result.ok
    error = segment_result.error
    error_type: str | None = None
    if not healthy:
        if segment_result.status_code is not None and segment_result.status_code != 200:
            error_type = "http_error"
        elif error and "timed out" in error.lower():
            error_type = "timeout"
        else:
            error_type = "network_error"

    return ProbeResult(
        stream_name=target.name,
        url=target.url,
        protocol="dash",
        stream_type=resolved_stream_type,
        timestamp=now,
        healthy=healthy,
        manifest_status_code=resp.status_code,
        manifest_latency_seconds=manifest_latency,
        segment=segment_result,
        abr_variants_count=abr_variants_count,
        audio_tracks_count=audio_tracks_count,
        target_duration_seconds=target_duration,
        media_sequence=resolved_seg.segment_number,
        last_segment_id=resolved_seg.last_segment_id,
        is_live=is_live,
        error=error,
        error_type=error_type,
        tags=dict(target.tags),
    )


async def _fetch_dash_segment(
    client: httpx.AsyncClient,
    *,
    media_url: str,
    timeout: float,
    headers: dict[str, str],
    capture_bytes: bool,
) -> SegmentCheckResult:
    ts0 = time.perf_counter()
    try:
        sresp = await client.get(media_url, timeout=timeout, headers=headers, follow_redirects=True)
        latency = time.perf_counter() - ts0
    except httpx.TimeoutException as exc:
        return SegmentCheckResult(
            url=media_url,
            status_code=None,
            latency_seconds=time.perf_counter() - ts0,
            error=f"DASH segment request timed out: {exc}",
        )
    except httpx.HTTPError as exc:
        return SegmentCheckResult(
            url=media_url,
            status_code=None,
            latency_seconds=time.perf_counter() - ts0,
            error=f"DASH segment request error: {exc}",
        )

    body = sresp.content
    size = len(body)
    if sresp.status_code != 200:
        return SegmentCheckResult(
            url=media_url,
            status_code=sresp.status_code,
            latency_seconds=latency,
            size_bytes=size,
            error=f"DASH segment returned HTTP {sresp.status_code}",
        )

    if size == 0:
        return SegmentCheckResult(
            url=media_url,
            status_code=sresp.status_code,
            latency_seconds=latency,
            size_bytes=0,
            error="DASH segment response body is empty (0 bytes)",
        )

    throughput_bps = (size * 8.0) / max(latency, 1e-6)
    return SegmentCheckResult(
        url=media_url,
        status_code=sresp.status_code,
        latency_seconds=latency,
        size_bytes=size,
        throughput_bps=throughput_bps,
        content=body if capture_bytes else None,
    )


async def _fetch_optional_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    timeout: float,
    headers: dict[str, str],
) -> bytes | None:
    try:
        resp = await client.get(url, timeout=timeout, headers=headers, follow_redirects=True)
        if resp.status_code == 200 and resp.content:
            return resp.content
    except httpx.HTTPError:
        logger.debug("Optional DASH asset fetch failed for %s", url)
    return None
