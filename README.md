# SINISTER FAST PANEL

Lightweight, multi-account Instagram group management dashboard with a premium obsidian glassmorphic UI, independent per-account configurations, real-time Group Fetch, scheduled Single GC / Multi GC / Fast Messaging workers, Group Name Changer, and a real-time Server-Sent Events **Global Live Activity Console**.

## Features

- **Fleet Overview (`HUB`)** — Real-time metrics from backend database (total/active accounts, fetched groups, active messaging tasks, active rename tasks, Fast Messaging status, recent activity, latest errors).
- **Multi-Account Management (`ACCOUNTS` & `SESSIONS`)** — Independent account configurations, encrypted session storage (Fernet), edit/rename account, disconnect (never calls `logout()` on Instagram browser sessions), reconnect, and delete.
- **Single GC Messaging** — Fetch inbox groups or paste numeric Thread ID / Instagram Direct GC link, multi-line message editor with rotation, prefix, `{target}` replacement, delay, cooldown, cycles (`0` = continuous until stopped), Start/Stop, Test send.
- **Multi GC Messaging** — Select individual groups, Select All / Deselect All, selected counter, genuine numeric Thread IDs preserved as strings, scheduled background worker.
- **Fast Messaging** — Dedicated per-account toggle, group picker, interval, cooldown, cycles, Start/Stop, automatic halt on platform rate-limit/challenge/restriction errors.
- **Group Name Changer** — Fetch groups, current name display, manual Thread ID/URL, instant rename & scheduled background rename task, rename history (`previous → new`).
- **Global Live Activity Console** — Permanently docked dark terminal streaming real backend events via Server-Sent Events (`/api/logs/stream`) with auto-reconnect, duplicate prevention, Pause/Resume, Clear, Reload, Auto-Scroll, Search, and Account / Activity Type / Status filters.

## Local Run

```bash
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

## Render Deployment

Included: `render.yaml`, `Procfile`, `runtime.txt`, `requirements.txt`, `.env.example`.

Start command (single worker preserves isolated per-account task handles & clients; 12 threads keep SSE responsive):

```bash
gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 12 --timeout 120
```

Set these environment variables on Render:
- `SECRET_KEY` (generated)
- `SESSION_ENCRYPTION_KEY` (generated)
- `DATABASE_URL` (Render PostgreSQL connection string)
- `PANEL_ADMIN_PASSWORD` (optional admin lock screen)
- `SESSION_COOKIE_SECURE=true`

## Run Tests

```bash
pytest -v
```
