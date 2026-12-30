# Personal Binance Spot Trading Application

A local-first, single-owner Binance Spot trading application. The initial release is designed for personal use, with a modular architecture that can support a future private deployment.

**Phase 7 is merged into development.** Phase 8 adds the Binance Spot connection and the owner-approved Live Manual workflow. [Live Manual reference](docs/live-execution.md)

The [Paper execution reference](docs/paper-execution.md) covers Paper Manual approvals, Paper Automated entries, automatic exits, capital adjustments, the journal, and historical replay.

The [Phase 5 strategy scanner reference](docs/strategy-scanner.md) covers the strategy formulas and indicative trade plans.

The authoritative product requirements, architecture decisions, implementation phases, and acceptance criteria are maintained in [`PLAN_2026-12-30_v5.md`](PLAN_2026-12-30_v5.md). This README covers local setup, verification, and recovery.

---

## Architecture

The application uses a modular monolith architecture.

- **Backend:** Python 3.12, FastAPI, asynchronous application lifecycle.
- **Frontend:** React, TypeScript, Vite, and React Router.
- **UI:** Tailwind CSS and shadcn/ui.
- **Database:** PostgreSQL 17.
- **Database access:** SQLAlchemy 2.x Async Core, `asyncpg`, and explicit parameterized SQL.
- **Migrations:** Alembic with asynchronous PostgreSQL support.
- **Background processing:** Separate worker process sharing the backend codebase and database.
- **Logging:** Structlog with structured JSON output and sensitive-data redaction.
- **Local development:** Docker Compose.

The API and worker run as separate processes. Both share application configuration and database infrastructure.

SQLAlchemy ORM, `DeclarativeBase`, mapped classes, and `AsyncSession` are not used in this project.

### Application folder responsibilities

The backend follows these responsibilities:

| Folder | Responsibility |
|---|---|
| `api/` | FastAPI routes, HTTP request handling, and response handling |
| `models/` | Data structures and SQLAlchemy Core table definitions |
| `services/` | Business logic, database queries, and transaction handling |
| `core/` | Configuration, logging, and shared application settings |
| `db/` | Database engine, connection lifecycle, and shared metadata |

Application database operations belong in `services/`. API routes should not contain direct application database queries.

Database access uses SQLAlchemy Core with explicit parameterized SQL and transaction boundaries.

Folders and modules are added when needed. Empty folders are not required.

---

## Repository structure

```text
binance-app/
├── backend/
│   ├── app/
│   │   ├── api/
│   │   │   ├── auth.py
│   │   │   └── health.py
│   │   ├── core/
│   │   │   ├── config.py
│   │   │   └── logging.py
│   │   ├── db/
│   │   │   ├── database.py
│   │   │   ├── metadata.py
│   │   │   └── urls.py
│   │   ├── models/
│   │   │   └── schema.py
│   │   ├── services/
│   │   ├── main.py
│   │   └── worker.py
│   ├── migrations/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/
│   ├── scripts/
│   │   └── provision_roles.sql
│   ├── tests/
│   │   ├── test_config.py
│   │   ├── test_logging.py
│   │   ├── test_main.py
│   │   ├── test_phase_two.py
│   │   └── test_worker.py
│   ├── alembic.ini
│   └── pyproject.toml
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   ├── hooks/
│   │   ├── pages/
│   │   ├── test/
│   │   ├── App.tsx
│   │   ├── index.css
│   │   └── main.tsx
│   ├── package.json
│   ├── pnpm-lock.yaml
│   └── vite.config.ts
├── .env.example
├── .gitignore
├── compose.yaml
├── PLAN_2026-12-30_v5.md
└── README.md
```

---

## Prerequisites

Install the following tools:

- Python 3.12
- Node.js 22
- pnpm
- Docker Engine or Docker Desktop with Docker Compose v2
- Git

Verify installations:

```bash
python3.12 --version
node --version
pnpm --version
docker --version
docker compose version
git --version
```

---

## Initial setup

1. From the repository root, create `.env` from [the example](.env.example)
   if you do not already have one. Restrict it to your local user.

   ```bash
   rtk cp -n .env.example .env
   rtk chmod 600 .env
   ```

2. Set separate passwords for the PostgreSQL administrator, migration login,
   runtime login, and application owner. Put the two PostgreSQL login URLs in
   `MIGRATION_DATABASE_URL` and `DATABASE_URL`, respectively. Both logins connect
   to one database at the Compose loopback address `127.0.0.1:5433`. The migration
   login can change the schema. The runtime login is limited to application data
   operations. Percent-encode special characters in URL passwords. `OWNER_EMAIL` and
   `OWNER_PASSWORD` are backend-only seed inputs. Use a valid email and a
   password of 9–1024 characters without line breaks. Use single quotes for
   passwords containing spaces, dollar signs, or comment markers. The seed reads
   owner values literally, including expressions such as `${example}`.

   For a fresh volume, use `binance_admin` as `POSTGRES_USER`. For an existing
   Phase 1 volume, keep its original `POSTGRES_DB`, `POSTGRES_USER`, and
   administrator password. The Docker entrypoint uses those variables when it
   first initializes an empty volume. Changing them cannot recreate or rename
   the existing administrator. Preserve the existing volume and replace the
   Phase 1 administrator URL in `DATABASE_URL` with the `yellow_runtime` URL.

3. From the repository root, create the Python environment and install backend
   dependencies.

   ```bash
   rtk proxy python3.12 -m venv .venv
   rtk proxy .venv/bin/python -m pip install -e './backend[dev]'
   ```

4. Start and initialize the local database from the repository root.

   ```bash
   rtk proxy .venv/bin/python backend/scripts/start_database.py
   ```

   Startup waits for PostgreSQL, provisions the two application roles, applies
   migrations, and seeds the owner from `.env`. It sets database role passwords
   during first setup and uses the existing passwords on later starts. The
   seeder stores the normalized email and Argon2id hash with its audit record.
   Matching owner credentials work on repeated starts. A conflict reports that
   the owner already exists with different credentials and preserves that
   account. After seeding, both `OWNER_*` values can be removed from `.env`.
   Keep your sign-in password in your password manager.

5. From `frontend/`, select Node 22.23.1 and install the locked dependencies.

   ```bash
   rtk proxy fnm exec --using=22.23.1 rtk pnpm install --frozen-lockfile
   ```

## Running the application

After the database startup command succeeds, start these processes in
separate terminals. Activate the repository-root virtual environment with
`source ../.venv/bin/activate` from `backend/` before the Python commands.

| Directory | Command |
|---|---|
| `backend/` | `rtk proxy uvicorn app.main:app --reload --no-access-log` |
| `backend/` | `rtk proxy python -m app.worker` |
| `frontend/` | `rtk proxy fnm exec --using=22.23.1 rtk pnpm dev` |

Open [http://localhost:5173](http://localhost:5173) in Chrome and sign in with the
seeded owner credentials. The browser forwards auth requests through the Vite
`/api` proxy. Use **Sign out** in the workspace header to revoke the session. Sign
in again after 30 minutes without authenticated activity or after 12 hours
total. A successful trading mode change resets the idle timer. Passive status
checks leave it running. After five failed attempts in 15 minutes, wait for the
15-minute lock to expire.

The API exposes liveness at `http://127.0.0.1:8000/health` and database readiness
at `http://127.0.0.1:8000/ready`. The worker runs separately.

### Market Scanner

Open **Market Scanner** after signing in. The lineup refreshes once Binance's
completed UTC daily candle is available after **8:00 a.m. Manila time**. Each
eligible BTC, ETH, SOL, or ZEC pair takes one of the 20 slots. Remaining slots
go to eligible pairs by average daily USDT quote volume over 30 completed UTC
days. The current lineup stays visible between refreshes. A failed live
eligibility check or stale or incomplete source makes the affected pair
unavailable until current data clears the condition.

The worker uses Binance Spot's market-data-only endpoints. Configure the
listing age, daily quote volume, maximum spread, minimum depth per side, depth
window, and base-asset favorites in
[`backend/app/core/market_constants.py`](backend/app/core/market_constants.py).
The configurable stablecoin exclusion defaults to AEUR, BUSD,
DAI, EURC, EURI, FDUSD, PAXG, PYUSD, RLUSD, TUSD, U, USD1, USDC, USDE, USDP, USDS,
USDT, USTC, XAUT, and XUSD. Review changes against current classifications.
Restart the API and worker after changing settings. Membership changes are
applied on the next daily publication. [Binance stablecoin classifications](https://www.binance.com/en/price/stablecoins) · [CoinGecko stablecoin classifications](https://www.coingecko.com/en/categories/stablecoins)

For a stalled refresh, check the dashboard and worker logs for
`market_universe_retry`, confirm the local clock and database readiness, and
check public Binance connectivity. The worker retries with bounded backoff.
A late daily bar that could affect selection delays publication until the bar
arrives. Complete hourly evidence of zero trading can establish an exclusion
when the resulting 30-day average would be below the volume minimum.
It rebuilds books from a fresh snapshot after gaps or reconnects. It starts
with 100 closed bars per live interval, then backfills from the saved
continuity checkpoint in pages of up to 100 bars. It records ticker, aggregate
trade, and book observations in UTC minute buckets. The API marks
the worker stale after 15 seconds without a heartbeat and a pair stale after
30 seconds without fresh ticker or book evidence. The scanner polls every
five seconds while the route is visible. A successful recovery restores live
status and refreshes the lineup if today's publication is due.

### Trading settings

Open **Settings** to change the trading environment or operation mode. The
workspace header shows the server-confirmed state on every signed-in page. An
explicit **LIVE** warning stays visible whenever Live is selected.

- A new installation starts in **Paper Manual**. Restarting FastAPI keeps the
  saved environment and resets the operation mode to Manual. Refreshing the
  browser reloads the current server state.
- FastAPI waits up to two seconds for the startup reset before serving health
  and readiness probes. Trading mode stays unavailable during reset cleanup.
  Mode requests can retry initialization after cleanup finishes.
- To switch environments, confirm the destination shown in Settings. Each
  switch lands in Manual and requires both environments to have no open
  positions or pending orders and to pass local reconciliation.
- To enable Paper Automated, confirm the change. Switching operation modes
  preserves existing positions and orders. Unknown or unresolved order status
  blocks the change until reconciled.
- **Live Automated** stays locked through Phase 11. Phase 3 checks local
  records only. Exchange reconciliation and order execution arrive in later
  phases.

If trading settings are unavailable, check PostgreSQL and the backend logs, then
retry in Settings. Verify the reported environment and mode before confirming
another change. A stale confirmation requires reviewing the current state first.

## Database migrations

Use `MIGRATION_DATABASE_URL` and run Alembic commands from `backend/` with the
virtual environment active. Apply the schema with `rtk proxy alembic upgrade head`
and confirm the revision with `rtk proxy alembic current`. Run
`rtk proxy alembic check` to compare the schema with SQLAlchemy metadata. API
and worker startup leave schema changes to Alembic.

Phase 2 adds its schema to a fresh database or the Phase 1 baseline, which has no
application revisions to stamp or backfill. Provision roles before upgrading.
Phase 3 revision `20261229_03` grants the runtime role updates to `environment`,
`operation_mode`, and `updated_at` on the existing settings row. It requires no
backfill and leaves order, position, and audit records as stored. For recovery
from a failed local upgrade on a database with data, verify the current Alembic
revision and use a verified backup or a forward repair.
If a local unpublished revision fails, correct it and retry on disposable data.
For data you need to keep, use a verified backup or an approved forward repair.

Phase 4 revision `20261230_04` adds public market data tables. The candle key
uses instrument, interval, and UTC open time. The observation key uses
instrument and UTC minute. Both support ordered time-range reads. The scanner
reads the most recent daily publication by its UTC date and joins the current
status for that generation. Apply the revision before starting the updated API
and worker. The previous processes can continue using their original schema
contracts while transitioning. If ingestion must stop, stop the worker and
leave stored data available. Verify the final revision and restart with
loopback configuration after repair.

## Local security and operations

The local OS operator and PostgreSQL administrator are trusted. Untrusted
websites, malformed requests, and visitors without a valid session are outside
the owner boundary. The API checks the browser Host and Origin on auth and mode writes
and authenticates session requests on the server. It stores only password
hashes and session token verifiers. The browser keeps the session token in a
host-only, Secure, HttpOnly, SameSite=Strict cookie. Keep both servers on
loopback. A process that controls the local host or the database administrator
can access or change the local data.

| Principal | Authorized access |
|---|---|
| Visitor | Health and readiness probes, and login from the documented browser origin |
| Owner with a valid session | Protected workspace, passive session and scanner status, confirmed trading mode changes, and server-side sign-out |
| API and worker as `yellow_runtime` | Read the owner and shared definitions, manage session and throttle records within column grants, update environment and mode settings, access trading rows only in an explicit Paper or Live transaction, append audit events, insert public market symbols, candles and daily publications, and upsert public market observations and health status |
| `yellow_migration` | Own application schema and objects, seed the owner, apply migrations, and restore application data |
| Local PostgreSQL administrator | Provision logins, own the database, inspect audit history, and perform backup and recovery |

New installations start in Paper Manual. The configured environment and
operation mode are stored separately. Scoped links carry their environment.
Runtime transactions without a selected environment have no access to trading
rows. The runtime cannot read, edit, delete, or truncate audit history.
The runtime can read historical scanner publications and append new dates.
Only the worker uses market-data write paths. The scanner API is an
owner-authenticated passive read. Public provider data affects market
availability and cannot alter trading mode or submit orders.

An administrator investigating an unexpected mode change can query
`audit_events` for `category = 'mode'`. The records show the previous and
requested state, the outcome, the actor when available, and a correlation ID.

### Authentication incident response

The owner monitors audit history locally. Run the following in the administrator's
`psql` session when login failures recur or the app reports throttling. Any
`throttled` event or five or more denials in the last 15 minutes triggers review.

```sql
SELECT action, outcome, count(*), max(occurred_at) AS latest
FROM audit_events
WHERE category = 'security'
  AND occurred_at >= now() - interval '15 minutes'
  AND outcome IN ('denied', 'throttled')
GROUP BY action, outcome
ORDER BY latest DESC;
```

Use the correlation ID and safe reason to investigate a specific event. If the API
logs `auth_store_unavailable` or `auth_denial_audit_unavailable`, check `/ready`
and PostgreSQL health. A failed audit write leaves a structured log signal.

If the activity is unexpected, stop the API and worker, keep the database on
loopback, and preserve the protected audit history using the backup procedure
below. Revoke outstanding sessions as shown in that procedure, then verify the
local process and database access before restarting. If credentials may be
compromised, resolve credential replacement with the owner before reopening
access. Verify the previous session returns 401 and a new owner login succeeds.
This local workflow uses owner inspection. Automated alerting and CI security
scanning are rollout work before remote deployment.

### Backup and restore drill

Run from the repository root against the local Compose PostgreSQL instance.
Use a trusted source archive and an unused restore database name. Keep the API
and worker pointed at their current database until restore verification is done.

1. Create a consistent custom-format dump of the application's `public`
   schema. It includes sensitive owner, session, trading, and audit data. Keep
   it in a private directory or encrypted storage and restrict access. Each
   run creates a private directory and prints the archive path after the dump
   succeeds. Keep your previous archive until you have verified the new one.

   ```bash
   (
     umask 077
     backup_dir=$(rtk proxy mktemp -d ./yellow-engine-backup.XXXXXXXX) || exit 1
     partial="$backup_dir/yellow-engine.partial.dump"
     trap 'rtk proxy rm -f "$partial"' EXIT

     rtk proxy docker compose exec -T db sh -c 'exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --schema=public' > "$partial" &&
       rtk proxy mv "$partial" "$backup_dir/yellow-engine.dump" &&
       printf '%s\n' "$backup_dir/yellow-engine.dump"
   )
   ```

2. Create and provision a separate database. Drop the empty default
   `public` schema from the new target so the archive can recreate it. The local
   administrator restores the archived ownership, grants, and row policies. Set
   `archive` to the successful backup path you selected.

   ```bash
   archive='./yellow-engine-backup.REPLACE_ME/yellow-engine.dump'
   test -f "$archive" && test -r "$archive" &&
     rtk docker compose exec -T db sh -c 'exec createdb -U "$POSTGRES_USER" --template=template0 binance_trading_restore' &&
     rtk docker compose exec -T db sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d binance_trading_restore' < backend/scripts/provision_roles.sql &&
     rtk docker compose exec -T db sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d binance_trading_restore -c "DROP SCHEMA public"' &&
     rtk proxy docker compose exec -T db sh -c 'exec pg_restore -U "$POSTGRES_USER" -d binance_trading_restore --single-transaction --exit-on-error' < "$archive"
   ```

   In a fresh cluster, open an administrator `psql` session after provisioning
   the roles. Run `\password yellow_migration` and `\password yellow_runtime`
   with the passwords for the restored database's connection URLs before
   connecting either role.

3. Before connecting any API or worker to the restored database, revoke every
   restored session and record that action. The same transaction works on the
   original database during incident response after confirming the target.

   ```bash
   rtk proxy docker compose exec -T db psql -X -v ON_ERROR_STOP=1 -U yellow_migration -d binance_trading_restore <<'SQL'
   BEGIN;
   UPDATE sessions SET revoked_at = now() WHERE revoked_at IS NULL;
   INSERT INTO audit_events (id, category, action, target, outcome, correlation_id)
   VALUES (gen_random_uuid(), 'security', 'session_revocation', 'owner_session',
           'success', gen_random_uuid());
   COMMIT;
   SQL
   ```

4. Point temporary migration and runtime configuration at the restored database.
   Run `rtk proxy alembic current` and check that the revision matches the source.
   Confirm that a prior cookie returns 401 and that a fresh owner sign-in and
   sign-out work. As `yellow_runtime`, verify that queries within a Paper
   transaction return Paper rows, queries within a Live transaction return Live
   rows, and queries without a selected environment return neither. Verify that
   a security audit insert succeeds and that attempts to update, delete, or
   truncate audit history fail. Reopen access only after these checks pass.

---

## Stopping the application

Stop the API using `Ctrl+C` in its terminal.

Stop the worker using `Ctrl+C` in its terminal.

Stop the frontend using `Ctrl+C` in its terminal.

Stop PostgreSQL from the repository root:

```bash
docker compose down
```

This stops the containers but preserves the named PostgreSQL data volume.

**Warning:** The following command also deletes the PostgreSQL data volume and its contents:

```bash
docker compose down -v
```

Use it only when you intentionally want to permanently delete the local database data.

---

## Testing and code quality

From `backend/` with the virtual environment active, run `rtk pytest -v`,
`rtk proxy ruff check .`, and `rtk proxy ruff format --check .`. The full
integration suite requires matching runtime and migration URLs for a migrated,
disposable database named `phase_two_*`. Set `PHASE_TWO_TEST_DATABASE` to that
exact name. The suite resets synthetic owner, session, audit, and trading data on
that target. Use an empty validation database with synthetic credentials.

From `frontend/` on Node 22.23.1, run `rtk pnpm test`, `rtk pnpm lint`, and
`rtk pnpm build`. The build runs TypeScript compilation before Vite.

| Workflow | Expected behavior and verification |
|---|---|
| Local database startup and owner seed | Verify first startup and a repeat on disposable PostgreSQL using `backend/scripts/start_database.py`. Sign in with the seeded owner and confirm that conflicting credentials preserve the account. `backend/tests/test_phase_two.py` covers the seed, login, and access boundaries. |
| Sign-in and protected routes | A signed-out visit to `/reports` opens sign-in. Verify login, refresh, bad credentials, throttling, unavailable service, and expiry in `frontend/src/test/App.test.tsx` and the backend integration suite. Use local Chrome on `http://localhost:5173` to verify the same-origin proxy and Secure cookie. |
| Sign-out | The header action clears the browser cookie. A replay of the old session returns 401. Verify in the frontend and backend suites and in local Chrome. |
| Database boundaries and recovery | Validate both migration paths, runtime audit permissions, scoped reads and writes, and pooled connection reset. Run the [backup and restore drill](#backup-and-restore-drill) with synthetic records. |

---

## Current implementation status

### Phase 1 — Project foundation and local development environment

| Component | Status |
|---|---|
| Repository and environment configuration | Implemented |
| PostgreSQL Docker Compose service | Implemented |
| FastAPI backend skeleton | Implemented |
| Pydantic settings validation | Implemented |
| SQLAlchemy Async Core engine | Implemented |
| Alembic asynchronous configuration | Implemented |
| Shared SQLAlchemy Core metadata | Implemented |
| Health and readiness endpoints | Implemented |
| Structlog JSON logging | Implemented |
| Sensitive-data redaction | Implemented |
| Separate worker process skeleton | Implemented |
| Backend automated tests | Implemented |
| React + TypeScript + Vite frontend | Implemented |
| Frontend navigation shell | Implemented |
| Frontend placeholder pages | Implemented |
| Frontend automated tests | Implemented |
| Local development documentation | Implemented |
| Phase 1 completion | Confirmed by the owner on 2026-12-29 |

### Phase 1 verification results

**Backend**

- Pytest: 12 passed.
- Ruff lint: passed.
- Ruff formatting: passed.
- PostgreSQL connectivity: verified.

**Frontend**

- Vitest: 9 passed.
- ESLint: passed.
- TypeScript compilation: passed.
- Vite production build: passed.

The backend test suite currently emits a Starlette/httpx deprecation warning. It does not cause test failures and remains a non-blocking item for review.

### Phase 2 verification results

| Area | Local validation |
|---|---|
| Schema and roles | PostgreSQL 17.12 reached Alembic `20261229_02` on a fresh database and the Phase 1 baseline. Repeat upgrades and schema drift checks passed. The runtime role started in Paper Manual with scoped trading and append-only audit access. |
| Backend and browser application | 34 backend tests, both Ruff checks, 17 frontend tests, ESLint, and the TypeScript and Vite build passed. The frontend asset scan found no seed credentials. |
| Chrome | Chrome 158 on `http://localhost:5173` verified protected routing, login, Secure cookie attributes, refresh, logout and replay rejection, and distinct unavailable-service feedback. |
| Recovery | A separate database restored the application data, grants, and policies. Previously restored sessions were revoked. Fresh login, Paper/Live isolation, and audit permissions passed on the restored database. |
| Acceptance | Accepted and merged into `development` in PR #3 at `afe376c`. |

### Phase 3 verification map

Run the backend and frontend suites in their respective directories. The database
scenarios require a migrated, disposable local PostgreSQL instance with the
documented runtime and migration roles and synthetic data.

| Entry point | Expected result | Verification |
|---|---|---|
| Settings and the shared workspace header | A successful change updates both views. Canceling, stale state, and denied changes preserve or refresh the server-confirmed state. Every authenticated Live page displays `LIVE`. | `rtk pnpm test` and the local Chrome workflow |
| Authenticated trading-mode API and FastAPI startup | The server enforces allowed transitions, rejects unauthorized or cross-origin changes, and restores Manual on restart. The runtime app rejects Live Automated and isolated tests verify its guard. | `rtk pytest -v` against the disposable PostgreSQL target |
| Phase 2 database upgrade | Revision `20261229_03` grants only the required settings updates and keeps RLS and append-only audit permissions in effect. | `rtk proxy alembic upgrade head`, `rtk proxy alembic current`, and `rtk proxy alembic check` |

### Phase 4 verification map

| Entry point | Expected result | Verification |
|---|---|---|
| Market Scanner | Signed-in owner sees ranked membership, favorites, and current availability. The lineup remains visible during a disconnect and the workspace keeps its `LIVE` warning. | Frontend `rtk pnpm test` and local Chrome through Vite, FastAPI, the worker, and a disposable database |
| Public market worker | UTC ranking and exclusions are reproducible. Duplicate events are ignored and missing candle intervals and book gaps are repaired before availability returns. | Backend `rtk pytest -v` with simulated transport failures and a bounded public Binance connectivity check |
| Phase 4 database and scanner API | The new grants are limited to public market data. Publication is atomic and append-only. The scanner endpoint requires a valid owner session and polling is passive. | Alembic fresh and upgrade checks and backend `rtk pytest -v` on the disposable PostgreSQL target |

---

## Development rules

1. Read `PLAN_2026-12-30_v5.md` before implementing changes.
2. Implement only the currently authorized phase.
3. Keep the project local-first and single-owner.
4. Use SQLAlchemy Async Core, not ORM.
5. Use explicit parameterized SQL and transaction boundaries.
6. Keep application database operations in `services/`.
7. Keep API routes free of direct application database queries.
8. Keep database infrastructure in `db/`.
9. Keep SQLAlchemy Core table definitions in `models/` when needed.
10. Never commit credentials, virtual environments, or generated caches.
11. Run tests and code-quality checks before committing.
12. Update documentation when implementation or approved requirements change.
13. Stop for owner review at each phase acceptance gate.

---

**Authoritative reference:** [`PLAN_2026-12-30_v5.md`](PLAN_2026-12-30_v5.md)
