"use strict";

(() => {
  const POLL_INTERVAL_MS = 3000;
  const DEFAULT_CAPACITY = 60;

  const state = {
    data: null,
    filterType: "all",
    filterProtocol: "all",
    searchQuery: "",
    selectedStream: null,
    paused: false,
    pollTimer: null,
    lastFetchOk: false,
    lastUpdatedAt: null,
    simulator: { available: false, mode: null },
    player: {
      activeStreamName: null,
      hlsInstance: null,
      dashInstance: null,
    },
  };

  // DOM References
  const el = {
    utcClock: document.getElementById("utc-clock"),
    liveDot: document.getElementById("live-dot"),
    pollStatusText: document.getElementById("poll-status-text"),
    togglePollBtn: document.getElementById("toggle-poll-btn"),
    togglePollLabel: document.getElementById("toggle-poll-label"),
    pollIconPause: document.getElementById("poll-icon-pause"),
    pollIconPlay: document.getElementById("poll-icon-play"),
    grafanaLink: document.getElementById("grafana-link"),
    prometheusLink: document.getElementById("prometheus-link"),
    kpiTotal: document.getElementById("kpi-total"),
    kpiHealthy: document.getElementById("kpi-healthy"),
    kpiDegraded: document.getElementById("kpi-degraded"),
    kpiStalled: document.getElementById("kpi-stalled"),
    kpiDown: document.getElementById("kpi-down"),
    kpiUpdated: document.getElementById("kpi-updated"),
    incidentBanner: document.getElementById("incident-banner"),
    incidentTitle: document.getElementById("incident-banner-title"),
    incidentList: document.getElementById("incident-list"),
    searchInput: document.getElementById("stream-search"),
    visibleCount: document.getElementById("visible-count"),
    streamList: document.getElementById("stream-list"),
    inspectorEmpty: document.getElementById("inspector-empty"),
    inspectorContent: document.getElementById("inspector-content"),
    inspStatePill: document.getElementById("insp-state-pill"),
    inspProtoBadge: document.getElementById("insp-proto-badge"),
    inspTypeBadge: document.getElementById("insp-type-badge"),
    inspName: document.getElementById("insp-name"),
    inspUrl: document.getElementById("insp-url"),
    copyUrlBtn: document.getElementById("copy-url-btn"),
    copyUrlLabel: document.getElementById("copy-url-label"),
    inspErrorBox: document.getElementById("insp-error-box"),
    inspErrorType: document.getElementById("insp-error-type"),
    inspErrorMsg: document.getElementById("insp-error-msg"),
    playerStatus: document.getElementById("player-status"),
    previewVideo: document.getElementById("preview-video"),
    playerStandby: document.getElementById("player-standby"),
    playerStandbyText: document.getElementById("player-standby-text"),
    playerLoadBtn: document.getElementById("player-load-btn"),
    playerStopBtn: document.getElementById("player-stop-btn"),
    playerHint: document.getElementById("player-hint"),
    latencyChart: document.getElementById("latency-chart"),
    inspUptime: document.getElementById("insp-uptime"),
    inspTelemetryGrid: document.getElementById("insp-telemetry-grid"),
    simPanel: document.getElementById("sim-panel"),
    simModeBadge: document.getElementById("sim-mode-badge"),
    simFeedback: document.getElementById("sim-feedback"),
    inspLogBody: document.getElementById("insp-log-body"),
    tooltip: document.getElementById("tick-tooltip"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatUtcTime(isoString) {
    if (!isoString) return "—";
    const d = new Date(isoString);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toISOString().slice(11, 19);
  }

  function formatLatency(ms) {
    if (ms === null || ms === undefined) return "—";
    if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
    return `${Math.round(ms)} ms`;
  }

  function formatBitrate(bps) {
    if (!bps || bps <= 0) return "—";
    if (bps >= 1_000_000) return `${(bps / 1_000_000).toFixed(2)} Mbps`;
    return `${Math.round(bps / 1000)} kbps`;
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "—";
    if (bytes >= 1_048_576) return `${(bytes / 1_048_576).toFixed(2)} MB`;
    return `${(bytes / 1024).toFixed(1)} KB`;
  }

  function stateLabel(item) {
    if (item.state === "stall" || item.is_stalled) {
      const dur = item.stall_duration_seconds ? ` ${Math.round(item.stall_duration_seconds)}s` : "";
      return `Stalled${dur}`;
    }
    if (item.state === "error" || !item.healthy) return "Down";
    if (item.state === "warn") return "Slow";
    return "Healthy";
  }

  function stateClass(stateName) {
    if (stateName === "stall") return "stall";
    if (stateName === "error") return "error";
    if (stateName === "warn") return "warn";
    return "healthy";
  }

  function browserPlayableUrl(stream) {
    // Rewrite Docker internal simulator hostname so the browser on host can play it
    if (stream.url.includes("://fault-simulator:")) {
      return stream.url.replace("://fault-simulator:", `://${window.location.hostname}:`);
    }
    return stream.url;
  }

  // Sync URL query params for deep-linking filters & selected stream
  function loadStateFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const type = params.get("type");
    const proto = params.get("protocol");
    const q = params.get("q");
    const stream = params.get("stream");

    if (type && ["all", "live", "vod"].includes(type)) state.filterType = type;
    if (proto && ["all", "hls", "dash"].includes(proto)) state.filterProtocol = proto;
    if (q) {
      state.searchQuery = q;
      el.searchInput.value = q;
    }
    if (stream) state.selectedStream = stream;

    updateFilterButtonStates();
  }

  function syncUrlState() {
    const params = new URLSearchParams();
    if (state.filterType !== "all") params.set("type", state.filterType);
    if (state.filterProtocol !== "all") params.set("protocol", state.filterProtocol);
    if (state.searchQuery.trim()) params.set("q", state.searchQuery.trim());
    if (state.selectedStream) params.set("stream", state.selectedStream);
    const query = params.toString();
    const nextUrl = query ? `${window.location.pathname}?${query}` : window.location.pathname;
    window.history.replaceState(null, "", nextUrl);
  }

  function updateFilterButtonStates() {
    document.querySelectorAll("[data-filter-type]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.filterType === state.filterType);
    });
    document.querySelectorAll("[data-filter-protocol]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.filterProtocol === state.filterProtocol);
    });
  }

  function getFilteredStreams() {
    const streams = state.data?.streams || [];
    const q = state.searchQuery.trim().toLowerCase();
    return streams.filter((s) => {
      if (state.filterType !== "all" && s.stream_type !== state.filterType) return false;
      if (state.filterProtocol !== "all" && s.protocol !== state.filterProtocol) return false;
      if (q) {
        const tagStr = Object.values(s.tags || {}).join(" ").toLowerCase();
        const hay = `${s.stream} ${s.protocol} ${s.stream_type} ${tagStr}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderSummary() {
    const summary = state.data?.summary;
    if (!summary) return;
    el.kpiTotal.textContent = String(summary.reported_streams ?? summary.configured_streams ?? 0);
    el.kpiHealthy.textContent = String(summary.healthy_streams ?? 0);
    el.kpiDegraded.textContent = String(summary.degraded_streams ?? 0);
    el.kpiStalled.textContent = String(summary.stalled_streams ?? 0);
    el.kpiDown.textContent = String(summary.unhealthy_streams ?? 0);
    el.kpiUpdated.textContent = state.data?.server_time_utc
      ? `${formatUtcTime(state.data.server_time_utc)} UTC`
      : "—";
  }

  function renderIncidents() {
    const alerts = state.data?.alerts || [];
    if (alerts.length === 0) {
      el.incidentBanner.hidden = true;
      el.incidentList.innerHTML = "";
      return;
    }

    el.incidentBanner.hidden = false;
    el.incidentTitle.textContent =
      alerts.length === 1
        ? "1 active stream incident"
        : `${alerts.length} active stream incidents`;

    el.incidentList.innerHTML = alerts
      .map((a) => {
        const warnCls = a.severity === "warning" ? " incident-chip--warn" : "";
        return `
          <li>
            <button type="button" class="incident-chip${warnCls}" data-jump-stream="${escapeHtml(a.stream)}">
              <span class="incident-chip__tag">${escapeHtml(a.name)}</span>
              <span>${escapeHtml(a.stream)}</span>
              <span class="mono" style="color: var(--text-secondary)">${escapeHtml(a.summary)}</span>
            </button>
          </li>
        `;
      })
      .join("");
  }

  function renderStreamWall() {
    const streams = getFilteredStreams();
    const capacity = state.data?.history_capacity || DEFAULT_CAPACITY;

    el.visibleCount.textContent =
      streams.length === 1 ? "1 stream" : `${streams.length} streams`;

    if (streams.length === 0) {
      el.streamList.innerHTML = `
        <div class="empty-state">
          <p>No streams match the current filter.</p>
        </div>
      `;
      return;
    }

    // Auto-select first stream on initial load if none selected
    if (!state.selectedStream || !state.data.streams.some((s) => s.stream === state.selectedStream)) {
      state.selectedStream = streams[0].stream;
      syncUrlState();
    }

    const html = streams
      .map((s) => {
        const sc = stateClass(s.state);
        const selected = s.stream === state.selectedStream ? " is-selected" : "";
        const ticks = s.history || [];
        const padCount = Math.max(0, capacity - ticks.length);

        const emptySlots = Array.from({ length: padCount }, () =>
          `<span class="tick tick--empty" aria-hidden="true"></span>`
        ).join("");

        const filledSlots = ticks
          .map((tick, idx) => {
            const tc = stateClass(tick.state);
            const label = `${s.stream} at ${formatUtcTime(tick.timestamp_utc)} UTC: ${tick.state}, segment ${formatLatency(tick.segment_latency_ms)}, seq ${tick.media_sequence ?? "n/a"}`;
            return `<button
              type="button"
              class="tick tick--${tc}"
              data-stream="${escapeHtml(s.stream)}"
              data-tick-idx="${idx}"
              aria-label="${escapeHtml(label)}"
            ></button>`;
          })
          .join("");

        const media = s.media_info;
        const codecSummary =
          media && !media.error
            ? `${media.resolution} ${(media.video_codec || "").toUpperCase()}`
            : "Inspecting…";
        const audioOk = media && !media.error ? (media.has_audio ? "Audio OK" : "No audio") : "—";
        const segLat = s.segment ? formatLatency(s.segment.latency_ms) : "—";
        const seqVal = s.media_sequence !== null && s.media_sequence !== undefined ? String(s.media_sequence) : "—";
        const oldestUtc = ticks.length > 0 ? `${formatUtcTime(ticks[0].timestamp_utc)} UTC` : "Waiting…";
        const newestUtc = ticks.length > 0 ? `${formatUtcTime(ticks[ticks.length - 1].timestamp_utc)} UTC` : "—";

        return `
          <article class="stream-rail${selected}" role="listitem" data-rail-stream="${escapeHtml(s.stream)}">
            <div class="stream-rail__head">
              <div class="stream-rail__meta">
                <button type="button" class="stream-rail__select" data-select-stream="${escapeHtml(s.stream)}">
                  <span class="stream-rail__name">${escapeHtml(s.stream)}</span>
                </button>
                <span class="state-pill state-pill--${sc}">${escapeHtml(stateLabel(s))}</span>
                <span class="meta-badge mono">${escapeHtml(s.protocol.toUpperCase())}</span>
                <span class="meta-badge">${escapeHtml(s.stream_type === "live" ? "Live" : "VOD")}</span>
              </div>

              <div class="telemetry-inline">
                <span class="telemetry-inline__item">Seg <strong class="tabular">${escapeHtml(segLat)}</strong></span>
                <span class="telemetry-inline__item">Seq <strong class="tabular">${escapeHtml(seqVal)}</strong></span>
                <span class="telemetry-inline__item">ABR <strong class="tabular">${escapeHtml(s.abr_variants_count)}</strong></span>
                <span class="telemetry-inline__item"><strong>${escapeHtml(codecSummary)}</strong></span>
                <span class="telemetry-inline__item"><strong>${escapeHtml(audioOk)}</strong></span>
              </div>
            </div>

            <div class="segment-strip-wrap">
              <div class="segment-strip" role="group" aria-label="Segment health timeline for ${escapeHtml(s.stream)}">
                ${emptySlots}${filledSlots}
              </div>
              <div class="segment-strip__axis mono tabular">
                <span>${escapeHtml(oldestUtc)}</span>
                <span>${escapeHtml(ticks.length)}/${escapeHtml(capacity)} samples · Uptime ${escapeHtml(s.uptime_percent ?? 100)}%</span>
                <span>Live edge · ${escapeHtml(newestUtc)}</span>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    // Preserve keyboard focus across 3s live refreshes
    const active = document.activeElement;
    let restoreSelector = null;
    if (active && el.streamList.contains(active)) {
      if (active.dataset.selectStream) {
        restoreSelector = `[data-select-stream="${CSS.escape(active.dataset.selectStream)}"]`;
      } else if (active.dataset.stream && active.dataset.tickIdx !== undefined) {
        restoreSelector = `.tick[data-stream="${CSS.escape(active.dataset.stream)}"][data-tick-idx="${CSS.escape(active.dataset.tickIdx)}"]`;
      }
    }

    el.streamList.innerHTML = html;

    if (restoreSelector) {
      const target = el.streamList.querySelector(restoreSelector);
      if (target) target.focus({ preventScroll: true });
    }
  }

  function renderLatencyChart(ticks) {
    if (!ticks || ticks.length < 2) {
      el.latencyChart.innerHTML = `<div class="empty-state" style="padding: 26px 8px;">Collecting latency history…</div>`;
      return;
    }

    const w = 360;
    const h = 76;
    const padX = 6;
    const padY = 8;
    const plotW = w - padX * 2;
    const plotH = h - padY * 2;

    const segVals = ticks.map((t) => t.segment_latency_ms ?? 0);
    const manVals = ticks.map((t) => t.manifest_latency_ms ?? 0);
    const maxVal = Math.max(1600, ...segVals, ...manVals);

    const xAt = (i) => padX + (i / Math.max(ticks.length - 1, 1)) * plotW;
    const yAt = (v) => padY + plotH - Math.min(v / maxVal, 1) * plotH;

    const segPath = segVals
      .map((v, i) => `${i === 0 ? "M" : "L"}${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`)
      .join(" ");
    const manPath = manVals
      .map((v, i) => `${i === 0 ? "M" : "L"}${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`)
      .join(" ");
    const warnY = yAt(1500).toFixed(1);

    const anomalyDots = ticks
      .map((t, i) => {
        if (t.state !== "error" && t.state !== "stall") return "";
        const fill = t.state === "stall" ? "#F97316" : "#EF4444";
        return `<circle cx="${xAt(i).toFixed(1)}" cy="${yAt(t.segment_latency_ms ?? 0).toFixed(1)}" r="3.2" fill="${fill}" />`;
      })
      .join("");

    el.latencyChart.innerHTML = `
      <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
        <line x1="${padX}" y1="${warnY}" x2="${w - padX}" y2="${warnY}" stroke="rgba(245,158,11,0.45)" stroke-dasharray="3 3" stroke-width="1" />
        <text x="${w - padX}" y="${Math.max(10, Number(warnY) - 3)}" fill="#93A4BA" font-family="JetBrains Mono, monospace" font-size="9" text-anchor="end">1.5 s warn</text>
        <path d="${manPath}" fill="none" stroke="#94A3B8" stroke-dasharray="4 3" stroke-width="1.3" />
        <path d="${segPath}" fill="none" stroke="#38BDF8" stroke-width="1.8" />
        ${anomalyDots}
      </svg>
    `;
  }

  function renderInspector() {
    const streams = state.data?.streams || [];
    const selected = streams.find((s) => s.stream === state.selectedStream);

    if (!selected) {
      el.inspectorEmpty.hidden = false;
      el.inspectorContent.hidden = true;
      return;
    }

    el.inspectorEmpty.hidden = true;
    el.inspectorContent.hidden = false;

    const sc = stateClass(selected.state);
    el.inspStatePill.className = `state-pill state-pill--${sc}`;
    el.inspStatePill.textContent = stateLabel(selected);
    el.inspProtoBadge.textContent = selected.protocol.toUpperCase();
    el.inspTypeBadge.textContent = selected.stream_type === "live" ? "Live" : "VOD";
    el.inspName.textContent = selected.stream;
    el.inspUrl.textContent = selected.url;
    el.inspUrl.title = selected.url;

    // Stop active preview player if user switched to a different stream
    if (state.player.activeStreamName && state.player.activeStreamName !== selected.stream) {
      stopPreviewPlayer();
    }

    if (selected.error) {
      el.inspErrorBox.hidden = false;
      el.inspErrorType.textContent = selected.is_stalled
        ? "Live manifest stall detected"
        : `Probe error (${selected.error_type || "fault"})`;
      el.inspErrorMsg.textContent = selected.error;
    } else {
      el.inspErrorBox.hidden = true;
    }

    renderLatencyChart(selected.history || []);

    const uptime = selected.uptime_percent ?? 100;
    el.inspUptime.textContent = `${uptime}% uptime`;
    el.inspUptime.style.color =
      uptime >= 99 ? "var(--status-ok)" : uptime >= 90 ? "var(--status-warn)" : "var(--status-error)";

    const m = selected.media_info;
    const seg = selected.segment;
    const rows = [
      ["Manifest HTTP", `${selected.manifest_status_code ?? "ERR"} · ${formatLatency(selected.manifest_latency_ms)}`],
      ["Segment HTTP", seg ? `${seg.status_code ?? "ERR"} · ${formatLatency(seg.latency_ms)}` : "—"],
      ["Segment size", seg ? formatBytes(seg.size_bytes) : "—"],
      ["Throughput", seg ? formatBitrate(seg.throughput_bps) : "—"],
      ["Media sequence", selected.media_sequence !== null && selected.media_sequence !== undefined ? String(selected.media_sequence) : "—"],
      ["Target duration", selected.target_duration_seconds ? `${selected.target_duration_seconds} s` : "—"],
      ["ABR variants", `${selected.abr_variants_count} video / ${selected.audio_tracks_count} audio`],
      ["PDT drift", selected.program_date_time_drift_seconds !== null && selected.program_date_time_drift_seconds !== undefined ? `${selected.program_date_time_drift_seconds} s` : "n/a"],
      ["Video codec", m && !m.error ? `${(m.video_codec || "none").toUpperCase()} · ${m.resolution}` : "Pending…"],
      ["Audio codec", m && !m.error ? `${(m.audio_codec || "none").toUpperCase()} · ${m.audio_channels || 0}ch` : "Pending…"],
      ["Frame rate", m && m.fps ? `${m.fps} fps` : "—"],
      ["Measured bitrate", m && m.bitrate_bps ? formatBitrate(m.bitrate_bps) : "—"],
    ];

    el.inspTelemetryGrid.innerHTML = rows
      .map(
        ([k, v]) => `
          <div class="telemetry-kv">
            <dt>${escapeHtml(k)}</dt>
            <dd title="${escapeHtml(v)}">${escapeHtml(v)}</dd>
          </div>
        `
      )
      .join("");

    // Recent probe log (latest 8 reversed)
    const recent = (selected.history || []).slice(-8).reverse();
    el.inspLogBody.innerHTML = recent
      .map((t) => {
        const tc = stateClass(t.state);
        const httpCode = t.segment_status_code ?? t.manifest_status_code ?? "ERR";
        return `
          <tr>
            <td>${escapeHtml(formatUtcTime(t.timestamp_utc))}</td>
            <td><span class="state-pill state-pill--${tc}" style="padding:1px 6px;font-size:10.5px">${escapeHtml(t.state)}</span></td>
            <td>${escapeHtml(t.media_sequence ?? "—")}</td>
            <td>${escapeHtml(httpCode)}</td>
            <td>${escapeHtml(t.segment_latency_ms !== null ? Math.round(t.segment_latency_ms) : "—")}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderSimulatorControls() {
    if (!state.simulator.available) {
      el.simPanel.hidden = true;
      return;
    }
    el.simPanel.hidden = false;
    el.simModeBadge.textContent = state.simulator.mode || "healthy";
    document.querySelectorAll("[data-sim-mode]").forEach((btn) => {
      btn.classList.toggle("is-current", btn.dataset.simMode === state.simulator.mode);
    });
  }

  // On-demand Live Video Preview Player (hls.js & dash.js)
  function stopPreviewPlayer() {
    if (state.player.hlsInstance) {
      state.player.hlsInstance.destroy();
      state.player.hlsInstance = null;
    }
    if (state.player.dashInstance) {
      state.player.dashInstance.reset();
      state.player.dashInstance = null;
    }
    el.previewVideo.pause();
    el.previewVideo.removeAttribute("src");
    el.previewVideo.load();
    state.player.activeStreamName = null;
    el.playerStandby.hidden = false;
    el.playerStandbyText.textContent = "Player on standby to save bandwidth.";
    el.playerStopBtn.hidden = true;
    el.playerStatus.textContent = "Standby";
  }

  function startPreviewPlayer() {
    const streams = state.data?.streams || [];
    const selected = streams.find((s) => s.stream === state.selectedStream);
    if (!selected) return;

    stopPreviewPlayer();
    const url = browserPlayableUrl(selected);
    state.player.activeStreamName = selected.stream;
    el.playerStandby.hidden = true;
    el.playerStopBtn.hidden = false;
    el.playerStatus.textContent = "Loading…";

    if (selected.protocol === "hls") {
      if (window.Hls && window.Hls.isSupported()) {
        const hls = new window.Hls({
          lowLatencyMode: false,
          liveSyncDurationCount: 2,
          liveMaxLatencyDurationCount: 6,
          maxBufferLength: 12,
        });
        state.player.hlsInstance = hls;
        hls.loadSource(url);
        hls.attachMedia(el.previewVideo);
        hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
          el.playerStatus.textContent = "Playing (HLS)";
          el.previewVideo.play().catch(() => {
            el.playerStatus.textContent = "Ready (press play)";
          });
        });
        hls.on(window.Hls.Events.ERROR, (_evt, data) => {
          if (data.fatal) {
            el.playerStatus.textContent = `Playback error (${data.details || "CORS/network"})`;
          }
        });
        return;
      }
      if (el.previewVideo.canPlayType("application/vnd.apple.mpegurl")) {
        el.previewVideo.src = url;
        el.playerStatus.textContent = "Playing (Native HLS)";
        el.previewVideo.play().catch(() => {});
        return;
      }
    }

    if (selected.protocol === "dash" && window.dashjs) {
      const dashPlayer = window.dashjs.MediaPlayer().create();
      state.player.dashInstance = dashPlayer;
      dashPlayer.initialize(el.previewVideo, url, true);
      dashPlayer.on(window.dashjs.MediaPlayer.events.STREAM_INITIALIZED, () => {
        el.playerStatus.textContent = "Playing (DASH)";
      });
      dashPlayer.on(window.dashjs.MediaPlayer.events.ERROR, () => {
        el.playerStatus.textContent = "Playback error (CORS or unsupported codec)";
      });
      return;
    }

    el.playerStandby.hidden = false;
    el.playerStandbyText.textContent = "Playback library unavailable offline. Open URL in VLC or ffplay.";
    el.playerStatus.textContent = "Unavailable";
  }

  // Tooltip for Segment Ticks
  function showTickTooltip(button) {
    const streamName = button.dataset.stream;
    const idx = Number(button.dataset.tickIdx);
    const stream = (state.data?.streams || []).find((s) => s.stream === streamName);
    const tick = stream?.history?.[idx];
    if (!tick) return;

    const sc = stateClass(tick.state);
    el.tooltip.innerHTML = `
      <div class="tick-tooltip__top">
        <strong class="mono">${escapeHtml(formatUtcTime(tick.timestamp_utc))} UTC</strong>
        <span class="state-pill state-pill--${sc}">${escapeHtml(tick.state)}</span>
      </div>
      <div class="tick-tooltip__grid">
        <span class="tick-tooltip__k">Sequence</span>
        <span class="tick-tooltip__v">${escapeHtml(tick.media_sequence ?? "—")}</span>
        <span class="tick-tooltip__k">Manifest</span>
        <span class="tick-tooltip__v">${escapeHtml(tick.manifest_status_code ?? "ERR")} · ${escapeHtml(formatLatency(tick.manifest_latency_ms))}</span>
        <span class="tick-tooltip__k">Segment</span>
        <span class="tick-tooltip__v">${escapeHtml(tick.segment_status_code ?? "ERR")} · ${escapeHtml(formatLatency(tick.segment_latency_ms))}</span>
        <span class="tick-tooltip__k">Size</span>
        <span class="tick-tooltip__v">${escapeHtml(formatBytes(tick.segment_size_bytes))}</span>
        <span class="tick-tooltip__k">Throughput</span>
        <span class="tick-tooltip__v">${escapeHtml(formatBitrate(tick.throughput_bps))}</span>
        ${
          tick.stall_duration_seconds > 0
            ? `<span class="tick-tooltip__k">Stall timer</span><span class="tick-tooltip__v">${escapeHtml(tick.stall_duration_seconds)} s</span>`
            : ""
        }
      </div>
      ${tick.error ? `<div class="tick-tooltip__err">${escapeHtml(tick.error)}</div>` : ""}
    `;

    el.tooltip.hidden = false;
    const rect = button.getBoundingClientRect();
    const tipRect = el.tooltip.getBoundingClientRect();
    const margin = 10;

    let left = rect.left + rect.width / 2 - tipRect.width / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - tipRect.width - margin));

    let top = rect.top - tipRect.height - 10;
    if (top < margin) {
      top = rect.bottom + 10;
    }

    el.tooltip.style.left = `${Math.round(left)}px`;
    el.tooltip.style.top = `${Math.round(top)}px`;
  }

  function hideTickTooltip() {
    el.tooltip.hidden = true;
  }

  // Polling & Data Fetching
  async function fetchTelemetry() {
    try {
      const resp = await fetch("/api/v1/history", { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      state.data = await resp.json();
      state.lastFetchOk = true;
      state.lastUpdatedAt = Date.now();
      updateLiveIndicator();
      renderSummary();
      renderIncidents();
      renderStreamWall();
      renderInspector();
    } catch (_err) {
      state.lastFetchOk = false;
      updateLiveIndicator();
    }
  }

  async function fetchSimulatorStatus() {
    try {
      const resp = await fetch("/api/v1/simulator/status", { cache: "no-store" });
      if (!resp.ok) return;
      state.simulator = await resp.json();
      renderSimulatorControls();
    } catch (_err) {
      state.simulator = { available: false, mode: null };
      renderSimulatorControls();
    }
  }

  async function triggerSimulatorMode(mode, delay) {
    el.simFeedback.textContent = `Applying mode "${mode}"…`;
    try {
      const q = new URLSearchParams({ mode });
      if (delay) q.set("delay", delay);
      const resp = await fetch(`/api/v1/simulator/mode?${q.toString()}`, { method: "POST" });
      const data = await resp.json();
      if (!resp.ok || !data.available) {
        el.simFeedback.textContent = data.error || "Failed to contact fault simulator.";
        return;
      }
      state.simulator = data;
      renderSimulatorControls();
      el.simFeedback.textContent =
        mode === "stall"
          ? "Stall injected: sequence frozen (alert triggers after 12 s threshold)."
          : `Simulator mode switched to "${data.mode}".`;
      // Focus local-fault-simulator rail so the operator sees it immediately
      if ((state.data?.streams || []).some((s) => s.stream === "local-fault-simulator")) {
        selectStream("local-fault-simulator");
      }
    } catch (_err) {
      el.simFeedback.textContent = "Unable to reach simulator proxy.";
    }
  }

  function selectStream(name) {
    state.selectedStream = name;
    syncUrlState();
    renderStreamWall();
    renderInspector();
  }

  function updateLiveIndicator() {
    el.liveDot.classList.remove("live-dot--active", "live-dot--paused", "live-dot--stale");
    if (state.paused) {
      el.liveDot.classList.add("live-dot--paused");
      el.pollStatusText.textContent = "Paused";
    } else if (!state.lastFetchOk && state.lastUpdatedAt !== null) {
      el.liveDot.classList.add("live-dot--stale");
      el.pollStatusText.textContent = "Stale · retrying…";
    } else {
      el.liveDot.classList.add("live-dot--active");
      el.pollStatusText.textContent = "Live · 3s";
    }
  }

  function startPolling() {
    stopPolling();
    if (state.paused || document.hidden) return;
    state.pollTimer = window.setInterval(() => {
      if (!state.paused && !document.hidden) {
        fetchTelemetry();
      }
    }, POLL_INTERVAL_MS);
  }

  function stopPolling() {
    if (state.pollTimer !== null) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  function updateUtcClock() {
    const now = new Date();
    el.utcClock.textContent = `${now.toISOString().slice(11, 19)} UTC`;
  }

  // Event Wiring
  function bindEvents() {
    // Point Grafana & Prometheus links to the same hostname as the NOC UI
    const host = window.location.hostname || "localhost";
    el.grafanaLink.href = `http://${host}:3000`;
    el.prometheusLink.href = `http://${host}:9090/alerts`;

    el.togglePollBtn.addEventListener("click", () => {
      state.paused = !state.paused;
      el.togglePollBtn.setAttribute("aria-pressed", String(state.paused));
      el.togglePollLabel.textContent = state.paused ? "Resume" : "Pause";
      el.pollIconPause.hidden = state.paused;
      el.pollIconPlay.hidden = !state.paused;
      updateLiveIndicator();
      if (state.paused) {
        stopPolling();
      } else {
        fetchTelemetry();
        startPolling();
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopPolling();
      } else if (!state.paused) {
        fetchTelemetry();
        startPolling();
      }
    });

    document.querySelectorAll("[data-filter-type]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filterType = btn.dataset.filterType;
        updateFilterButtonStates();
        syncUrlState();
        renderStreamWall();
        renderInspector();
      });
    });

    document.querySelectorAll("[data-filter-protocol]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filterProtocol = btn.dataset.filterProtocol;
        updateFilterButtonStates();
        syncUrlState();
        renderStreamWall();
        renderInspector();
      });
    });

    el.searchInput.addEventListener("input", () => {
      state.searchQuery = el.searchInput.value;
      syncUrlState();
      renderStreamWall();
      renderInspector();
    });

    // Event delegation on Stream Wall (selection + tick tooltips)
    el.streamList.addEventListener("click", (evt) => {
      const tickBtn = evt.target.closest(".tick[data-stream]");
      if (tickBtn) {
        selectStream(tickBtn.dataset.stream);
        showTickTooltip(tickBtn);
        return;
      }
      const selectBtn = evt.target.closest("[data-select-stream]");
      if (selectBtn) {
        selectStream(selectBtn.dataset.selectStream);
        return;
      }
      const rail = evt.target.closest("[data-rail-stream]");
      if (rail) {
        selectStream(rail.dataset.railStream);
      }
    });

    el.streamList.addEventListener("mouseover", (evt) => {
      const tickBtn = evt.target.closest(".tick[data-stream]");
      if (tickBtn) showTickTooltip(tickBtn);
    });

    el.streamList.addEventListener("mouseout", (evt) => {
      if (evt.target.closest(".tick[data-stream]")) hideTickTooltip();
    });

    el.streamList.addEventListener("focusin", (evt) => {
      const tickBtn = evt.target.closest(".tick[data-stream]");
      if (tickBtn) showTickTooltip(tickBtn);
    });

    el.streamList.addEventListener("focusout", (evt) => {
      if (evt.target.closest(".tick[data-stream]")) hideTickTooltip();
    });

    el.incidentList.addEventListener("click", (evt) => {
      const chip = evt.target.closest("[data-jump-stream]");
      if (chip) {
        selectStream(chip.dataset.jumpStream);
      }
    });

    el.copyUrlBtn.addEventListener("click", async () => {
      const streams = state.data?.streams || [];
      const selected = streams.find((s) => s.stream === state.selectedStream);
      if (!selected) return;
      try {
        await navigator.clipboard.writeText(browserPlayableUrl(selected));
        el.copyUrlLabel.textContent = "Copied";
        window.setTimeout(() => {
          el.copyUrlLabel.textContent = "Copy URL";
        }, 1800);
      } catch (_err) {
        el.copyUrlLabel.textContent = "Copy failed";
      }
    });

    el.playerLoadBtn.addEventListener("click", startPreviewPlayer);
    el.playerStopBtn.addEventListener("click", stopPreviewPlayer);

    document.querySelectorAll("[data-sim-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        triggerSimulatorMode(btn.dataset.simMode, btn.dataset.simDelay);
      });
    });

    window.addEventListener("scroll", hideTickTooltip, { passive: true });
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") hideTickTooltip();
    });
  }

  // Boot
  loadStateFromUrl();
  bindEvents();
  updateUtcClock();
  window.setInterval(updateUtcClock, 1000);
  fetchTelemetry();
  fetchSimulatorStatus();
  startPolling();
})();
