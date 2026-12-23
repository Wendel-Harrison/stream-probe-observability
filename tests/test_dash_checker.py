"""Unit tests for the async MPEG-DASH (MPD) checker."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
import respx

from stream_probe.config import GlobalConfig, StreamTarget
from stream_probe.dash_checker import (
    check_dash_stream,
    parse_iso8601_duration,
    render_dash_template,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PT2S", 2.0),
        ("PT2.006S", 2.006),
        ("PT10M", 600.0),
        ("PT1H2M3.5S", 3723.5),
        ("P1DT1H", 90000.0),
        (None, None),
        ("invalid", None),
    ],
)
def test_parse_iso8601_duration(raw: str | None, expected: float | None) -> None:
    result = parse_iso8601_duration(raw)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected, abs=1e-4)


def test_render_dash_template_substitutions() -> None:
    rendered = render_dash_template(
        "$RepresentationID$/seg_$Number%05d$_$Time$_$Bandwidth$_$$.m4s",
        representation_id="V720",
        bandwidth=2500000,
        number=42,
        time_value=96000,
    )
    assert rendered == "V720/seg_00042_96000_2500000_$.m4s"


@respx.mock
async def test_check_dash_live_timeline_with_base_url() -> None:
    mpd_text = (FIXTURES / "dash_live_timeline.mpd").read_text(encoding="utf-8")

    respx.get("https://cdn.example.com/live.isml/.mpd").mock(
        return_value=httpx.Response(200, text=mpd_text)
    )
    # SegmentTimeline: t=50000, d=2000, r=2 -> 3 segments: 50000, 52000, 54000
    respx.get("https://cdn.example.com/live.isml/dash/live-video_500k-54000.dash").mock(
        return_value=httpx.Response(200, content=b"dash-video-segment")
    )
    respx.get("https://cdn.example.com/live.isml/dash/live-video_500k.dash").mock(
        return_value=httpx.Response(200, content=b"dash-video-init")
    )
    # Audio SegmentTimeline: t=1000000, d=96000, r=2 -> last start = 1192000
    respx.get("https://cdn.example.com/live.isml/dash/live-audio_64k-1192000.dash").mock(
        return_value=httpx.Response(200, content=b"dash-audio-segment")
    )
    respx.get("https://cdn.example.com/live.isml/dash/live-audio_64k.dash").mock(
        return_value=httpx.Response(200, content=b"dash-audio-init")
    )

    target = StreamTarget(
        name="test-dash-timeline",
        url="https://cdn.example.com/live.isml/.mpd",
        protocol="dash",
        variant_selection="lowest",
    )
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig(), capture_media_bytes=True)

    assert result.healthy is True
    assert result.is_live is True
    assert result.stream_type == "live"
    assert result.abr_variants_count == 2
    assert result.audio_tracks_count == 1
    assert result.media_sequence == 502  # startNumber 500 + 2
    assert result.target_duration_seconds == pytest.approx(2.0)
    assert result.segment is not None
    assert result.segment.init_content == b"dash-video-init"
    assert result.segment.content == b"dash-video-segment"
    assert result.segment.audio_init_content == b"dash-audio-init"
    assert result.segment.audio_content == b"dash-audio-segment"


@respx.mock
async def test_check_dash_live_number_template() -> None:
    mpd_text = (FIXTURES / "dash_live_number.mpd").read_text(encoding="utf-8")

    respx.get("https://livesim.example.com/test/Manifest.mpd").mock(
        return_value=httpx.Response(200, text=mpd_text)
    )
    respx.get(re.compile(r"^https://livesim\.example\.com/test/V300/\d+\.m4s$")).mock(
        return_value=httpx.Response(200, content=b"m4s-live-chunk")
    )

    target = StreamTarget(
        name="test-dash-number",
        url="https://livesim.example.com/test/Manifest.mpd",
        protocol="dash",
    )
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig())

    assert result.healthy is True
    assert result.is_live is True
    assert result.abr_variants_count == 2
    assert result.audio_tracks_count == 1
    assert result.media_sequence is not None
    assert result.media_sequence > 0
    assert result.segment is not None
    assert result.segment.size_bytes == len(b"m4s-live-chunk")


@respx.mock
async def test_check_dash_vod_static_manifest() -> None:
    mpd_text = (FIXTURES / "dash_vod.mpd").read_text(encoding="utf-8")

    respx.get("https://cdn.example.com/bbb/bbb.mpd").mock(
        return_value=httpx.Response(200, text=mpd_text)
    )
    respx.get("https://cdn.example.com/bbb/bbb_360p/bbb_360p_1.m4v").mock(
        return_value=httpx.Response(200, content=b"vod-segment-1")
    )

    target = StreamTarget(
        name="test-dash-vod",
        url="https://cdn.example.com/bbb/bbb.mpd",
        protocol="dash",
    )
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig())

    assert result.healthy is True
    assert result.is_live is False
    assert result.stream_type == "vod"
    assert result.abr_variants_count == 2
    assert result.audio_tracks_count == 1
    assert result.target_duration_seconds == pytest.approx(4.0)


@respx.mock
async def test_check_dash_invalid_xml_returns_parse_error() -> None:
    respx.get("https://cdn.example.com/broken.mpd").mock(
        return_value=httpx.Response(200, text="<MPD><unclosed>")
    )
    target = StreamTarget(name="broken-mpd", url="https://cdn.example.com/broken.mpd")
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig())

    assert result.healthy is False
    assert result.error_type == "parse_error"


@respx.mock
async def test_check_dash_http_404_manifest() -> None:
    respx.get("https://cdn.example.com/missing.mpd").mock(return_value=httpx.Response(404))
    target = StreamTarget(name="missing-mpd", url="https://cdn.example.com/missing.mpd")
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig())

    assert result.healthy is False
    assert result.manifest_status_code == 404
    assert result.error_type == "http_error"


@respx.mock
async def test_check_dash_ignores_image_jpeg_thumbnail_adaptation_set() -> None:
    mpd_text = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" publishTime="2026-12-23T02:28:12Z">'
        '<Period id="1" start="PT0S">'
        '<AdaptationSet mimeType="video/mp4">'
        '<SegmentTemplate timescale="10000000" media="$RepresentationID$/Segment-$Time$.m4v" initialization="$RepresentationID$/init.m4i">'
        '<SegmentTimeline><S t="500000000" d="20000000" r="2" /></SegmentTimeline>'
        "</SegmentTemplate>"
        '<Representation id="stream_01" width="1024" height="576" bandwidth="2240000" codecs="avc1.4d401f" />'
        '<Representation id="stream_02" width="1920" height="1080" bandwidth="7000000" codecs="avc1.4d4028" />'
        "</AdaptationSet>"
        '<AdaptationSet mimeType="image/jpeg">'
        '<SegmentTemplate timescale="10000000" media="$RepresentationID$/Segment-$Time$.jpg">'
        '<SegmentTimeline><S t="500000000" d="20000000" r="2" /></SegmentTimeline>'
        "</SegmentTemplate>"
        '<Representation id="thumbs" width="256" height="144" bandwidth="12000" />'
        "</AdaptationSet>"
        "</Period></MPD>"
    )
    respx.get("https://cdn.example.com/ll/manifest.mpd").mock(
        return_value=httpx.Response(200, text=mpd_text)
    )
    video_route = respx.get("https://cdn.example.com/ll/stream_01/Segment-540000000.m4v").mock(
        return_value=httpx.Response(200, content=b"h264-segment")
    )

    target = StreamTarget(
        name="ll-dash-test",
        url="https://cdn.example.com/ll/manifest.mpd",
        protocol="dash",
        variant_selection="lowest",
    )
    async with httpx.AsyncClient() as client:
        result = await check_dash_stream(client, target, GlobalConfig())

    assert result.healthy is True
    assert video_route.called
    assert result.abr_variants_count == 2  # Excludes image/jpeg thumbnail track
    assert result.media_sequence == 27  # 540000000 // 20000000
