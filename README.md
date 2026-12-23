<p align="left">
  <img src="src/stream_probe/static/logo.svg" alt="Stream Probe logo" width="56" height="56" />
</p>

# stream-probe-observability

[![CI](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml/badge.svg)](https://github.com/Wendel-Harrison/stream-probe-observability/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Prometheus](https://img.shields.io/badge/prometheus-metrics-E6522C.svg?logo=prometheus&logoColor=white)](https://prometheus.io/)
[![Grafana](https://img.shields.io/badge/grafana-provisioned-F46800.svg?logo=grafana&logoColor=white)](https://grafana.com/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **Language / Idioma:** **English** | [Português (BR)](README.pt-BR.md)

**Real-time HLS & MPEG-DASH synthetic stream monitor featuring a Touchstream-inspired Live Web UI (segment timeline strips, on-demand `hls.js`/`dash.js` preview & chaos controls), `ffprobe` media inspection, and Observability-as-Code (Prometheus + Grafana).**

---

## The Real-World Problem

In 24x7 OTT streaming platforms, basic HTTP ping checks miss the silent failures that actually break viewer playback:

- **Live Manifest Stalls:** HTTP returns `200 OK`, yet `#EXT-X-MEDIA-SEQUENCE` (HLS) or `SegmentTimeline` (MPEG-DASH) stops advancing while players spin infinitely on stale buffers.
- **Origin / Edge Segment Errors:** The master playlist loads fine, while downstream `.ts`, `.m4s`, `.m4v`, or `.dash` segments return `HTTP 404/503` or empty payloads.
- **Latency & Throughput Degradation:** Slow segment fetch times push players into rebuffering or ABR ladder down-shifts before a full outage registers.
- **Silent Media Corruption:** Missing audio tracks, unexpected codec switches, or broken CMAF/fMP4 initialization segments that only `ffprobe` elementary-stream inspection catches.

`stream-probe-observability` continuously validates HLS and MPEG-DASH endpoints end-to-end and ships with a **built-in Operations Web UI**, **8 pre-provisioned Prometheus alert rules**, and a **Grafana dashboard** in a single `docker compose up -d`.

---

## Architecture

```mermaid
flowchart LR
    S["Live HLS & MPEG-DASH Streams\n(Public Targets + Local Overrides)"] --> P["stream-probe\n(Python Async · httpx · m3u8 · XML MPD)"]
    SIM["Local HLS Fault Simulator :8089\n(RFC 8216 Loop · Stall / 503 / Latency)"] -.->|Synthetic Live HLS| P
    P -->|Piped init + segment| FF["ffprobe Inspector\n(Async Subprocess + TTL Cache)"]
    FF --> P
    P -->|"/ :9108 (HTML/CSS/JS)\n/api/v1/history · /api/v1/simulator/*"| UI["Live Web UI\n(Segment Strips · hls.js / dash.js · Chaos)"]
    UI -.->|One-click fault injection| SIM
    P -->|"/metrics :9108"| PR["Prometheus :9090\n(+ 8 Alert Rules)"]
    PR --> G["Grafana :3000\n(Provisioned Dashboard + Active Alerts)"]
    P -->|"Structured JSONL Logs"| LOGS["Stdout / probe-events.jsonl"]
```

For a deep dive into the stall-detection state machine, CMAF/fMP4 `ffprobe` piping, DASH `SegmentTimeline` vs. `$Number$` resolution, and the Web UI ring buffer, see [docs/architecture.md](docs/architecture.md).

---

## Live Operations Web UI (`http://localhost:9108/`)

Built directly into the `stream-probe` HTTP server with zero extra containers or build steps:

- **Segment Timeline Monitor (Touchstream-inspired):** Displays a 60-cycle horizontal strip of compact vertical bars per stream (oldest left → live edge right) distinguishing **Healthy** (green), **Slow ≥ 1.5s** (amber), **Live Stall** (orange diagonal stripes), and **HTTP / Timeout Error** (red) using color, height, and texture.
- **Interactive Inspection Tooltips:** Hovering or keyboard-focusing any segment bar reveals exact UTC time, `#EXT-X-MEDIA-SEQUENCE` / DASH sequence index, HTTP status codes, manifest & segment latency, payload size, throughput, and failure reason.
- **Stream Inspector & On-Demand Video Preview:** Select any stream to view a dual-series SVG latency chart (segment vs. manifest with 1.5s threshold and anomaly dots), full `ffprobe` codec/resolution/FPS/audio telemetry, recent probe log, and an on-demand **`hls.js` / `dash.js` live player** with a **`Stable (10s)` / `LL-DASH`** buffer mode toggle for MPEG-DASH streams.
- **Integrated Chaos Fault Controls:** When running the `demo` profile, control `local-fault-simulator` directly from the UI (`Healthy`, `Inject stall`, `Inject HTTP 503`, `Latency 2.5 s`) and watch segment bars and incident banners react in real time.
- **Clean Light-Mode UX:** `Inter` typography with `tabular-nums`, URL-synced protocol/search/stream filters, explicit `Pause / Resume` polling control (auto-pauses on hidden tabs), keyboard focus indicators, and `prefers-reduced-motion` support.

---

## Quick Start (1 Command)

> **Prerequisites:** Docker + Docker Compose (all committed targets are public, free reference streams — zero credentials or private URLs required).

```bash
git clone https://github.com/Wendel-Harrison/stream-probe-observability.git
cd stream-probe-observability

# Standard stack (Web UI + Prometheus + Grafana):
make up

# Or full interactive demo (+ local synthetic HLS fault simulator on :8089):
make up-demo
```

Once running (~10–15s for the initial probe cycle):

| Service | URL | Notes |
| :--- | :--- | :--- |
| **Stream Probe Web UI** | http://localhost:9108 | Live segment timeline strips, `ffprobe` inspector, `hls.js`/`dash.js` preview & chaos controls |
| **Grafana Dashboard** | http://localhost:3000 | `admin` / `admin` — auto-opens **Stream Probe — HLS & MPEG-DASH Health Overview** + Active Alerts |
| **Prometheus & Alerts** | http://localhost:9090/alerts | Scrapes `stream-probe:9108` every 10s + evaluates 8 alert rules |
| **History & Status APIs** | http://localhost:9108/api/v1/history | 60-cycle segment history, active incidents & `ffprobe` metadata (`/api/v1/status` for snapshot) |
| **Prometheus Metrics** | http://localhost:9108/metrics | Native Prometheus / OpenMetrics exposition |
| **Health / Readiness** | http://localhost:9108/healthz | Liveness (`/healthz`) and readiness (`/readyz`) endpoints |

Verify every service end-to-end with:

```bash
make smoke
```

---

## Live Fault Injection Demo (Trigger Alerts in 30 Seconds)

With `make up-demo` running, trigger realistic incidents either via the **Fault simulator** buttons inside `http://localhost:9108/` or via `curl`:

```bash
# 1. Inject a Live Manifest Stall (freezes #EXT-X-MEDIA-SEQUENCE)
curl -X POST "http://localhost:8089/admin/mode?mode=stall"

# 2. Inject HTTP 503 Origin Overload on segments
curl -X POST "http://localhost:8089/admin/mode?mode=http503"

# 3. Inject 2.5s artificial segment download latency
curl -X POST "http://localhost:8089/admin/mode?mode=latency&delay=2.5"

# 4. Recover back to a healthy live stream
curl -X POST "http://localhost:8089/admin/mode?mode=healthy"
```

After ~15s in `stall`, orange-striped stall bars and the incident banner appear in the Web UI; after ~25–30s, `StreamStalled` transitions to `FIRING` in Prometheus and in the Grafana **Active Prometheus Alerts** table.

---

## Configuring Streams & NDA-Safe Local Overrides

Public reference streams live in [config/targets.yaml](config/targets.yaml):

| Target Name | Protocol | Mode | Source | Highlights |
| :--- | :---: | :---: | :--- | :--- |
| `unified-live-dash` | MPEG-DASH | Live | Unified Streaming | Dynamic MPD with `<BaseURL>` + `<SegmentTimeline>` (`$Time$`) |
| `local-fault-simulator` | HLS | Live | Local (`demo` profile) | Continuous 16s FFmpeg H.264/AAC keyframe-aligned loop with RFC 8216 `#EXT-X-DISCONTINUITY-SEQUENCE` and chaos controls |

### Adding Private / Lab Streams Safely (Gitignored)

To monitor internal, staging, or custom HLS/MPEG-DASH streams without ever risking committing private URLs to Git, create a gitignored **`config/targets.local.yaml`** file:

```yaml
streams:
  - name: "my-live-channel"
    url: "https://example-cdn.net/live/channel/manifest.mpd"
    protocol: "auto"           # hls | dash | auto
    stream_type: "live"        # live | vod | auto
    enabled: true
    probe_interval_seconds: 10
    stall_threshold_seconds: 20
```

`docker-compose.yml` automatically sets `PROBE_EXTRA_CONFIG_PATH=/app/config/targets.local.yaml` and merges any streams defined there with `config/targets.yaml` at startup. Both `.gitignore` and `.dockerignore` exclude `*.local.yaml` so private endpoints are never committed or baked into Docker images.

---

## Run Locally Without Docker

Requires Python 3.11+ and `ffprobe` (via FFmpeg):

```bash
make install
# Execute a single probe pass across all targets and print JSON summary:
make run-once

# Or start the Web UI + Prometheus exporter locally on http://localhost:9108:
make run
```

---

## Key Metrics & Provisioned Alerts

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
| `stream_probe_media_info` | Gauge | `stream, protocol, video_codec, audio_codec, resolution` | Codec and resolution info metric with automatic stale-label cleanup |

**Provisioned Prometheus Alert Rules ([alerts.yml](observability/prometheus/alerts.yml)):**
`StreamDown` (`critical`), `StreamStalled` (`critical`), `HighManifestLatency` (`warning`), `HighSegmentLatency` (`warning`), `HttpErrorSpike` (`warning`), `MissingAudioTrack` (`warning`), `HighLiveEdgeDrift` (`warning`), and `ProbeExporterDown` (`critical`).

---

## Repository Structure

```text
stream-probe-observability/
├── src/stream_probe/
│   ├── main.py                  # CLI entrypoint + embedded HTTP server (Web UI, /metrics, /api/v1/*)
│   ├── config.py                # Pydantic v2 YAML loader + PROBE_EXTRA_CONFIG_PATH local merge
│   ├── models.py                # Typed ProbeResult, MediaInfo & NOC history tick models
│   ├── hls_checker.py           # Async HLS master/media parser, ByteRange (206) & PDT drift
│   ├── dash_checker.py          # Async MPD parser (BaseURL, SegmentTimeline, $Number$, thumbnail filter)
│   ├── ffprobe_inspector.py     # Async piped ffprobe inspector (init + segment) + TTL cache
│   ├── metrics.py               # Prometheus registry & low-cardinality label hygiene
│   ├── scheduler.py             # Per-target async scheduler, StallTracker & 60-cycle ring buffer
│   ├── logging_setup.py         # Structured JSON / JSONL logging
│   └── static/                  # Light-mode Operations Web UI (zero build step)
│       ├── index.html
│       ├── styles.css
│       ├── app.js               # Segment strips, SVG chart, hls.js/dash.js preview & chaos controls
│       └── logo.svg             # Custom SVG brand mark & favicon
├── config/
│   └── targets.yaml             # Public live targets (add private streams in targets.local.yaml)
├── observability/
│   ├── prometheus/              # prometheus.yml + 8 alert rules (alerts.yml)
│   └── grafana/provisioning/    # Datasource + auto-provisioned NOC dashboard JSON
├── scripts/
│   ├── simulate-fault.py        # Continuous FFmpeg HLS loop with RFC 8216 discontinuity & chaos API
│   ├── run-local.sh             # Local venv runner
│   └── smoke-test.sh            # End-to-end health & metrics check
├── tests/                       # 51 async unit tests + HLS/DASH/ffprobe fixtures
├── docs/architecture.md         # Internal design & ecosystem integration guide
├── Dockerfile
├── docker-compose.yml
├── Makefile
└── .github/workflows/ci.yml
```

---

## Engineering Decisions

- **Zero extra network traffic for `ffprobe` on CMAF/fMP4 & DASH:** Standalone `.m4s`/`.m4v` fragments lack the `moov` atom required by `ffprobe`. Whenever the 60s `ffprobe` TTL expires, the probe fetches the tiny initialization segment (`#EXT-X-MAP` or DASH `initialization`), concatenates `init + segment` in memory, pipes it into `ffprobe -i pipe:0` with a hard timeout, and immediately frees raw buffers.
- **Real-world LL-DASH & HLS edge cases:** Supports RFC 8216 `#EXT-X-BYTERANGE` (`HTTP 206`), demuxed DASH/CMAF audio inspection (merging audio & video `ffprobe` metadata), exclusion of `image/jpeg` thumbnail and trick-mode DASH `AdaptationSet`s from video ABR counting, and incremental sequence derivation for `$Time$`-based `SegmentTimeline` manifests.
- **RFC 8216 Continuous Chaos Simulator:** Pre-generates 8 keyframe-aligned 2-second MPEG-TS segments (16s monotonic PTS) and emits exact `#EXT-X-DISCONTINUITY` + `#EXT-X-DISCONTINUITY-SEQUENCE` boundaries so `hls.js`, Safari, and VLC play continuously without MSE timestamp stalls.
- **Label Hygiene:** HTTP status codes are bucketed to `status_class`, stale `stream_probe_media_info` labels are purged on codec/resolution changes, and Grafana status panels use `instant: true` queries to prevent ghost series.

---

## Development & Testing

```bash
make install     # Create .venv and install package + dev tools
make lint        # Ruff linter + formatting checks
make test-cov    # Pytest async unit suite (51 tests) with coverage report
```

CI runs automatically on GitHub Actions across Python 3.11 & 3.12, validating lint, unit tests, `promtool check config` on Prometheus alert rules, Grafana dashboard JSON syntax, and Docker image build + `ffprobe` verification.

---

## Streaming Engineering Portfolio Ecosystem

This repository is **Project 1 of 3** in a modular open-source streaming platform portfolio:

1. **`stream-probe-observability`** *(this repo)* — Async HLS/DASH probe, Live Operations Web UI, `ffprobe` inspector, Prometheus alerts & Grafana dashboards.
2. **`streaming-pipeline-devops`** *(next)* — Automated mini-headend in Docker (`MPEG-TS` → ABR `HLS/DASH` → Nginx Origin/Cache + Node.js Control API).
3. **`stream-ops-ai-copilot`** *(next)* — MCP Server + deterministic CDN/probe log analytics + AI incident root-cause & post-mortem copilot.

---

## License

MIT — see [LICENSE](LICENSE).
