# stream-probe-observability

[![CI](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml/badge.svg)](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Prometheus](https://img.shields.io/badge/prometheus-metrics-E6522C.svg?logo=prometheus&logoColor=white)](https://prometheus.io/)
[![Grafana](https://img.shields.io/badge/grafana-provisioned-F46800.svg?logo=grafana&logoColor=white)](https://grafana.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **Language / Idioma:** **English** | [Português (BR)](README.pt-BR.md)

**Real-time HLS & MPEG-DASH stream health monitor, `ffprobe` media inspector, and Observability-as-Code stack (Prometheus + Grafana) designed for 24x7 OTT & live video operations.**

---

## The Real-World Problem

In 24x7 OTT streaming platforms, basic HTTP ping checks miss the silent failures that actually break viewer playback:

- **Live Manifest Stalls:** HTTP returns `200 OK`, yet `#EXT-X-MEDIA-SEQUENCE` or the DASH `SegmentTimeline` stops advancing while players spin infinitely on stale buffers.
- **Origin / Edge Segment Errors:** The master playlist loads fine, while downstream `.ts`, `.m4s`, or `.dash` media segments return `HTTP 404/503` or empty payloads.
- **Latency & Throughput Degradation:** Slow segment fetch times push players into rebuffering or ABR ladder down-shifts before an outage fully registers.
- **Silent Media Corruption:** Missing audio tracks, unexpected codec switches, or broken CMAF/fMP4 initialization segments that only `ffprobe` elementary-stream inspection reveals.

`stream-probe-observability` continuously validates HLS and MPEG-DASH endpoints end-to-end and ships with **pre-provisioned Prometheus alert rules and a NOC-ready Grafana dashboard** in a single `docker compose up -d`.

---

## Architecture

```mermaid
flowchart LR
    S["Public HLS & MPEG-DASH Streams\n(Live & VOD Reference Targets)"] --> P["stream-probe\n(Python Async · httpx · m3u8 · XML MPD)"]
    SIM["Local HLS Fault Simulator\n(Optional Chaos Profile)"] -.->|Stall / 503 / Latency| P
    P -->|Piped init + segment| FF["ffprobe Inspector\n(Async Subprocess + TTL Cache)"]
    FF --> P
    P -->|"/metrics :9108"| PR["Prometheus\n(+ 8 Alert Rules)"]
    PR --> G["Grafana :3000\n(Auto-Provisioned Dashboard)"]
    P -->|"/api/v1/status"| API["JSON Health Snapshot"]
    P -->|"Structured JSONL Logs"| LOGS["Stdout / probe-events.jsonl"]
```

For a deep dive into the stall-detection state machine, CMAF/fMP4 `ffprobe` piping, and DASH `SegmentTimeline` vs `$Number$` resolution, see [docs/architecture.md](docs/architecture.md).

---

## Quick Start (1 Command)

> **Prerequisites:** Docker + Docker Compose (all default targets are free, public reference streams — zero credentials or private URLs required).

```bash
git clone https://github.com/Wendel-Harrison/stream-probe-observability.git
cd stream-probe-observability
docker compose up -d --build
```

Once running (takes ~15–20s for the initial probe cycle):

| Service | URL | Credentials / Notes |
| :--- | :--- | :--- |
| **Broadcast NOC Web UI** | http://localhost:9108 | Touchstream-inspired live segment timeline strips, inspector, `hls.js`/`dash.js` preview & chaos controls |
| **Grafana Dashboard** | http://localhost:3000 | `admin` / `admin` — auto-opens **Stream Probe — HLS & MPEG-DASH Health Overview** (including Active Alerts) |
| **Prometheus & Alerts** | http://localhost:9090/alerts | Scrapes `stream-probe:9108` every 10s + evaluates 8 alert rules |
| **Live JSON APIs** | http://localhost:9108/api/v1/history | Fleet summary, 60-cycle segment tick history, active alerts & `ffprobe` codecs (`/api/v1/status` for snapshot) |
| **Prometheus Metrics** | http://localhost:9108/metrics | Raw OpenMetrics / Prometheus exposition |
| **Health / Readiness** | http://localhost:9108/healthz | Liveness (`/healthz`) and readiness (`/readyz`) probes |

Run the built-in smoke test to verify every component:

```bash
make smoke
```

---

## Run Locally Without Docker

Requires Python 3.11+ and `ffprobe` (via FFmpeg):

```bash
make install
# Execute a single probe pass across all targets and print JSON summary:
make run-once

# Or start the continuous probe server locally on :9108:
make run
```

---

## Live Fault Injection Demo (Trigger Alerts in 30 Seconds)

Verify that **Live Stall Detection**, **HTTP Error Spikes**, and **High Segment Latency** alerts fire end-to-end using the built-in synthetic HLS origin (`scripts/simulate-fault.py`):

```bash
# 1. Start stack with the optional chaos demo profile enabled
make up-demo

# 2. Inject a Live Manifest Stall (freezes #EXT-X-MEDIA-SEQUENCE)
curl -X POST "http://localhost:8089/admin/mode?mode=stall"

# 3. Watch stream_probe_live_stalled=1 and StreamStalled firing in Prometheus
#    http://localhost:9090/alerts

# 4. Inject HTTP 503 Origin Overload on segments
curl -X POST "http://localhost:8089/admin/mode?mode=http503"

# 5. Inject 2.5s artificial segment download latency
curl -X POST "http://localhost:8089/admin/mode?mode=latency&delay=2.5"

# 6. Recover back to healthy live stream
curl -X POST "http://localhost:8089/admin/mode?mode=healthy"
```

---

## Default Public Reference Streams

Configured in [config/targets.yaml](config/targets.yaml) (all public, free, NDA-safe):

| Target Name | Protocol | Mode | Source | Highlights |
| :--- | :---: | :---: | :--- | :--- |
| `unified-live-hls` | HLS | Live | Unified Streaming | Multi-bitrate ABR + live sliding window + `#EXT-X-PROGRAM-DATE-TIME` |
| `unified-live-dash` | MPEG-DASH | Live | Unified Streaming | Dynamic MPD with `<BaseURL>` + `<SegmentTimeline>` (`$Time$`) |
| `dashif-livesim2` | MPEG-DASH | Live | DASH-IF Reference | Dynamic MPD with duration-based `<SegmentTemplate>` (`$Number$`) |
| `mux-bbb-hls` | HLS | VOD | Mux | Classic H.264/AAC ABR ladder (5 renditions) |
| `apple-bipbop-fmp4-hls` | HLS | VOD | Apple Developer | CMAF / fMP4 with `#EXT-X-MAP` init segments & separated audio groups |
| `akamai-bbb-dash` | MPEG-DASH | VOD | Akamai | Multi-rendition static MPD (180p up to 4K) |
| `local-fault-simulator` | HLS | Live | Local (Demo profile) | Synthetic FFmpeg H.264/AAC stream with on-demand fault injection |

---

## Key Metrics Exposed (`/metrics`)

| Metric | Type | Labels | Purpose |
| :--- | :---: | :--- | :--- |
| `stream_probe_up` | Gauge | `stream, protocol, stream_type` | Overall stream health (`1` healthy, `0` down or stalled) |
| `stream_probe_live_stalled` | Gauge | `stream, protocol` | `1` when a live stream sequence stops advancing past threshold |
| `stream_probe_stall_duration_seconds` | Gauge | `stream, protocol` | Elapsed seconds since last sequence / segment change |
| `stream_probe_media_sequence` | Gauge | `stream, protocol` | Latest HLS `#EXT-X-MEDIA-SEQUENCE` or DASH live segment index |
| `stream_probe_program_date_time_drift_seconds` | Gauge | `stream, protocol` | Estimated live-edge drift from `#EXT-X-PROGRAM-DATE-TIME` |
| `stream_probe_manifest_latency_seconds` | Gauge / Hist | `stream, protocol` | Manifest fetch latency (`_fetch_duration_seconds` histogram) |
| `stream_probe_segment_latency_seconds` | Gauge / Hist | `stream, protocol` | Media segment download latency (`_fetch_duration_seconds` histogram) |
| `stream_probe_segment_throughput_bps` | Gauge | `stream, protocol` | Effective segment download throughput (bits/sec) |
| `stream_probe_http_requests_total` | Counter | `stream, protocol, resource, status_class` | Request counts bucketed into `2xx/3xx/4xx/5xx/error` |
| `stream_probe_abr_variants_count` | Gauge | `stream, protocol` | Number of video ABR renditions advertised |
| `stream_probe_media_has_video` / `_has_audio` | Gauge | `stream, protocol` | Elementary video/audio stream presence confirmed by `ffprobe` |
| `stream_probe_media_bitrate_bps` | Gauge | `stream, protocol` | Measured/declared stream bitrate from `ffprobe` |
| `stream_probe_media_info` | Gauge | `stream, protocol, video_codec, audio_codec, resolution` | Codec and resolution info metric with stale-label cleanup |

### Provisioned Prometheus Alert Rules ([alerts.yml](observability/prometheus/alerts.yml))

- `StreamDown` (`critical`) — `stream_probe_up == 0` for 30s
- `StreamStalled` (`critical`) — `stream_probe_live_stalled == 1` for 15s
- `HighManifestLatency` (`warning`) — manifest latency > 1.5s for 1m
- `HighSegmentLatency` (`warning`) — segment latency > 2.0s for 1m
- `HttpErrorSpike` (`warning`) — >= 3 non-2xx/network errors in 5m
- `MissingAudioTrack` (`warning`) — stream reachable but `ffprobe` reports no audio stream for 2m
- `HighLiveEdgeDrift` (`warning`) — `#EXT-X-PROGRAM-DATE-TIME` drift > 30s for 1m
- `ProbeExporterDown` (`critical`) — Prometheus scrape target unreachable for 30s

---

## Engineering Decisions

- **Zero extra network traffic for `ffprobe` on CMAF/fMP4 & DASH:** Standalone `.m4s` fragments lack the `moov` header required by `ffprobe`. Whenever `ffprobe` inspection is due (TTL-cached every 60s), the probe fetches the tiny initialization segment (`#EXT-X-MAP` or DASH `initialization`), concatenates `init + segment` in memory, pipes it into `ffprobe -i pipe:0` with a hard timeout, and immediately frees raw buffers to keep memory flat.
- **Demuxed Audio Verification:** In MPEG-DASH and Apple fMP4 HLS, audio lives in separate `AdaptationSet`s or `#EXT-X-MEDIA` playlists. The probe inspects both tracks and merges metadata so `MissingAudioTrack` never false-positives on CMAF streams.
- **Live vs. VOD Discrimination:** Static playlists (`#EXT-X-ENDLIST` / `type="static"`) are never falsely alerted as stalled, while live manifests track both sequence progression and last segment identifiers.
- **Label Hygiene:** Cardinality is tightly bounded (status codes bucketed to `status_class`), and old `stream_probe_media_info` label sets are automatically purged if codecs or resolutions change.

---

## Development & Testing

```bash
make install     # Create .venv and install package + dev tools
make lint        # Ruff linter + formatting checks
make test-cov    # Pytest async unit suite with coverage report
```

CI runs automatically on GitHub Actions across Python 3.11 & 3.12, validating code lint, unit tests, `promtool check config` on Prometheus rules, Grafana JSON schema validity, and Docker image build + `ffprobe` smoke checks.

---

## Streaming Engineering Portfolio Ecosystem

This repository is **Project 1 of 3** in a modular open-source streaming platform portfolio:

1. **`stream-probe-observability`** *(this repo)* — Async HLS/DASH health probe, `ffprobe` inspector, Prometheus alerts & Grafana dashboards.
2. **`streaming-pipeline-devops`** *(coming next)* — Automated mini-headend in Docker (`MPEG-TS` → ABR `HLS/DASH` → Nginx Origin/Cache + Node.js Control API).
3. **`stream-ops-ai-copilot`** *(coming next)* — MCP Server + deterministic CDN/probe log analytics + AI incident root-cause & post-mortem copilot.

---

## License

MIT — see [LICENSE](LICENSE).
