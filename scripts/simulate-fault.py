#!/usr/bin/env python3
"""Local synthetic live HLS origin with runtime fault-injection controls.

Pre-generates a continuous multi-segment H.264/AAC MPEG-TS loop via FFmpeg on
startup (with monotonic PTS/DTS and aligned 2s IDR keyframes) and serves an
RFC 8216 compliant live sliding-window HLS stream with exact
#EXT-X-DISCONTINUITY-SEQUENCE tracking across loop boundaries so hls.js,
Safari, and VLC play continuously without timestamp stalls.

Supported runtime modes:
  - healthy  : normal live HLS stream advancing #EXT-X-MEDIA-SEQUENCE every 2s
  - stall    : freezes #EXT-X-MEDIA-SEQUENCE to trigger StreamStalled alert
  - http503  : returns HTTP 503 on media segments to trigger HttpErrorSpike & StreamDown
  - latency  : injects configurable artificial delay (seconds) on segment responses

Control API:
  GET  /admin/status
  POST /admin/mode?mode=stall
  POST /admin/mode?mode=http503
  POST /admin/mode?mode=latency&delay=2.5
  POST /admin/mode?mode=healthy
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_SEG_NUM_RE = re.compile(r"^/live/seg_(\d+)\.ts$")


def generate_sample_segments(
    count: int = 8,
    segment_duration: int = 2,
) -> list[tuple[bytes, float]]:
    """Generate a continuous loop of keyframe-aligned H.264+AAC MPEG-TS segments."""
    fallback = [(b"\x47" + (b"\x00" * 187) * 64, float(segment_duration)) for _ in range(count)]
    if not shutil.which("ffmpeg"):
        return fallback

    total_seconds = count * segment_duration
    fps = 25
    gop = fps * segment_duration

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        playlist_path = tmp / "index.m3u8"
        seg_pattern = str(tmp / "part_%03d.ts")
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=640x360:rate={fps}",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            str(total_seconds),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-b:v",
            "400k",
            "-maxrate",
            "450k",
            "-bufsize",
            "800k",
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
            "-force_key_frames",
            f"expr:gte(t,n_forced*{segment_duration})",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "hls",
            "-hls_time",
            str(segment_duration),
            "-hls_list_size",
            "0",
            "-hls_flags",
            "independent_segments",
            "-hls_segment_filename",
            seg_pattern,
            str(playlist_path),
        ]
        try:
            subprocess.run(cmd, check=True, timeout=30)
            if not playlist_path.is_file():
                return fallback

            segments: list[tuple[bytes, float]] = []
            pending_dur = float(segment_duration)
            for raw_line in playlist_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line.startswith("#EXTINF:"):
                    dur_part = line.removeprefix("#EXTINF:").split(",", 1)[0]
                    try:
                        pending_dur = float(dur_part)
                    except ValueError:
                        pending_dur = float(segment_duration)
                elif line and not line.startswith("#"):
                    seg_file = tmp / line
                    if seg_file.is_file():
                        segments.append((seg_file.read_bytes(), pending_dur))

            return segments if segments else fallback
        except Exception:
            return fallback


def generate_sample_ts() -> bytes:
    """Compatibility helper returning the first generated MPEG-TS segment."""
    return generate_sample_segments(count=1, segment_duration=2)[0][0]


class SimulatorState:
    def __init__(
        self,
        segments: list[tuple[bytes, float]] | bytes,
        segment_duration: int = 2,
        window_size: int = 6,
    ) -> None:
        if isinstance(segments, bytes):
            self.segments = [(segments, float(segment_duration))]
        else:
            self.segments = segments
        self.segment_duration = segment_duration
        self.window_size = window_size
        self.mode = "healthy"
        self.delay_seconds = 0.0
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._frozen_sequence: int | None = None
        self._frozen_pdt: datetime | None = None

    def segment_for_sequence(self, seq_num: int) -> tuple[bytes, float]:
        return self.segments[seq_num % len(self.segments)]

    def current_sequence(self) -> tuple[int, datetime]:
        with self._lock:
            if self.mode == "stall" and self._frozen_sequence is not None and self._frozen_pdt:
                return self._frozen_sequence, self._frozen_pdt
            now = time.time()
            seq = 1000 + int((now - self._started_at) // self.segment_duration)
            pdt = datetime.fromtimestamp(now, tz=UTC) - timedelta(
                seconds=self.segment_duration * self.window_size
            )
            return seq, pdt

    def set_mode(self, mode: str, delay_seconds: float = 0.0) -> dict[str, Any]:
        valid = {"healthy", "stall", "http503", "latency"}
        if mode not in valid:
            raise ValueError(f"Unsupported mode '{mode}'. Choose from: {sorted(valid)}")
        with self._lock:
            now = time.time()
            if mode == "stall":
                self._frozen_sequence = 1000 + int(
                    (now - self._started_at) // self.segment_duration
                )
                self._frozen_pdt = datetime.fromtimestamp(now, tz=UTC) - timedelta(
                    seconds=self.segment_duration * self.window_size
                )
            else:
                self._frozen_sequence = None
                self._frozen_pdt = None
            self.mode = mode
            self.delay_seconds = max(0.0, delay_seconds) if mode == "latency" else 0.0
            return self.status_unlocked()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self.status_unlocked()

    def status_unlocked(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "delay_seconds": self.delay_seconds,
            "segment_bytes": len(self.segments[0][0]),
            "loop_segments": len(self.segments),
            "frozen_sequence": self._frozen_sequence,
        }


def build_handler(state: SimulatorState) -> type[BaseHTTPRequestHandler]:
    class FaultSimHandler(BaseHTTPRequestHandler):
        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/admin/status":
                self._send_json(HTTPStatus.OK, state.status())
                return

            if path == "/live/master.m3u8":
                master = (
                    "#EXTM3U\n"
                    "#EXT-X-VERSION:3\n"
                    "#EXT-X-INDEPENDENT-SEGMENTS\n"
                    '#EXT-X-STREAM-INF:BANDWIDTH=480000,RESOLUTION=640x360,FRAME-RATE=25.000,CODECS="avc1.42c01e,mp4a.40.2"\n'
                    "variant_360p.m3u8\n"
                    '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720,FRAME-RATE=25.000,CODECS="avc1.64001f,mp4a.40.2"\n'
                    "variant_720p.m3u8\n"
                )
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/vnd.apple.mpegurl",
                    master.encode("utf-8"),
                )
                return

            if path in {"/live/variant_360p.m3u8", "/live/variant_720p.m3u8"}:
                seq, pdt = state.current_sequence()
                loop_len = len(state.segments)
                disc_seq = seq // loop_len
                max_dur = max(dur for _, dur in state.segments)
                target_dur = max(state.segment_duration, int(max_dur + 0.999))

                lines = [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    "#EXT-X-INDEPENDENT-SEGMENTS",
                    f"#EXT-X-TARGETDURATION:{target_dur}",
                    f"#EXT-X-MEDIA-SEQUENCE:{seq}",
                    f"#EXT-X-DISCONTINUITY-SEQUENCE:{disc_seq}",
                    f"#EXT-X-PROGRAM-DATE-TIME:{pdt.isoformat().replace('+00:00', 'Z')}",
                ]
                for offset in range(state.window_size):
                    seg_num = seq + offset
                    _, seg_dur = state.segment_for_sequence(seg_num)
                    if offset > 0 and (seg_num % loop_len == 0):
                        lines.append("#EXT-X-DISCONTINUITY")
                    lines.append(f"#EXTINF:{seg_dur:.3f},")
                    lines.append(f"seg_{seg_num}.ts")

                payload = ("\n".join(lines) + "\n").encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "application/vnd.apple.mpegurl", payload)
                return

            seg_match = _SEG_NUM_RE.match(path)
            if seg_match:
                seq_num = int(seg_match.group(1))
                current = state.status()
                if current["mode"] == "latency" and current["delay_seconds"] > 0:
                    time.sleep(current["delay_seconds"])
                if current["mode"] == "http503":
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "Simulated 503 Origin Overload"},
                    )
                    return
                seg_bytes, _ = state.segment_for_sequence(seq_num)
                self._send_bytes(HTTPStatus.OK, "video/MP2T", seg_bytes)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/admin/mode":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            params = parse_qs(parsed.query)
            mode = (params.get("mode") or [""])[0]
            delay = float((params.get("delay") or ["2.5"])[0])
            try:
                updated = state.set_mode(mode, delay_seconds=delay)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, updated)

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, indent=2).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _send_bytes(self, status: HTTPStatus, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range")
            self.end_headers()
            self.wfile.write(data)

    return FaultSimHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Synthetic live HLS origin with chaos controls")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8089)
    args = parser.parse_args()

    print("Generating 16s continuous H.264/AAC MPEG-TS loop (8 x 2s keyframe-aligned segments)...")
    sample_segments = generate_sample_segments(count=8, segment_duration=2)
    state = SimulatorState(sample_segments, segment_duration=2, window_size=6)
    server = ThreadingHTTPServer((args.host, args.port), build_handler(state))
    print(
        f"HLS Fault Simulator listening on http://{args.host}:{args.port}/live/master.m3u8 "
        f"({len(sample_segments)} segments)"
    )
    print(
        f"Admin API: POST http://{args.host}:{args.port}/admin/mode?mode=healthy|stall|http503|latency"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
