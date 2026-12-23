"""Async HLS (HTTP Live Streaming) manifest, ABR ladder, and segment checker."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urljoin

import httpx
import m3u8

from stream_probe.config import GlobalConfig, StreamTarget
from stream_probe.models import ProbeResult, SegmentCheckResult

logger = logging.getLogger(__name__)

_VIDEO_CODEC_PREFIXES = ("avc1", "avc3", "hvc1", "hev1", "vp09", "vp9", "av01", "mp4v")
_AUDIO_CODEC_PREFIXES = ("mp4a", "ac-3", "ec-3", "opus", "flac", "dtsc", "dtse")


def _has_video_codec(codecs: str | None) -> bool:
    if not codecs:
        return False
    tokens = [token.strip().lower() for token in codecs.split(",")]
    return any(token.startswith(_VIDEO_CODEC_PREFIXES) for token in tokens)


def _has_audio_codec(codecs: str | None) -> bool:
    if not codecs:
        return False
    tokens = [token.strip().lower() for token in codecs.split(",")]
    return any(token.startswith(_AUDIO_CODEC_PREFIXES) for token in tokens)


def select_hls_variant(
    playlists: list[m3u8.Playlist],
    strategy: Literal["lowest", "middle", "highest", "first"] = "lowest",
) -> tuple[m3u8.Playlist, int]:
    """Select a representative video ABR variant and return (chosen_playlist, video_variant_count)."""
    video_variants = [
        p
        for p in playlists
        if (p.stream_info and p.stream_info.resolution)
        or (p.stream_info and _has_video_codec(p.stream_info.codecs))
    ]
    candidates = video_variants or list(playlists)
    variant_count = len(video_variants) if video_variants else len(playlists)

    if strategy == "first":
        return candidates[0], variant_count

    ordered = sorted(
        candidates,
        key=lambda p: p.stream_info.bandwidth if p.stream_info and p.stream_info.bandwidth else 0,
    )
    if strategy == "lowest":
        return ordered[0], variant_count
    if strategy == "highest":
        return ordered[-1], variant_count
    # middle
    return ordered[len(ordered) // 2], variant_count


def compute_pdt_drift_seconds(
    playlist: m3u8.M3U8,
    now_utc: datetime | None = None,
) -> float | None:
    """Compute live-edge drift from #EXT-X-PROGRAM-DATE-TIME if present in the playlist."""
    if not playlist.segments:
        return None

    anchor_pdt: datetime | None = None
    accumulated_duration = 0.0

    for segment in reversed(playlist.segments):
        accumulated_duration += float(segment.duration or 0.0)
        if segment.program_date_time is not None:
            anchor_pdt = segment.program_date_time
            break

    if anchor_pdt is None:
        return None

    if anchor_pdt.tzinfo is None:
        anchor_pdt = anchor_pdt.replace(tzinfo=UTC)

    reference_now = now_utc or datetime.now(tz=UTC)
    live_edge_ts = anchor_pdt.timestamp() + accumulated_duration
    return max(0.0, reference_now.timestamp() - live_edge_ts)


def parse_hls_byterange(byterange: str | None) -> str | None:
    """Convert an HLS BYTERANGE ('length@offset') into an HTTP Range header value."""
    if not byterange:
        return None
    raw = byterange.strip().strip('"')
    if "@" not in raw:
        return None
    length_str, offset_str = raw.split("@", 1)
    try:
        length = int(length_str)
        offset = int(offset_str)
    except ValueError:
        return None
    if length <= 0 or offset < 0:
        return None
    return f"bytes={offset}-{offset + length - 1}"


def _count_audio_tracks(master: m3u8.M3U8) -> int:
    audio_media = [m for m in master.media if (m.type or "").upper() == "AUDIO"]
    if audio_media:
        return len(audio_media)
    # Fallback: muxed audio signaled via CODECS attribute
    if any(p.stream_info and _has_audio_codec(p.stream_info.codecs) for p in master.playlists):
        return 1
    return 0


async def check_hls_stream(
    client: httpx.AsyncClient,
    target: StreamTarget,
    global_cfg: GlobalConfig,
    *,
    capture_media_bytes: bool = False,
) -> ProbeResult:
    """Probe an HLS master or media playlist and its latest media segment."""
    now = time.time()
    timeout = target.effective_timeout(global_cfg)
    headers = {"User-Agent": global_cfg.user_agent, **target.headers}

    # 1. Fetch top-level manifest
    t0 = time.perf_counter()
    try:
        resp = await client.get(target.url, timeout=timeout, headers=headers, follow_redirects=True)
        manifest_latency = time.perf_counter() - t0
    except httpx.TimeoutException as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_latency_seconds=time.perf_counter() - t0,
            error=f"Manifest request timed out: {exc}",
            error_type="timeout",
            tags=dict(target.tags),
        )
    except httpx.HTTPError as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_latency_seconds=time.perf_counter() - t0,
            error=f"Manifest request error: {exc}",
            error_type="network_error",
            tags=dict(target.tags),
        )

    if resp.status_code != 200:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error=f"Manifest returned HTTP {resp.status_code}",
            error_type="http_error",
            tags=dict(target.tags),
        )

    manifest_text = resp.text
    if "#EXTM3U" not in manifest_text:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error="Invalid HLS playlist: missing #EXTM3U header",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    effective_master_url = str(resp.url)
    try:
        parsed = m3u8.loads(manifest_text, uri=effective_master_url)
    except Exception as exc:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            error=f"Failed to parse HLS manifest: {exc}",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    variant_status_code: int | None = None
    variant_latency: float | None = None
    abr_variants_count = 1
    audio_tracks_count = 0
    media_playlist = parsed
    media_playlist_url = effective_master_url
    audio_rendition_uri: str | None = None

    # 2. If Master Playlist, inspect ABR variants & fetch chosen media playlist
    if parsed.is_variant and parsed.playlists:
        chosen_variant, abr_variants_count = select_hls_variant(
            parsed.playlists,
            strategy=target.variant_selection,
        )
        audio_tracks_count = _count_audio_tracks(parsed)

        # Track separate audio rendition URL (common in fMP4/CMAF HLS like Apple Bipbop)
        audio_group_id = chosen_variant.stream_info.audio if chosen_variant.stream_info else None
        if audio_group_id:
            for media in parsed.media:
                if (
                    (media.type or "").upper() == "AUDIO"
                    and media.group_id == audio_group_id
                    and media.uri
                ):
                    audio_rendition_uri = urljoin(effective_master_url, media.uri)
                    break

        media_playlist_url = urljoin(effective_master_url, chosen_variant.uri)
        tv0 = time.perf_counter()
        try:
            vresp = await client.get(
                media_playlist_url,
                timeout=timeout,
                headers=headers,
                follow_redirects=True,
            )
            variant_latency = time.perf_counter() - tv0
            variant_status_code = vresp.status_code
        except httpx.TimeoutException as exc:
            return ProbeResult(
                stream_name=target.name,
                url=target.url,
                protocol="hls",
                stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
                timestamp=now,
                healthy=False,
                manifest_status_code=resp.status_code,
                manifest_latency_seconds=manifest_latency,
                variant_latency_seconds=time.perf_counter() - tv0,
                abr_variants_count=abr_variants_count,
                audio_tracks_count=audio_tracks_count,
                error=f"Variant playlist request timed out: {exc}",
                error_type="timeout",
                tags=dict(target.tags),
            )
        except httpx.HTTPError as exc:
            return ProbeResult(
                stream_name=target.name,
                url=target.url,
                protocol="hls",
                stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
                timestamp=now,
                healthy=False,
                manifest_status_code=resp.status_code,
                manifest_latency_seconds=manifest_latency,
                variant_latency_seconds=time.perf_counter() - tv0,
                abr_variants_count=abr_variants_count,
                audio_tracks_count=audio_tracks_count,
                error=f"Variant playlist request error: {exc}",
                error_type="network_error",
                tags=dict(target.tags),
            )

        if vresp.status_code != 200 or "#EXTM3U" not in vresp.text:
            return ProbeResult(
                stream_name=target.name,
                url=target.url,
                protocol="hls",
                stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
                timestamp=now,
                healthy=False,
                manifest_status_code=resp.status_code,
                manifest_latency_seconds=manifest_latency,
                variant_status_code=vresp.status_code,
                variant_latency_seconds=variant_latency,
                abr_variants_count=abr_variants_count,
                audio_tracks_count=audio_tracks_count,
                error=f"Variant playlist failed (HTTP {vresp.status_code})",
                error_type="http_error" if vresp.status_code != 200 else "parse_error",
                tags=dict(target.tags),
            )

        media_playlist_url = str(vresp.url)
        try:
            media_playlist = m3u8.loads(vresp.text, uri=media_playlist_url)
        except Exception as exc:
            return ProbeResult(
                stream_name=target.name,
                url=target.url,
                protocol="hls",
                stream_type=target.stream_type if target.stream_type != "auto" else "unknown",
                timestamp=now,
                healthy=False,
                manifest_status_code=resp.status_code,
                manifest_latency_seconds=manifest_latency,
                variant_status_code=vresp.status_code,
                variant_latency_seconds=variant_latency,
                abr_variants_count=abr_variants_count,
                audio_tracks_count=audio_tracks_count,
                error=f"Failed to parse variant playlist: {exc}",
                error_type="parse_error",
                tags=dict(target.tags),
            )

    # 3. Inspect media playlist properties
    playlist_type = (media_playlist.playlist_type or "").upper()
    inferred_live = (not media_playlist.is_endlist) and (playlist_type != "VOD")
    if target.stream_type == "live":
        is_live = True
    elif target.stream_type == "vod":
        is_live = False
    else:
        is_live = inferred_live

    resolved_stream_type = "live" if is_live else "vod"
    target_duration = (
        float(media_playlist.target_duration)
        if media_playlist.target_duration is not None
        else None
    )
    media_sequence = (
        int(media_playlist.media_sequence) if media_playlist.media_sequence is not None else None
    )
    pdt_drift = compute_pdt_drift_seconds(media_playlist) if is_live else None

    if not media_playlist.segments:
        return ProbeResult(
            stream_name=target.name,
            url=target.url,
            protocol="hls",
            stream_type=resolved_stream_type,
            timestamp=now,
            healthy=False,
            manifest_status_code=resp.status_code,
            manifest_latency_seconds=manifest_latency,
            variant_status_code=variant_status_code,
            variant_latency_seconds=variant_latency,
            abr_variants_count=abr_variants_count,
            audio_tracks_count=audio_tracks_count,
            target_duration_seconds=target_duration,
            media_sequence=media_sequence,
            is_live=is_live,
            error="Media playlist contains zero segments",
            error_type="parse_error",
            tags=dict(target.tags),
        )

    # Pick latest segment for live streams, or first segment for VOD
    chosen_segment = media_playlist.segments[-1] if is_live else media_playlist.segments[0]
    segment_url = urljoin(media_playlist_url, chosen_segment.uri)
    last_segment_id = media_playlist.segments[-1].uri
    seg_range_header = parse_hls_byterange(chosen_segment.byterange)

    # 4. Fetch media segment (and optional init section for fMP4/CMAF)
    segment_result = await _fetch_segment(
        client,
        segment_url=segment_url,
        timeout=timeout,
        headers=headers,
        byte_range=seg_range_header,
        capture_bytes=capture_media_bytes,
    )

    if capture_media_bytes and segment_result.ok:
        # Handle fMP4/CMAF #EXT-X-MAP initialization segment (including BYTERANGE)
        if chosen_segment.init_section and chosen_segment.init_section.uri:
            init_url = urljoin(media_playlist_url, chosen_segment.init_section.uri)
            init_range = parse_hls_byterange(chosen_segment.init_section.byterange)
            segment_result.init_content = await _fetch_optional_bytes(
                client, init_url, timeout=timeout, headers=headers, byte_range=init_range
            )

        # If audio is on a separate HLS media playlist, sample its init + segment for ffprobe
        if audio_rendition_uri:
            audio_init, audio_seg = await _fetch_hls_audio_sample(
                client, audio_rendition_uri, is_live=is_live, timeout=timeout, headers=headers
            )
            segment_result.audio_init_content = audio_init
            segment_result.audio_content = audio_seg

    healthy = segment_result.ok
    error = segment_result.error
    error_type: str | None = None
    if not healthy:
        if segment_result.status_code is not None and segment_result.status_code not in {200, 206}:
            error_type = "http_error"
        elif error and "timed out" in error.lower():
            error_type = "timeout"
        else:
            error_type = "network_error"

    return ProbeResult(
        stream_name=target.name,
        url=target.url,
        protocol="hls",
        stream_type=resolved_stream_type,
        timestamp=now,
        healthy=healthy,
        manifest_status_code=resp.status_code,
        manifest_latency_seconds=manifest_latency,
        variant_status_code=variant_status_code,
        variant_latency_seconds=variant_latency,
        segment=segment_result,
        abr_variants_count=abr_variants_count,
        audio_tracks_count=audio_tracks_count,
        target_duration_seconds=target_duration,
        media_sequence=media_sequence,
        last_segment_id=last_segment_id,
        program_date_time_drift_seconds=pdt_drift,
        is_live=is_live,
        error=error,
        error_type=error_type,
        tags=dict(target.tags),
    )


async def _fetch_segment(
    client: httpx.AsyncClient,
    *,
    segment_url: str,
    timeout: float,
    headers: dict[str, str],
    byte_range: str | None = None,
    capture_bytes: bool,
) -> SegmentCheckResult:
    req_headers = {**headers, "Range": byte_range} if byte_range else headers
    ts0 = time.perf_counter()
    try:
        sresp = await client.get(
            segment_url, timeout=timeout, headers=req_headers, follow_redirects=True
        )
        latency = time.perf_counter() - ts0
    except httpx.TimeoutException as exc:
        return SegmentCheckResult(
            url=segment_url,
            status_code=None,
            latency_seconds=time.perf_counter() - ts0,
            error=f"Segment request timed out: {exc}",
        )
    except httpx.HTTPError as exc:
        return SegmentCheckResult(
            url=segment_url,
            status_code=None,
            latency_seconds=time.perf_counter() - ts0,
            error=f"Segment request error: {exc}",
        )

    body = sresp.content
    size = len(body)
    if sresp.status_code not in {200, 206}:
        return SegmentCheckResult(
            url=segment_url,
            status_code=sresp.status_code,
            latency_seconds=latency,
            size_bytes=size,
            error=f"Segment returned HTTP {sresp.status_code}",
        )

    if size == 0:
        return SegmentCheckResult(
            url=segment_url,
            status_code=sresp.status_code,
            latency_seconds=latency,
            size_bytes=0,
            error="Segment response body is empty (0 bytes)",
        )

    throughput_bps = (size * 8.0) / max(latency, 1e-6)
    return SegmentCheckResult(
        url=segment_url,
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
    byte_range: str | None = None,
) -> bytes | None:
    req_headers = {**headers, "Range": byte_range} if byte_range else headers
    try:
        resp = await client.get(url, timeout=timeout, headers=req_headers, follow_redirects=True)
        if resp.status_code in {200, 206} and resp.content:
            return resp.content
    except httpx.HTTPError:
        logger.debug("Optional asset fetch failed for %s", url)
    return None


async def _fetch_hls_audio_sample(
    client: httpx.AsyncClient,
    audio_playlist_url: str,
    *,
    is_live: bool,
    timeout: float,
    headers: dict[str, str],
) -> tuple[bytes | None, bytes | None]:
    """Fetch a single audio segment (+ optional init) for separated HLS audio groups."""
    try:
        resp = await client.get(
            audio_playlist_url, timeout=timeout, headers=headers, follow_redirects=True
        )
        if resp.status_code != 200 or "#EXTM3U" not in resp.text:
            return None, None
        playlist = m3u8.loads(resp.text, uri=str(resp.url))
        if not playlist.segments:
            return None, None
        seg = playlist.segments[-1] if is_live else playlist.segments[0]
        base_url = str(resp.url)
        seg_bytes = await _fetch_optional_bytes(
            client,
            urljoin(base_url, seg.uri),
            timeout=timeout,
            headers=headers,
            byte_range=parse_hls_byterange(seg.byterange),
        )
        init_bytes: bytes | None = None
        if seg.init_section and seg.init_section.uri:
            init_bytes = await _fetch_optional_bytes(
                client,
                urljoin(base_url, seg.init_section.uri),
                timeout=timeout,
                headers=headers,
                byte_range=parse_hls_byterange(seg.init_section.byterange),
            )
        return init_bytes, seg_bytes
    except Exception:
        logger.debug("Audio rendition sample fetch failed for %s", audio_playlist_url)
        return None, None
