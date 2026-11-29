# R1a Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Three sibling repos (`erp-api`, `erp-crm`, `erp-web`) where a staff user can log in to the React CRM, see a permission-gated users screen, and where the backend provides the shared foundations every later module relies on: RBAC, audit log, document numbering, file storage, chart of accounts and balanced journal posting.

**Architecture:** FastAPI app (repo `erp-api`, code at repo root) organised by business module (`models / schemas / repository / service / router` per module); routers call services, services own transactions. Sync SQLAlchemy 2.0 on PostgreSQL via psycopg 3, Alembic migrations, Celery + Redis for background jobs. CRM (repo `erp-crm`) is a Vite React SPA that generates its own TypeScript client from `erp-api/openapi.json` (committed in erp-api). `erp-web` (Next.js) is only initialised in R1a; it is built in R2. The three repos sit side by side under `digital-ocean-tech/`.

**Tech Stack:** Python 3.12, uv, FastAPI, SQLAlchemy 2.0, Alembic, Pydantic v2, pydantic-settings, psycopg[binary] 3, PyJWT, pwdlib[argon2], boto3, puremagic, Celery 5, Redis 7, PostgreSQL 16, pytest, testcontainers; Node 22, pnpm 9, Vite, React 19, TypeScript, Tailwind v4, shadcn/ui, TanStack Query + Router, React Hook Form + Zod, openapi-typescript + openapi-fetch, Vitest; GitHub Actions; DigitalOcean App Platform.

**Spec:** `docs/superpowers/specs/2026-11-29-platform-stack-design.md` (design) and `requirement.md` (master spec, esp. §13, §19, §21, §22 implementation rules).

## Global Constraints

- UUID primary keys on every table (`uuid.uuid4` default, Postgres `UUID` type).
- All timestamps `TIMESTAMP WITH TIME ZONE`, stored in UTC; business dates (document date, fiscal year) are computed in `Asia/Kolkata`.
- Money is `NUMERIC(18,2)` / Python `Decimal`. Never `float` anywhere in money paths (lint: a test greps `app` for `Float(`).
- Fiscal year runs 1 April – 31 March, labelled `"2026-27"`.
- Never delete posted financial records; corrections are reversal entries.
- Secrets only via environment variables; `.env` is git-ignored, `.env.example` is committed.
- Every schema change ships as an Alembic migration; `alembic upgrade head` on an empty DB must succeed in CI.
- Staff API under `/api/crm/*`; public API (R2) under `/api/public/*`. All `/api/crm/*` routes except `/api/crm/auth/login`, `/api/crm/auth/refresh` and `/api/crm/auth/logout` (cookie-identified) require an authenticated staff user.
- Default roles (exact names): Super Admin, Admin, Sales Manager, Sales Executive, Purchase Manager, Inventory Manager, Accountant, Employee.
- Permission actions (exact): view, create, edit, delete, approve, export, download.

## Review Focus

1. **Two users posting at the same instant get the same invoice number.** Concurrent `next_number` calls must yield distinct, gapless numbers → threaded test in Task 6.
2. **Document dated 31 Mar 23:30 IST lands in the wrong fiscal year** because UTC is already 1 Apr → fiscal year from IST date; test in Task 6.
3. **A file renamed `virus.exe → invoice.pdf` is accepted.** Type must be detected from content (magic bytes), not extension or client MIME → test in Task 8.
4. **A deactivated employee keeps working with a still-valid access token or refresh cookie.** `is_active` checked on every request and on refresh → test in Task 3.
5. **A stolen refresh token is replayed after rotation.** Reuse of a rotated token revokes the whole token family → test in Task 3.

---

## File Structure

```
digital-ocean-tech/            (plain folder, not a repo)
  erp-api/                     (git repo — backend; also holds requirement.md and docs/superpowers/)
    .gitignore .env.example docker-compose.yml pyproject.toml uv.lock alembic.ini Dockerfile openapi.json
    .github/workflows/ci.yml   .do/app.yaml
    alembic/ (env.py, versions/)
    scripts/export_openapi.py  scripts/seed.py
    app/
      main.py config.py db.py models_base.py models_registry.py worker.py
      common/time.py
      auth/ rbac/ audit/ numbering/ accounting/ files/   (models, schemas, service, router, …)
    tests/ conftest.py + one test file per module
  erp-crm/                     (git repo — React CRM)
    package.json (pnpm, packageManager pnpm@9.15.9) vite.config.ts index.html components.json
    .github/workflows/ci.yml   .do/app.yaml
    src/ main.tsx
         api/schema.d.ts (generated)  api/client.ts (createApiClient)
         auth/ (AuthProvider.tsx, LoginPage.tsx)  layout/AppShell.tsx  routes/ (users.tsx, roles.tsx, dashboard.tsx)  lib/can.ts
  erp-web/                     (git repo — Next.js website, R2; only `git init` + README in R1a)
```

---

### Task 1: Monorepo scaffold, local infra, API health endpoint

> **Done (b7dfed4, d249229).** Later restructured into the three-repo layout (commit "chore: split into erp-api repo"): backend moved to the erp-api root, root package.json/pnpm-workspace removed, compose Postgres on host port 5434.

**Files:**
- Create: `package.json`, `pnpm-workspace.yaml`, `docker-compose.yml`, `.env.example`, `apps/api/pyproject.toml`, `apps/api/app/main.py`, `apps/api/app/config.py`, `tests/test_health.py`
- Modify: `.gitignore` (add `dist/`, `.pytest_cache/`, `apps/api/var/`)

**Interfaces:**
- Produces: `create_app() -> FastAPI` in `app/main.py`; `get_settings() -> Settings` (lru_cached) in `app/config.py` with fields `database_url: str`, `redis_url: str`, `jwt_secret: str`, `access_token_minutes: int = 15`, `refresh_token_days: int = 14`, `cors_origins: list[str]`, `storage_backend: Literal["local","s3"] = "local"`, `local_storage_dir: str = "var/uploads"`, `s3_endpoint`, `s3_bucket`, `s3_key`, `s3_secret`, `s3_region` (all `str | None`), `max_upload_mb: int = 15`, `environment: Literal["development","staging","production","test"]`.

- [ ] **Step 1:** `docker-compose.yml` with `postgres:16` (port 5432, db `erp`, user/pass `erp`) and `redis:7` (port 6379). `.env.example` lists every Settings field. Root `package.json` workspace scripts: `dev:crm`, `gen:api`, `test:crm`. `pnpm-workspace.yaml`: `apps/*`, `packages/*`.
- [ ] **Step 2:** `uv init` in `apps/api`, add runtime + dev deps from Tech Stack (dev: pytest, httpx, testcontainers[postgres], ruff).
- [ ] **Step 3: Write failing test** `test_health_returns_ok`: `TestClient(create_app()).get("/api/health")` → 200, `{"status": "ok"}`.
- [ ] **Step 4:** Run `uv run pytest tests/test_health.py -v` → FAIL (import error).
- [ ] **Step 5:** Implement `create_app()` with CORS from settings and `GET /api/health`.
- [ ] **Step 6:** Run test → PASS. Run `docker compose up -d` → both containers healthy.
- [ ] **Step 7: Commit** `chore: scaffold monorepo, local infra and API health check`.

### Task 2: Database base, Alembic, test fixtures, Celery app

**Files:**
- Create: `app/db.py`, `app/models_base.py`, `app/common/time.py`, `app/worker.py`, `alembic.ini`, `alembic/env.py`, `tests/conftest.py`, `tests/test_time.py`, `tests/test_no_float_money.py`, `tests/test_worker.py`

**Interfaces:**
- Produces:
  - `Base(DeclarativeBase)`; mixins `UUIDPk` (`id: Mapped[uuid.UUID]`) and `Timestamps` (`created_at`, `updated_at`, tz-aware, server default `now()`).
  - `get_db() -> Iterator[Session]` FastAPI dependency.
  - `now_utc() -> datetime`, `today_ist() -> date`, `to_ist_date(dt: datetime) -> date`, `fiscal_year(d: date) -> str`.
  - Celery app `celery_app` in `app/worker.py`, task `ping() -> str` returning `"pong"`.
  - Test fixtures: session-scoped `pg_url` (testcontainers Postgres 16, runs `alembic upgrade head`), function-scoped `db: Session` (wrapped in an outer transaction + SAVEPOINT, rolled back after each test), `client: TestClient` overriding `get_db` with that session.

- [ ] **Step 1: Write failing tests** in `tests/test_time.py`:
  - `fiscal_year(date(2026,4,1)) == "2026-27"`, `fiscal_year(date(2027,3,31)) == "2026-27"`, `fiscal_year(date(2026,3,31)) == "2025-26"`.
  - `to_ist_date(datetime(2027,3,31,18,30,tzinfo=UTC)) == date(2027,4,1)` (00:00 IST).
- [ ] **Step 2:** `test_no_float_money.py`: walks `app/**/*.py`, asserts no occurrence of `Float(` or `: float`. `test_worker.py`: with `celery_app.conf.task_always_eager = True`, `ping.delay().get() == "pong"`.
- [ ] **Step 3:** Run `uv run pytest -v` → time/worker tests FAIL.
- [ ] **Step 4:** Implement modules above; Alembic `env.py` reads `get_settings().database_url` and `Base.metadata`; create an empty initial revision.
- [ ] **Step 5:** Run `uv run pytest -v` → PASS (container starts, migrations apply).
- [ ] **Step 6: Commit** `feat(api): database base, migrations, test fixtures and Celery app`.

### Task 3: Staff users and authentication

**Files:**
- Create: `app/auth/{models,schemas,security,service,router,deps}.py`, Alembic revision `users_and_refresh_tokens`, `tests/test_auth.py`

**Interfaces:**
- Consumes: `Base`, `UUIDPk`, `Timestamps`, `get_db`, `get_settings`, `now_utc`.
- Produces:
  - Model `User`: `email` (unique, lower-cased), `full_name`, `password_hash`, `is_active: bool = True`, `is_superadmin: bool = False`, `last_login_at`.
  - Model `RefreshToken`: `user_id`, `token_hash` (sha256, unique), `family_id: UUID`, `expires_at`, `revoked_at | None`, `replaced_by_id | None`.
  - `hash_password(p: str) -> str`, `verify_password(p: str, h: str) -> bool` (argon2 via pwdlib).
  - `create_access_token(user_id: UUID) -> str` (HS256, `sub`, `exp`, `type="access"`).
  - `auth.service.login(db, email, password) -> tuple[str, str]` (access, raw refresh); `rotate_refresh(db, raw) -> tuple[str, str]`; `logout(db, raw) -> None`.
  - Dependency `current_user(db, authorization header) -> User` in `auth/deps.py`.
  - Routes: `POST /api/crm/auth/login` (body `{email, password}` → `{access_token}` + `Set-Cookie: refresh_token`, httpOnly, Secure except in development, SameSite=Strict, path `/api/crm/auth`), `POST /api/crm/auth/refresh`, `POST /api/crm/auth/logout`, `GET /api/crm/auth/me` → `{id, email, full_name, is_superadmin, permissions: list[str]}` (permissions filled by Task 4; empty list until then).

- [ ] **Step 1: Write failing tests** in `tests/test_auth.py` (create user via `auth.service.create_user(db, email, full_name, password)`):
  - `test_login_success_sets_cookie_and_returns_token`: 200, `access_token` present, `refresh_token` cookie httpOnly.
  - `test_login_wrong_password_401` and `test_login_unknown_email_401` return the **same** body `{"detail": "Invalid email or password"}`.
  - `test_me_requires_token`: no header → 401.
  - `test_refresh_rotates_token`: refresh → new cookie value differs; old cookie on second use → 401.
  - `test_refresh_reuse_revokes_family` (Review Focus 5): after rotation, replaying the old token → 401 **and** the new token now also → 401.
  - `test_inactive_user_rejected` (Review Focus 4): set `is_active=False` after login → `/me` with existing access token → 401; refresh → 401.
  - `test_email_case_insensitive`: created as `A@x.com`, login as `a@X.com` → 200.
- [ ] **Step 2:** Run `uv run pytest tests/test_auth.py -v` → FAIL.
- [ ] **Step 3:** Implement. Login rate limiting: 5 failed attempts per email per 15 min → 429 (behind a small `RateLimiter` protocol: Redis-backed in real envs, in-memory in tests). Add test `test_login_rate_limited_after_5_failures`.
- [ ] **Step 4:** Run tests → PASS.
- [ ] **Step 5: Commit** `feat(api): staff authentication with rotating refresh tokens`.

### Task 4: RBAC — roles, permissions, guards, user admin

**Files:**
- Create: `app/rbac/{models,permissions,service,router,seed}.py`, revision `rbac`, `scripts/seed.py`, `tests/test_rbac.py`
- Modify: `app/auth/router.py` (`/me` returns permissions)

**Interfaces:**
- Consumes: `User`, `current_user`.
- Produces:
  - Models `Role` (`name` unique, `description`, `is_system`), `Permission` (`code` unique, e.g. `"vendors.create"`), `role_permissions`, `user_roles`.
  - `permissions.MODULES: tuple[str, ...]` = `users, roles, audit, settings, vendors, customers, brands, categories, hsn, products, warehouses, inventory, purchases, invoice_ai, sales, quotations, invoices, payments, accounts, journals, expenses, gst, tds, shipping, leads, reports, files`; `ACTIONS = ("view","create","edit","delete","approve","export","download")`; `ALL_CODES` = cartesian product.
  - `rbac.service.user_permissions(db, user) -> set[str]` (superadmin → `ALL_CODES`).
  - Dependency factory `require(code: str) -> Callable` raising 403 `{"detail": "Missing permission: <code>"}`.
  - `rbac.seed.seed_rbac(db) -> None` — idempotent; creates all permissions and the 8 default roles with this mapping:
    - Super Admin: flag `is_superadmin` on user (role exists for display), all codes.
    - Admin: all codes except `roles.delete`.
    - Sales Manager: `customers.*`, `products.view`, `inventory.view`, `sales.*`, `quotations.*`, `invoices.*`, `payments.view/create`, `shipping.*`, `leads.*`, `reports.view/export`.
    - Sales Executive: `customers.view/create/edit`, `products.view`, `inventory.view`, `quotations.view/create/edit/download`, `sales.view/create`, `leads.view/create/edit`.
    - Purchase Manager: `vendors.*`, `products.view/create/edit`, `brands.*`, `categories.*`, `hsn.view`, `inventory.view`, `purchases.*`, `invoice_ai.*`, `shipping.view/edit`, `payments.view`.
    - Inventory Manager: `products.view/edit`, `warehouses.*`, `inventory.*`, `purchases.view`, `shipping.*`.
    - Accountant: `accounts.*`, `journals.*`, `payments.*`, `expenses.*`, `gst.*`, `tds.*`, `invoices.view/download`, `purchases.view/approve`, `reports.*`, `vendors.view`, `customers.view`.
    - Employee: `products.view`, `inventory.view`.
  - Routes (all guarded): `GET /api/crm/users` (`users.view`), `POST /api/crm/users` (`users.create`), `PATCH /api/crm/users/{id}` (`users.edit`; fields `full_name, is_active, role_ids`), `GET /api/crm/roles` (`roles.view`), `PUT /api/crm/roles/{id}/permissions` (`roles.edit`).
  - `scripts/seed.py`: runs `seed_rbac`, `seed_chart_of_accounts` (Task 7), and creates a superadmin from `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD` if absent.

- [ ] **Step 1: Write failing tests:**
  - `test_seed_is_idempotent`: run twice → role count 8, permission count `len(ALL_CODES)`.
  - `test_sales_executive_cannot_create_user`: 403 with exact detail `"Missing permission: users.create"`.
  - `test_admin_can_create_user_and_assign_role`: 201; new user's `/me` permissions equal that role's codes.
  - `test_superadmin_has_all_permissions`.
  - `test_union_of_multiple_roles`: user with Sales Executive + Inventory Manager has `inventory.create` and `quotations.create`.
  - `test_cannot_deactivate_self`: PATCH own `is_active=false` → 400.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): role-based access control with default roles`.

### Task 5: Audit log

**Files:**
- Create: `app/audit/{models,service,router}.py`, revision `audit_logs`, `tests/test_audit.py`
- Modify: `app/rbac/router.py` (user create/update and role permission changes call `record`), `app/auth/service.py` (login success/failure recorded)

**Interfaces:**
- Produces:
  - Model `AuditLog`: `actor_id | None`, `action` (e.g. `"user.update"`), `entity_type`, `entity_id | None`, `before: JSONB | None`, `after: JSONB | None`, `ip | None`, `created_at`. Insert-only (no update/delete route; DB trigger raising on UPDATE/DELETE in the migration).
  - `audit.service.record(db, *, actor: User | None, action: str, entity_type: str, entity_id: UUID | None, before: dict | None = None, after: dict | None = None, ip: str | None = None) -> None` — writes in the caller's transaction (no commit). Strips keys `password`, `password_hash`, `token_hash`.
  - `GET /api/crm/audit-logs?entity_type&entity_id&actor_id&page&page_size` (`audit.view`), newest first, `page_size` max 100.

- [ ] **Step 1: Write failing tests:** `test_user_update_writes_before_after` (is_active true→false captured); `test_password_never_in_audit`; `test_audit_rows_cannot_be_updated` (raw `UPDATE audit_logs` raises); `test_failed_login_recorded` (`action="auth.login_failed"`, actor None).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): append-only audit log`.

### Task 6: Document numbering

**Files:**
- Create: `app/numbering/{models,service}.py`, revision `document_sequences`, `tests/test_numbering.py`

**Interfaces:**
- Consumes: `fiscal_year`.
- Produces:
  - Model `DocumentSequence`: `doc_type` (str), `fiscal_year` (str), `prefix` (str), `next_value: int`, `padding: int = 5`; unique (`doc_type`, `fiscal_year`).
  - `DOC_PREFIXES: dict[str, str]` = `{"purchase_invoice": "PI", "grn": "GRN", "quotation": "QT", "sales_order": "SO", "tax_invoice": "INV", "payment_received": "RCPT", "payment_made": "PAY", "journal": "JV"}`.
  - `numbering.service.next_number(db, doc_type: str, doc_date: date) -> str` — formats `"{prefix}/{fy_short}/{n:0{padding}d}"`, e.g. `"INV/26-27/00001"` (short FY label `yy-yy` so every number is ≤ 16 chars per CGST Rule 46(b)). Locks the row with `SELECT … FOR UPDATE`; creates the row on first use (handle the insert race with `INSERT … ON CONFLICT DO NOTHING` then re-select for update). Runs inside the caller's transaction, so a rolled-back document does not consume a number (gapless).

- [ ] **Step 1: Write failing tests:**
  - `test_first_number`: `next_number(db, "tax_invoice", date(2026,11,29)) == "INV/26-27/00001"`, second call `…/00002`.
  - `test_resets_per_fiscal_year`: date `2027,4,1` → `"INV/27-28/00001"`.
  - `test_rollback_does_not_consume_number`.
  - `test_unknown_doc_type_raises_value_error`.
  - `test_concurrent_numbers_unique` (Review Focus 1): 20 threads, each with its own committed session against `pg_url`, call `next_number` for `"tax_invoice"` → 20 distinct values, exactly `INV/31-32/00001`…`00020`.
  - `test_fy_uses_ist_date` (Review Focus 2): helper `doc_date_for(datetime(2027,3,31,18,45,tzinfo=UTC))` (defined in `numbering/service.py` as `to_ist_date` passthrough) yields FY `2027-28`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): gapless fiscal-year document numbering`.

### Task 7: Chart of accounts and balanced journal posting

**Files:**
- Create: `app/accounting/{models,service,seed,router}.py`, revision `accounting_core`, `tests/test_accounting.py`

**Interfaces:**
- Consumes: `next_number` (`"journal"`), `audit.record`, `require`.
- Produces:
  - Model `Account`: `code` (unique str), `name`, `type` enum `asset|liability|equity|income|expense`, `parent_id | None`, `is_system: bool`, `is_active`.
  - Model `JournalEntry`: `number` (unique), `entry_date: date`, `narration`, `source_type | None`, `source_id | None`, `reverses_id | None`, `reversed_by_id | None`, `posted_by_id`, `posted_at`.
  - Model `JournalLine`: `entry_id`, `account_id`, `debit NUMERIC(18,2) default 0`, `credit NUMERIC(18,2) default 0`, `party_type | None` (`customer|vendor`), `party_id | None`; DB CHECK `(debit >= 0 AND credit >= 0 AND (debit = 0) <> (credit = 0))`.
  - Dataclass `LineIn(account_code: str, debit: Decimal = 0, credit: Decimal = 0, party_type: str | None = None, party_id: UUID | None = None)`.
  - `accounting.service.post_journal(db, *, entry_date: date, narration: str, lines: list[LineIn], actor: User, source_type: str | None = None, source_id: UUID | None = None) -> JournalEntry`. Raises `UnbalancedJournalError` if `sum(debit) != sum(credit)`, `ValueError` for <2 lines, zero total, negative amounts, a line with both or neither side, >2 decimal places, or unknown/inactive account code.
  - `reverse_journal(db, entry_id, *, actor, reason: str) -> JournalEntry` — swaps debit/credit, links both ways; reversing twice raises `ValueError`.
  - `seed_chart_of_accounts(db)` — idempotent; system accounts with these codes/names/types:
    - Assets: `1000 Cash in Hand`, `1010 Bank Accounts`, `1100 Accounts Receivable`, `1200 Inventory`, `1300 Input CGST`, `1301 Input SGST`, `1302 Input IGST`, `1310 TDS Receivable`, `1400 Vendor Advances`
    - Liabilities: `2000 Accounts Payable`, `2100 Output CGST`, `2101 Output SGST`, `2102 Output IGST`, `2200 TDS Payable`, `2300 Customer Advances`
    - Equity: `3000 Owner's Capital`, `3100 Retained Earnings`, `3200 Opening Balance Equity`
    - Income: `4000 Sales`, `4100 Shipping Income`, `4900 Round Off`
    - Expense: `5000 Cost of Goods Sold`, `5100 Rent`, `5110 Salaries`, `5120 Electricity`, `5130 Internet`, `5140 Transportation`, `5150 Office Expenses`, `5160 Repairs`, `5170 Marketing`, `5190 Other Expenses`, `5200 Inventory Adjustments`
  - Routes: `GET /api/crm/accounts` (`accounts.view`), `GET /api/crm/journals/{id}` (`journals.view`). (Manual journal UI is out of R1a scope.)

- [ ] **Step 1: Write failing tests:** `test_seed_creates_33_accounts_idempotently`; `test_balanced_journal_posts_with_number` (`JV/26-27/00001`); `test_unbalanced_rejected_and_nothing_written`; parametrised `test_invalid_lines_rejected` covering single line, zero total, negative debit, both sides, `Decimal("10.005")`, unknown code; `test_reverse_creates_mirror_entry`; `test_cannot_reverse_twice`; `test_db_check_blocks_both_sides` (raw insert violates CHECK); `test_post_journal_writes_audit`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): chart of accounts and balanced journal posting`.

### Task 8: Secure file storage

**Files:**
- Create: `app/files/{models,storage,service,router}.py`, revision `stored_files`, `tests/test_files.py`, `tests/fixtures/` (tiny `sample.pdf`, `sample.png`, `sample.jpg`, `fake.pdf` = ELF/PE header bytes)

**Interfaces:**
- Produces:
  - `Storage` Protocol: `put(key: str, data: bytes, content_type: str) -> None`, `get(key: str) -> bytes`, `presigned_url(key: str, expires_s: int = 300) -> str`. Implementations `LocalStorage(root: Path)` and `S3Storage` (boto3, DO Spaces endpoint, private ACL). `get_storage() -> Storage` picks by `settings.storage_backend`.
  - Model `StoredFile`: `key` (unique, `"{purpose}/{yyyy}/{mm}/{uuid}{ext}"`), `original_name`, `content_type`, `size_bytes`, `sha256` (indexed), `purpose` enum `invoice_upload|document|product_image|pdf_output`, `uploaded_by_id`.
  - `ALLOWED_TYPES = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}`.
  - `files.service.save_upload(db, *, data: bytes, original_name: str, purpose: str, actor: User) -> StoredFile` — detects type with `python-magic` from bytes; rejects (`UnsupportedFileType`, HTTP 415) types not in `ALLOWED_TYPES`; rejects size > `max_upload_mb` (HTTP 413) or 0 bytes (400); sanitises name; records audit `file.upload`. Malware scanning: a `scan(data) -> None` hook called before storage, no-op in R1a with a TODO naming ClamAV (spec §21 "malware scanning strategy").
  - Routes: `POST /api/crm/files` (multipart, `files.create`), `GET /api/crm/files/{id}/url` → `{url}` presigned (`files.download`).

- [ ] **Step 1: Write failing tests:** `test_upload_pdf_png_jpg_ok` (parametrised); `test_exe_renamed_pdf_rejected_415` (Review Focus 3); `test_oversize_rejected_413` (set `max_upload_mb=1`, 1.1 MB payload); `test_empty_rejected_400`; `test_path_traversal_name_sanitised` (`"../../etc/passwd.pdf"` → key has no `..`); `test_download_url_requires_permission` (Employee → 403); `test_local_storage_roundtrip`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): validated file uploads with pluggable storage`.

### Task 9: OpenAPI export (erp-api)

**Files:**
- Create: `scripts/export_openapi.py`, generated `openapi.json` (committed), `tests/test_openapi.py`

**Interfaces:**
- Produces: `openapi.json` at the erp-api repo root — the contract erp-crm (Task 10) and erp-web (R2) generate their clients from. Script usage: `uv run python scripts/export_openapi.py openapi.json` writes `json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"`.

- [ ] **Step 1: Write failing test** `test_committed_openapi_is_current`: the committed `openapi.json` equals the freshly generated schema (message on failure: "openapi.json is stale — run scripts/export_openapi.py"). Also assert it contains path `/api/crm/auth/login`.
- [ ] **Step 2:** Run `uv run pytest tests/test_openapi.py -v` → FAIL (no script/file).
- [ ] **Step 3:** Implement script, generate `openapi.json`.
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5: Commit** `feat(api): export committed OpenAPI contract`.

### Task 10: CRM app — login, app shell, users screen

**Files:**
- Repo: `../erp-crm` (create it: `git init`, branch `main`, then work on branch `r1a-foundation`).
- Create: Vite React TS template at the erp-crm root, `src/api/schema.d.ts` (generated), `src/api/client.ts`, `src/auth/AuthProvider.tsx`, `src/auth/LoginPage.tsx`, `src/layout/AppShell.tsx`, `src/routes/{dashboard,users}.tsx`, `src/lib/can.ts`, tests `src/**/*.test.tsx`

**Interfaces:**
- Consumes: `../erp-api/openapi.json` (Task 9), `/api/crm/auth/*`, `/api/crm/users`, `/api/crm/roles`.
- Produces:
  - Script `pnpm gen:api` = `openapi-typescript ${OPENAPI_PATH:-../erp-api/openapi.json} -o src/api/schema.d.ts`; generated file committed.
  - `createApiClient(opts: { baseUrl: string; getToken: () => string | null; onUnauthorized: () => Promise<string | null> }) => Client` in `src/api/client.ts` (openapi-fetch typed by `paths`); middleware attaches `Authorization: Bearer`, sends `credentials: "include"`, and on a 401 calls `onUnauthorized` once then retries once.
  - `AuthProvider` holding access token **in memory only** (never localStorage); on boot calls `/auth/refresh` to restore session; exposes `useAuth(): { user, permissions: Set<string>, login(email, pw), logout() }`.
  - `can(permissions: Set<string>, code: string): boolean`; `<Can code="users.create">` component.
  - AppShell: collapsible sidebar (state persisted in localStorage), top bar with user menu + logout; sidebar items hidden when the user lacks `<module>.view`. R1a items: Dashboard, Users, Roles (Roles page lists roles read-only).
  - Users page: TanStack Table with search, sort, pagination; "New user" dialog (React Hook Form + Zod: email, full name, password ≥ 12 chars, roles multiselect) shown only with `users.create`; toast on success; activate/deactivate with confirmation dialog.
  - Visual direction: follow the `frontend-design` skill once for the CRM design tokens (calm, dense ERP UI; shadcn/ui), desktop-first.

- [ ] **Step 1: Write failing Vitest + Testing Library tests:** `retries_once_on_401` (mocked fetch 401 then 200; `onUnauthorized` called once; retry carries the new token); `login_shows_error_on_401` ("Invalid email or password" visible); `sidebar_hides_users_without_permission`; `new_user_button_hidden_without_users_create`; `token_not_written_to_localStorage`.
- [ ] **Step 2:** Run `pnpm test` (in erp-crm) → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS; `pnpm build` → no TS errors.
- [ ] **Step 5: Manual check:** `docker compose up -d`, `uv run alembic upgrade head && uv run python scripts/seed.py`, `uv run fastapi dev app/main.py` (in erp-api), `pnpm dev` (in erp-crm) → log in as seed admin, create a Sales Executive user, log in as them in a private window, confirm Users is hidden.
- [ ] **Step 6: Commit** (in erp-crm) `feat(crm): login, app shell and users management`. Also `git init` `../erp-web` with a one-line README (`Customer website — Next.js, built in R2`) and commit it on `main`.

### Task 11: CI and deployment descriptor

**Files:**
- Create: `.github/workflows/ci.yml`, `Dockerfile`, `.do/app.yaml`, `tests/test_migrations.py`

**Interfaces:**
- Produces (erp-api): CI job (uv sync, ruff check, pytest incl. the stale-openapi test — testcontainers uses runner Docker); `.do/app.yaml` with service `api` (Dockerfile, `/api/health` check, `alembic upgrade head` as a pre-deploy job), worker `worker` (`celery -A app.worker worker`), managed Postgres 16 and Redis.
- Produces (erp-crm): CI job (pnpm install, Vitest, build; `pnpm gen:api` uses `OPENAPI_PATH` pointing at a checkout of erp-api or its raw `openapi.json` URL, then `git diff --exit-code src/api` to catch a stale client); `.do/app.yaml` static site `crm` with `VITE_API_BASE_URL`.
- Both: env vars as secrets referencing `.env.example` names. Branch `main` → staging app, tag `v*` → production app.

- [ ] **Step 1: Write failing test** `test_migrations_up_down_up`: on a fresh container, `upgrade head` → `downgrade base` → `upgrade head` succeeds.
- [ ] **Step 2:** Run → FAIL if any downgrade is missing; fix migrations → PASS.
- [ ] **Step 3:** Add workflows + Dockerfile; `docker build .` (in erp-api) succeeds locally.
- [ ] **Step 4:** Push each repo to its GitHub repo (owner creates them) → CI green. Creating the DO apps with `doctl apps create --spec .do/app.yaml` is done by the owner with their account; it is not automated in this plan.
- [ ] **Step 5: Commit** `ci: test pipeline, API image and App Platform spec`.

---

## Done when

- `uv run pytest` (erp-api) and `pnpm test` (erp-crm) pass locally and in CI.
- Seed admin can log in to the CRM, create users with roles, and permissions are enforced on both API (403) and UI (hidden).
- `post_journal`, `next_number`, `save_upload`, `audit.record`, `require()` exist with the signatures above for R1b to build on.
