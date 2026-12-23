"""Prometheus metrics registry and probe result exporter."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from stream_probe import __version__
from stream_probe.models import ProbeResult

_LATENCY_BUCKETS = (0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)


def status_code_class(code: int | None) -> str:
    """Bucket an HTTP status code into 2xx/3xx/4xx/5xx/error for low-cardinality labels."""
    if code is None:
        return "error"
    if 200 <= code < 300:
        return "2xx"
    if 300 <= code < 400:
        return "3xx"
    if 400 <= code < 500:
        return "4xx"
    if 500 <= code < 600:
        return "5xx"
    return "other"


class ProbeMetrics:
    """Encapsulates all Prometheus metrics for stream-probe-observability."""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry if registry is not None else CollectorRegistry()
        self._up_labels: dict[str, tuple[str, str, str]] = {}
        self._media_info_labels: dict[str, tuple[str, str, str, str, str]] = {}

        self.build_info = Gauge(
            "stream_probe_build_info",
            "Build and version metadata for stream-probe-observability.",
            ["version"],
            registry=self.registry,
        )
        self.build_info.labels(version=__version__).set(1)

        self.targets_configured = Gauge(
            "stream_probe_targets_configured",
            "Number of enabled stream targets currently monitored.",
            registry=self.registry,
        )
        self.targets_healthy = Gauge(
            "stream_probe_targets_healthy",
            "Number of monitored stream targets currently healthy.",
            registry=self.registry,
        )

        self.stream_up = Gauge(
            "stream_probe_up",
            "Stream health status (1 = healthy, 0 = unhealthy or stalled).",
            ["stream", "protocol", "stream_type"],
            registry=self.registry,
        )
        self.http_status_code = Gauge(
            "stream_probe_http_status_code",
            "Last observed HTTP status code (0 on network/timeout error).",
            ["stream", "protocol", "resource"],
            registry=self.registry,
        )
        self.http_requests_total = Counter(
            "stream_probe_http_requests_total",
            "Total HTTP probe requests by resource and status class.",
            ["stream", "protocol", "resource", "status_class"],
            registry=self.registry,
        )

        self.manifest_latency_seconds = Gauge(
            "stream_probe_manifest_latency_seconds",
            "Last manifest fetch latency in seconds.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.manifest_fetch_duration = Histogram(
            "stream_probe_manifest_fetch_duration_seconds",
            "Histogram of manifest fetch durations in seconds.",
            ["stream", "protocol"],
            buckets=_LATENCY_BUCKETS,
            registry=self.registry,
        )
        self.segment_latency_seconds = Gauge(
            "stream_probe_segment_latency_seconds",
            "Last media segment download latency in seconds.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.segment_fetch_duration = Histogram(
            "stream_probe_segment_fetch_duration_seconds",
            "Histogram of media segment download durations in seconds.",
            ["stream", "protocol"],
            buckets=_LATENCY_BUCKETS,
            registry=self.registry,
        )
        self.segment_size_bytes = Gauge(
            "stream_probe_segment_size_bytes",
            "Size of the last fetched media segment in bytes.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.segment_throughput_bps = Gauge(
            "stream_probe_segment_throughput_bps",
            "Effective download throughput for the last media segment in bits per second.",
            ["stream", "protocol"],
            registry=self.registry,
        )

        self.abr_variants_count = Gauge(
            "stream_probe_abr_variants_count",
            "Number of video ABR renditions/representations advertised in the manifest.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.audio_tracks_count = Gauge(
            "stream_probe_audio_tracks_count",
            "Number of audio tracks/groups advertised in the manifest.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.target_duration_seconds = Gauge(
            "stream_probe_target_duration_seconds",
            "Target or representative segment duration advertised in the manifest.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_sequence = Gauge(
            "stream_probe_media_sequence",
            "Latest HLS EXT-X-MEDIA-SEQUENCE or MPEG-DASH live segment number.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.live_stalled = Gauge(
            "stream_probe_live_stalled",
            "1 if a live stream manifest sequence is frozen past the stall threshold, else 0.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.stall_duration_seconds = Gauge(
            "stream_probe_stall_duration_seconds",
            "Elapsed seconds since the last observed sequence/segment change on a live stream.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.pdt_drift_seconds = Gauge(
            "stream_probe_program_date_time_drift_seconds",
            "Estimated live-edge drift in seconds from EXT-X-PROGRAM-DATE-TIME.",
            ["stream", "protocol"],
            registry=self.registry,
        )

        self.media_has_video = Gauge(
            "stream_probe_media_has_video",
            "1 if ffprobe detected a valid video elementary stream, else 0.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_has_audio = Gauge(
            "stream_probe_media_has_audio",
            "1 if ffprobe detected a valid audio elementary stream, else 0.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_video_width = Gauge(
            "stream_probe_media_video_width",
            "Video width in pixels reported by ffprobe.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_video_height = Gauge(
            "stream_probe_media_video_height",
            "Video height in pixels reported by ffprobe.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_video_fps = Gauge(
            "stream_probe_media_video_fps",
            "Video frame rate reported by ffprobe.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_bitrate_bps = Gauge(
            "stream_probe_media_bitrate_bps",
            "Measured or declared stream bitrate in bits per second reported by ffprobe.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.media_info = Gauge(
            "stream_probe_media_info",
            "Info metric carrying ffprobe video/audio codec and resolution labels.",
            ["stream", "protocol", "video_codec", "audio_codec", "resolution"],
            registry=self.registry,
        )

        self.last_probe_timestamp = Gauge(
            "stream_probe_last_probe_timestamp_seconds",
            "Unix timestamp of the last completed probe cycle for this stream.",
            ["stream", "protocol"],
            registry=self.registry,
        )
        self.errors_total = Counter(
            "stream_probe_errors_total",
            "Total probe errors by stream, protocol, and error type.",
            ["stream", "protocol", "error_type"],
            registry=self.registry,
        )

    def set_fleet_summary(self, configured: int, healthy: int) -> None:
        self.targets_configured.set(configured)
        self.targets_healthy.set(healthy)

    def record(self, result: ProbeResult) -> None:
        """Update all Prometheus gauges, histograms, and counters from a ProbeResult."""
        stream = result.stream_name
        proto = result.protocol
        stype = result.stream_type or "unknown"

        # Clean up stale label set if stream_type transitions from 'unknown' to 'live'/'vod'
        up_key = (stream, proto, stype)
        prev_up = self._up_labels.get(stream)
        if prev_up is not None and prev_up != up_key:
            self.stream_up.remove(*prev_up)
        self._up_labels[stream] = up_key
        self.stream_up.labels(*up_key).set(1 if result.healthy else 0)

        self.last_probe_timestamp.labels(stream=stream, protocol=proto).set(result.timestamp)

        # Manifest HTTP metrics
        self.http_status_code.labels(stream=stream, protocol=proto, resource="manifest").set(
            result.manifest_status_code or 0
        )
        self.http_requests_total.labels(
            stream=stream,
            protocol=proto,
            resource="manifest",
            status_class=status_code_class(result.manifest_status_code),
        ).inc()
        self.manifest_latency_seconds.labels(stream=stream, protocol=proto).set(
            result.manifest_latency_seconds
        )
        self.manifest_fetch_duration.labels(stream=stream, protocol=proto).observe(
            result.manifest_latency_seconds
        )

        # Variant playlist HTTP metrics (HLS master playlists)
        if result.variant_status_code is not None or result.variant_latency_seconds is not None:
            self.http_status_code.labels(
                stream=stream, protocol=proto, resource="variant_manifest"
            ).set(result.variant_status_code or 0)
            self.http_requests_total.labels(
                stream=stream,
                protocol=proto,
                resource="variant_manifest",
                status_class=status_code_class(result.variant_status_code),
            ).inc()

        # Segment metrics
        if result.segment is not None:
            seg = result.segment
            self.http_status_code.labels(stream=stream, protocol=proto, resource="segment").set(
                seg.status_code or 0
            )
            self.http_requests_total.labels(
                stream=stream,
                protocol=proto,
                resource="segment",
                status_class=status_code_class(seg.status_code),
            ).inc()
            self.segment_latency_seconds.labels(stream=stream, protocol=proto).set(
                seg.latency_seconds
            )
            self.segment_fetch_duration.labels(stream=stream, protocol=proto).observe(
                seg.latency_seconds
            )
            self.segment_size_bytes.labels(stream=stream, protocol=proto).set(seg.size_bytes)
            if seg.throughput_bps is not None:
                self.segment_throughput_bps.labels(stream=stream, protocol=proto).set(
                    seg.throughput_bps
                )

        # Manifest structure & continuity
        if result.abr_variants_count > 0:
            self.abr_variants_count.labels(stream=stream, protocol=proto).set(
                result.abr_variants_count
            )
        self.audio_tracks_count.labels(stream=stream, protocol=proto).set(result.audio_tracks_count)
        if result.target_duration_seconds is not None:
            self.target_duration_seconds.labels(stream=stream, protocol=proto).set(
                result.target_duration_seconds
            )
        if result.media_sequence is not None:
            self.media_sequence.labels(stream=stream, protocol=proto).set(result.media_sequence)

        self.live_stalled.labels(stream=stream, protocol=proto).set(1 if result.is_stalled else 0)
        self.stall_duration_seconds.labels(stream=stream, protocol=proto).set(
            result.stall_duration_seconds
        )
        if result.program_date_time_drift_seconds is not None:
            self.pdt_drift_seconds.labels(stream=stream, protocol=proto).set(
                result.program_date_time_drift_seconds
            )

        # Media metadata from ffprobe
        if result.media_info is not None and result.media_info.error is None:
            info = result.media_info
            self.media_has_video.labels(stream=stream, protocol=proto).set(
                1 if info.has_video else 0
            )
            self.media_has_audio.labels(stream=stream, protocol=proto).set(
                1 if info.has_audio else 0
            )
            if info.width is not None:
                self.media_video_width.labels(stream=stream, protocol=proto).set(info.width)
            if info.height is not None:
                self.media_video_height.labels(stream=stream, protocol=proto).set(info.height)
            if info.fps is not None:
                self.media_video_fps.labels(stream=stream, protocol=proto).set(info.fps)
            if info.bitrate_bps is not None:
                self.media_bitrate_bps.labels(stream=stream, protocol=proto).set(info.bitrate_bps)

            info_key = (
                stream,
                proto,
                info.video_codec or "none",
                info.audio_codec or "none",
                info.resolution,
            )
            prev_info = self._media_info_labels.get(stream)
            if prev_info is not None and prev_info != info_key:
                self.media_info.remove(*prev_info)
            self._media_info_labels[stream] = info_key
            self.media_info.labels(*info_key).set(1)
        elif result.media_info is not None and result.media_info.error:
            self.errors_total.labels(
                stream=stream, protocol=proto, error_type="ffprobe_error"
            ).inc()

        # Probe errors
        if not result.healthy and result.error_type:
            self.errors_total.labels(
                stream=stream, protocol=proto, error_type=result.error_type
            ).inc()
