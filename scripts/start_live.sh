#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/home/don01/.gemini/antigravity/scratch/taqwa-masala-automation"
cd "$PROJECT_DIR"

echo "Starting TAQWA MASALA BAZAR FastAPI server..."
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 > logs/uvicorn.log 2>&1 &
API_PID=$!

echo "Starting live background worker..."
.venv/bin/python -m app.workers.event_worker > logs/worker.log 2>&1 &
WORKER_PID=$!

echo "Starting daily scheduled post & reminder worker..."
.venv/bin/python -m app.workers.scheduled_worker > logs/scheduler.log 2>&1 &
SCHED_PID=$!

trap 'kill "$API_PID" "$WORKER_PID" "$SCHED_PID" 2>/dev/null || true' EXIT

echo "Starting free Cloudflare Quick Tunnel (copy the https://...trycloudflare.com/webhook URL into Meta Dashboard)..."
~/.local/bin/cloudflared tunnel --url http://127.0.0.1:8000 --no-autoupdate
