# Architecture & Design Deep Dive

This document describes the internal mechanics of `stream-probe-observability`, key streaming protocol nuances handled by the probe, the embedded Live Operations Web UI, and how the service integrates with sibling repositories (`streaming-pipeline-devops` and `stream-ops-ai-copilot`).

---

## 1. End-to-End Probe Lifecycle

Each enabled target in `config/targets.yaml` (plus any optional gitignored targets merged via `PROBE_EXTRA_CONFIG_PATH`) runs in its own `asyncio` task coordinated by `ProbeScheduler` (`src/stream_probe/scheduler.py`) behind an `asyncio.Semaphore(max_concurrency)`:

```mermaid
sequenceDiagram
    participant Sched as ProbeScheduler
    participant Checker as HLS / DASH Checker
    participant Origin as Stream Origin / CDN
    participant Stall as StallTracker
    participant FF as FFprobeInspector
    participant Ring as 60-Cycle Ring Buffer
    participant Prom as ProbeMetrics (/metrics)

    Sched->>Checker: probe_target(capture_media_bytes=ffprobe_due)
    Checker->>Origin: GET Master Manifest (.m3u8 / .mpd)
    Origin-->>Checker: 200 OK (ABR ladder, audio tracks)
    opt HLS Master Playlist
        Checker->>Origin: GET Selected Variant Media Playlist
        Origin-->>Checker: 200 OK (media-sequence, PDT, segments)
    end
    Checker->>Origin: GET Latest Media Segment (+ optional init.mp4 / audio sample)
    Origin-->>Checker: 200 / 206 (bytes, latency, throughput)
    Checker-->>Sched: ProbeResult
    Sched->>Stall: evaluate(result, stall_threshold_seconds)
    opt ffprobe TTL expired & segment OK
        Sched->>FF: inspect_bytes(init + segment) via pipe:0
        FF-->>Sched: MediaInfo (codecs, WxH, fps, bitrate, has_audio)
    end
    Sched->>Sched: Release raw segment byte buffers
    Sched->>Ring: Append compact tick + recompute active incidents
    Sched->>Prom: record(result)
    Sched->>Sched: Emit structured JSONL event
```

---

## 2. Protocol-Specific Handling

### HLS (`src/stream_probe/hls_checker.py`)
- **Master vs. Media Playlists:** Detects master playlists (`is_variant`) vs. direct media playlists.
- **Audio-Only Exclusion:** Filters `#EXT-X-STREAM-INF` entries to video-bearing variants (checking `RESOLUTION` and video codec prefixes `avc1`, `hvc1`, `hev1`, `vp09`, `av01`) before applying `lowest` / `middle` / `highest` / `first` selection.
- **Live vs. VOD:** Classifies streams as `live` when `#EXT-X-ENDLIST` is absent and `#EXT-X-PLAYLIST-TYPE` is not `VOD` (overridable per target).
- **Live-Edge Drift:** Computes `#EXT-X-PROGRAM-DATE-TIME` drift relative to UTC wall clock by anchoring on the latest segment carrying PDT and summing trailing segment durations.
- **CMAF / fMP4 & RFC 8216 ByteRange:** Parses `#EXT-X-BYTERANGE` and `#EXT-X-MAP` byte ranges into HTTP `Range: bytes=start-end` requests (`206 Partial Content`) and samples separate `#EXT-X-MEDIA:TYPE=AUDIO` renditions when `ffprobe` inspection is due.

### MPEG-DASH (`src/stream_probe/dash_checker.py`)
- **Zero-Dependency XML Parser:** Uses Python's `xml.etree.ElementTree` with namespace-agnostic tag matching and explicit `is not None` child checks (avoiding ElementTree empty-element truthiness pitfalls).
- **Thumbnail & Trick-Mode Exclusion:** Ignores `image/*` (e.g., `image/jpeg` trick-mode thumbnails), `text/*`, `application/*`, and `<EssentialProperty schemeIdUri="...trickmode..."/>` `AdaptationSet`s so they are never counted as video ABR renditions or selected for media probing.
- **Hierarchical `<BaseURL>` Resolution:** Resolves `<BaseURL>` elements across `MPD -> Period -> AdaptationSet -> Representation` using RFC 3986 `urljoin`.
- **All Common Segment Addressing Modes:**
  1. `<SegmentTemplate>` + `<SegmentTimeline>` (`$Time$` and `$Number$`), expanding `<S t="..." d="..." r="..."/>` in $O(\text{entries})$. For LL-DASH `$Time$` timelines without an explicit `startNumber`, derives an incremental sequence index (`chosen_time // segment_duration_ticks`) so `stream_probe_media_sequence` advances monotonically.
  2. `<SegmentTemplate duration="..." startNumber="...">` (`$Number$`), computing the live edge segment index per ISO/IEC 23009-1:
     $$\text{segment\_number} = \text{startNumber} + \left\lfloor \frac{t_{\text{now}} - t_{\text{availabilityStart}} - t_{\text{periodStart}}}{\text{duration} / \text{timescale}} \right\rfloor - 1$$
  3. `<SegmentList>` (`<SegmentURL media="..."/>`) and single-file `<BaseURL>` fallback.
- **Demuxed Audio + Video Inspection:** Samples both video and audio `AdaptationSet`s when `ffprobe` is due and merges elementary-stream metadata via `MediaInfo.merge_audio`.

---

## 3. Live Stall Detection State Machine

`StallTracker` maintains a lightweight per-stream tuple `(last_sequence, last_segment_id, last_change_ts)`:

1. **VOD streams** are bypassed immediately (`is_stalled = False`, `stall_duration_seconds = 0`).
2. On the **first healthy live probe**, the tracker initializes `last_change_ts = now`.
3. On subsequent healthy probes:
   - If `media_sequence` OR `last_segment_id` changed, `last_change_ts` resets to `now` and `stall_duration_seconds = 0`.
   - If unchanged, `stall_duration_seconds = now - last_change_ts`.
   - Once `stall_duration_seconds >= stall_threshold_seconds`, the probe marks `is_stalled = True`, `healthy = False`, `error_type = "stall"`, flipping `stream_probe_live_stalled` to `1` and `stream_probe_up` to `0`.
4. As soon as the manifest resumes advancing, the stream automatically recovers on the next probe cycle.

---

## 4. Embedded Live Operations Web UI (`src/stream_probe/static/`)

Served directly by `src/stream_probe/main.py` on port `:9108` with zero build tooling or extra containers:

- **Endpoints:**
  - `GET /` → Light-mode Operations UI (`index.html`, `styles.css`, `app.js`, `logo.svg`)
  - `GET /favicon.ico` → Serves `logo.svg` (`image/svg+xml`)
  - `GET /api/v1/history` → Fleet summary, active incidents (`alerts`), and per-stream `deque(maxlen=60)` segment ticks + computed `uptime_percent`
  - `GET /api/v1/status` → Lightweight current snapshot without tick arrays
  - `GET /api/v1/simulator/status` & `POST /api/v1/simulator/mode` → Same-origin proxy to the optional local HLS fault simulator (`PROBE_SIMULATOR_URL`)
- **Live Preview Player:** On-demand `hls.js` / `dash.js` playback inside the Stream Inspector, with a **`Stable (10s)` / `LL-DASH`** buffer toggle for MPEG-DASH streams so operators can compare relaxed monitoring playback against aggressive low-latency edge chasing.
- **Continuous Chaos Simulator (`scripts/simulate-fault.py`):** Pre-generates 8 keyframe-aligned 2-second MPEG-TS segments (16s monotonic PTS) using FFmpeg and maintains RFC 8216 `#EXT-X-DISCONTINUITY` + `#EXT-X-DISCONTINUITY-SEQUENCE` boundaries on loop wrap so browser players stream continuously without MSE timestamp collisions.

---

## 5. Configuration & Local NDA-Safe Overrides

`load_config()` in `src/stream_probe/config.py` loads `PROBE_CONFIG_PATH` (`config/targets.yaml`) and optionally merges any streams defined in `PROBE_EXTRA_CONFIG_PATH` (`config/targets.local.yaml` when present). Because `*.local.yaml` is excluded in both `.gitignore` and `.dockerignore`, private lab or staging streams can be monitored locally without ever entering Git history or Docker image layers.

---

## 6. Integration With Ecosystem Projects

- **With Project 2 (`streaming-pipeline-devops`):** Add the local Nginx Origin URLs (`http://<origin>/hls/master.m3u8` and `http://<origin>/dash/manifest.mpd`) to `config/targets.local.yaml` to monitor your self-hosted FFmpeg ABR headend in real time.
- **With Project 3 (`stream-ops-ai-copilot`):** Enable `PROBE_LOG_JSONL_PATH=/app/logs/probe-events.jsonl` (enabled by default in `docker-compose.yml`) or query `GET /api/v1/history` and Prometheus metrics directly from the MCP server during incident triage.
