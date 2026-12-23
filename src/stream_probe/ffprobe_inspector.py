"""Async ffprobe wrapper with timeout protection and interval-based caching."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from typing import Any

from stream_probe.models import MediaInfo

logger = logging.getLogger(__name__)


def parse_fraction(raw: str | None) -> float | None:
    """Parse an ffprobe rational string such as '30000/1001' or '25/1'."""
    if not raw:
        return None
    raw = raw.strip()
    if "/" in raw:
        num_str, den_str = raw.split("/", 1)
        try:
            num = float(num_str)
            den = float(den_str)
        except ValueError:
            return None
        if den == 0 or num <= 0:
            return None
        return num / den
    try:
        value = float(raw)
        return value if value > 0 else None
    except ValueError:
        return None


def _safe_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(float(value))
        return parsed if parsed > 0 else None
    except (ValueError, TypeError):
        return None


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
        return parsed if parsed > 0 else None
    except (ValueError, TypeError):
        return None


def parse_ffprobe_output(
    payload: dict[str, Any],
    *,
    sample_size_bytes: int | None = None,
    inspected_at: float | None = None,
) -> MediaInfo:
    """Extract normalized video/audio metadata from ffprobe JSON output."""
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}

    video_stream: dict[str, Any] | None = None
    audio_stream: dict[str, Any] | None = None

    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and video_stream is None:
            video_stream = stream
        elif codec_type == "audio" and audio_stream is None:
            audio_stream = stream

    fps: float | None = None
    if video_stream:
        fps = parse_fraction(video_stream.get("avg_frame_rate")) or parse_fraction(
            video_stream.get("r_frame_rate")
        )

    duration = _safe_float(fmt.get("duration"))
    if duration is None and video_stream:
        duration = _safe_float(video_stream.get("duration"))
    if duration is None and audio_stream:
        duration = _safe_float(audio_stream.get("duration"))

    bitrate = _safe_int(fmt.get("bit_rate"))
    if bitrate is None:
        stream_bitrates = [
            b
            for b in (
                _safe_int(video_stream.get("bit_rate")) if video_stream else None,
                _safe_int(audio_stream.get("bit_rate")) if audio_stream else None,
            )
            if b is not None
        ]
        if stream_bitrates:
            bitrate = sum(stream_bitrates)
        elif sample_size_bytes and duration:
            bitrate = int((sample_size_bytes * 8) / duration)

    return MediaInfo(
        has_video=video_stream is not None,
        has_audio=audio_stream is not None,
        video_codec=video_stream.get("codec_name") if video_stream else None,
        audio_codec=audio_stream.get("codec_name") if audio_stream else None,
        width=_safe_int(video_stream.get("width")) if video_stream else None,
        height=_safe_int(video_stream.get("height")) if video_stream else None,
        fps=fps,
        bitrate_bps=bitrate,
        duration_seconds=duration,
        audio_channels=_safe_int(audio_stream.get("channels")) if audio_stream else None,
        audio_sample_rate=_safe_int(audio_stream.get("sample_rate")) if audio_stream else None,
        inspected_at=inspected_at if inspected_at is not None else time.time(),
    )


class FFprobeInspector:
    """Runs ffprobe asynchronously over piped media bytes or URLs with TTL caching."""

    def __init__(self, binary: str = "ffprobe") -> None:
        self.binary = binary
        self._cache: dict[str, MediaInfo] = {}
        self._last_attempt: dict[str, float] = {}

    @property
    def is_available(self) -> bool:
        return shutil.which(self.binary) is not None

    def should_inspect(
        self, stream_name: str, interval_seconds: float, now: float | None = None
    ) -> bool:
        """Return True if the target's cached media info is missing or expired."""
        current = now if now is not None else time.time()
        last = self._last_attempt.get(stream_name)
        return last is None or (current - last) >= interval_seconds

    def get_cached(self, stream_name: str) -> MediaInfo | None:
        return self._cache.get(stream_name)

    def store_cache(self, stream_name: str, info: MediaInfo, now: float | None = None) -> None:
        current = now if now is not None else time.time()
        self._last_attempt[stream_name] = current
        self._cache[stream_name] = info

    async def inspect_bytes(
        self,
        data: bytes,
        *,
        timeout_seconds: float = 12.0,
    ) -> MediaInfo:
        """Pipe downloaded segment bytes (optionally prefixed with init.mp4) into ffprobe."""
        if not data:
            return MediaInfo(error="Empty media payload for ffprobe", inspected_at=time.time())

        if not self.is_available:
            return MediaInfo(
                error=f"ffprobe binary '{self.binary}' not found in PATH",
                inspected_at=time.time(),
            )

        cmd = [
            self.binary,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-i",
            "pipe:0",
        ]

        return await self._run_ffprobe(
            cmd,
            stdin_bytes=data,
            sample_size_bytes=len(data),
            timeout_seconds=timeout_seconds,
        )

    async def inspect_url(
        self,
        url: str,
        *,
        timeout_seconds: float = 12.0,
    ) -> MediaInfo:
        """Fallback inspection directly against a media URL."""
        if not self.is_available:
            return MediaInfo(
                error=f"ffprobe binary '{self.binary}' not found in PATH",
                inspected_at=time.time(),
            )

        cmd = [
            self.binary,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            url,
        ]
        return await self._run_ffprobe(cmd, stdin_bytes=None, timeout_seconds=timeout_seconds)

    async def _run_ffprobe(
        self,
        cmd: list[str],
        *,
        stdin_bytes: bytes | None,
        sample_size_bytes: int | None = None,
        timeout_seconds: float,
    ) -> MediaInfo:
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE
                if stdin_bytes is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            return MediaInfo(
                error=f"ffprobe timed out after {timeout_seconds:.1f}s",
                inspected_at=time.time(),
            )
        except OSError as exc:
            return MediaInfo(error=f"ffprobe execution failed: {exc}", inspected_at=time.time())

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            return MediaInfo(
                error=f"ffprobe exited with code {proc.returncode}: {err_msg or 'unknown error'}",
                inspected_at=time.time(),
            )

        try:
            payload = json.loads(stdout.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            return MediaInfo(
                error=f"Failed to decode ffprobe JSON: {exc}",
                inspected_at=time.time(),
            )

        return parse_ffprobe_output(payload, sample_size_bytes=sample_size_bytes)
