"""Unit tests for Prometheus metrics recording and label hygiene."""

from __future__ import annotations

from prometheus_client import CollectorRegistry

from stream_probe.metrics import ProbeMetrics, status_code_class
from stream_probe.models import MediaInfo, ProbeResult, SegmentCheckResult


def test_status_code_class_buckets() -> None:
    assert status_code_class(200) == "2xx"
    assert status_code_class(302) == "3xx"
    assert status_code_class(404) == "4xx"
    assert status_code_class(503) == "5xx"
    assert status_code_class(None) == "error"


def test_record_healthy_result_updates_all_metrics() -> None:
    registry = CollectorRegistry()
    metrics = ProbeMetrics(registry=registry)

    result = ProbeResult(
        stream_name="demo-live",
        url="https://example.com/live.m3u8",
        protocol="hls",
        stream_type="live",
        timestamp=1700000000.0,
        healthy=True,
        manifest_status_code=200,
        manifest_latency_seconds=0.12,
        variant_status_code=200,
        variant_latency_seconds=0.08,
        segment=SegmentCheckResult(
            url="https://example.com/seg1.ts",
            status_code=200,
            latency_seconds=0.25,
            size_bytes=50_000,
            throughput_bps=1_600_000.0,
        ),
        abr_variants_count=4,
        audio_tracks_count=2,
        target_duration_seconds=2.0,
        media_sequence=991,
        program_date_time_drift_seconds=5.5,
        is_live=True,
        is_stalled=False,
        stall_duration_seconds=0.0,
        media_info=MediaInfo(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            width=1280,
            height=720,
            fps=25.0,
            bitrate_bps=1_500_000,
        ),
    )

    metrics.record(result)

    assert (
        registry.get_sample_value(
            "stream_probe_up",
            {"stream": "demo-live", "protocol": "hls", "stream_type": "live"},
        )
        == 1.0
    )
    assert (
        registry.get_sample_value(
            "stream_probe_abr_variants_count", {"stream": "demo-live", "protocol": "hls"}
        )
        == 4.0
    )
    assert (
        registry.get_sample_value(
            "stream_probe_media_sequence", {"stream": "demo-live", "protocol": "hls"}
        )
        == 991.0
    )
    assert (
        registry.get_sample_value(
            "stream_probe_media_has_audio", {"stream": "demo-live", "protocol": "hls"}
        )
        == 1.0
    )
    assert (
        registry.get_sample_value(
            "stream_probe_media_info",
            {
                "stream": "demo-live",
                "protocol": "hls",
                "video_codec": "h264",
                "audio_codec": "aac",
                "resolution": "1280x720",
            },
        )
        == 1.0
    )


def test_stale_media_info_labels_are_removed_on_codec_change() -> None:
    registry = CollectorRegistry()
    metrics = ProbeMetrics(registry=registry)

    r1 = ProbeResult(
        stream_name="adaptive-stream",
        url="https://example.com/live.m3u8",
        protocol="hls",
        stream_type="live",
        timestamp=100.0,
        healthy=True,
        manifest_status_code=200,
        media_info=MediaInfo(
            has_video=True,
            has_audio=True,
            video_codec="h264",
            audio_codec="aac",
            width=640,
            height=360,
        ),
    )
    r2 = ProbeResult(
        stream_name="adaptive-stream",
        url="https://example.com/live.m3u8",
        protocol="hls",
        stream_type="live",
        timestamp=160.0,
        healthy=True,
        manifest_status_code=200,
        media_info=MediaInfo(
            has_video=True,
            has_audio=True,
            video_codec="hevc",
            audio_codec="aac",
            width=1920,
            height=1080,
        ),
    )

    metrics.record(r1)
    metrics.record(r2)

    assert (
        registry.get_sample_value(
            "stream_probe_media_info",
            {
                "stream": "adaptive-stream",
                "protocol": "hls",
                "video_codec": "h264",
                "audio_codec": "aac",
                "resolution": "640x360",
            },
        )
        is None
    )
    assert (
        registry.get_sample_value(
            "stream_probe_media_info",
            {
                "stream": "adaptive-stream",
                "protocol": "hls",
                "video_codec": "hevc",
                "audio_codec": "aac",
                "resolution": "1920x1080",
            },
        )
        == 1.0
    )


def test_unhealthy_stalled_result_increments_error_counter() -> None:
    registry = CollectorRegistry()
    metrics = ProbeMetrics(registry=registry)

    stalled = ProbeResult(
        stream_name="frozen-live",
        url="https://example.com/live.m3u8",
        protocol="hls",
        stream_type="live",
        timestamp=200.0,
        healthy=False,
        manifest_status_code=200,
        is_live=True,
        is_stalled=True,
        stall_duration_seconds=35.0,
        error="Live stream stalled",
        error_type="stall",
    )
    metrics.record(stalled)

    assert (
        registry.get_sample_value(
            "stream_probe_live_stalled", {"stream": "frozen-live", "protocol": "hls"}
        )
        == 1.0
    )
    assert (
        registry.get_sample_value(
            "stream_probe_errors_total",
            {"stream": "frozen-live", "protocol": "hls", "error_type": "stall"},
        )
        == 1.0
    )
