"""Unit tests for StallTracker, ProbeScheduler, and the embedded HTTP endpoints."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from urllib.request import urlopen

import httpx
import respx
from prometheus_client import CollectorRegistry

from stream_probe.config import AppConfig, GlobalConfig, StreamTarget
from stream_probe.ffprobe_inspector import FFprobeInspector
from stream_probe.main import create_http_server
from stream_probe.metrics import ProbeMetrics
from stream_probe.models import MediaInfo, ProbeResult
from stream_probe.scheduler import ProbeScheduler, StallTracker

FIXTURES = Path(__file__).parent / "fixtures"


def _make_live_result(seq: int, seg: str, ts: float) -> ProbeResult:
    return ProbeResult(
        stream_name="live-channel",
        url="https://example.com/live.m3u8",
        protocol="hls",
        stream_type="live",
        timestamp=ts,
        healthy=True,
        manifest_status_code=200,
        media_sequence=seq,
        last_segment_id=seg,
        is_live=True,
    )


def test_stall_tracker_detects_freeze_and_recovers() -> None:
    tracker = StallTracker()

    # T=0: initial observation
    r0 = tracker.evaluate(_make_live_result(100, "seg_102.ts", ts=1000.0), threshold_seconds=20.0)
    assert r0.healthy is True
    assert r0.is_stalled is False
    assert r0.stall_duration_seconds == 0.0

    # T=10: unchanged, below 20s threshold
    r1 = tracker.evaluate(_make_live_result(100, "seg_102.ts", ts=1010.0), threshold_seconds=20.0)
    assert r1.healthy is True
    assert r1.is_stalled is False
    assert r1.stall_duration_seconds == 10.0

    # T=22: unchanged past 20s threshold -> STALLED!
    r2 = tracker.evaluate(_make_live_result(100, "seg_102.ts", ts=1022.0), threshold_seconds=20.0)
    assert r2.healthy is False
    assert r2.is_stalled is True
    assert r2.error_type == "stall"
    assert r2.stall_duration_seconds == 22.0

    # T=30: sequence advances -> RECOVERED!
    r3 = tracker.evaluate(_make_live_result(101, "seg_103.ts", ts=1030.0), threshold_seconds=20.0)
    assert r3.healthy is True
    assert r3.is_stalled is False
    assert r3.stall_duration_seconds == 0.0


def test_stall_tracker_never_flags_vod() -> None:
    tracker = StallTracker()
    for ts in (1000.0, 1030.0, 1100.0):
        vod = ProbeResult(
            stream_name="vod-movie",
            url="https://example.com/vod.m3u8",
            protocol="hls",
            stream_type="vod",
            timestamp=ts,
            healthy=True,
            media_sequence=0,
            last_segment_id="seg_001.ts",
            is_live=False,
        )
        evaluated = tracker.evaluate(vod, threshold_seconds=10.0)
        assert evaluated.healthy is True
        assert evaluated.is_stalled is False


@respx.mock
async def test_scheduler_run_once_and_http_endpoints(monkeypatch) -> None:
    master_text = (FIXTURES / "hls_master.m3u8").read_text(encoding="utf-8")
    media_text = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:4\n"
        "#EXT-X-TARGETDURATION:2\n"
        "#EXT-X-MEDIA-SEQUENCE:100\n"
        "#EXTINF:2.000,\n"
        "seg_100.ts\n"
        "#EXTINF:2.000,\n"
        "seg_102.ts\n"
    )

    respx.get("https://cdn.example.com/live/master.m3u8").mock(
        return_value=httpx.Response(200, text=master_text)
    )
    respx.get("https://cdn.example.com/live/variant_360p.m3u8").mock(
        return_value=httpx.Response(200, text=media_text)
    )
    respx.get("https://cdn.example.com/live/seg_102.ts").mock(
        return_value=httpx.Response(200, content=b"\x47" * 2048)
    )

    cfg = AppConfig(
        global_config=GlobalConfig(ffprobe_enabled=True),
        streams=[
            StreamTarget(
                name="demo-hls",
                url="https://cdn.example.com/live/master.m3u8",
                protocol="hls",
            )
        ],
    )
    metrics = ProbeMetrics(registry=CollectorRegistry())
    inspector = FFprobeInspector()
    monkeypatch.setattr(FFprobeInspector, "is_available", property(lambda self: True))

    async def fake_inspect_bytes(data: bytes, *, timeout_seconds: float = 12.0) -> MediaInfo:
        return MediaInfo(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            width=640,
            height=360,
            fps=25.0,
            bitrate_bps=658_000,
        )

    monkeypatch.setattr(inspector, "inspect_bytes", fake_inspect_bytes)

    scheduler = ProbeScheduler(config=cfg, metrics=metrics, ffprobe=inspector)
    results = await scheduler.run_once()

    assert len(results) == 1
    assert results[0].healthy is True
    assert results[0].media_info is not None
    assert results[0].media_info.video_codec == "h264"
    # Raw segment bytes must be released after ffprobe inspection
    assert results[0].segment is not None
    assert results[0].segment.content is None

    # Verify embedded HTTP endpoints (/healthz, /readyz, /metrics, /api/v1/status)
    server = create_http_server("127.0.0.1", 0, metrics, scheduler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{port}/healthz") as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["status"] == "ok"

        with urlopen(f"http://127.0.0.1:{port}/readyz") as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["status"] == "ready"

        with urlopen(f"http://127.0.0.1:{port}/") as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Stream Probe NOC" in html
            assert "/static/app.js" in html

        with urlopen(f"http://127.0.0.1:{port}/static/styles.css") as resp:
            assert resp.status == 200
            assert "segment-strip" in resp.read().decode("utf-8")

        with urlopen(f"http://127.0.0.1:{port}/static/logo.svg") as resp:
            assert resp.status == 200
            assert "<svg" in resp.read().decode("utf-8")

        with urlopen(f"http://127.0.0.1:{port}/favicon.ico") as resp:
            assert resp.status == 200
            assert "<svg" in resp.read().decode("utf-8")

        with urlopen(f"http://127.0.0.1:{port}/api/v1/status") as resp:
            assert resp.status == 200
            body = json.loads(resp.read())
            assert body["summary"]["healthy_streams"] == 1
            assert body["streams"][0]["stream"] == "demo-hls"
            assert "history" not in body["streams"][0]

        with urlopen(f"http://127.0.0.1:{port}/api/v1/history") as resp:
            assert resp.status == 200
            hist_body = json.loads(resp.read())
            assert hist_body["history_capacity"] == 60
            assert len(hist_body["streams"][0]["history"]) == 1
            assert hist_body["streams"][0]["history"][0]["state"] == "healthy"
            assert hist_body["streams"][0]["uptime_percent"] == 100.0

        with urlopen(f"http://127.0.0.1:{port}/metrics") as resp:
            assert resp.status == 200
            metrics_text = resp.read().decode("utf-8")
            assert (
                'stream_probe_up{protocol="hls",stream="demo-hls",stream_type="live"} 1.0'
                in metrics_text
            )
    finally:
        server.shutdown()
        server.server_close()
