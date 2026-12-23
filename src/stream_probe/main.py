"""Application entrypoint, CLI flags, and embedded Prometheus/Health HTTP server."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from stream_probe import __version__
from stream_probe.config import load_config
from stream_probe.logging_setup import configure_logging
from stream_probe.metrics import ProbeMetrics
from stream_probe.scheduler import ProbeScheduler

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _proxy_simulator_request(
    simulator_url: str,
    path: str,
    *,
    method: str = "GET",
    timeout: float = 2.0,
) -> tuple[bool, dict[str, Any]]:
    """Forward a status or mode-change call to the optional local fault simulator."""
    base = simulator_url.rstrip("/")
    req = Request(f"{base}{path}", method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return True, payload
    except HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:
            body = {"error": f"Simulator returned HTTP {exc.code}"}
        return False, body
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return False, {"error": f"Fault simulator unreachable: {exc}"}


def create_http_server(
    host: str,
    port: int,
    metrics: ProbeMetrics,
    scheduler: ProbeScheduler,
    *,
    simulator_url: str | None = None,
) -> ThreadingHTTPServer:
    """Create a threaded HTTP server exposing the NOC UI, /metrics, /healthz, and /api/v1/*."""
    started_at = time.time()
    sim_url = (
        simulator_url
        if simulator_url is not None
        else os.getenv("PROBE_SIMULATOR_URL", "http://127.0.0.1:8089")
    )

    class ProbeHTTPHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/metrics":
                payload = generate_latest(metrics.registry)
                self._send_bytes(HTTPStatus.OK, CONTENT_TYPE_LATEST, payload)
                return

            if path == "/healthz":
                body = {
                    "status": "ok",
                    "version": __version__,
                    "uptime_seconds": round(time.time() - started_at, 2),
                }
                self._send_json(HTTPStatus.OK, body)
                return

            if path == "/readyz":
                if scheduler.is_ready:
                    self._send_json(HTTPStatus.OK, {"status": "ready"})
                else:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"status": "starting", "detail": "Waiting for initial probe cycle"},
                    )
                return

            if path == "/api/v1/status":
                self._send_json(HTTPStatus.OK, scheduler.snapshot(include_history=False))
                return

            if path == "/api/v1/history":
                self._send_json(HTTPStatus.OK, scheduler.snapshot(include_history=True))
                return

            if path == "/api/v1/simulator/status":
                ok, payload = _proxy_simulator_request(sim_url, "/admin/status", method="GET")
                self._send_json(
                    HTTPStatus.OK,
                    {"available": ok, **payload},
                )
                return

            if path in {"/", "/index.html"}:
                self._serve_static_file("index.html")
                return

            if path == "/favicon.ico":
                self._serve_static_file("logo.svg")
                return

            if path.startswith("/static/"):
                rel_name = path.removeprefix("/static/")
                self._serve_static_file(rel_name)
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {
                    "error": "not_found",
                    "endpoints": [
                        "/",
                        "/metrics",
                        "/healthz",
                        "/readyz",
                        "/api/v1/status",
                        "/api/v1/history",
                        "/api/v1/simulator/status",
                    ],
                },
            )

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/v1/simulator/mode":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return

            params = parse_qs(parsed.query)
            mode = (params.get("mode") or [""])[0]
            delay = (params.get("delay") or ["2.5"])[0]
            if not mode and self.headers.get("Content-Length"):
                try:
                    raw_len = int(self.headers["Content-Length"])
                    body = json.loads(self.rfile.read(raw_len).decode("utf-8"))
                    mode = str(body.get("mode", ""))
                    delay = str(body.get("delay", delay))
                except Exception:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                    return

            query = urlencode({"mode": mode, "delay": delay})
            ok, payload = _proxy_simulator_request(sim_url, f"/admin/mode?{query}", method="POST")
            status = HTTPStatus.OK if ok else HTTPStatus.BAD_GATEWAY
            self._send_json(status, {"available": ok, **payload})

        def _serve_static_file(self, rel_path: str) -> None:
            candidate = (STATIC_DIR / rel_path).resolve()
            if not candidate.is_file() or not str(candidate).startswith(str(STATIC_DIR.resolve())):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "static_asset_not_found"})
                return
            known_types = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
                ".ico": "image/x-icon",
            }
            content_type = known_types.get(candidate.suffix.lower())
            if content_type is None:
                mime_type, _ = mimetypes.guess_type(str(candidate))
                content_type = mime_type or "application/octet-stream"
            self._send_bytes(HTTPStatus.OK, content_type, candidate.read_bytes())

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", encoded)

        def _send_bytes(self, status: HTTPStatus, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("HTTP %s - " + format, self.address_string(), *args)

    return ThreadingHTTPServer((host, port), ProbeHTTPHandler)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stream-probe",
        description="Async HLS & MPEG-DASH stream health monitor and Prometheus exporter.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=os.getenv("PROBE_CONFIG_PATH", "config/targets.yaml"),
        help="Path to targets YAML configuration file (default: config/targets.yaml)",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("PROBE_HTTP_HOST", "0.0.0.0"),
        help="HTTP server bind address (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("PROBE_HTTP_PORT", "9108")),
        help="HTTP server port for /metrics and /healthz (default: 9108)",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("PROBE_LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR)",
    )
    parser.add_argument(
        "--jsonl-log",
        default=os.getenv("PROBE_LOG_JSONL_PATH"),
        help="Optional path to write structured JSONL probe logs",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single probe cycle across all enabled targets, print JSON summary, and exit",
    )
    return parser


async def run_service(args: argparse.Namespace) -> int:
    """Boot configuration, metrics, HTTP server, and async probe scheduler."""
    configure_logging(level=args.log_level, jsonl_path=args.jsonl_log)
    config = load_config(args.config)
    metrics = ProbeMetrics()
    scheduler = ProbeScheduler(config=config, metrics=metrics)

    logger.info(
        "Starting stream-probe-observability v%s with %d enabled stream(s)",
        __version__,
        len(config.enabled_streams),
        extra={
            "event": "startup",
            "config_path": str(args.config),
            "enabled_streams": [s.name for s in config.enabled_streams],
            "ffprobe_available": scheduler.ffprobe.is_available,
        },
    )

    if args.once:
        await scheduler.run_once()
        print(json.dumps(scheduler.snapshot(), indent=2, ensure_ascii=False))
        return 0

    server = create_http_server(args.host, args.port, metrics, scheduler)
    server_thread = threading.Thread(target=server.serve_forever, name="probe-http", daemon=True)
    server_thread.start()

    logger.info(
        "HTTP metrics and health server listening on http://%s:%d",
        args.host,
        args.port,
        extra={
            "event": "http_server_started",
            "host": args.host,
            "port": args.port,
            "endpoints": ["/metrics", "/healthz", "/readyz", "/api/v1/status"],
        },
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        await scheduler.run_forever(stop_event)
    finally:
        logger.info("Shutting down stream-probe-observability", extra={"event": "shutdown"})
        server.shutdown()
        server.server_close()

    return 0


def cli(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        exit_code = asyncio.run(run_service(args))
    except KeyboardInterrupt:
        exit_code = 0
    sys.exit(exit_code)


if __name__ == "__main__":
    cli()
