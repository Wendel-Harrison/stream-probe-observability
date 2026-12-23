"""Async stream probe scheduler, live-stall tracker, and ffprobe coordinator."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from stream_probe.config import AppConfig, StreamTarget
from stream_probe.dash_checker import check_dash_stream
from stream_probe.ffprobe_inspector import FFprobeInspector
from stream_probe.hls_checker import check_hls_stream
from stream_probe.metrics import ProbeMetrics
from stream_probe.models import ProbeResult

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LiveStallState:
    """Tracks the last observed live media sequence / segment identifier."""

    last_sequence: int | None
    last_segment_id: str | None
    last_change_ts: float


class StallTracker:
    """Detects live stream manifest stalls when sequence numbers stop advancing."""

    def __init__(self) -> None:
        self._states: dict[str, LiveStallState] = {}

    def evaluate(self, result: ProbeResult, threshold_seconds: float) -> ProbeResult:
        """Update stall state for a stream and flag the result if frozen past threshold."""
        if not result.is_live:
            result.is_stalled = False
            result.stall_duration_seconds = 0.0
            return result

        state = self._states.get(result.stream_name)
        if not result.healthy:
            if state is not None:
                result.stall_duration_seconds = max(0.0, result.timestamp - state.last_change_ts)
            return result

        marker_seq = result.media_sequence
        marker_seg = result.last_segment_id

        if state is None:
            self._states[result.stream_name] = LiveStallState(
                last_sequence=marker_seq,
                last_segment_id=marker_seg,
                last_change_ts=result.timestamp,
            )
            result.is_stalled = False
            result.stall_duration_seconds = 0.0
            return result

        changed = (marker_seq != state.last_sequence) or (marker_seg != state.last_segment_id)
        if changed:
            state.last_sequence = marker_seq
            state.last_segment_id = marker_seg
            state.last_change_ts = result.timestamp
            result.is_stalled = False
            result.stall_duration_seconds = 0.0
            return result

        stall_duration = max(0.0, result.timestamp - state.last_change_ts)
        result.stall_duration_seconds = stall_duration
        if stall_duration >= threshold_seconds:
            result.is_stalled = True
            result.healthy = False
            result.error_type = "stall"
            result.error = (
                f"Live stream stalled: media sequence ({marker_seq}) unchanged for "
                f"{stall_duration:.1f}s (threshold {threshold_seconds:.1f}s)"
            )
        else:
            result.is_stalled = False

        return result


class ProbeScheduler:
    """Coordinates periodic async probing of all configured HLS and MPEG-DASH targets."""

    def __init__(
        self,
        config: AppConfig,
        metrics: ProbeMetrics,
        *,
        ffprobe: FFprobeInspector | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.metrics = metrics
        self.ffprobe = ffprobe if ffprobe is not None else FFprobeInspector()
        self._external_client = client
        self.stall_tracker = StallTracker()
        self._semaphore = asyncio.Semaphore(config.global_config.max_concurrency)
        self._latest_results: dict[str, ProbeResult] = {}
        self._history_capacity = 60
        self._history: dict[str, deque[dict[str, Any]]] = {}
        self._completed_probes = 0

    @property
    def is_ready(self) -> bool:
        enabled = self.config.enabled_streams
        if not enabled:
            return True
        return self._completed_probes > 0

    def snapshot(self, *, include_history: bool = False) -> dict[str, Any]:
        """Return a JSON-serializable fleet status snapshot for /api/v1/status & /api/v1/history."""
        results = [self._latest_results[name] for name in sorted(self._latest_results)]
        healthy_count = sum(1 for r in results if r.healthy)
        degraded_count = sum(1 for r in results if r.health_state() == "warn")
        stalled_count = sum(1 for r in results if r.is_stalled)
        active_alerts = self._compute_active_alerts(results)

        streams_payload: list[dict[str, Any]] = []
        for r in results:
            item = r.to_dict()
            ticks = list(self._history.get(r.stream_name, ()))
            if ticks:
                ok_ticks = sum(1 for t in ticks if t["healthy"])
                item["uptime_percent"] = round((ok_ticks / len(ticks)) * 100.0, 1)
                seg_lats = [
                    t["segment_latency_ms"] for t in ticks if t["segment_latency_ms"] is not None
                ]
                item["avg_segment_latency_ms"] = (
                    round(sum(seg_lats) / len(seg_lats), 1) if seg_lats else None
                )
            else:
                item["uptime_percent"] = 100.0 if r.healthy else 0.0
                item["avg_segment_latency_ms"] = (
                    round(r.segment.latency_seconds * 1000, 1) if r.segment else None
                )
            if include_history:
                item["history"] = ticks
            streams_payload.append(item)

        return {
            "server_time_utc": datetime.now(tz=UTC).isoformat(),
            "history_capacity": self._history_capacity,
            "summary": {
                "configured_streams": len(self.config.enabled_streams),
                "reported_streams": len(results),
                "healthy_streams": healthy_count,
                "degraded_streams": degraded_count,
                "unhealthy_streams": len(results) - healthy_count,
                "stalled_streams": stalled_count,
                "active_alerts_count": len(active_alerts),
                "ffprobe_available": self.ffprobe.is_available,
            },
            "alerts": active_alerts,
            "streams": streams_payload,
        }

    @staticmethod
    def _compute_active_alerts(results: list[ProbeResult]) -> list[dict[str, Any]]:
        """Derive live operational alerts directly from current probe results."""
        alerts: list[dict[str, Any]] = []
        now_iso = datetime.now(tz=UTC).isoformat()
        for r in results:
            if r.is_stalled:
                alerts.append(
                    {
                        "name": "StreamStalled",
                        "severity": "critical",
                        "stream": r.stream_name,
                        "protocol": r.protocol,
                        "summary": f"Live manifest frozen for {r.stall_duration_seconds:.0f}s (seq {r.media_sequence})",
                        "timestamp_utc": now_iso,
                    }
                )
            elif not r.healthy:
                alerts.append(
                    {
                        "name": "StreamDown",
                        "severity": "critical",
                        "stream": r.stream_name,
                        "protocol": r.protocol,
                        "summary": r.error or "Stream probe failed",
                        "timestamp_utc": now_iso,
                    }
                )
            else:
                seg_lat = r.segment.latency_seconds if r.segment else 0.0
                if r.manifest_latency_seconds >= 1.5:
                    alerts.append(
                        {
                            "name": "HighManifestLatency",
                            "severity": "warning",
                            "stream": r.stream_name,
                            "protocol": r.protocol,
                            "summary": f"Manifest latency at {r.manifest_latency_seconds * 1000:.0f} ms (threshold 1500 ms)",
                            "timestamp_utc": now_iso,
                        }
                    )
                if seg_lat >= 2.0:
                    alerts.append(
                        {
                            "name": "HighSegmentLatency",
                            "severity": "warning",
                            "stream": r.stream_name,
                            "protocol": r.protocol,
                            "summary": f"Segment download latency at {seg_lat * 1000:.0f} ms (threshold 2000 ms)",
                            "timestamp_utc": now_iso,
                        }
                    )
                if (
                    r.media_info is not None
                    and r.media_info.error is None
                    and not r.media_info.has_audio
                ):
                    alerts.append(
                        {
                            "name": "MissingAudioTrack",
                            "severity": "warning",
                            "stream": r.stream_name,
                            "protocol": r.protocol,
                            "summary": "ffprobe detected no audio elementary stream",
                            "timestamp_utc": now_iso,
                        }
                    )
        return alerts

    async def probe_target(
        self,
        client: httpx.AsyncClient,
        target: StreamTarget,
    ) -> ProbeResult:
        """Run a full probe cycle (manifest + segment + stall check + cached ffprobe) for one target."""
        global_cfg = self.config.global_config
        ffprobe_enabled = target.effective_ffprobe_enabled(global_cfg) and self.ffprobe.is_available
        ffprobe_interval = target.effective_ffprobe_interval(global_cfg)
        ffprobe_due = ffprobe_enabled and self.ffprobe.should_inspect(target.name, ffprobe_interval)

        async with self._semaphore:
            protocol = target.resolved_protocol
            if protocol == "dash":
                result = await check_dash_stream(
                    client,
                    target,
                    global_cfg,
                    capture_media_bytes=ffprobe_due,
                )
            else:
                result = await check_hls_stream(
                    client,
                    target,
                    global_cfg,
                    capture_media_bytes=ffprobe_due,
                )

        # Evaluate live manifest stall
        stall_threshold = target.effective_stall_threshold(global_cfg)
        self.stall_tracker.evaluate(result, stall_threshold)

        # Inspect media bytes with ffprobe when due; otherwise attach cached metadata
        if ffprobe_due and result.segment is not None and result.segment.ok:
            primary_payload = (result.segment.init_content or b"") + (result.segment.content or b"")
            media_info = await self.ffprobe.inspect_bytes(
                primary_payload,
                timeout_seconds=global_cfg.ffprobe_timeout_seconds,
            )
            if (
                media_info.error is None
                and not media_info.has_audio
                and result.segment.audio_content
            ):
                audio_payload = (
                    result.segment.audio_init_content or b""
                ) + result.segment.audio_content
                audio_info = await self.ffprobe.inspect_bytes(
                    audio_payload,
                    timeout_seconds=global_cfg.ffprobe_timeout_seconds,
                )
                if audio_info.error is None:
                    media_info = media_info.merge_audio(audio_info)

            self.ffprobe.store_cache(target.name, media_info)
            result.media_info = media_info
        elif ffprobe_enabled:
            result.media_info = self.ffprobe.get_cached(target.name)

        # Release raw segment byte buffers immediately to keep resident memory flat
        if result.segment is not None:
            result.segment.content = None
            result.segment.init_content = None
            result.segment.audio_content = None
            result.segment.audio_init_content = None

        self._latest_results[target.name] = result
        ring = self._history.setdefault(target.name, deque(maxlen=self._history_capacity))
        ring.append(result.to_tick())
        self._completed_probes += 1
        self.metrics.record(result)

        healthy_total = sum(1 for item in self._latest_results.values() if item.healthy)
        self.metrics.set_fleet_summary(
            configured=len(self.config.enabled_streams),
            healthy=healthy_total,
        )

        log_level = logging.INFO if result.healthy else logging.WARNING
        logger.log(
            log_level,
            "Probe completed for stream '%s' (%s): healthy=%s",
            result.stream_name,
            result.protocol,
            result.healthy,
            extra={
                "event": "probe_result",
                "probe": result.to_dict(),
            },
        )
        return result

    async def run_once(self) -> list[ProbeResult]:
        """Run a single probe pass across all enabled streams concurrently."""
        enabled = self.config.enabled_streams
        self.metrics.set_fleet_summary(configured=len(enabled), healthy=0)
        if not enabled:
            logger.warning("No enabled stream targets found in configuration")
            return []

        if self._external_client is not None:
            return list(
                await asyncio.gather(
                    *(self.probe_target(self._external_client, target) for target in enabled)
                )
            )

        limits = httpx.Limits(
            max_connections=max(self.config.global_config.max_concurrency * 2, 16),
            max_keepalive_connections=max(self.config.global_config.max_concurrency, 8),
        )
        async with httpx.AsyncClient(limits=limits) as client:
            return list(
                await asyncio.gather(*(self.probe_target(client, target) for target in enabled))
            )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Continuously probe each enabled target on its configured interval until stop_event."""
        enabled = self.config.enabled_streams
        self.metrics.set_fleet_summary(configured=len(enabled), healthy=0)
        if not enabled:
            logger.warning("No enabled stream targets found; idling until shutdown")
            await stop_event.wait()
            return

        limits = httpx.Limits(
            max_connections=max(self.config.global_config.max_concurrency * 2, 16),
            max_keepalive_connections=max(self.config.global_config.max_concurrency, 8),
        )
        async with httpx.AsyncClient(limits=limits) as client:
            tasks = [
                asyncio.create_task(
                    self._target_loop(client, target, stop_event, stagger_seconds=idx * 0.25),
                    name=f"probe-{target.name}",
                )
                for idx, target in enumerate(enabled)
            ]
            try:
                await stop_event.wait()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _target_loop(
        self,
        client: httpx.AsyncClient,
        target: StreamTarget,
        stop_event: asyncio.Event,
        *,
        stagger_seconds: float,
    ) -> None:
        interval = target.effective_interval(self.config.global_config)
        if stagger_seconds > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=stagger_seconds)
                return
            except TimeoutError:
                pass

        while not stop_event.is_set():
            try:
                await self.probe_target(client, target)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error probing target '%s'", target.name)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                return
            except TimeoutError:
                continue
