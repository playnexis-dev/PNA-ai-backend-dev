# PLAYNEXIS Backend

FastAPI backend for PLAYNEXIS Player, Owner, and Admin workflows. It provides email and Google authentication, profiles, arenas, turfs, rolling slots, bookings, simulated payments, media, reviews, notifications, audit events, and dashboard summaries through Supabase.

## Requirements

- Python 3.13 or 3.14
- Poetry 2.x (recommended) or pip
- A Supabase project
- Optional Node.js/npm for the local Supabase CLI package

## Setup With Poetry

```powershell
git clone <backend-repository-url>
cd PNA-Bckend
py -3.14 -m venv .venv
poetry env use .\.venv\Scripts\python.exe
poetry install
Copy-Item .env.example .env
poetry run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

API docs are available at `http://127.0.0.1:8000/docs`.

These commands use Python 3.14. Substitute `py -3.13` to use Python 3.13.
Fill in `.env` with your Supabase credentials before starting the API.

## Setup With Pip

`pyproject.toml` and `poetry.lock` are canonical. `requirements.txt` is an exported runtime fallback.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Regenerate the pip fallback after changing runtime dependencies:

```powershell
poetry self add poetry-plugin-export
poetry export --without-hashes --only main -f requirements.txt -o requirements.txt
```

## Environment Variables

- `SUPABASE_URL`: Supabase project URL.
- `SUPABASE_ANON_KEY`: Public/anonymous key used for user authentication.
- `SUPABASE_SERVICE_KEY`: Server-only Secret/service-role key for privileged operations.
- `SUPABASE_KEY`: Supported legacy single server key; keep it backend-only.
- `JWT_SECRET_KEY`: Long random secret for signed application tickets.
- `FRONTEND_URL`: Canonical frontend origin, without a trailing slash.
- `BACKEND_URL`: Canonical backend origin, without a trailing slash.
- `ARENA_MEDIA_BUCKET`: Supabase Storage bucket used for arena/turf media.
- `CRON_SECRET`: Long secret protecting the slot roll-forward endpoint.
- `SMTP_*`: PLAYNEXIS email verification delivery configuration.
- `DATABASE_URL`: Optional and used only by standalone schema scripts.

Never commit `.env`, database passwords, Supabase Secret keys, SMTP credentials, or OAuth secrets.

## Supabase Setup

1. Create a Supabase project and configure email/Google authentication.
2. Add localhost, Preview, and Production frontend redirect URLs.
3. Configure PLAYNEXIS SMTP if email verification is enabled.
4. Create the media Storage bucket named by `ARENA_MEDIA_BUCKET` and apply its policies.
5. Apply all files in `supabase/migrations` in filename order through Supabase SQL Editor.
6. Run migrations twice in Preview to confirm idempotency before Production.

To create or repair a project manually:

```powershell
poetry run python scripts/check_create_supabase_tables.py --database-url "postgresql://USER:PASSWORD@HOST:PORT/postgres" --force
```

Use the Supabase transaction pooler URL when the direct host is unavailable. Startup never creates tables automatically.

Optional scripts:

```powershell
poetry run python scripts/seed_demo_data.py
poetry run python scripts/bootstrap_admin.py --help
```

## Validation

```powershell
poetry check
poetry run python -m compileall -q app scripts
poetry run pytest -q
```

Health endpoints:

- `GET /health/live`: process liveness only.
- `GET /health/ready`: verifies Supabase connectivity and returns `503` when unavailable.

## Vercel Deployment

1. Apply migrations to the target Supabase project.
2. Configure all backend environment variables in Vercel.
3. Set `CRON_SECRET`; Vercel calls `GET /cron/slots/roll-forward` daily.
4. Deploy the backend Preview first. `vercel.json` places functions in `hnd1`, near Supabase `ap-northeast-1`.
5. Point the frontend Preview to the backend Preview and run role-based smoke tests.
6. Promote only after authentication, booking, media, maps, audit, and cron checks pass.

Public arena summaries use short CDN caching with stale-while-revalidate. Protected responses and mutations remain private/uncached.

## Performance Design

- Compact paginated arena list/search responses
- PostgreSQL search, dashboard aggregate, auth-context, and slot-roll-forward functions
- Explicit list columns and batched owner/profile reads
- Reused public/admin Supabase clients with bounded timeouts
- Request and upstream timing diagnostics without secret or personal-data logging
- Synchronous handlers for synchronous Supabase calls so FastAPI does not block its event loop

## Troubleshooting

- `401/403`: verify public/Secret key separation and user role/profile records.
- Missing column/function: apply pending migrations and allow Supabase schema cache to refresh.
- Slow public lists: verify performance migrations, response payload, Vercel region, and CDN headers.
- Cron `401`: ensure Vercel sends `Authorization: Bearer <CRON_SECRET>`.
- Google redirect errors: verify Google Console, Supabase settings, and application URLs.
