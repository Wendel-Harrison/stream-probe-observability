"""Unit tests for the async HLS checker using mocked HTTP responses."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import m3u8
import pytest
import respx

from stream_probe.config import GlobalConfig, StreamTarget
from stream_probe.hls_checker import (
    check_hls_stream,
    compute_pdt_drift_seconds,
    parse_hls_byterange,
    select_hls_variant,
)

FIXTURES = Path(__file__).parent / "fixtures"


def test_select_hls_variant_ignores_audio_only_renditions() -> None:
    master_text = (FIXTURES / "hls_master.m3u8").read_text(encoding="utf-8")
    parsed = m3u8.loads(master_text, uri="https://cdn.example.com/live/master.m3u8")

    lowest, count = select_hls_variant(parsed.playlists, strategy="lowest")
    highest, _ = select_hls_variant(parsed.playlists, strategy="highest")
    middle, _ = select_hls_variant(parsed.playlists, strategy="middle")

    assert count == 3  # Excludes audio_only_64k.m3u8
    assert lowest.uri == "variant_360p.m3u8"
    assert middle.uri == "variant_720p.m3u8"
    assert highest.uri == "variant_1080p.m3u8"


def test_compute_pdt_drift_seconds() -> None:
    playlist_text = (FIXTURES / "hls_live_seq100.m3u8").read_text(encoding="utf-8")
    parsed = m3u8.loads(playlist_text, uri="https://cdn.example.com/live/variant.m3u8")
    # 3 segments x 2s = 6s after 20:00:00Z -> live edge at 20:00:06Z
    now_utc = datetime(2026, 12, 22, 20, 0, 14, tzinfo=UTC)
    drift = compute_pdt_drift_seconds(parsed, now_utc=now_utc)
    assert drift == pytest.approx(8.0, abs=0.01)


@respx.mock
async def test_check_hls_live_master_and_segment_success() -> None:
    master_text = (FIXTURES / "hls_master.m3u8").read_text(encoding="utf-8")
    live_media_text = (FIXTURES / "hls_live_seq100.m3u8").read_text(encoding="utf-8")

    respx.get("https://cdn.example.com/live/master.m3u8").mock(
        return_value=httpx.Response(200, text=master_text)
    )
    respx.get("https://cdn.example.com/live/variant_360p.m3u8").mock(
        return_value=httpx.Response(200, text=live_media_text)
    )
    respx.get("https://cdn.example.com/live/seg_102.ts").mock(
        return_value=httpx.Response(200, content=b"\x47" * 4096)
    )

    target = StreamTarget(
        name="test-live-hls",
        url="https://cdn.example.com/live/master.m3u8",
        protocol="hls",
        variant_selection="lowest",
    )
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig(), capture_media_bytes=True)

    assert result.healthy is True
    assert result.is_live is True
    assert result.stream_type == "live"
    assert result.manifest_status_code == 200
    assert result.variant_status_code == 200
    assert result.abr_variants_count == 3
    assert result.audio_tracks_count == 2
    assert result.media_sequence == 100
    assert result.target_duration_seconds == 2.0
    assert result.last_segment_id == "seg_102.ts"
    assert result.segment is not None
    assert result.segment.ok is True
    assert result.segment.size_bytes == 4096
    assert result.segment.content == b"\x47" * 4096


@respx.mock
async def test_check_hls_vod_fmp4_captures_init_section() -> None:
    vod_text = (FIXTURES / "hls_vod_fmp4.m3u8").read_text(encoding="utf-8")

    respx.get("https://cdn.example.com/vod/playlist.m3u8").mock(
        return_value=httpx.Response(200, text=vod_text)
    )
    respx.get("https://cdn.example.com/vod/seg_000.m4s").mock(
        return_value=httpx.Response(200, content=b"moof-mdat-data")
    )
    respx.get("https://cdn.example.com/vod/init.mp4").mock(
        return_value=httpx.Response(200, content=b"ftyp-moov-init")
    )

    target = StreamTarget(
        name="test-vod-fmp4",
        url="https://cdn.example.com/vod/playlist.m3u8",
        protocol="hls",
    )
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig(), capture_media_bytes=True)

    assert result.healthy is True
    assert result.is_live is False
    assert result.stream_type == "vod"
    assert result.segment is not None
    assert result.segment.init_content == b"ftyp-moov-init"
    assert result.segment.content == b"moof-mdat-data"


@respx.mock
async def test_check_hls_segment_503_failure() -> None:
    live_media_text = (FIXTURES / "hls_live_seq100.m3u8").read_text(encoding="utf-8")
    respx.get("https://cdn.example.com/live/index.m3u8").mock(
        return_value=httpx.Response(200, text=live_media_text)
    )
    respx.get("https://cdn.example.com/live/seg_102.ts").mock(
        return_value=httpx.Response(503, text="Origin overloaded")
    )

    target = StreamTarget(name="broken-seg", url="https://cdn.example.com/live/index.m3u8")
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig())

    assert result.healthy is False
    assert result.error_type == "http_error"
    assert result.segment is not None
    assert result.segment.status_code == 503


@respx.mock
async def test_check_hls_invalid_manifest_header() -> None:
    respx.get("https://cdn.example.com/bad.m3u8").mock(
        return_value=httpx.Response(200, text="<html>Not an m3u8</html>")
    )
    target = StreamTarget(name="bad-hls", url="https://cdn.example.com/bad.m3u8")
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig())

    assert result.healthy is False
    assert result.error_type == "parse_error"
    assert "#EXTM3U" in (result.error or "")


@respx.mock
async def test_check_hls_manifest_timeout() -> None:
    respx.get("https://cdn.example.com/slow.m3u8").mock(
        side_effect=httpx.ReadTimeout("Timed out waiting for origin")
    )
    target = StreamTarget(name="slow-hls", url="https://cdn.example.com/slow.m3u8")
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig())

    assert result.healthy is False
    assert result.error_type == "timeout"
    assert result.manifest_status_code is None


def test_parse_hls_byterange() -> None:
    assert parse_hls_byterange("718@0") == "bytes=0-717"
    assert parse_hls_byterange('"1000@500"') == "bytes=500-1499"
    assert parse_hls_byterange("invalid") is None
    assert parse_hls_byterange(None) is None


@respx.mock
async def test_check_hls_byterange_sends_range_header() -> None:
    playlist_text = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        '#EXT-X-MAP:URI="main.mp4",BYTERANGE="718@0"\n'
        "#EXTINF:6.0,\n"
        "#EXT-X-BYTERANGE:1024@718\n"
        "main.mp4\n"
        "#EXT-X-ENDLIST\n"
    )
    respx.get("https://cdn.example.com/cmaf/prog.m3u8").mock(
        return_value=httpx.Response(200, text=playlist_text)
    )
    seg_route = respx.get(
        "https://cdn.example.com/cmaf/main.mp4", headers={"Range": "bytes=718-1741"}
    ).mock(return_value=httpx.Response(206, content=b"segment-bytes"))
    init_route = respx.get(
        "https://cdn.example.com/cmaf/main.mp4", headers={"Range": "bytes=0-717"}
    ).mock(return_value=httpx.Response(206, content=b"init-bytes"))

    target = StreamTarget(name="cmaf-range", url="https://cdn.example.com/cmaf/prog.m3u8")
    async with httpx.AsyncClient() as client:
        result = await check_hls_stream(client, target, GlobalConfig(), capture_media_bytes=True)

    assert result.healthy is True
    assert seg_route.called
    assert init_route.called
    assert result.segment is not None
    assert result.segment.status_code == 206
    assert result.segment.init_content == b"init-bytes"
    assert result.segment.content == b"segment-bytes"
