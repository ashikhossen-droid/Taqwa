#!/usr/bin/env bash
set -euo pipefail

mkdir -p /app/data /app/backups /app/logs

if [ ! -f /app/data/auto_publish.txt ]; then
    echo "on" > /app/data/auto_publish.txt
fi

if [ ! -f /app/data/business_mode.txt ]; then
    echo "${BUSINESS_LAUNCH_MODE:-prelaunch}" > /app/data/business_mode.txt
fi

echo "Seeding initial product catalog (idempotent)..."
python -m scripts.seed_products || true

run_with_restart() {
    local name="$1"
    local logfile="$2"
    shift 2
    local child=""
    trap 'if [ -n "$child" ]; then kill "$child" 2>/dev/null || true; fi; exit 0' TERM INT
    while true; do
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Starting ${name}..." >> "$logfile"
        "$@" >> "$logfile" 2>&1 &
        child=$!
        wait "$child" || true
        child=""
        echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] ${name} exited; restarting in 5s..." >> "$logfile"
        sleep 5
    done
}

echo "Starting background event worker (with auto-restart)..."
run_with_restart "event_worker" "/app/logs/worker.log" python -m app.workers.event_worker &
WORKER_PID=$!

echo "Starting scheduled post & reminder worker (with auto-restart)..."
run_with_restart "scheduled_worker" "/app/logs/scheduler.log" python -m app.workers.scheduled_worker &
SCHED_PID=$!

trap 'kill "$WORKER_PID" "$SCHED_PID" 2>/dev/null || true' EXIT

echo "Starting FastAPI server on port ${PORT:-8000}..."
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
