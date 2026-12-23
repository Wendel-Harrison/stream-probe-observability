"""Unit tests for structured JSON and JSONL logging."""

from __future__ import annotations

import json
from pathlib import Path

from stream_probe.logging_setup import configure_logging


def test_configure_logging_writes_structured_jsonl(tmp_path: Path) -> None:
    jsonl_file = tmp_path / "logs" / "events.jsonl"
    logger = configure_logging(level="INFO", jsonl_path=jsonl_file)
    logger.info("Stream healthy", extra={"event": "probe_result", "stream": "demo-live"})

    lines = jsonl_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["level"] == "INFO"
    assert record["message"] == "Stream healthy"
    assert record["event"] == "probe_result"
    assert record["stream"] == "demo-live"
    assert "timestamp" in record
