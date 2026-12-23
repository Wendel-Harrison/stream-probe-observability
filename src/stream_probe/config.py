"""YAML configuration loader and Pydantic v2 validation models."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

STREAM_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


class GlobalConfig(BaseModel):
    """Default probe settings applied to all stream targets unless overridden."""

    probe_interval_seconds: float = Field(default=15.0, ge=1.0, le=3600.0)
    http_timeout_seconds: float = Field(default=10.0, ge=1.0, le=120.0)
    ffprobe_enabled: bool = True
    ffprobe_interval_seconds: float = Field(default=60.0, ge=5.0, le=3600.0)
    ffprobe_timeout_seconds: float = Field(default=12.0, ge=1.0, le=60.0)
    stall_threshold_seconds: float = Field(default=25.0, ge=3.0, le=600.0)
    max_concurrency: int = Field(default=6, ge=1, le=64)
    user_agent: str = "stream-probe-observability/0.1.0"


class StreamTarget(BaseModel):
    """Configuration for a single monitored HLS or MPEG-DASH endpoint."""

    name: str
    url: str
    protocol: Literal["hls", "dash", "auto"] = "auto"
    stream_type: Literal["live", "vod", "auto"] = "auto"
    enabled: bool = True
    probe_interval_seconds: float | None = Field(default=None, ge=1.0, le=3600.0)
    http_timeout_seconds: float | None = Field(default=None, ge=1.0, le=120.0)
    ffprobe_enabled: bool | None = None
    ffprobe_interval_seconds: float | None = Field(default=None, ge=5.0, le=3600.0)
    stall_threshold_seconds: float | None = Field(default=None, ge=3.0, le=600.0)
    variant_selection: Literal["lowest", "middle", "highest", "first"] = "lowest"
    headers: dict[str, str] = Field(default_factory=dict)
    tags: dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not STREAM_NAME_RE.match(cleaned):
            raise ValueError(f"Invalid stream name '{value}': must match {STREAM_NAME_RE.pattern}")
        return cleaned

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid stream URL '{value}': must be an http(s) URL")
        return cleaned

    @property
    def resolved_protocol(self) -> Literal["hls", "dash"]:
        """Resolve 'auto' protocol based on the manifest URL path."""
        if self.protocol != "auto":
            return self.protocol
        path = urlparse(self.url).path.lower()
        if path.endswith(".mpd") or "/.mpd" in path:
            return "dash"
        return "hls"

    def effective_interval(self, global_cfg: GlobalConfig) -> float:
        return (
            self.probe_interval_seconds
            if self.probe_interval_seconds is not None
            else global_cfg.probe_interval_seconds
        )

    def effective_timeout(self, global_cfg: GlobalConfig) -> float:
        return (
            self.http_timeout_seconds
            if self.http_timeout_seconds is not None
            else global_cfg.http_timeout_seconds
        )

    def effective_ffprobe_enabled(self, global_cfg: GlobalConfig) -> bool:
        return (
            self.ffprobe_enabled if self.ffprobe_enabled is not None else global_cfg.ffprobe_enabled
        )

    def effective_ffprobe_interval(self, global_cfg: GlobalConfig) -> float:
        return (
            self.ffprobe_interval_seconds
            if self.ffprobe_interval_seconds is not None
            else global_cfg.ffprobe_interval_seconds
        )

    def effective_stall_threshold(self, global_cfg: GlobalConfig) -> float:
        return (
            self.stall_threshold_seconds
            if self.stall_threshold_seconds is not None
            else global_cfg.stall_threshold_seconds
        )


class AppConfig(BaseModel):
    """Top-level configuration parsed from targets.yaml."""

    model_config = ConfigDict(populate_by_name=True)

    global_config: GlobalConfig = Field(default_factory=GlobalConfig, alias="global")
    streams: list[StreamTarget] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_names(self) -> AppConfig:
        seen: set[str] = set()
        for stream in self.streams:
            if stream.name in seen:
                raise ValueError(f"Duplicate stream target name: '{stream.name}'")
            seen.add(stream.name)
        return self

    @property
    def enabled_streams(self) -> list[StreamTarget]:
        return [stream for stream in self.streams if stream.enabled]


def load_config(config_path: str | Path) -> AppConfig:
    """Load, validate, and apply optional local override file and env overrides."""
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root in {path} must be a YAML mapping")

    # Optionally merge extra gitignored local stream targets (e.g. config/targets.local.yaml)
    extra_config_raw = os.getenv("PROBE_EXTRA_CONFIG_PATH", "").strip()
    if extra_config_raw:
        extra_path = Path(extra_config_raw)
        if extra_path.is_file():
            with extra_path.open("r", encoding="utf-8") as handle:
                extra_data = yaml.safe_load(handle) or {}
            if isinstance(extra_data, dict) and isinstance(extra_data.get("streams"), list):
                base_streams = list(raw.get("streams") or [])
                by_name = {
                    s.get("name"): idx for idx, s in enumerate(base_streams) if isinstance(s, dict)
                }
                for item in extra_data["streams"]:
                    if isinstance(item, dict) and item.get("name") in by_name:
                        base_streams[by_name[item["name"]]] = item
                    else:
                        base_streams.append(item)
                raw = {**raw, "streams": base_streams}

    cfg = AppConfig.model_validate(raw)

    # Allow enabling disabled streams (such as the local fault simulator) via env var
    extra_enabled_raw = os.getenv("PROBE_ENABLE_STREAMS", "").strip()
    if extra_enabled_raw:
        extra_names = {item.strip() for item in extra_enabled_raw.split(",") if item.strip()}
        for stream in cfg.streams:
            if stream.name in extra_names:
                stream.enabled = True

    return cfg
