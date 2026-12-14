# TAQWA MASALA BAZAR — Complete Python AI Automation System

Python-first, modular automation system for **তাকওয়া মশলা বাজার** (`Page ID: 248750388325614`, Ishwardi, Pabna, Bangladesh).

## Local Development Setup (Ubuntu)

```bash
cd "/home/don01/.gemini/antigravity/scratch/taqwa-masala-automation"
~/.local/bin/uv sync --python 3.12
cp .env.example .env
.venv/bin/python -m scripts.init_database
.venv/bin/python -m scripts.seed_products
```

## Run Local Services

```bash
# FastAPI Webhook & Admin Server
.venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

# Optional ARQ Worker (requires local redis-server)
.venv/bin/arq app.workers.event_worker.WorkerSettings
```

## Database Backup & Restore (SQLite)

```bash
# Create online-safe backup (retains latest 14 backups)
.venv/bin/python -m scripts.backup_database

# Restore from a verified backup (stop API & worker first)
cp backups/taqwa_masala_YYYYMMDD_HHMMSS_ffffff.db data/taqwa_masala.db
```

## Testing & Code Quality

```bash
.venv/bin/pytest -v
.venv/bin/ruff check .
```

## VPS & PostgreSQL Migration Checklist

1. Create a verified backup of `data/taqwa_masala.db` (`python -m scripts.backup_database`).
2. Provision Ubuntu VPS with Docker & Reverse Proxy (Nginx/Caddy with HTTPS/TLS).
3. Configure `.env` with strong secrets (`META_APP_SECRET`, `META_VERIFY_TOKEN`, `META_PAGE_ACCESS_TOKEN`, `GEMINI_API_KEY`, `ADMIN_API_KEY`, `POSTGRES_PASSWORD`).
4. Run `docker compose up -d --build` (`postgres`, `redis`, `api`, `worker`).
5. Run Alembic migrations against PostgreSQL: `docker compose exec api alembic upgrade head`.
6. Seed initial catalog if starting fresh: `docker compose exec api python -m scripts.seed_products`.
7. Point Meta Webhook callback URL to `https://your-domain.com/webhook` and verify `GET /health`.
8. Schedule daily `backup_database` / `pg_dump` cron and verify restore procedure.

## Production Security Checklist

- `ENFORCE_WEBHOOK_SIGNATURE=true` and non-empty `META_APP_SECRET`
- Strong random `ADMIN_API_KEY` (`X-Admin-Key`) and least-privilege `X-Admin-Role`
- Never commit `.env`, Google service account JSON, or `.db` files to Git
- Keep Meta App in Development Mode for admin tests before submitting App Review for Live Mode
