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

```bash
# edit repo: OWNER/erp-api, CORS_ORIGINS and ENVIRONMENT in .do/app.yaml first
doctl apps create --spec .do/app.yaml
```

Set the `SECRET` env vars in the App Platform console. See the header of
`.do/app.yaml` for staging (branch `main`) vs production (tag `v*`).
`alembic upgrade head` runs as a PRE_DEPLOY job on every deploy.
