#!/usr/bin/env python3
"""Local synthetic live HLS origin with runtime fault-injection controls.

Generates a real 2-second H.264/AAC MPEG-TS sample via FFmpeg on startup (with
synthetic fallback bytes if FFmpeg is unavailable) and serves a live sliding-window
HLS stream that can switch between failure modes on demand:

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


def generate_sample_ts() -> bytes:
    """Generate a tiny real 2s H.264+AAC MPEG-TS segment using ffmpeg if installed."""
    if not shutil.which("ffmpeg"):
        return b"\x47" + (b"\x00" * 187) * 64

    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "sample.ts"
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-b:v",
            "350k",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-f",
            "mpegts",
            str(out_path),
        ]
        try:
            subprocess.run(cmd, check=True, timeout=15)
            return out_path.read_bytes()
        except Exception:
            return b"\x47" + (b"\x00" * 187) * 64


class SimulatorState:
    def __init__(self, segment_bytes: bytes, segment_duration: int = 2) -> None:
        self.segment_bytes = segment_bytes
        self.segment_duration = segment_duration
        self.mode = "healthy"
        self.delay_seconds = 0.0
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._frozen_sequence: int | None = None
        self._frozen_pdt: datetime | None = None

    def current_sequence(self) -> tuple[int, datetime]:
        with self._lock:
            if self.mode == "stall" and self._frozen_sequence is not None and self._frozen_pdt:
                return self._frozen_sequence, self._frozen_pdt
            now = time.time()
            seq = 1000 + int((now - self._started_at) // self.segment_duration)
            pdt = datetime.fromtimestamp(now, tz=UTC) - timedelta(seconds=self.segment_duration * 4)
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
                    seconds=self.segment_duration * 4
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
            "segment_bytes": len(self.segment_bytes),
            "frozen_sequence": self._frozen_sequence,
        }


def build_handler(state: SimulatorState) -> type[BaseHTTPRequestHandler]:
    class FaultSimHandler(BaseHTTPRequestHandler):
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
                    '#EXT-X-STREAM-INF:BANDWIDTH=450000,RESOLUTION=640x360,CODECS="avc1.42c01e,mp4a.40.2"\n'
                    "variant_360p.m3u8\n"
                    '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"\n'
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
                lines = [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    f"#EXT-X-TARGETDURATION:{state.segment_duration}",
                    f"#EXT-X-MEDIA-SEQUENCE:{seq}",
                    f"#EXT-X-PROGRAM-DATE-TIME:{pdt.isoformat().replace('+00:00', 'Z')}",
                ]
                for offset in range(4):
                    lines.append(f"#EXTINF:{state.segment_duration:.3f},")
                    lines.append(f"seg_{seq + offset}.ts")
                payload = ("\n".join(lines) + "\n").encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "application/vnd.apple.mpegurl", payload)
                return

            if path.startswith("/live/seg_") and path.endswith(".ts"):
                current = state.status()
                if current["mode"] == "latency" and current["delay_seconds"] > 0:
                    time.sleep(current["delay_seconds"])
                if current["mode"] == "http503":
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "Simulated 503 Origin Overload"},
                    )
                    return
                self._send_bytes(HTTPStatus.OK, "video/MP2T", state.segment_bytes)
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

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
            self.end_headers()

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

    print("Generating synthetic H.264/AAC MPEG-TS sample segment...")
    sample_ts = generate_sample_ts()
    state = SimulatorState(sample_ts)
    server = ThreadingHTTPServer((args.host, args.port), build_handler(state))
    print(f"HLS Fault Simulator listening on http://{args.host}:{args.port}/live/master.m3u8")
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
