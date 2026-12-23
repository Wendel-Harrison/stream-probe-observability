#!/usr/bin/env bash
set -euo pipefail

PROBE_URL="${PROBE_URL:-http://localhost:9108}"
PROM_URL="${PROM_URL:-http://localhost:9090}"
GRAFANA_URL="${GRAFANA_URL:-http://localhost:3000}"

echo "==> Checking stream-probe /healthz (${PROBE_URL}/healthz)"
curl -fsS "${PROBE_URL}/healthz" | sed 's/^/  /'
echo ""

echo "==> Checking stream-probe /metrics (${PROBE_URL}/metrics)"
METRICS="$(curl -fsS "${PROBE_URL}/metrics")"
for metric in \
  stream_probe_up \
  stream_probe_manifest_latency_seconds \
  stream_probe_segment_latency_seconds \
  stream_probe_abr_variants_count \
  stream_probe_live_stalled; do
  if ! grep -q "^${metric}" <<< "$METRICS"; then
    echo "ERROR: Expected metric '${metric}' not found in /metrics output" >&2
    exit 1
  fi
  echo "  [OK] ${metric}"
done

echo "==> Checking Prometheus health (${PROM_URL}/-/healthy)"
curl -fsS "${PROM_URL}/-/healthy"
echo ""

echo "==> Checking Grafana health (${GRAFANA_URL}/api/health)"
curl -fsS "${GRAFANA_URL}/api/health"
echo ""

echo "==> Smoke test passed!"
