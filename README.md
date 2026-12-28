# Personal Binance Spot Trading Application

A local-first, single-user Binance Spot trading application. The initial release is designed for personal use, with a modular architecture that can support a future private deployment.

**Project status:** Phase 1 — Project foundation and local development environment (in progress).

The authoritative product requirements, architecture decisions, implementation phases, and acceptance criteria are maintained in [`PLAN_2026-12-28_v4.md`](PLAN_2026-12-28_v4.md). This README documents how to work with the current implementation; it does not replace the project plan.

---

## Architecture

The application uses a modular monolith architecture:

- **Backend:** Python 3.12, FastAPI, asynchronous application lifecycle.
- **Frontend:** React, TypeScript, Vite (planned; not yet initialized).
- **Database:** PostgreSQL 17.
- **Database access:** SQLAlchemy 2.x Async Core, `asyncpg`, and explicit parameterized SQL.
- **Migrations:** Alembic with asynchronous PostgreSQL support.
- **Background processing:** Separate worker process sharing the backend codebase and database.
- **Logging:** Structlog with structured JSON output and sensitive-data redaction.
- **Local development:** Docker Compose.

The API and worker run as separate processes. Both share application configuration and database infrastructure.

SQLAlchemy ORM, `DeclarativeBase`, mapped classes, and `AsyncSession` are not used in this project.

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
│   │   └── versions/
│   ├── tests/
│   │   ├── test_config.py
│   │   ├── test_logging.py
│   │   ├── test_main.py
│   │   └── test_worker.py
│   ├── alembic.ini
│   └── pyproject.toml
├── frontend/                 # To be initialized
├── .env                      # Local configuration; never commit
├── .env.example
├── .gitignore
├── compose.yaml
├── PLAN_2026-12-28_v4.md
└── README.md
```

## Prerequisites

Install the following tools:

- Python 3.12
- Docker Engine or Docker Desktop with Docker Compose v2
- Git

Node.js 22 and npm will be required when frontend development begins.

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

PostgreSQL must be healthy before starting the backend.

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

Return to the repository root when needed:

```bash
cd ..
```

### 5. Verify database migrations configuration

From the `backend` directory, with the virtual environment active:

```bash
alembic current
```

Alembic obtains the database URL from the application settings and connects asynchronously.

Database schema changes must be managed through Alembic migrations. Application startup must not automatically create or mutate the database schema.

## Running the application

The following commands describe the current backend implementation. Frontend commands will be added when the frontend is initialized.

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

The health endpoint checks whether the application is running. The readiness endpoint checks PostgreSQL connectivity.

### Start the background worker

Terminal 2:

```bash
cd backend
source .venv/bin/activate
python -m app.worker
```

The worker runs independently of the API process and currently provides a minimal lifecycle skeleton. Actual background tasks will be introduced in later phases.

### Stop the services

- Stop the API using `Ctrl+C` in its terminal.
- Stop the worker using `Ctrl+C` in its terminal.
- Stop PostgreSQL from the repository root:

```bash
docker compose down
```

This stops the containers but preserves the named PostgreSQL data volume.

To remove the PostgreSQL data volume as well, use:

```bash
docker compose down -v
```

**Warning:** The `-v` option permanently deletes the local PostgreSQL volume and its data.

## Testing and code quality

Run backend checks from the `backend` directory with the virtual environment activated:

```bash
ruff check .
ruff format --check .
python -m pytest -v
```

Current backend tests cover:

- Configuration defaults and validation.
- Secret-safe database URL settings.
- Sensitive-data redaction.
- Health endpoint behavior.
- Readiness endpoint behavior when PostgreSQL is unavailable.
- Worker database-engine cleanup during shutdown.

Frontend tests will be documented when the frontend test environment is established.

## Current implementation status

### Phase 1 — Project foundation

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
| React + TypeScript + Vite frontend | Pending |
| Frontend navigation shell | Pending |
| Frontend automated tests | Pending |
| Complete local development documentation | In progress |
| Phase 1 acceptance gate | Pending |

**Latest backend verification:** 12 tests passed. Ruff lint and formatting checks passed.

The test suite currently emits a Starlette/httpx deprecation warning that remains to be reviewed.

## Development rules

1. Read `PLAN_2026-12-28_v4.md` before implementing changes.
2. Implement only the currently authorized phase.
3. Keep the project local-first and single-owner.
4. Use SQLAlchemy Async Core, not ORM.
5. Use parameterized SQL and explicit transaction boundaries.
6. Keep database operations in the appropriate data-access layer.
7. Never commit credentials, virtual environments, or generated caches.
8. Run tests and code-quality checks before committing.
9. Update documentation when implementation or approved requirements change.
10. Stop for owner review at each phase acceptance gate.

## Scope restrictions

Phase 1 does not include:

- Binance API integration.
- Market data collection.
- Trading strategies or signals.
- Paper or Live order execution.
- AI integration.
- Discord notifications.
- Automated trading.

These belong to later phases and must not be implemented ahead of authorization.

---

**Authoritative reference:** [`PLAN_2026-12-28_v4.md`](PLAN_2026-12-28_v4.md)
