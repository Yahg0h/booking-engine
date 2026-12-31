<div align="center">

# Booking Engine


**A multi-tenant appointment booking REST API built with FastAPI and MySQL.**
Covers the full lifecycle from organization creation, users, professionals, procedures, customers and appointment management, including a waitlist for fully booked time slots.

[![Python 3.14+](https://img.shields.io/badge/python-3.14+-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-green.svg)](https://fastapi.tiangolo.com/)
[![MySQL 8.0+](https://img.shields.io/badge/MySQL-8.0+-orange.svg)](https://www.mysql.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

</div>

---

## About

Booking Engine is a backend REST API designed to manage appointment scheduling across multiple independent organizations. Each organization operates with its own professionals, procedures, working hours, and customer base. The system handles availability calculation, blackout periods, cancellation policies, waitlist offers for fully booked slots, rate limiting, audit logging, and role-based access control — all through a single, structured API.

---

## Features

- **Multi-tenant architecture** — each organization is fully isolated with its own data and access rules
- **Dynamic availability engine** — calculates open slots in real time based on working hours, existing appointments, blackouts, and professional buffer times
- **Waitlist for fully booked slots** — customers can queue for a busy time slot; when an appointment is cancelled, the next eligible customer receives an offer, with expiration, cooldown, and automatic reoffers handled in the background
- **Role-based access control (RBAC)** — three-tier hierarchy: `ROOT`, `OWNER`, and `STAFF`
- **Professional blackout management** — professionals can request time-off blocks; owners approve or reject them
- **Cancellation policy enforcement** — configurable per-organization cancellation buffer (in hours)
- **Distributed locking** — Redis-based locks prevent double-booking race conditions
- **Comprehensive audit logging** — every mutation is recorded with actor, old values, new values, and IP address
- **Structured JSON logging** — supports both plain text and JSON log formats
- **Rate limiting** — per-endpoint request throttling via SlowAPI
- **JWT authentication** — stateless authentication with configurable expiration
- **Idempotency keys** — ensures safe retries for critical mutations via `Idempotent-Key` header; prevents duplicate appointments, customers, and professionals
- **Redis cache management** — multi-tier caching strategy with tiered TTLs (5s to 30min) and smart invalidation patterns
- **Statistics & analytics endpoints** — real-time appointment, revenue, and customer metrics with date-range filtering and weekly/monthly/yearly grouping
- **Advanced reporting** — PDF and CSV report generation with metadata, summary metrics, and detailed data export
- **Interactive API docs** — Swagger UI available at `/docs`

---

## Tech Stack

| Layer | Technology |
|---|---|
| Framework | [FastAPI](https://fastapi.tiangolo.com/) |
| ASGI Server | [Uvicorn](https://www.uvicorn.org/) |
| ORM / DB Driver | [SQLAlchemy](https://www.sqlalchemy.org/) + [aiomysql](https://github.com/PyMySQL/aiomysql) |
| Database | MySQL 8.0 |
| Cache / Locking | Redis |
| Background jobs | [Celery](https://docs.celeryq.dev/) (Redis as broker) |
| Authentication | JWT ([PyJWT](https://pyjwt.readthedocs.io/)) |
| Password Hashing | [Passlib](https://passlib.readthedocs.io/) + Argon2 |
| Data Validation | [Pydantic v2](https://docs.pydantic.dev/) |
| Settings Management | [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) |
| Rate Limiting | [SlowAPI](https://slowapi.readthedocs.io/) |
| Logging | [python-json-logger](https://github.com/madzak/python-json-logger) |
| Caching & Locking | [redis-py](https://github.com/redis/redis-py) |
| Data Analysis | [pandas](https://pandas.pydata.org/) |
| PDF Generation | [reportlab](https://www.reportlab.com/) |
| Migrations | [Alembic](https://alembic.sqlalchemy.org/) |
| Testing | [pytest](https://docs.pytest.org/) + [pytest-asyncio](https://pytest-asyncio.readthedocs.io/) + [httpx](https://www.python-httpx.org/) |
| Containerization | Docker + Docker Compose |
| CI | GitHub Actions |

---

## Project Structure

```
booking-engine/
├── app/
│   ├── api/
│   │   └── v1/
│   │       ├── middleware/         # ASGI middleware
│   │       │   ├── idempotency.py  # Idempotency enforcement and response caching
│   │       │   └── rate_limiter.py # Shared SlowAPI limiter instance
│   │       ├── routes/             # HTTP route handlers
│   │       │   ├── root/           # ROOT-only admin routes
│   │       │   │   ├── appointments.py
│   │       │   │   ├── customers.py
│   │       │   │   ├── organizations.py
│   │       │   │   ├── procedures.py
│   │       │   │   ├── professionals.py
│   │       │   │   ├── reports.py  # PDF/CSV report generation
│   │       │   │   ├── statistics.py # Aggregated metrics endpoints
│   │       │   │   └── users.py
│   │       │   ├── appointments.py
│   │       │   ├── auth.py
│   │       │   ├── availability.py
│   │       │   ├── customers.py
│   │       │   ├── organizations.py
│   │       │   ├── procedures.py
│   │       │   ├── professionals.py
│   │       │   ├── users.py
│   │       │   └── waitlist.py     # Waitlist entries, offers, panel reads and notices
│   │       ├── schemas/
│   │       │   └── schemas.py      # All Pydantic request/response models
│   │       └── services/           # Business logic layer
│   │           ├── appointment_service.py
│   │           ├── audit_service.py
│   │           ├── auth_service.py
│   │           ├── availability_service.py
│   │           ├── cache_service.py       # Redis locks, caching decorator, and helpers
│   │           ├── concurrency_errors.py  # Domain conflict exceptions and MySQL error translation
│   │           ├── customer_service.py
│   │           ├── datetime_utils.py      # UTC datetime normalization and timezone helpers
│   │           ├── idempotency_service.py # Redis check/store for idempotent requests
│   │           ├── organization_service.py
│   │           ├── organization_settings_service.py
│   │           ├── outbox_service.py      # Transactional outbox persistence, retries, and sweeper
│   │           ├── password_service.py
│   │           ├── permission_service.py
│   │           ├── procedure_service.py
│   │           ├── professional_locks.py  # Deterministic row-level FOR UPDATE locking for professionals
│   │           ├── professional_service.py
│   │           ├── report_generator.py    # PDF and CSV file generation
│   │           ├── report_service.py      # Report data queries via pandas
│   │           ├── slot_lock.py           # Token-owned Redis distributed locks per time slot
│   │           ├── statistics_service.py  # Statistics and metrics aggregation
│   │           ├── user_service.py
│   │           ├── waitlist_rules.py      # Pure waitlist rules (no database access)
│   │           └── waitlist_service.py    # Waitlist transactions and queries
│   ├── worker/
│   │   ├── celery_app.py           # Celery application and beat schedule
│   │   └── tasks/
│   │       ├── outbox_tasks.py     # Celery tasks for outbox event processing and 30s sweeper
│   |       └── waitlist_tasks.py   # Periodic offer expiration task
│   ├── config.py                   # Environment settings via pydantic-settings
│   ├── database.py                 # SQLAlchemy async engine setup
│   ├── logging_config.py           # Structured logging configuration
│   └── main.py                     # FastAPI app initialization and router registration
├── tests/
│   ├── integration/                # Integration tests (route-level)
│   └── unit/
│       └── services/               # Unit tests for individual services
├── .github/
│   └── workflows/
│       └── ci.yml                  # GitHub Actions CI pipeline
├── alembic.ini                     # Alembic configuration (migration tool)
├── migrations/                     # Alembic migration scripts (versions/)
├── schema.sql                      # Baseline schema, read by the first migration (never edited)
├── compose.yaml                    # Docker Compose (API, worker, beat, MySQL, Redis)
├── compose.override.yaml           # Local development only: publishes MySQL and Redis ports
├── Dockerfile                      # Production Docker image
├── requirements.txt
├── pytest.ini
├── README.md
├── .env.example                    # Environment variable template
└── .env                            # Environment variables (not committed)
```

---

## Database Schema

The database (`booking_engine`) is built by Alembic migrations in [`migrations/versions/`](migrations/versions). The first migration applies [`schema.sql`](schema.sql), which defines the baseline; later migrations change it. `schema.sql` is never edited. The database contains 13 tables:

| Table | Description |
|---|---|
| `organizations` | Top-level tenant. Defines name, slug, and operating time bounds. |
| `organization_settings` | Per-organization settings: operating weekdays, cancellation buffer hours, and the waitlist settings (`waitlist_max_attempts`, `waitlist_offer_minutes`, `waitlist_cooldown_minutes`). |
| `users` | System users with roles `ROOT`, `OWNER`, or `STAFF`. `ROOT` has no organization. |
| `professionals` | Service providers linked to a user account and an organization. Stores `buffer_time_minutes`. |
| `procedures` | Services offered by an organization (name, description, duration, price). |
| `professional_procedures` | Many-to-many join between professionals and the procedures they offer. |
| `working_hours` | Weekly schedule for each professional (one record per weekday). |
| `blackouts` | Time-off blocks requested by professionals, with approval workflow (`PENDING` → `ACCEPTED`/`REJECTED`). |
| `customers` | End-users of the booking service, scoped to an organization. |
| `appointments` | Booked sessions linking a customer, professional, and procedure with a start/end time and status. `active_slot` is a generated column: it equals `start_at` for `SCHEDULED` and `COMPLETED` rows and `NULL` otherwise, and it is unique per professional. `rescheduled_from_id` points to the row a rescheduled appointment replaced. |
| `waitlist_entries` | Customers queued for a specific professional and start time. Holds the entry status, offer expiration, attempts, cooldown, and exit reason. |
| `audit_logs` | Append-only log of all mutations, with actor, entity, old/new values, and IP address. |
| `outbox_events` | Events written in the same transaction as a change (for example, a slot released by a cancellation). Holds the status (`PENDING`, `PROCESSING`, `PROCESSED`, `FAILED`), the retry count, and the next attempt time. |

**Key relationships:**

```
organizations ──< organization_settings (1:1)
organizations ──< users (1:N)
organizations ──< professionals (1:N)
organizations ──< procedures (1:N)
organizations ──< customers (1:N)
professionals ──< professional_procedures >── procedures (M:N)
professionals ──< working_hours (1:N)
professionals ──< blackouts (1:N)
professionals ──< appointments (1:N)
customers     ──< appointments (1:N)
procedures    ──< appointments (1:N)
professionals ──< waitlist_entries (1:N)
customers     ──< waitlist_entries (1:N)
appointments  ──> appointments (rescheduled_from_id)
```

### Database Migrations

The schema is managed with [Alembic](https://alembic.sqlalchemy.org/). Migrations live in `migrations/versions/` and run in order.

```bash
# Apply all pending migrations
alembic upgrade head

# Show the revision the database is at
alembic current

# Create a new migration
alembic revision -m "describe the change"
```

Rules:
- Migrations are applied forward. `downgrade()` is implemented only where it is needed. For example, the revision that creates `waitlist_entries` (`0bdca53c1f65`) drops the table on downgrade. Other revisions keep an empty `downgrade()` until they are needed. To revert a change that has no downgrade, write a new migration.
- Never edit a migration that has already been applied to a shared database.
- Never edit `schema.sql`. It is the baseline read at runtime by the first migration.
- Migrations run as a separate step (`alembic upgrade head`), never on application startup.

> **Upgrading an existing environment:** the waitlist revisions add columns to `organization_settings` and create `waitlist_entries`. A MySQL data volume created by an older version has no migration history, so run `docker compose down -v` and start again to rebuild the schema from the migrations. This deletes the local database.

> **Concurrency revisions:** `ffc89e0f0b9e` adds `active_slot` (with its unique constraint), `rescheduled_from_id`, and `outbox_events`. `424efe009d40` adds `next_attempt_at` to `outbox_events`. The unique constraint fails if the database already has two `SCHEDULED` or `COMPLETED` appointments for the same professional and start time. Resolve those duplicates before running `alembic upgrade head`; the revisions do not remove them. A volume from an older version needs the same `docker compose down -v` reset described above.

---

## Setup & Installation

### Prerequisites

- Python 3.14+
- MySQL 8.0+
- Redis
- Docker & Docker Compose *(for Docker setup)*

---

### Option 1: Local Setup (without Docker)

**1. Clone the repository**

```bash
git clone https://github.com/Yahg0h/booking-engine.git
cd booking-engine
```

**2. Create and activate a virtual environment**

```bash
python -m venv venv

# Linux/macOS
source venv/bin/activate

# Windows
venv\Scripts\activate
```

**3. Install dependencies**

```bash
pip install -r requirements.txt
```

**4. Configure environment variables**

Copy `.env.example` and fill in your values:

```bash
cp .env.example .env
```

```env
# Database
DB_USER=booking_admin
DB_PASSWORD=your_password
DB_HOST=localhost
DB_PORT=3306
DB_NAME=booking_engine

# Security
JWT_SECRET=your_very_long_random_secret_here

# CORS
ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000

# Redis
REDIS_SECRET_KEY=your_redis_secret
REDIS_PASSWORD=your_redis_password
CACHE_DEFAULT_TTL=1800
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0

# MySQL root password (to be used only by the db container)
MYSQL_ROOT_PASSWORD=your_root_password

# Optional
DEBUG=false
# Log format: Text or JSON
LOG_FORMAT=TEXT
LOG_LEVEL=INFO
```

**5. Create the database and apply migrations**

Create the empty database first; the migrations create its tables:

```bash
mysql -u root -p -e "CREATE DATABASE booking_engine;"
alembic upgrade head
```

`alembic` reads the `DB_*` values from `.env`, so `DB_NAME` must match the database created above.

**6. Start the server**

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

The API will be available at `http://localhost:8000`.  
Interactive docs: `http://localhost:8000/docs`

**7. (Optional) Start the background worker and scheduler**

Waitlist offer expiration and the outbox sweeper run as Celery tasks. Without these two processes, expired offers are not released automatically and outbox events are not delivered. Run them in two separate terminals, from the project root with the virtual environment active:

```bash
# Worker: consumes the `waitlist` and `outbox` queues
celery -A app.worker.celery_app:celery_app worker -Q waitlist,outbox --loglevel=info

# Scheduler: enqueues the expiration task every minute and the outbox sweeper every 30 seconds
celery -A app.worker.celery_app:celery_app beat --schedule=/tmp/celerybeat-schedule --loglevel=info
```

---

### Option 2: Docker Setup (Recommended)

**1. Clone the repository**

```bash
git clone https://github.com/Yahg0h/booking-engine.git
cd booking-engine
```

**2. Configure environment variables**

Copy `.env.example` to `.env` and fill in every value. Use a different password for each service:

```bash
cp .env.example .env
```

At minimum, set these values:

```env
DB_PASSWORD=your_db_password
MYSQL_ROOT_PASSWORD=your_root_password
REDIS_PASSWORD=your_redis_password
JWT_SECRET=your_very_long_random_secret
REDIS_SECRET_KEY=your_redis_secret
```

**3. Start all services**

```bash
docker compose up --build
```

This starts six services:
- `db` — MySQL 8.0, empty on first start
- `redis` — Redis cache, lock store, and Celery broker
- `migrate` — runs `alembic upgrade head` once and exits. The other application services only start after it succeeds.
- `api` — FastAPI application on port `8000`
- `worker` — Celery worker consuming the `waitlist` and `outbox` queues (waitlist offer expiration and outbox event delivery)
- `beat` — Celery scheduler that enqueues the expiration task every minute and the outbox sweeper every 30 seconds. It only schedules; the worker runs the tasks.

The Redis service requires a password (`REDIS_PASSWORD`). The `db` and `redis` services are not published to the host by `compose.yaml`; they are reachable only from the other containers on the Compose network.

For local development, `compose.override.yaml` is loaded automatically by `docker compose up` and binds ports `3306` and `6379` exclusively to `127.0.0.1` (localhost). This keeps MySQL and Redis unreachable from the external network while allowing you to run the test suite from your machine or inspect the database with a desktop SQL client (note that any user with shell access on the host can reach `127.0.0.1`).

To connect with a desktop SQL client (such as **DBeaver**, **TablePlus**, or **DataGrip**) in local development, use:
- **Host:** `127.0.0.1`
- **Port:** `3306`
- **Database:** `booking_engine` (from `DB_NAME` in `.env`)
- **Username / Password:** `DB_USER` and `DB_PASSWORD` from `.env`

> Outside local development, avoid connecting with `root` or the application write user. Instead, create a dedicated read-only user via `GRANT SELECT ON booking_engine.* TO 'readonly_viewer'@'127.0.0.1'` for manual inspection.

To run the stack without publishing any database or Redis ports even to `localhost` (recommended for production deployments), pass only the base file:

```bash
docker compose -f compose.yaml up -d --build
```

The `migrate` container waits for MySQL to pass its health check. The `api`, `worker`, and `beat` containers wait for the migration to complete successfully, and for MySQL and Redis to pass their health checks.

**4. Verify the API is running**

```bash
curl http://localhost:8000/health
```

To confirm the waitlist scheduler and worker are running:

```bash
docker compose logs -f worker beat
```

**Stop the containers:**

```bash
docker compose down
```

**Stop and remove volumes (resets database):**

```bash
docker compose down -v
```

**Changing MySQL credentials:** the MySQL image reads `MYSQL_USER`, `MYSQL_PASSWORD`, and `MYSQL_ROOT_PASSWORD` only when the data volume is empty. If you change them after the first start, reset the volume:

```bash
docker compose down -v
docker compose up -d --build
```

---

## Continuous Integration

The CI pipeline is defined in [`.github/workflows/ci.yml`](.github/workflows/ci.yml) and runs on every push to `main`, `develop`, or any `feature/**` or `feat/**` branch, and on pull requests to `main` or `develop`.

The pipeline performs the following steps in order:

| Step | Description |
|---|---|
| **Checkout** | Fetches the repository code |
| **Setup Python 3.14** | Installs Python with pip caching enabled |
| **Install dependencies** | Installs `requirements.txt` plus test tools (`pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `mypy`) |
| **Wait for MySQL** | Polls until the MySQL service container is accepting connections (up to 30 attempts) |
| **Wait for Redis** | Polls until the Redis service container responds to `PING` |
| **Apply migrations** | Runs `alembic upgrade head` against the `booking_engine_test` database |
| **Run tests** | Executes the full test suite with coverage reporting (`--cov=app --cov-report=xml`) |
| **Upload coverage** | Sends the coverage report to Codecov |
| **Lint with Ruff** | Checks `app/` and `tests/` for style and error rules (`E`, `W`, `F`). Non-blocking. |
| **Type checking with Mypy** | Runs static type analysis on `app/`. Non-blocking. |
| **Summary** | Prints a completion message regardless of step outcomes |

The test environment variables (database credentials, JWT secret, and Redis host) are injected directly into the test runner step. No `.env` file is used in CI.

**Redis in CI runs without a password.** `REDIS_PASSWORD` is not set in the workflow, because GitHub Actions service containers do not accept a `command:` that would enable `--requirepass`. The password-protected Redis path is therefore covered only by local test runs.

⚠️ **Critical Warning for Testing Setup**

The `api_register_root()` helper in `conftest.py:157` executes `DELETE FROM users WHERE role = 'ROOT'` to ensure tests run without duplicate ROOT account conflicts.

**Risk:** If tests are run against a **production** database, **all ROOT accounts will be permanently removed**.

**How it works:**
1. Attempts to log in using fixed credentials (`root_test_fixed@bookingengine.com` / `rootpass_fixed_123`)
2. If it receives a 401 (account exists but password differs), it deletes ALL ROOT accounts and recreates the test account
3. If it receives a 409 (email already registered), it likewise deletes all ROOT accounts and recreates the test account

**How to protect yourself:**
- Use `.env.test` or a `DATABASE_URL` variable pointing exclusively to a **test** database
- Never run `pytest` against production connections
- If accidentally run in production:
  - Delete the account created by the test (`root_test_fixed@bookingengine.com`)
  - Recover the password/email for the original ROOT account

---

## Routes

All routes are prefixed with `/v1`. The API also exposes `/` (welcome) and `/health` (status check) at the root level.

Authentication uses **JWT Bearer tokens**. Obtain a token via `POST /v1/login` and include it in the `Authorization: Bearer <token>` header.

---

### Auth

| Method | Endpoint | Description | Auth Required |
|---|---|---|---|
| `POST` | `/v1/register` | Register a new user account | Optional |
| `POST` | `/v1/login` | Authenticate and receive a JWT token | No |

---

### Users

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/users` | Create a STAFF user account | OWNER / ROOT |
| `POST` | `/v1/users/owners` | Create an OWNER user account | ROOT only |
| `GET` | `/v1/users` | List users (filtered by role/status) | OWNER / ROOT |
| `GET` | `/v1/users/{id}` | Get a specific user | OWNER / ROOT |
| `PATCH` | `/v1/users/{id}` | Update own profile (requires current password) | Self only |
| `PATCH` | `/v1/users/admin/update/{id}` | Admin update of any user | OWNER / ROOT |
| `DELETE` | `/v1/users/{id}` | Deactivate a user account | OWNER / ROOT |

---

### Organizations

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/organizations` | Create an organization | ROOT only |
| `GET` | `/v1/organizations/{id}` | Get organization details | OWNER / ROOT |
| `PATCH` | `/v1/organizations/{id}` | Update organization details | OWNER / ROOT |
| `GET` | `/v1/organizations/{id}/settings` | Get organization settings (including waitlist settings) | OWNER / ROOT |
| `PATCH` | `/v1/organizations/{id}/settings` | Update organization settings (including waitlist settings) | OWNER / ROOT |

Waitlist settings accepted by `PATCH /v1/organizations/{id}/settings`:

| Field | Allowed range | Default |
|---|---|---|
| `waitlist_max_attempts` | 1 to 3 | 3 |
| `waitlist_offer_minutes` | 10 to 15 | 13 |
| `waitlist_cooldown_minutes` | 1 to 3 | 2 |

Values outside the range are rejected with a validation error (`422`).

---

### Professionals

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/professionals` | Create a professional | OWNER / ROOT |
| `GET` | `/v1/professionals` | List professionals in an organization | OWNER / ROOT |
| `GET` | `/v1/professionals/all` | List all professionals across all orgs | ROOT only |
| `GET` | `/v1/professionals/{id}` | Get public professional info | Public |
| `PATCH` | `/v1/professionals/{id}` | Update a professional | OWNER / ROOT |
| `DELETE` | `/v1/professionals/{id}` | Deactivate a professional | OWNER / ROOT |

**Working Hours**

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/professionals/{id}/working-hours` | Add a working hours entry | OWNER / ROOT |
| `GET` | `/v1/professionals/{professional_id}/working-hours` | List working hours | Public |
| `PATCH` | `/v1/professionals/{professional_id}/working-hours/{id}` | Update a working hours entry | OWNER / ROOT |

**Blackouts**

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/professionals/{id}/blackouts` | Create a blackout request (status `PENDING`; changes no waitlist entry) | Professional (self) |
| `GET` | `/v1/professionals/{id}/blackouts` | List blackouts for a professional | OWNER / ROOT |
| `GET` | `/v1/professionals/blackouts/{id}` | Get a specific blackout | OWNER / ROOT |
| `POST` | `/v1/blackouts/{id}/approve` | Approve a blackout. Accepted blackouts cancel the waitlist entries in their window (see [Waitlist](#waitlist)) | OWNER / ROOT |
| `POST` | `/v1/blackouts/{id}/reject` | Reject a blackout | OWNER / ROOT |

Only `PENDING` blackouts can be approved or rejected. Approving an already approved or rejected blackout returns `409`, except that a repeated approval of an accepted blackout returns `200` without creating new audit records.

**Professional–Procedure Assignments**

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/professionals/{id}/procedures` | Assign a procedure to a professional | OWNER / ROOT |
| `GET` | `/v1/professionals/{id}/procedures` | List procedures assigned to a professional | OWNER / ROOT |
| `PATCH` | `/v1/professionals/{id}/procedures/{procedure_id}` | Update assignment (toggle active) | OWNER / ROOT |

---

### Procedures

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/procedures` | Create a procedure | OWNER / ROOT |
| `GET` | `/v1/procedures` | List procedures in an organization | Public |
| `GET` | `/v1/procedures/{id}` | Get a specific procedure | Public |
| `PATCH` | `/v1/procedures/{id}` | Update a procedure | OWNER / ROOT |
| `DELETE` | `/v1/procedures/{id}` | Deactivate a procedure | OWNER / ROOT |

---

### Customers

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/customers` | Create a customer | OWNER / STAFF / ROOT |
| `GET` | `/v1/customers` | List customers in an organization | OWNER / STAFF / ROOT |
| `GET` | `/v1/customers/{id}` | Get a specific customer | OWNER / STAFF / ROOT |
| `PATCH` | `/v1/customers/{id}` | Update customer information | OWNER / STAFF / ROOT |
| `DELETE` | `/v1/customers/{id}` | Deactivate a customer | OWNER / ROOT |

---

### Availability

| Method | Endpoint | Description | Auth Required |
|---|---|---|---|
| `GET` | `/v1/availability` | Get available booking slots for a given date | No |

Query parameters: `organization_id`, `professional_id`, `procedure_id`, `date`

---

### Appointments

| Method | Endpoint | Description | Access |
|---|---|---|---|
| `POST` | `/v1/appointments` | Book an appointment | OWNER / STAFF / ROOT |
| `GET` | `/v1/appointments` | List appointments with filters | OWNER / STAFF / ROOT |
| `GET` | `/v1/appointments/{id}` | Get a specific appointment | OWNER / STAFF / ROOT |
| `PATCH` | `/v1/appointments/{id}` | Update an appointment | OWNER / STAFF / ROOT |
| `DELETE` | `/v1/appointments/{id}` | Cancel an appointment. If the slot has a waitlist, the next eligible customer receives an offer in the same transaction | OWNER / STAFF / ROOT |

#### Appointment error responses

Requests that change the schedule take a Redis slot lock and then lock the database rows (see [Concurrency](#concurrency)). When the slot is busy, the request fails at once instead of waiting.

| Code | HTTP | Route | When |
|---|---|---|---|
| `Slot is currently being updated. Please try again.` | `409` | `POST`, `PATCH`, `DELETE` | Another request holds the slot lock. `POST` uses `Slot no longer available. Please try again.` for the same case |
| `This time slot is currently unavailable due to a concurrent update. Please try again.` | `409` | `POST`, `PATCH`, `DELETE` | MySQL reported a duplicate active slot (1062), a lock wait timeout (1205), or a deadlock (1213) |
| `This time slot is reserved for the waitlist.` | `409` | `POST`, `PATCH` | The slot has an active waitlist offer or a waiting queue |
| `Selected time is not available.` | `409` | `POST`, `PATCH` | The slot is not in the professional's availability (for example, it is already booked) |
| `Cannot reopen a COMPLETED appointment.` | `409` | `PATCH` | A completed appointment was asked to change to a status that would reopen it |
| `Professional or procedure does not belong to the specified organization.` | `422` | `POST` | The professional or procedure belongs to another organization |
| `The appointment date must be from today onwards.` | `422` | `POST`, `PATCH` | The requested date is in the past |
| Other business rule violations | `422` | `POST`, `PATCH` | Raised by the service as a `ValueError`, for example when the professional does not offer the procedure or the time is outside working hours |
| `No fields to update.` | `422` | `PATCH` | The request changed nothing |
| `Cannot cancel appointment less than N hours before the scheduled time.` | `422` | `DELETE` | The cancellation buffer of the organization has not been reached |

Direct booking (`POST /v1/appointments`) checks the waitlist inside the locked section. A slot with an active offer or waiting customers returns `409`.

---

### Waitlist

The waitlist lets staff queue a customer for a time slot that is already booked. When the booking is cancelled, the first eligible customer in the queue receives an **offer** for that slot. Staff confirm the offer by phone and register it in the system. Customers do not log in and do not receive automatic notifications.

All waitlist routes are operated only by `OWNER` and `STAFF` users of the organization. `ROOT` receives `403` on these routes.

| Method | Endpoint | Description | Success | Rate limit |
|---|---|---|---|---|
| `POST` | `/v1/waitlist` | Add a customer to the queue for a professional and start time | `201` | 30/min |
| `POST` | `/v1/waitlist/{id}/remove` | Remove an `IN_QUEUE` entry (reason `REMOVED_BY_ORGANIZATION`) | `200` | 30/min |
| `POST` | `/v1/waitlist/{id}/open` | Mark an active offer as viewed (sets `viewed_at` on the first open only) | `200` | 60/min |
| `POST` | `/v1/waitlist/{id}/decline` | Decline an active offer on behalf of the customer. Counts as an attempt | `200` | 30/min |
| `POST` | `/v1/waitlist/{id}/confirm` | Confirm an active offer and create the appointment | `201` (`200` on repeat) | 30/min |
| `POST` | `/v1/waitlist/{id}/notify` | Mark a closed or cancelled entry as notified (idempotent) | `200` | 60/min |
| `GET` | `/v1/waitlist/offers` | List active offers (`expires_at` in the future), with `seconds_remaining` | `200` | 60/min |
| `GET` | `/v1/waitlist/queues` | List open queues, with each customer's `position` and `in_cooldown` | `200` | 60/min |
| `GET` | `/v1/waitlist/notices` | List closed or cancelled entries not yet notified (paginated) | `200` | 60/min |

**Request body: `POST /v1/waitlist`**

```json
{
  "professional_id": 1,
  "customer_id": 2,
  "start_at": "2026-12-25T10:00:00-03:00"
}
```

`start_at` must include a timezone offset. Naive datetimes are rejected with `422`.

**Request body: `POST /v1/waitlist/{id}/confirm`**

```json
{
  "procedure_id": 3,
  "notes": "Confirmed by phone"
}
```

The procedure is checked before the offer: it must exist (`404`), belong to the organization (`403`), and be active (`422`). The appointment duration comes from the procedure.

**Query parameters**

- `GET /v1/waitlist/offers` and `GET /v1/waitlist/queues`: `professional_id` (optional).
- `GET /v1/waitlist/notices`: `limit` (1 to 100, default 50) and `offset` (default 0). The response is `{"items": [...], "total": int, "limit": int, "offset": int}`. Items are ordered by `id`.

**Confirmation responses**

- `201`: the offer was confirmed and an appointment was created. The response contains `entry` and `appointment`.
- `200`: the same offer was already confirmed and its appointment is still active. No new appointment is created.
- `422` (`CONFIRM_ENTRY_NOT_OFFERED`): the appointment of an already confirmed offer was later cancelled.

#### Waitlist error responses

| Code | HTTP | When |
|---|---|---|
| `SLOT_CANCELLED` | `422` | The schedule was cancelled (blackout approved). Message: `Appointment cancelled.` |
| `SLOT_IS_FREE` | `422` | Attempt to queue a customer for a slot that is available. Book it directly instead |
| `CUSTOMER_ALREADY_BOOKED` | `409` | The customer already has an active appointment at that time |
| `DUPLICATE_ACTIVE_ENTRY` | `409` | The customer already has an `IN_QUEUE` or `OFFERED` entry for that slot |
| `ENTRY_CURRENTLY_OFFERED` | `422` | Removal attempted on an `OFFERED` entry. Decline the offer first |
| `ENTRY_NOT_IN_QUEUE` | `409` | Removal attempted on an entry that is no longer in the queue |
| `ENTRY_NOT_OFFERED` | `409` | `open` or `decline` on an entry that has no active offer |
| `OFFER_EXPIRED` | `409` | `open` or `decline` after the offer expired |
| `CONFIRM_ENTRY_NOT_OFFERED` | `422` | `confirm` on an entry that has no active offer |
| `CONFIRM_OFFER_EXPIRED` | `422` | `confirm` after the offer expired |
| `SLOT_ALREADY_BOOKED` | `409` | `confirm` while another appointment already occupies the slot |
| `ENTRY_NOT_NOTIFIABLE` | `409` | `notify` on an entry that is not closed or cancelled with a notifiable reason |

Other responses: `404` when the entry does not exist or belongs to another organization; `403` for `ROOT` and for users of another organization's professional or customer; `422` for an inactive professional or customer.

Note the intentional difference: `open` and `decline` return `409` when the entry is not offered, while `confirm` returns `422`.

---

### Statistics *(ROOT only)*

All statistics routes are prefixed with `/v1/root` and results are cached in Redis.

| Method | Endpoint | Description | Cache TTL |
|---|---|---|---|
| `GET` | `/v1/root/statistics/appointments/global` | Appointment metrics across all organizations | 5 min |
| `GET` | `/v1/root/statistics/revenue/global` | Revenue metrics across all organizations | 10 min |
| `GET` | `/v1/root/statistics/customers/global` | Customer metrics across all organizations | 15 min |
| `GET` | `/v1/root/statistics/appointments/{organization_id}` | Appointment metrics for one organization | 5 min |
| `GET` | `/v1/root/statistics/revenue/{organization_id}` | Revenue metrics for one organization | 10 min |
| `GET` | `/v1/root/statistics/customers/{organization_id}` | Customer metrics for one organization | 15 min |

Query parameters: `start_date`, `end_date` (all); `group_by=week\|month\|year` (revenue only)

---

### Reports *(ROOT only)*

All report routes are prefixed with `/v1/root` and return a streaming `application/pdf` or `text/csv` file.

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/v1/root/reports/appointments/global` | Download global appointments report |
| `GET` | `/v1/root/reports/revenue/global` | Download global revenue report |
| `GET` | `/v1/root/reports/customers/global` | Download global customers report |

Query parameters: `format=pdf\|csv`, `start_date`, `end_date`, `professional_id`, `customer_id` (appointments/customers), `group_by` (revenue)

---

## Waitlist

This section describes the rules the waitlist follows. The API reference is in [Waitlist routes](#waitlist).

### Concepts

- **One queue per exact slot.** Each professional and start time has its own queue.
- **Position** is the order of `joined_at`. A customer who declines, or whose offer expires without being cancelled, returns to the queue with a new `joined_at` and goes to the end.
- **Eligible entry:** status `IN_QUEUE`, no active offer on the slot, and `next_offer_at` in the past or empty.
- **Active offer:** status `OFFERED` with `expires_at` in the future.
- **Source of truth:** MySQL. Redis is used for the appointment lock and as the Celery broker. Queue state does not depend on Redis.

### Slot states

| State | Meaning |
|---|---|
| FREE | No eligible or cooling-down entry in the queue. |
| BLOCKED | At least one entry is eligible or cooling down, and there is no active offer. |
| OFFERED | An active offer exists for the slot. |
| CONFIRMED | A real appointment exists. |
| CANCELLED | The professional's schedule was cancelled for that time. |

Precedence when several conditions apply: CANCELLED > CONFIRMED > OFFERED > BLOCKED > FREE.

### Entry statuses

| Status | Meaning | Leaves the queue? |
|---|---|---|
| `IN_QUEUE` | Waiting for its turn. | No |
| `OFFERED` | Received an offer that is still within its deadline. | No |
| `CONFIRMED` | The offer was confirmed and became an appointment. | Yes |
| `CLOSED` | The slot was booked by another customer. | Yes |
| `CANCELLED` | The schedule was cancelled, the entry was removed, or a limit was reached. | Yes |

Exit reasons (`exit_reason`): `CONFIRMED`, `SLOT_BOOKED`, `SCHEDULE_CANCELLED`, `REMOVED_BY_ORGANIZATION`, `MAX_ATTEMPTS_REACHED`, `MAX_UNVIEWED_REACHED`.

Entries that leave the queue are kept in the database for history. They are never physically deleted.

### Configuration

Each organization sets three values (see [Organizations](#organizations)):

| Setting | Meaning | Allowed | Default |
|---|---|---|---|
| `waitlist_max_attempts` | Attempts (viewed offers that expired or were declined) or unseen expirations before the entry leaves the queue | 1 to 3 | 3 |
| `waitlist_offer_minutes` | How long an offer stays active | 10 to 15 | 13 |
| `waitlist_cooldown_minutes` | Wait after an expired or declined offer before the entry can be offered again | 1 to 3 | 2 |

With the default values, the worst case for one entry that is offered, expires, and returns three times is about 43 minutes of blocking: three offers of 13 minutes and two cooldowns of 2 minutes between them.

### Joining the queue

Owners and staff can add a customer when all of these are true:
- the customer has no appointment at that time;
- the slot is not cancelled;
- the customer has no `IN_QUEUE` or `OFFERED` entry for that slot.

A new entry starts as `IN_QUEUE`, with `attempts` = 0 and `unseen_expirations` = 0. A customer can only join a slot that is blocked or offered. A free slot is rejected with `SLOT_IS_FREE`; the customer should be booked directly.

### When an appointment is cancelled

When `DELETE /v1/appointments/{id}` succeeds, in the same transaction:
1. The first eligible entry, in `joined_at` order, is found. Entries in cooldown are skipped.
2. If it exists, it becomes `OFFERED`, with `expires_at` = now + `waitlist_offer_minutes`, and `viewed_at` is cleared.
3. If no entry is eligible, the slot stays BLOCKED while entries are cooling down, and becomes FREE otherwise.

No offer is made while the slot still has an active appointment or an accepted blackout.

### Opening, declining, and confirming an offer

- **Open** (`/open`): records `viewed_at` on the first open. Later opens keep the first timestamp. Opening an expired offer returns `409`.
- **Decline** (`/decline`): always counts as an attempt, even if the offer was never opened, because the customer answered. The entry follows the same rules as an expired viewed offer: it returns to the end of the queue after the cooldown, or leaves the queue when it reaches `waitlist_max_attempts`. If it returns to the queue, the slot is offered to the next eligible entry in the same transaction.
- **Confirm** (`/confirm`): creates the appointment and marks the entry `CONFIRMED`. All other `IN_QUEUE` and `OFFERED` entries for the slot become `CLOSED` with `SLOT_BOOKED`. Confirmation fails if the offer expired, was cancelled by a schedule cancellation, or the slot already has an appointment.

### Blackouts and schedule cancellation

When a professional's blackout is **approved**, in the same transaction the waitlist entries that start inside the blackout window (`start_at >= window start` and `start_at < window end`) and are `IN_QUEUE` or `OFFERED` become `CANCELLED` with `SCHEDULE_CANCELLED`. The window is half-open, so an entry that starts exactly at the end of the window is not affected.

Blackouts created by professionals stay `PENDING` and do not change the queue until an owner approves them. Rejecting a blackout does not reopen entries that were already cancelled.

### Expiration task

Offers expire through a periodic Celery task that runs every minute:

- **Scheduler (`beat`)** enqueues `expire_overdue_offers_task`. It only schedules the task.
- **Worker (`worker`)** runs the task from the `waitlist` queue.
- Each candidate offer (`OFFERED` with `expires_at` <= now) is processed in its own transaction. The professional row is locked first, the entry is re-read with `FOR UPDATE`, and the expiration is applied only if the entry is still expired.
- When an offer expires, the next eligible entry in the same slot receives an offer in the same transaction.
- The task is idempotent: running it twice does not change the result of the second run.

### Concurrency

Every state change uses a conditional `UPDATE` on the expected state, so only one concurrent operation can change a row. Transactions lock the professional row before the slot's waitlist rows, in a fixed order, which avoids deadlocks. Concurrent confirmation and expiration, and concurrent cancellation and decline, have been tested to leave at most one active offer per slot.

### Audit log

Every action that changes the queue is recorded in `audit_logs` with `entity_type` = `WAITLIST_ENTRY`, except as noted:

| Action | Recorded when | Actor |
|---|---|---|
| `CREATE` | An entry joins the queue | Staff user |
| `REMOVE` | An entry is removed by the organization | Staff user |
| `DECLINE` | An offer is declined | Staff user |
| `OFFER` | An offer is made after a decline (`trigger` = `offer_declined`), after a cancellation (`trigger` = `appointment_canceled`), or after an expiration (`trigger` = `offer_expired`) | Staff user, or NULL for expirations |
| `CONFIRM` | An offer is confirmed | Staff user |
| `CREATE` (`APPOINTMENT`) | The appointment created by a confirmation | Staff user |
| `CANCEL` | An entry is cancelled by a schedule cancellation (`trigger` = `schedule_cancelled`) | Staff user who approved the blackout |
| `EXPIRE` | An offer expires by the scheduled task (`metadata.source` = `system`) | NULL (system) |

Not recorded: `open` (viewing an offer) and `notify` (marking a notice as sent).

Audit records are written in the route after the service transaction commits, following the project convention. Expiration records are written by the task inside the same transaction as the change.

### Customer notices

When an entry is closed or cancelled for a reason that the customer should hear about (`SLOT_BOOKED`, `SCHEDULE_CANCELLED`, `MAX_ATTEMPTS_REACHED`, `MAX_UNVIEWED_REACHED`), it appears in `GET /v1/waitlist/notices` until staff call `POST /v1/waitlist/{id}/notify`. Entries removed by the organization or confirmed do not appear. Marking an entry as notified is idempotent: a second call keeps the original `notified_at`.

### Limitations

- The system does not send messages. Staff contact customers by phone and use the routes above to record what happened.
- Customer notifications are not automatic, so `notified_at` only records what staff reported.

---

## Concurrency

Changes to the same professional's schedule are serialized in layers. Each layer catches a different kind of race, and a request that loses at any layer gets a `409` instead of a corrupted schedule.

### Slot key and database constraint

- The Redis key for a slot is `lock:slot:{professional_id}:{utc_epoch_seconds}`. The API normalizes `start_at` to UTC and drops microseconds, and that same value is used for the key, the insert and the response.
- `active_slot` is `start_at` for `SCHEDULED` and `COMPLETED` rows and `NULL` otherwise. `UNIQUE (professional_id, active_slot)` makes a second active booking in the same slot fail with MySQL error 1062.
- `CANCELLED` and `NO_SHOW` rows do not occupy a slot, so any number of them can exist for the same time.

### Locking order

1. **Redis slot lock.** Acquired with `SET ... NX EX 8` and a per-request UUID token. It is released by a Lua script that deletes the key only when the token matches, so a slow request cannot release a lock that another request now holds. If the lock is already held, the request returns `409` immediately.
2. **Transaction.** Opened after the Redis lock is acquired.
3. **Professional rows.** Locked with `SELECT ... FOR UPDATE` in ascending `id` order. Reschedules that move between two professionals lock both rows in that order.
4. **Appointment and waitlist rows.** Locked with `FOR UPDATE` where the operation changes them. Status is checked again after the lock.
5. **COMMIT, then release.** The Redis lock is released after the commit, and the availability cache is invalidated.

A reschedule locks the origin and the destination slot in a fixed order. If the second lock fails, the first one is released before the response is sent.

### Lock wait timeout

Each database connection sets `innodb_lock_wait_timeout = 2` seconds when it is opened. This applies to the API engine and to the worker engines. MySQL's default of 50 seconds would be longer than the Redis lock TTL and the cache polling timeout. A lock wait that times out returns `409` (error 1205). The statistics and report engines are read-only and do not set this value.

### Error translation

MySQL errors 1062 (duplicate entry), 1205 (lock wait timeout) and 1213 (deadlock) are translated into `409 Conflict` with the message `This time slot is currently unavailable due to a concurrent update. Please try again.`. The route layer never returns these as `500`.

### Outbox and sweeper

Events such as "slot released" are written in the same transaction as the change that produced them, so an event exists only if the change was committed.

- **Statuses:** `PENDING`, `PROCESSING`, `PROCESSED`, `FAILED`.
- **Delivery:** the `process_outbox_event` task runs on the `outbox` queue with Celery's automatic retries turned off. A worker claims an event with a conditional `UPDATE`, which also increments `retry_count`. Only one worker can claim a given attempt.
- **Retries:** a failed attempt returns the event to `PENDING` with a backoff of 10, 30, 90 and then 270 seconds. After the fifth attempt the event becomes `FAILED` and a structured log entry is written.
- **Sweeper:** runs every 30 seconds. It dispatches `PENDING` events whose `next_attempt_at` is at least 25 seconds in the past, and it pushes `next_attempt_at` forward by 60 seconds when it dispatches one, so the same event is not queued again on every cycle. It also returns `PROCESSING` events that have not changed for more than 120 seconds to `PENDING`, without incrementing `retry_count`.
- **Idempotency:** handlers reread the current state before acting, so running the same event twice has no extra effect.

The retry limit and the backoff values are constants in `outbox_service.py` (`OUTBOX_MAX_RETRIES`, `OUTBOX_BACKOFF_SECONDS`). They are not environment variables. The worker must consume the `outbox` queue (`-Q waitlist,outbox`).

### Timing constants

| Constant | Value | Purpose |
|---|---|---|
| Slot lock TTL | 8 seconds | Expiry of a slot lock if its holder dies |
| `innodb_lock_wait_timeout` | 2 seconds | Maximum wait for a row lock |
| Availability cache TTL | 5 seconds | Safety net behind explicit invalidation |
| Cache mutex TTL | 30 seconds | Expiry of a repopulation lock |
| Cache polling timeout | 25 seconds | How long a waiting request polls before returning `503` |
| `Retry-After` on cache `503` | 45 seconds | Value sent with the `503` response |

Batch recurrence is not part of this release. Its building block, `create_slot_atomically`, is in place and reused by the single-appointment route.

---

## Architecture

### How Routes Handle HTTP Errors

Routes are intentionally thin. They validate authorization, check for the existence of resources, and delegate all business logic to the service layer. HTTP errors are raised using FastAPI's `HTTPException` with explicit status codes:

```python
# Resource not found
if not resource:
    raise HTTPException(status_code=404, detail="Resource not found.")

# Unauthorized access
if not await check_access(user_id, org_id):
    raise HTTPException(status_code=403, detail="You aren't allowed to perform this action.")

# Business rule violation (from service layer)
try:
    result = await some_service(...)
except ValueError as e:
    raise HTTPException(status_code=409, detail=str(e))
```

Business rule violations (e.g., double-booking, cancellation policy violations) are raised as `ValueError` inside services and caught in the route, converted to `409 Conflict` or `422 Unprocessable Entity` as appropriate. This keeps HTTP concerns in the route layer and business logic in the service layer.

The waitlist uses a more explicit form: its rules raise `WaitlistRuleError` with a code, and the route maps each code to a status through `WAITLIST_ERROR_STATUS_MAP`. A code that has no mapping raises an error (`500`), so a new rule cannot silently return the wrong status.

---

### What Services Do

Services are the core of the application. They contain all database queries and business rules. They are fully decoupled from HTTP — they raise `ValueError` for domain rule violations and return plain Python dicts or primitive values.

Examples of responsibilities:

- **`availability_service`** — Calculates open time slots for a professional on a given date, factoring in working hours, existing appointments, buffer time, and blackout periods.
- **`appointment_service`** — Acquires a Redis distributed lock before checking availability, preventing race conditions when two requests target the same slot simultaneously.
- **`audit_service`** — Records every state mutation to `audit_logs`, including actor identity, old and new values, and the requesting IP address.
- **`permission_service`** — Provides reusable helpers (`is_root`, `is_owner`) consumed by routes to enforce RBAC.
- **`cache_service`** — Redis caching layer. Provides a `@cached(ttl)` decorator with stampede mutex protection (`lock:cache:*`), 25-second polling (`503 Retry-After: 45` on timeout), manual `get_cached` / `set_cached` / `delete_cached` helpers, `invalidate_pattern`, and `invalidate_availability_cache()` for post-commit storefront invalidation. Includes a custom JSON serializer that handles `datetime`, `Decimal`, pandas `DataFrame` and `Series` objects.
- **`slot_lock`** — Token-owned distributed Redis slot locks (`acquire` / `release`) using `SET NX EX 8` with per-request UUID tokens and atomic Lua-script deletion to prevent cross-request lock release.
- **`waitlist_rules`** — Pure functions (no database access) that decide queue outcomes: next eligible entry, expiration and decline results, slot state, entry validation, and offer confirmation. They are tested without a database.
- **`waitlist_service`** — Runs the waitlist transactions: joining, removing, offering, opening, declining, confirming, expiring, and cancelling entries for a schedule window. Each transaction locks the professional row first.

---

### What Pydantic Schemas Do

All schemas live in [`app/api/v1/schemas/schemas.py`](app/api/v1/schemas/schemas.py). They serve three purposes:

**1. Request validation** — FastAPI automatically validates incoming request bodies against the schema before the route handler runs. Invalid payloads return `422 Unprocessable Entity` with structured error details.

**2. Business rule validation** — Schemas use `@model_validator` to enforce cross-field rules that cannot be expressed as simple field constraints:

```python
class OrganizationBase(BaseModel):
    min_work_time: time
    max_work_time: time

    @model_validator(mode="after")
    def validate_work_time(self) -> "OrganizationBase":
        if self.min_work_time >= self.max_work_time:
            raise ValueError("min_work_time must be before max_work_time.")
        return self
```

**3. Response serialization** — `*Response` schemas with `model_config = ConfigDict(from_attributes=True)` map SQLAlchemy row results directly to structured JSON responses, preventing accidental exposure of sensitive fields like `password_hash`.

Each entity follows the pattern:
- `*Base` — shared fields
- `*Create` — fields required for creation
- `*Update` — all fields optional (partial update / PATCH)
- `*Response` — fields returned to the client (includes `id`, timestamps)

---

### Role-Based Access Control (RBAC)

Booking Engine implements a three-tier role system designed for multi-tenant SaaS operations:

#### ROOT
- **Scope**: Global, no organization
- **Responsibilities**:
  - Create and manage Organizations
  - Create OWNER accounts (the only user who can do this)
  - Change organization settings, including waitlist settings
  - Emergency access and system-level administration
- **Usage**: Typically one ROOT account per deployment; used only for initial setup and critical operations
- **Security**: ROOT has unrestricted access—handle credentials carefully in production
- **Limits**: ROOT cannot operate the waitlist (`403`)

#### OWNER
- **Scope**: Single organization
- **Responsibilities**:
  - Manage Staff accounts within the organization
  - Configure organization settings (operating weekdays, cancellation buffer, waitlist settings)
  - Approve or reject blackouts (staff availability blocks)
  - Operate the waitlist: add, remove, open, decline, confirm, notify
  - View all appointments, customers, and professionals within the organization
  - Perform administrative tasks (create/update/delete procedures, professionals, customers)
- **Usage**: One per organization; typically the business administrator
- **Permissions**: Cannot create other Organizations or OWNER accounts

#### STAFF
- **Scope**: Single organization, assigned professional profile
- **Responsibilities**:
  - View own appointments and schedule
  - Create blackouts (pending Owner approval)
  - View customers who have booked with them
  - Operate the waitlist: add, remove, open, decline, confirm, notify
- **Usage**: One per professional (e.g., therapist, stylist, consultant)
- **Permissions**: Limited to own professional data; cannot create other Staff accounts or manage organization-wide settings

---

### Professional Buffer Time

Applies a configurable buffer time (`buffer_time_minutes`) to manage setup/teardown between appointments:

#### How Buffer Works

1. **Appointment Duration**: The procedure itself (e.g., 60-minute massage)
2. **Buffer Application**: After the appointment `end_at`, add buffer time
3. **Slot Calculation**: When checking availability for a new appointment:
   - Required duration = procedure duration + professional buffer
   - Example: 60-minute procedure + 15-minute buffer = 75-minute slot needed

#### Example Timeline

- Professional: Dr. Silva (buffer_time_minutes = 15)
- Procedure: Consultation (30 minutes)

- Appointment 1:

- Start: 10:00 | End: 10:30
- Blocked until: 10:45 (end + buffer)

- Available from: 10:45

- Next appointment can be scheduled at: 10:45 (the system checks 10:45 + 30min = 11:15 fits)


#### Why Buffer Matters

- **Setup time**: Cleaning, preparing materials, reviewing notes
- **Transition time**: Moving between clients, mental reset
- **Prevents back-to-back exhaustion**: Staff has breathing room
- **Reduces no-shows**: Realistic scheduling improves reliability

---

### Idempotency Keys

Ensures safe retries for critical write operations. The `Idempotent-Key` header (UUID v4) must be included in POST and PATCH requests to prevent duplicate records.

**Critical routes** requiring idempotency:
- `POST /v1/appointments`
- `POST /v1/customers`
- `POST /v1/professionals/{id}/blackouts`
- `POST /v1/professionals/{id}/procedures`
- `POST /v1/waitlist`
- `POST /v1/waitlist/{id}/remove`
- `POST /v1/waitlist/{id}/open`
- `POST /v1/waitlist/{id}/decline`
- `POST /v1/waitlist/{id}/confirm`
- `POST /v1/waitlist/{id}/notify`
- `PATCH /v1/appointments/{id}`
- `PATCH /v1/customers/{id}`
- `PATCH /v1/organizations/{id}/settings`

**Example usage**:

```bash
curl -X POST http://localhost:8000/v1/appointments \
  -H "Authorization: Bearer <token>" \
  -H "Idempotent-Key: 550e8400-e29b-41d4-a716-446655440000" \
  -H "Content-Type: application/json" \
  -d '{
    "professional_id": 1,
    "customer_id": 2,
    "procedure_id": 3,
    "start_at": "2025-01-15T10:00:00Z"
  }'
```

**Implementation**:
- Middleware captures request body, extracts `Idempotent-Key`, and checks Redis cache
- Cache key format: `idempotency:{org_id}:{idempotency_key}`
- TTL: 5 minutes (300 seconds)
- Returns cached response if key exists; stores full response (success or error) after first execution
- Non-critical routes ignore missing headers; critical routes return `400 Bad Request`

---

### Redis Cache Management

Multi-tier caching strategy with smart invalidation to reduce database load while maintaining data freshness.

**Tiered TTL strategy**:

| Data Type | TTL | Use Case |
|-----------|-----|----------|
| Appointments, Availability, Blackouts | 5 seconds | Real-time data |
| Customers, Professionals, Users | 3 minutes | Moderate change frequency |
| Procedures, Org Settings | 30 minutes | Stable configuration |

**Cache key patterns**:
- `cache:booking_availability:*` (storefront availability, `GET /v1/availability`)
- `cache:list_appointments:*` (appointment listings)
- `cache:{function_name}:*` for the other cached routes, each with its own TTL
- `lock:cache:{cache_key}` (repopulation mutex, kept apart from `cache:*` so invalidation does not remove it)

**Invalidation** (automatic, after the database COMMIT): every write that changes availability calls `invalidate_availability_cache()`, which removes `cache:booking_availability:*` and `cache:list_appointments:*`. This covers appointment creation, rescheduling and cancellation; waitlist offers, declines, expirations and confirmations; blackout approval and edits; working hours; buffer time; professional status; and procedure changes.

The 5-second TTL of the availability cache is a safety net. A read that started before a commit can store older data after the invalidation, and that data expires within 5 seconds. Final availability checks inside a booking never read the cache.

When a cached value is being repopulated, other requests for the same key wait on the mutex and poll for up to 25 seconds. If the value is still missing, they receive `503` with `Retry-After: 45`.

**Cache configuration** (`.env`):

```env
# Cache TTL in seconds (default: 1800)
CACHE_DEFAULT_TTL=1800

# Redis connection (the API reads `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, and `REDIS_PASSWORD`)
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0
REDIS_PASSWORD=your_redis_password
```

**Cached endpoints** use `@cached(ttl=...)` decorator on GET routes:

```python
@router.get("/v1/organizations/{org_id}/appointments")
@cached(ttl=300)  # 5 minutes
async def list_appointments(org_id: int, ...):
    ...
```

**Custom JSON serializer** supports:
- `datetime`, `date` objects
- pandas `Timestamp`, `Decimal`, `DataFrame`, `Series`
- Automatic conversion during cache write/read

> The report routes (`routes/root/reports.py` at the root level and `organizations.py` at the organization level) use manual caching with `set-cached` instead of the decorator.

---

### Statistics & Analytics Endpoints

Real-time metrics aggregation for appointments, revenue, and customers with flexible date-range filtering.

**Available metrics**:

| Metric | Scope | Dimensions |
|--------|-------|-----------|
| Appointments | Org / Global | total, completed, cancelled, no_show, rates |
| Revenue | Org / Global | estimated (all), concrete (completed), grouped by week/month/year |
| Customers | Org / Global | unique per professional, engaged, inactive, rates |

**Routes**:

```
# Organization-level
GET /v1/organizations/{org_id}/statistics/appointments?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD
GET /v1/organizations/{org_id}/statistics/revenue?start_date&end_date&group_by=week|month|year
GET /v1/organizations/{org_id}/statistics/customers?start_date&end_date

# Global (ROOT-only)
GET /root/statistics/appointments/global?start_date&end_date
GET /root/statistics/revenue/global?start_date&end_date&group_by
GET /root/statistics/customers/global?start_date&end_date
GET /root/statistics/appointments/{organization_id}
GET /root/statistics/revenue/{organization_id}
GET /root/statistics/customers/{organization_id}
```

**Default periods** (if not specified):
- Appointments, Customers: last 30 days
- Revenue: week=7 days, month=30 days, year=365 days

**Rate limiting**: 5 requests/minute per user

**Cache TTL**: 5 minutes (appointments), 10 minutes (revenue), 15 minutes (customers)

**Example request**:

```bash
curl -X GET "http://localhost:8000/v1/organizations/1/statistics/revenue?start_date=2025-01-01&end_date=2025-01-31&group_by=week" \
  -H "Authorization: Bearer <token>"
```

**Response structure**:

```json
{
  "period": {
    "start_date": "2025-01-01",
    "end_date": "2025-01-31"
  },
  "metrics": {
    "estimated_revenue": 5000.00,
    "concrete_revenue": 3200.50,
    "week_of_2025_01_01": 800.00,
    "week_of_2025_01_08": 950.50,
    ...
  }
}
```

---

### Advanced Reporting

PDF and CSV report generation with metadata, summary metrics, and optional detailed data export.

**Report types**:
- **Appointments**: total, completed, cancelled, no_show counts and rates
- **Revenue**: estimated vs concrete, groupable by week/month/year
- **Customers**: unique per professional, active/inactive, engagement rates

**Routes**:

```
# Organization-level
GET /v1/organizations/{org_id}/reports/appointments?format=pdf|csv&start_date&end_date&professional_id&customer_id
GET /v1/organizations/{org_id}/reports/revenue?format=pdf|csv&start_date&end_date&professional_id&group_by
GET /v1/organizations/{org_id}/reports/customers?format=pdf|csv&start_date&end_date&professional_id

# Global (ROOT-only)
GET /root/reports/appointments/global?format=pdf|csv&start_date&end_date&professional_id&customer_id
GET /root/reports/revenue/global?format=pdf|csv&start_date&end_date&professional_id&group_by
GET /root/reports/customers/global?format=pdf|csv&start_date&end_date&professional_id
```

**Report structure**:

1. **Metadata** (PDF + CSV header): title, generation timestamp, organization ID, period, applied filters
2. **Summary** (PDF + CSV): key metrics in human-readable format
3. **Detailed data** (CSV only): full dataset for further analysis

**Rate limiting**: 2 requests/minute (reports are compute-heavy)

**Cache TTL**: 5 minutes (data changes frequently)

**Example request**:

```bash
# PDF export
curl -X GET "http://localhost:8000/v1/organizations/1/reports/appointments?format=pdf&start_date=2025-01-01&end_date=2025-01-31" \
  -H "Authorization: Bearer <token>" \
  -o appointments_report.pdf

# CSV export with filters
curl -X GET "http://localhost:8000/root/reports/revenue/global?format=csv&start_date=2025-01-01&end_date=2025-01-31&professional_id=5&group_by=week" \
  -H "Authorization: Bearer <token>" \
  -o revenue_report.csv
```

**PDF content**:
- Metadata section with title, date, organization, period, and filters
- Summary metrics (readable format)
- No charts or data tables (avoid duplication with CSV)

**CSV content**:
- Metadata header (title, date, organization, period, filters)
- Summary section (metrics)
- Detailed data table (raw query results for analysis)

---

## Synchronous Pandas in an Async Environment

Booking Engine executes synchronous pandas operations within a FastAPI/asyncio environment using `asyncio.to_thread()`, which offloads CPU-bound work to a thread pool without blocking the event loop.

### Why synchronous pandas is necessary

pandas does not have native async support. `pd.read_sql()` is synchronous and would block the event loop if executed directly inside a coroutine, causing timeouts for other requests.

### Implementation

In `statistics_service.py`:

```python
import asyncio
from sqlalchemy import create_engine, text

# Dedicated synchronous engine for pandas
engine_sync = create_engine(
    DATABASE_URL.replace("+aiomysql", "+pymysql"),
    pool_size=5,
    max_overflow=10
)

async def _read_sql_sync(query: str, params: dict = None) -> pd.DataFrame:
    """Executes a synchronous SQL query in a thread pool and returns a DataFrame."""
    def sync_read():
        with engine_sync.begin() as conn:
            result = conn.execute(text(query), params or {})
            return pd.DataFrame(result.mappings())
    
    # to_thread() moves the function to a thread pool and returns an awaitable
    return await asyncio.to_thread(sync_read)

async def get_appointments_statistics(org_id: int | None, start_date, end_date) -> dict:
    """Service that utilizes synchronous pandas."""
    query = """
        SELECT status, COUNT(*) as count
        FROM appointments
        WHERE start_at BETWEEN :start AND :end
        {'AND organization_id = :org_id' if org_id else ''}
        GROUP BY status
    """
    
    # Executes pandas in a separate thread
    df = await _read_sql_sync(query, {
        'start': start_date,
        'end': end_date,
        'org_id': org_id
    })
    
    # Processes the DataFrame (also within thread pool)
    return {
        'total': len(df),
        'completed': int(df[df['status'] == 'COMPLETED']['count'].sum()),
        'cancelled': int(df[df['status'] == 'CANCELLED']['count'].sum()),
    }
```

### How it works

1. **Request arrives** → FastAPI route is async
2. **`await asyncio.to_thread(sync_read)` call** → task sends `sync_read()` to the thread pool
3. **Event loop remains free** → handles other incoming requests while the thread executes pandas
4. **Thread finishes** → returns the DataFrame, `await` unblocks and resumes processing
5. **Response sent** → data reaches the client

### Advantages

- Pandas uses NumPy (C bindings) — very fast in threads
- Event loop never blocks; 100 concurrent requests work smoothly
- No changes required to pandas code (uses standard `pd.read_sql()`)

### Limitations

- Small thread pool (`pool_size=5`) — too many heavy queries may stall processing
- In-memory Pandas — large DataFrames (>1GB) can cause Out Of Memory (OOM) errors
- No caching → every statistics request re-executes the entire query

---

### Data Retention & Compliance (GDPR/CCPA)

This project implements **soft-delete-only** architecture for data retention, prioritizing compliance and auditability:

#### Retention Strategy

- **Soft Delete Only**: Records marked `is_active=false` are never physically deleted from the database
- **Audit Trail Preserved**: All changes logged in `audit_logs` table indefinitely
- **Owner Control**: Owners can remove accounts (users, professionals) via soft delete without data destruction
- **Query Filtering**: GET endpoints exclude inactive records by default; explicit `is_active=false` query required to view deleted data
- **Waitlist entries**: they are kept after they leave the queue (`CLOSED` or `CANCELLED`), so the history of offers stays available

#### GDPR/CCPA Compliance

**Right to be Forgotten (GDPR Article 17)**
- Soft delete allows "logical deletion"—data is hidden from normal operations
- Audit logs document the deletion action itself
- Trade-off: Complete data destruction not supported; clients requiring absolute deletion must handle via extended data policies

**Data Minimization (GDPR Article 5)**
- `is_active` filtering reduces unnecessary data exposure
- Owners can query only relevant periods using date-range filters
- Audit logs capture only fields that changed, not full records

**Accountability (GDPR Article 5.2)**
- Every data modification tracked: actor, timestamp, old/new values, IP address
- Enables compliance reporting for data access/modification audits

**Data Subject Requests**
- When a customer requests data export, query all `is_active=true` records + audit logs for that subject
- Soft-deleted records can be included if retention policy requires it

#### Limitations & Trade-offs

| Aspect | Decision | Trade-off |
|--------|----------|-----------|
| **Hard Delete** | Not supported by design | Clients needing absolute destruction must implement separately |
| **Storage Growth** | Indefinite retention | Database grows over time; consider archival strategies for 5+ year-old data |
| **Right to Erasure** | Logical deletion only | Not true GDPR erasure |
| **Performance** | `is_active` indexed | Query overhead minimal; indexes optimize filtering |

#### Recommended Practices

1. **Data Export Process**: Query `is_active=true` records + related audit logs for compliance requests
2. **Retention Window**: Consider archiving audit logs older than 7 years to optimize storage
3. **Deletion Workflows**: Document approval process for soft-deletes in your data retention policy
4. **Legal Review**: If used in production, have a GDPR/CCPA counsel review soft-delete strategy for your region

---

### Key Design Decisions & Trade-offs

#### 1. Soft Delete vs. Hard Delete

**Decision**: Soft delete only (no hard delete)

**Rationale**:
- Preserves audit trail—critical for compliance and dispute resolution
- Enables account recovery without data loss
- Supports GDPR compliance (data minimization via filtering, not destruction)
- Simple implementation: single `is_active` flag vs. cascading deletes

**Trade-off**: Database grows indefinitely; clients cannot achieve true data erasure

---

#### 2. Multi-Tenant Architecture

**Decision**: Organization as root entity; all data scoped to organization

**Rationale**:
- Enables one deployment to serve multiple businesses
- Clear data isolation at query level
- Supports OWNER-driven configuration (operating hours, cancellation policy)

**Trade-off**: Requires careful authorization checks on every route; risk of data leakage if `organization_id` validation missed

---

#### 3. Operating Weekdays as Config (Not DB Persisted)

**Decision**: `operating_weekdays` stored in `organization_settings` table (JSON)

**Rationale**:
- Rarely changes (set once, stable for months/years)
- Centralized in settings table alongside other org preferences
- Validated at availability calculation time, not at booking time

**Trade-off**: Changes to operating hours may affect already-scheduled appointments; clients must handle migration logic

---

#### 4. Appointment Status Enum (No `is_active`)

**Decision**: Use `status ENUM('SCHEDULED', 'COMPLETED', 'CANCELLED', 'NO_SHOW')` instead of `is_active`

**Rationale**:
- Semantic clarity: status describes the appointment lifecycle, not presence
- Enables business logic (cancel vs. no-show are distinct)
- Better reporting: count by status, not just active/inactive

**Trade-off**: Soft deletes require a separate `is_active` flag for users/professionals; inconsistent with appointments

---

#### 5. Distributed Locking for Overbooking Prevention

**Decision**: Redis `SET nx ex` pattern; Redlock deemed overkill

**Rationale**:
- Single-server personal project; Redlock complexity not justified
- 8-second lock timeout with per-request UUID tokens and Lua script release
- Lock key includes professional ID + timestamp → granular per-slot

**Trade-off**: Not production-ready for multi-server deployments; upgrade to Redlock or database-level locks if scaling to HA

---

#### 6. Logging: Routes vs. Services

**Decision**: Application logs + audit logs both belong in routes, not services

**Rationale**:
- Generated IDs (appointment_id, user_id) available after operation completes
- Consistent log structure across all endpoints
- Services remain stateless and testable
- Separation of concerns: services handle business logic, routes handle observability

**Trade-off**: Duplicate logging code across routes; mitigate with shared logging utilities

Exception: the waitlist expiration task is not a route. It writes its audit records inside its own transaction, so the change and its record are committed together.

---

#### 7. Rate Limiting Strategy

**Decision**: Tiered rate limits by endpoint criticality (e.g. Auth: 5/min, Appointments: 20/min, Customers: 50/min)

**Rationale**:
- Brute-force protection on sensitive endpoints (login, organization creation)
- Prevents overbooking spam via appointment creation
- Balances security and usability

**Trade-off**: May frustrate legitimate bulk operations; no API key / quota system for power users

---

#### 8. Waitlist State in MySQL, Not Redis

**Decision**: Queue state lives in `waitlist_entries`. Redis is only the Celery broker and the appointment lock store.

**Rationale**:
- A Redis restart cannot lose queue positions or offers
- Conditional `UPDATE`s and row locks in MySQL give the same guarantees the rest of the booking flow uses
- Pure rules (`waitlist_rules.py`) are tested without a database

**Trade-off**: Each queue change needs a database transaction, and the expiration task has to run on a schedule (every minute), so an offer can stay active up to about one minute past its deadline.

---

#### 9. Decline Counts as an Attempt

**Decision**: When a customer declines an offer by phone, the decline counts as an attempt even if the offer was never opened.

**Rationale**:
- The customer gave an answer, so the entry should not wait for a timeout
- Keeps the rule simple: a viewed offer that ends without a confirmation is an attempt

---

## Troubleshooting

### `Connection refused` on startup

Ensure MySQL and Redis are running and reachable. In the local setup, verify the values in `.env` match your running services. In Docker, the `api` container waits for health checks to pass — check container logs with:

```bash
docker compose logs api
docker compose logs db
docker compose logs redis
```

---

### `422 Unprocessable Entity` on requests

Pydantic validation failed. Check the response body for the `detail` field — it will contain the exact field and error message. Common causes:
- Missing required fields
- `min_work_time` >= `max_work_time`
- `operating_weekdays` containing values outside 1–7
- Customer with no email and no phone
- Appointment `start_at` set in the past
- Waitlist settings outside their allowed range, or a waitlist `start_at` without a timezone offset

---

### `409 Conflict` when booking

Either the selected time slot is no longer available (already booked or falls inside a blackout/buffer), or another request acquired the Redis lock for that slot at the same time. Retry with a different time slot. If the slot is fully booked, use the waitlist (`POST /v1/waitlist`) instead.

---

### `422` on appointment cancellation

The organization's `cancellation_buffer_hours` policy is being violated. The appointment cannot be cancelled within the configured buffer window before the scheduled time. Check the organization settings for the configured buffer value.

---

### Waitlist offers are not expiring

Offers expire only while the `beat` and `worker` services are running. Check both:

```bash
docker compose ps worker beat
docker compose logs --tail=100 worker beat
```

`beat` should log the task being scheduled every minute, and `worker` should log its execution. A failing entry is logged with its `entry_id` and skipped; other entries are still processed.

---

### `403 Forbidden` unexpectedly

Verify that:
1. Your JWT token is valid and not expired (default: 24 hours / 1440 minutes)
2. Your user account has the correct `role` for the operation
3. Your `organization_id` matches the resource you are trying to access
4. Your account `is_active` is `true`

Waitlist routes return `403` for `ROOT` accounts by design. Use an `OWNER` or `STAFF` account of the organization.

---

### MySQL authentication errors in Docker

The Docker image installs the `cryptography` package explicitly to support MySQL 8.0's `caching_sha2_password` authentication plugin. If you see authentication errors outside Docker, ensure `cryptography` is installed in your local environment:

```bash
pip install cryptography
```

---

### Tests failing locally

Ensure MySQL and Redis are running and reachable from your machine. With `compose.override.yaml` loaded by default, Compose publishes ports `3306` and `6379` on `127.0.0.1`:

```bash
docker compose up db redis -d
python -m pytest tests/ -v
```

If you see `Connection refused` on `127.0.0.1:3306` or `127.0.0.1:6379`, check that `compose.override.yaml` is present and that the containers are running with `docker compose ps`.

### `NOAUTH` or `WRONGPASS` from Redis

Redis requires `REDIS_PASSWORD`. Check that:
1. The value in `.env` matches the one used when the `redis` container started.
2. The `.env` file is in the project root, where you run `docker compose` and `pytest`.

Test the password from inside the container:

```bash
docker compose exec redis redis-cli ping
```

It should respond `PONG`, because the container already has the password in its environment.

---

### MySQL login fails after changing passwords

The MySQL data volume keeps the credentials from its first initialization. Changing `DB_PASSWORD` or `MYSQL_ROOT_PASSWORD` in `.env` has no effect until you reset the volume:

```bash
docker compose down -v
docker compose up -d --build
```

This deletes the local database. Do not run it against data you need.

---

### `migrate` container fails or the API does not start

The API starts only after the `migrate` container exits successfully. Check its output:

```bash
docker compose logs migrate
```

If the MySQL volume was created by an older version of this project, its tables have no migration history. Reset the volume so the migrations build the schema from scratch:

```bash
docker compose down -v
docker compose up -d --build
```

---

## License

This project is licensed under the [MIT License](LICENSE).

---

## Author

**Yahgoh**  
GitHub: [@Yahg0h](https://github.com/Yahg0h)  
Repository: [https://github.com/Yahg0h/booking-engine](https://github.com/Yahg0h/booking-engine)
