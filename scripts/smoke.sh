#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${SMOKE_PORT:-18300}"
DATA_DIR="$(mktemp -d)"
chmod 0700 "$DATA_DIR"
COOKIE_JAR="$(mktemp)"

cleanup() {
  if [ -n "${STUDIO_PID:-}" ] && kill -0 "$STUDIO_PID" 2>/dev/null; then
    kill "$STUDIO_PID" 2>/dev/null || true
    wait "$STUDIO_PID" 2>/dev/null || true
  fi
  rm -rf "$DATA_DIR" "$COOKIE_JAR"
}
trap cleanup EXIT

STUDIO_HOST="127.0.0.1" \
STUDIO_PORT="$PORT" \
STUDIO_DATA_DIR="$DATA_DIR" \
STUDIO_WORKER_DIR="$ROOT_DIR/worker" \
STUDIO_SEED_DIR="$ROOT_DIR/seed" \
  "$ROOT_DIR/bin/studio" &
STUDIO_PID=$!

BASE="http://127.0.0.1:${PORT}"
for i in $(seq 1 40); do
  if curl -sf "${BASE}/health" >/dev/null 2>&1; then
    break
  fi
  if [ "$i" -eq 40 ]; then
    echo "error: Datagrunt Studio did not become healthy on ${BASE}" >&2
    exit 1
  fi
  sleep 0.25
done

echo "[1/8] GET /health"
curl -sf "${BASE}/health" | grep -q '"status":"ok"'

echo "[2/8] GET / (workspace HTML + CSRF cookie)"
HOME_HTML="$(curl -sf -c "$COOKIE_JAR" "${BASE}/")"
echo "$HOME_HTML" | grep -q "Datagrunt Studio"
echo "$HOME_HTML" | grep -q "raw_sales_data.csv"
CSRF_TOKEN="$(awk '$6=="studio_csrf" {print $7}' "$COOKIE_JAR")"
test -n "$CSRF_TOKEN"

echo "[3/8] POST /query/run without CSRF fails closed (403)"
STATUS="$(curl -s -o /dev/null -w '%{http_code}' -X POST -d 'sql=SELECT 1' "${BASE}/query/run")"
test "$STATUS" -eq 403

echo "[4/8] POST /query/run with CSRF succeeds"
QUERY_HTML="$(curl -sf -b "$COOKIE_JAR" -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  --data-urlencode "sql=SELECT COUNT(*) AS n FROM imported.raw_sales_data" \
  "${BASE}/query/run")"
echo "$QUERY_HTML" | grep -q "studio-table"

echo "[5/8] POST /export streams CSV download"
CSV_OUT="$(curl -sf -b "$COOKIE_JAR" -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  --data-urlencode "sql=SELECT * FROM imported.raw_sales_data" \
  --data-urlencode "format=csv" \
  --data-urlencode "filename=smoke_sales" \
  "${BASE}/export")"
echo "$CSV_OUT" | grep -q "sku_name"

echo "[6/8] GET /workspace/notebooks starts marimo sidecar, opens welcome_studio.py, and proxies HTML"
NB_SWITCH_HDRS="$(mktemp)"
NB_SWITCH_BODY="$(curl -sf -D "$NB_SWITCH_HDRS" -b "$COOKIE_JAR" "${BASE}/workspace/notebooks")"
grep -qi "studio:show-notebooks" "$NB_SWITCH_HDRS"
grep -qF "/notebooks/?file=welcome_studio.py" "$NB_SWITCH_HDRS"
echo "$NB_SWITCH_BODY" | grep -q 'id="notebooks-rail"'
rm -f "$NB_SWITCH_HDRS"
NB_HTML="$(curl -sf -b "$COOKIE_JAR" "${BASE}/notebooks/")"
echo "$NB_HTML" | grep -qi "marimo"
! echo "$NB_HTML" | grep -qF ".marimo-token-"

echo "[7/8] POST /notebooks-control/sync-datasets enforces CSRF and writes Parquet snapshots"
SYNC_NO_CSRF="$(curl -s -o /dev/null -w '%{http_code}' -X POST "${BASE}/notebooks-control/sync-datasets")"
test "$SYNC_NO_CSRF" -eq 403
curl -sf -b "$COOKIE_JAR" -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  -X POST "${BASE}/notebooks-control/sync-datasets" >/dev/null
test -f "${DATA_DIR}/notebooks/_studio_data/manifest.json"
find "${DATA_DIR}/notebooks/_studio_data" -name '*.parquet' | grep -q .

echo "[8/8] POST /notebooks-control/open-sql creates a valid marimo notebook and triggers viewer"
OPEN_HDRS="$(mktemp)"
curl -sf -D "$OPEN_HDRS" -b "$COOKIE_JAR" -H "X-CSRF-Token: ${CSRF_TOKEN}" \
  --data-urlencode "sql=SELECT COUNT(*) AS n FROM imported.raw_sales_data" \
  "${BASE}/notebooks-control/open-sql" >/dev/null
grep -qi "studio:show-notebooks" "$OPEN_HDRS"
rm -f "$OPEN_HDRS"
GENERATED_NB="$(find "${DATA_DIR}/notebooks" -maxdepth 1 -name 'studio_query_*.py' | head -n 1)"
test -n "$GENERATED_NB"
"${ROOT_DIR}/worker/.venv/bin/python" -m marimo check "$GENERATED_NB" >/dev/null

echo "Smoke test passed against ${BASE}."
