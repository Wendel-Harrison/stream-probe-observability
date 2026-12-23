"""Unit tests for YAML configuration loading and Pydantic validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from stream_probe.config import AppConfig, GlobalConfig, StreamTarget, load_config


def test_load_default_targets_yaml() -> None:
    cfg = load_config(Path("config/targets.yaml"))
    assert isinstance(cfg, AppConfig)
    assert len(cfg.enabled_streams) >= 5
    names = {s.name for s in cfg.streams}
    assert "unified-live-hls" in names
    assert "dashif-livesim2" in names
    assert "local-fault-simulator" in names
    # Fault simulator is disabled by default unless PROBE_ENABLE_STREAMS is set
    sim = next(s for s in cfg.streams if s.name == "local-fault-simulator")
    assert sim.enabled is False


def test_probe_enable_streams_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBE_ENABLE_STREAMS", "local-fault-simulator")
    cfg = load_config(Path("config/targets.yaml"))
    sim = next(s for s in cfg.streams if s.name == "local-fault-simulator")
    assert sim.enabled is True


def test_probe_extra_config_path_merges_local_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = tmp_path / "targets.local.yaml"
    extra.write_text(
        "streams:\n"
        "  - name: local-extra-dash\n"
        "    url: https://example.com/extra/manifest.mpd\n"
        "    protocol: dash\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PROBE_EXTRA_CONFIG_PATH", str(extra))
    cfg = load_config(Path("config/targets.yaml"))
    names = {s.name for s in cfg.enabled_streams}
    assert "local-extra-dash" in names
    assert "unified-live-hls" in names


def test_auto_protocol_detection() -> None:
    hls = StreamTarget(name="s1", url="https://cdn.example.com/live/master.m3u8")
    dash = StreamTarget(name="s2", url="https://cdn.example.com/live/manifest.mpd")
    dash_dot = StreamTarget(name="s3", url="https://cdn.example.com/live.isml/.mpd")
    assert hls.resolved_protocol == "hls"
    assert dash.resolved_protocol == "dash"
    assert dash_dot.resolved_protocol == "dash"


def test_duplicate_stream_names_rejected() -> None:
    with pytest.raises(ValidationError, match="Duplicate stream target name"):
        AppConfig(
            streams=[
                StreamTarget(name="dup-stream", url="https://example.com/a.m3u8"),
                StreamTarget(name="dup-stream", url="https://example.com/b.m3u8"),
            ]
        )


def test_invalid_url_and_name_rejected() -> None:
    with pytest.raises(ValidationError, match="Invalid stream URL"):
        StreamTarget(name="ok-name", url="ftp://example.com/stream.m3u8")

    with pytest.raises(ValidationError, match="Invalid stream name"):
        StreamTarget(name="invalid name!", url="https://example.com/stream.m3u8")


def test_effective_overrides() -> None:
    global_cfg = GlobalConfig(
        probe_interval_seconds=15,
        http_timeout_seconds=10,
        ffprobe_enabled=True,
        ffprobe_interval_seconds=60,
        stall_threshold_seconds=25,
    )
    target = StreamTarget(
        name="custom",
        url="https://example.com/live.m3u8",
        probe_interval_seconds=5,
        ffprobe_enabled=False,
        stall_threshold_seconds=12,
    )
    assert target.effective_interval(global_cfg) == 5
    assert target.effective_timeout(global_cfg) == 10
    assert target.effective_ffprobe_enabled(global_cfg) is False
    assert target.effective_ffprobe_interval(global_cfg) == 60
    assert target.effective_stall_threshold(global_cfg) == 12


def test_missing_config_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does-not-exist.yaml")
