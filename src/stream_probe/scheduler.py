"""Async stream probe scheduler, live-stall tracker, and ffprobe coordinator."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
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
        self._completed_probes = 0

    @property
    def is_ready(self) -> bool:
        enabled = self.config.enabled_streams
        if not enabled:
            return True
        return self._completed_probes > 0

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable fleet status snapshot for /api/v1/status."""
        results = [self._latest_results[name] for name in sorted(self._latest_results)]
        healthy_count = sum(1 for r in results if r.healthy)
        stalled_count = sum(1 for r in results if r.is_stalled)
        return {
            "summary": {
                "configured_streams": len(self.config.enabled_streams),
                "reported_streams": len(results),
                "healthy_streams": healthy_count,
                "unhealthy_streams": len(results) - healthy_count,
                "stalled_streams": stalled_count,
                "ffprobe_available": self.ffprobe.is_available,
            },
            "streams": [r.to_dict() for r in results],
        }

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
