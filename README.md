# erp-api

FastAPI backend for the IT-hardware ERP (Python 3.12, uv, Postgres 16, Redis, Celery).

## Local development

```bash
docker compose up -d                 # Postgres :5434, Redis :6379
uv sync
cp .env.example .env                 # set SEED_ADMIN_EMAIL / SEED_ADMIN_PASSWORD
uv run alembic upgrade head
uv run python scripts/seed.py          # creates the seed admin from SEED_ADMIN_*
uv run uvicorn app.main:create_app --factory --reload
uv run pytest -q                     # needs Docker (testcontainers)
uv run ruff check .
```

Health check: `GET /api/health`. (`fastapi dev` does not work: the app is a factory.)

## Deploy (owner)

1. Create a **managed Valkey cluster** (name it `erp-valkey`, or change `cluster_name` in
   `.do/app.yaml`). Valkey cannot be an App Platform dev database. For production also
   create a **managed Postgres cluster** and reference it (`production: true`, `cluster_name`).
2. Edit `.do/app.yaml`: `repo: OWNER/erp-api`, `CORS_ORIGINS`, `ENVIRONMENT`, and `domains`.
3. Create the app:

```bash
doctl apps create --spec .do/app.yaml
```

**Custom same-site domains are REQUIRED** (`api.<domain>` for this app and `crm.<domain>`
for erp-crm). The refresh cookie is `SameSite=Strict`, and `*.ondigitalocean.app` is on the
Public Suffix List, so the default `ondigitalocean.app` URLs will log users out on every
page reload.

Set `SEED_ADMIN_EMAIL` and `SEED_ADMIN_PASSWORD` (>= 12 chars, no `REPLACE_ME`) in the
console before the first deploy: the seed validates them and fails the PRE_DEPLOY job
otherwise. It refuses to promote an existing non-superadmin user.

Set the `SECRET` env vars in the App Platform console. See the header of
`.do/app.yaml` for staging (branch `main`) vs production (tag `v*`).
The PRE_DEPLOY job runs `alembic upgrade head && python scripts/seed.py` on every
deploy; the seed is idempotent (RBAC, chart of accounts, admin) and skips the admin
when `SEED_ADMIN_*` is unset, so those two secrets can be removed after first deploy.

## Conventions

- **Transactions:** services `flush` and never `commit`; the router (or script/job) owns the
  commit. Exceptions: auth's failed-login, refresh-reuse and login-locked audit rows are
  committed inside the service/router so they persist even though a 401/429 follows.
- The uvicorn CMD runs with `--proxy-headers --forwarded-allow-ips=*` so audit IPs are client
  IPs behind the App Platform ingress.
