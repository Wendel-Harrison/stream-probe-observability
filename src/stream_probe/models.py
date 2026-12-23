"""Strongly typed domain models for stream probe results."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(slots=True)
class MediaInfo:
    """Media stream metadata extracted by ffprobe."""

    has_video: bool = False
    has_audio: bool = False
    video_codec: str | None = None
    audio_codec: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    bitrate_bps: int | None = None
    duration_seconds: float | None = None
    audio_channels: int | None = None
    audio_sample_rate: int | None = None
    error: str | None = None
    inspected_at: float | None = None

    @property
    def resolution(self) -> str:
        """Human-readable WxH resolution string."""
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return "unknown"

    def merge_audio(self, other: MediaInfo) -> MediaInfo:
        """Merge audio metadata from a separate audio segment (common in MPEG-DASH)."""
        if not other.has_audio:
            return self
        return MediaInfo(
            has_video=self.has_video,
            has_audio=True,
            video_codec=self.video_codec,
            audio_codec=self.audio_codec or other.audio_codec,
            width=self.width,
            height=self.height,
            fps=self.fps,
            bitrate_bps=(self.bitrate_bps or 0) + (other.bitrate_bps or 0) or None,
            duration_seconds=self.duration_seconds or other.duration_seconds,
            audio_channels=self.audio_channels or other.audio_channels,
            audio_sample_rate=self.audio_sample_rate or other.audio_sample_rate,
            error=self.error,
            inspected_at=self.inspected_at or other.inspected_at,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize metadata for JSON API and structured logs."""
        return {
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "resolution": self.resolution,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 3) if self.fps is not None else None,
            "bitrate_bps": self.bitrate_bps,
            "duration_seconds": (
                round(self.duration_seconds, 3) if self.duration_seconds is not None else None
            ),
            "audio_channels": self.audio_channels,
            "audio_sample_rate": self.audio_sample_rate,
            "error": self.error,
            "inspected_at": self.inspected_at,
        }


@dataclass(slots=True)
class SegmentCheckResult:
    """Result of fetching a media segment (and optional CMAF/fMP4 init segment)."""

    url: str
    status_code: int | None
    latency_seconds: float
    size_bytes: int = 0
    throughput_bps: float | None = None
    error: str | None = None
    content: bytes | None = field(default=None, repr=False)
    init_content: bytes | None = field(default=None, repr=False)
    audio_content: bytes | None = field(default=None, repr=False)
    audio_init_content: bytes | None = field(default=None, repr=False)

    @property
    def ok(self) -> bool:
        return self.error is None and self.status_code in {200, 206} and self.size_bytes > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status_code": self.status_code,
            "latency_ms": round(self.latency_seconds * 1000, 2),
            "size_bytes": self.size_bytes,
            "throughput_bps": round(self.throughput_bps, 2) if self.throughput_bps else None,
            "error": self.error,
        }


@dataclass(slots=True)
class ProbeResult:
    """Aggregated result of a single stream health probe cycle."""

    stream_name: str
    url: str
    protocol: str
    stream_type: str
    timestamp: float
    healthy: bool
    manifest_status_code: int | None = None
    manifest_latency_seconds: float = 0.0
    variant_status_code: int | None = None
    variant_latency_seconds: float | None = None
    segment: SegmentCheckResult | None = None
    abr_variants_count: int = 0
    audio_tracks_count: int = 0
    target_duration_seconds: float | None = None
    media_sequence: int | None = None
    last_segment_id: str | None = None
    program_date_time_drift_seconds: float | None = None
    is_live: bool = False
    is_stalled: bool = False
    stall_duration_seconds: float = 0.0
    media_info: MediaInfo | None = None
    error: str | None = None
    error_type: str | None = None
    tags: dict[str, str] = field(default_factory=dict)

    def health_state(self, *, warn_latency_seconds: float = 1.5) -> str:
        """Return normalized NOC health state: healthy, warn, stall, or error."""
        if self.is_stalled:
            return "stall"
        if not self.healthy:
            return "error"
        seg_lat = self.segment.latency_seconds if self.segment else 0.0
        if (
            self.manifest_latency_seconds >= warn_latency_seconds
            or seg_lat >= warn_latency_seconds
            or (
                self.program_date_time_drift_seconds is not None
                and self.program_date_time_drift_seconds >= 30.0
            )
        ):
            return "warn"
        return "healthy"

    def to_tick(self, *, warn_latency_seconds: float = 1.5) -> dict[str, Any]:
        """Serialize a compact history tick for the NOC segment health strip."""
        return {
            "timestamp": round(self.timestamp, 3),
            "timestamp_utc": datetime.fromtimestamp(self.timestamp, tz=UTC).isoformat(),
            "state": self.health_state(warn_latency_seconds=warn_latency_seconds),
            "healthy": self.healthy,
            "is_stalled": self.is_stalled,
            "stall_duration_seconds": round(self.stall_duration_seconds, 1),
            "manifest_status_code": self.manifest_status_code,
            "manifest_latency_ms": round(self.manifest_latency_seconds * 1000, 1),
            "segment_status_code": self.segment.status_code if self.segment else None,
            "segment_latency_ms": (
                round(self.segment.latency_seconds * 1000, 1) if self.segment else None
            ),
            "segment_size_bytes": self.segment.size_bytes if self.segment else 0,
            "throughput_bps": (
                round(self.segment.throughput_bps, 0)
                if self.segment and self.segment.throughput_bps is not None
                else None
            ),
            "media_sequence": self.media_sequence,
            "pdt_drift_seconds": (
                round(self.program_date_time_drift_seconds, 1)
                if self.program_date_time_drift_seconds is not None
                else None
            ),
            "error": self.error,
            "error_type": self.error_type,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize probe result into a JSON-friendly dictionary (no raw bytes)."""
        return {
            "timestamp_utc": datetime.fromtimestamp(self.timestamp, tz=UTC).isoformat(),
            "stream": self.stream_name,
            "url": self.url,
            "protocol": self.protocol,
            "stream_type": self.stream_type,
            "healthy": self.healthy,
            "state": self.health_state(),
            "is_live": self.is_live,
            "is_stalled": self.is_stalled,
            "stall_duration_seconds": round(self.stall_duration_seconds, 2),
            "manifest_status_code": self.manifest_status_code,
            "manifest_latency_ms": round(self.manifest_latency_seconds * 1000, 2),
            "variant_status_code": self.variant_status_code,
            "variant_latency_ms": (
                round(self.variant_latency_seconds * 1000, 2)
                if self.variant_latency_seconds is not None
                else None
            ),
            "segment": self.segment.to_dict() if self.segment else None,
            "abr_variants_count": self.abr_variants_count,
            "audio_tracks_count": self.audio_tracks_count,
            "target_duration_seconds": self.target_duration_seconds,
            "media_sequence": self.media_sequence,
            "program_date_time_drift_seconds": (
                round(self.program_date_time_drift_seconds, 2)
                if self.program_date_time_drift_seconds is not None
                else None
            ),
            "media_info": self.media_info.to_dict() if self.media_info else None,
            "error": self.error,
            "error_type": self.error_type,
            "tags": self.tags,
        }
