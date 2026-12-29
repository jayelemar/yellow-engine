# Personal Binance Spot Trading Application

A local-first, single-owner Binance Spot trading application. The initial release is designed for personal use, with a modular architecture that can support a future private deployment.

**Project status:** Phase 1 — Project foundation and local development environment (final review).

The authoritative product requirements, architecture decisions, implementation phases, and acceptance criteria are maintained in [`PLAN_2026-12-28_v4.md`](PLAN_2026-12-28_v4.md). This README documents how to work with the current implementation; it does not replace the project plan.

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
│   │   │   └── health.py
│   │   ├── core/
│   │   │   ├── config.py
│   │   │   └── logging.py
│   │   ├── db/
│   │   │   ├── database.py
│   │   │   └── metadata.py
│   │   ├── main.py
│   │   └── worker.py
│   ├── migrations/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/
│   ├── tests/
│   │   ├── test_config.py
│   │   ├── test_logging.py
│   │   ├── test_main.py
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
├── .env
├── .env.example
├── .gitignore
├── compose.yaml
├── PLAN_2026-12-28_v4.md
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

### 1. Clone or open the repository

```bash
git clone <repository-url>
cd binance-app
```

If the repository is already on your machine, navigate to its existing directory instead.

### 2. Configure environment variables

Create your local environment file using the example:

```bash
cp .env.example .env
```

Edit `.env` and configure the required application and PostgreSQL settings.

Restrict access to the file:

```bash
chmod 600 .env
```

**Security requirements:**

- Never commit `.env`.
- Never paste actual credentials into source code or documentation.
- Keep Binance credentials backend-only when Binance integration is implemented.
- Do not expose secrets in frontend code, logs, error messages, or AI requests.
- Keep `.env.example` limited to placeholder values.

### 3. Start PostgreSQL

From the repository root:

```bash
docker compose up -d db
```

Check its status:

```bash
docker compose ps
```

PostgreSQL must report healthy before starting the backend.

**Database port:** PostgreSQL is exposed on `127.0.0.1:5433` to avoid conflicts with other local PostgreSQL installations.

The database uses a persistent Docker named volume.

### 4. Set up the Python backend

Navigate to the backend directory:

```bash
cd backend
```

Create a virtual environment:

```bash
python3.12 -m venv .venv
```

Activate it:

```bash
source .venv/bin/activate
```

Install the project and development dependencies:

```bash
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### 5. Set up the frontend

Open another terminal from the repository root:

```bash
cd frontend
```

Install dependencies:

```bash
pnpm install
```

---

## Running the application

Start PostgreSQL first, then run the backend API, background worker, and frontend in separate terminals.

### Start the API

Terminal 1:

```bash
cd backend
source .venv/bin/activate
uvicorn app.main:app --reload
```

The API is available at:

- Health: http://127.0.0.1:8000/health
- Readiness: http://127.0.0.1:8000/ready
- API documentation: http://127.0.0.1:8000/docs

The health endpoint checks whether the application is running.

The readiness endpoint checks PostgreSQL connectivity.

### Start the background worker

Terminal 2:

```bash
cd backend
source .venv/bin/activate
python -m app.worker
```

The worker runs independently of the API process and currently provides a minimal lifecycle skeleton.

Actual background tasks will be introduced in later phases.

### Start the frontend

Terminal 3:

```bash
cd frontend
pnpm dev
```

Vite displays the local development URL in the terminal. The default URL is:

http://localhost:5173

The frontend currently provides the application shell, navigation, and placeholder pages.

---

## Database migrations

Alembic manages database schema changes.

From the backend directory, with the virtual environment active:

Check the current migration revision:

```bash
alembic current
```

View migration history:

```bash
alembic history
```

Apply migrations:

```bash
alembic upgrade head
```

Create a migration after actual SQLAlchemy Core table definitions or schema changes have been introduced:

```bash
alembic revision --autogenerate -m "describe_schema_change"
```

Review every generated migration before applying it.

Database schema changes must be managed through Alembic migrations. Application startup must not automatically create or mutate the database schema.

The initial Phase 1 foundation has no application domain tables or migration revisions yet. An empty migration should not be created just to initialize migration history.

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

### Backend

Run from the `backend/` directory with the virtual environment activated:

```bash
pytest -v
ruff check .
ruff format --check .
```

Current backend tests cover:

- Configuration defaults and validation.
- Environment variable overrides.
- Secret-safe database URL settings.
- Sensitive-data redaction.
- Health endpoint behavior.
- Readiness endpoint behavior.
- Database unavailable behavior.
- Worker database-engine cleanup during shutdown.

### Frontend

Run from the `frontend/` directory:

```bash
pnpm test
pnpm lint
pnpm build
```

Frontend tests currently cover:

- Root route redirection.
- Dashboard, scanner, journal, reports, and settings routes.
- Unknown route handling.
- Sidebar navigation.
- Active navigation state.

The production build runs TypeScript project compilation before Vite builds the frontend assets.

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
| Local development documentation | Implemented; final review pending |
| Phase 1 acceptance gate | Pending owner review |

### Latest verification results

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

---

## Development rules

1. Read `PLAN_2026-12-28_v4.md` before implementing changes.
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

## Scope restrictions

Phase 1 does not include:

- Binance API integration.
- Market data collection.
- Trading strategies or signals.
- Paper or Live order execution.
- AI integration.
- Discord notifications.
- Automated trading.
- Authentication or user management.
- Trading database tables or domain models.

These belong to later phases and must not be implemented ahead of authorization.

---

**Authoritative reference:** [`PLAN_2026-12-28_v4.md`](PLAN_2026-12-28_v4.md)
