"""Unit tests for ffprobe JSON parsing, caching, and subprocess safety."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from stream_probe.ffprobe_inspector import (
    FFprobeInspector,
    parse_ffprobe_output,
    parse_fraction,
)
from stream_probe.models import MediaInfo

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("30000/1001", 29.97002997),
        ("25/1", 25.0),
        ("60", 60.0),
        ("0/0", None),
        ("0/1", None),
        ("bad/val", None),
        (None, None),
    ],
)
def test_parse_fraction(raw: str | None, expected: float | None) -> None:
    actual = parse_fraction(raw)
    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected, abs=1e-4)


def test_parse_ffprobe_output_full_av() -> None:
    payload = json.loads((FIXTURES / "ffprobe_sample.json").read_text(encoding="utf-8"))
    info = parse_ffprobe_output(payload, inspected_at=1000.0)

    assert info.has_video is True
    assert info.has_audio is True
    assert info.video_codec == "h264"
    assert info.audio_codec == "aac"
    assert info.width == 1280
    assert info.height == 720
    assert info.resolution == "1280x720"
    assert info.fps == pytest.approx(29.97, abs=0.01)
    assert info.bitrate_bps == 1385000
    assert info.audio_channels == 2
    assert info.audio_sample_rate == 48000
    assert info.error is None


def test_parse_ffprobe_output_bitrate_fallback_from_size() -> None:
    payload = {
        "streams": [{"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080}],
        "format": {"duration": "2.0"},
    }
    info = parse_ffprobe_output(payload, sample_size_bytes=250_000)
    assert info.has_video is True
    assert info.has_audio is False
    assert info.video_codec == "hevc"
    assert info.bitrate_bps == 1_000_000


def test_merge_audio_for_demuxed_dash_tracks() -> None:
    video = MediaInfo(
        has_video=True,
        has_audio=False,
        video_codec="h264",
        width=640,
        height=360,
        bitrate_bps=300_000,
    )
    audio = MediaInfo(
        has_video=False,
        has_audio=True,
        audio_codec="aac",
        audio_channels=2,
        audio_sample_rate=48000,
        bitrate_bps=64_000,
    )
    merged = video.merge_audio(audio)
    assert merged.has_video is True
    assert merged.has_audio is True
    assert merged.video_codec == "h264"
    assert merged.audio_codec == "aac"
    assert merged.bitrate_bps == 364_000
    assert merged.audio_channels == 2


def test_ffprobe_cache_ttl() -> None:
    inspector = FFprobeInspector()
    assert inspector.should_inspect("stream-a", interval_seconds=60, now=100.0) is True

    info = MediaInfo(has_video=True, has_audio=True, video_codec="h264", audio_codec="aac")
    inspector.store_cache("stream-a", info, now=100.0)

    assert inspector.should_inspect("stream-a", interval_seconds=60, now=130.0) is False
    assert inspector.should_inspect("stream-a", interval_seconds=60, now=161.0) is True
    assert inspector.get_cached("stream-a") == info


async def test_ffprobe_timeout_kills_process(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.kill = MagicMock()
    mock_proc.wait = AsyncMock(return_value=-9)

    async def slow_communicate(input: bytes | None = None) -> tuple[bytes, bytes]:
        await asyncio.sleep(5)
        return b"", b""

    mock_proc.communicate = slow_communicate

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffprobe")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=mock_proc))

    inspector = FFprobeInspector()
    info = await inspector.inspect_bytes(b"fake-ts", timeout_seconds=0.05)

    assert info.error is not None
    assert "timed out" in info.error
    mock_proc.kill.assert_called_once()
