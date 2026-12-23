"""Application entrypoint, CLI flags, and embedded Prometheus/Health HTTP server."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from stream_probe import __version__
from stream_probe.config import load_config
from stream_probe.logging_setup import configure_logging
from stream_probe.metrics import ProbeMetrics
from stream_probe.scheduler import ProbeScheduler

logger = logging.getLogger(__name__)


def create_http_server(
    host: str,
    port: int,
    metrics: ProbeMetrics,
    scheduler: ProbeScheduler,
) -> ThreadingHTTPServer:
    """Create a threaded HTTP server exposing /metrics, /healthz, /readyz, and /api/v1/status."""
    started_at = time.time()

    class ProbeHTTPHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]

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

            if path in {"/", "/api/v1/status"}:
                self._send_json(HTTPStatus.OK, scheduler.snapshot())
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {
                    "error": "not_found",
                    "endpoints": ["/metrics", "/healthz", "/readyz", "/api/v1/status"],
                },
            )

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", encoded)

        def _send_bytes(self, status: HTTPStatus, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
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
