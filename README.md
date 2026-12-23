# PingBoard

**Self-hosted, multi-tenant uptime monitoring with incidents, alerts and public status pages.**

[![CI](https://github.com/Minhaj225/PingBoard/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Minhaj225/PingBoard/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)


https://github.com/user-attachments/assets/2bf17473-96e1-4570-8d4b-d86560ca691c

> Your API goes down and PingBoard flips red after three failed checks. It opens one
> incident, pings Slack, Discord and email, and keeps a no-login status page with
> 90 days of honest uptime.

## Table of contents

- [Features](#features)
- [Quick start](#quick-start)
- [Architecture](#architecture)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Development](#development)
- [Production deployment](#production-deployment)
- [Project layout](#project-layout)
- [Roadmap](#roadmap)

## Features

- **Monitors.** Each monitor is a URL, a check interval (30s to 1h) and assertions: status code, max latency, and whether the body contains or must not contain a string.
- **Flap protection.** A monitor goes `down` only after 3 consecutive failures and recovers on the first success.
- **Incidents.** An incident opens and resolves automatically. The database guarantees at most one open incident per monitor.
- **Alerts.** Notifications go to email, Slack and Discord through a queue, so a slow webhook never delays monitoring.
- **Public status pages.** Each page shows a 90-day uptime bar per service and needs no login. It never exposes target URLs, IDs or assertions.
- **Multi-tenant.** Organizations have `owner` / `admin` / `viewer` roles and email invites.
- **Authentication.** JWT access tokens with rotating refresh tokens, plus optional GitHub OAuth.
- **API keys.** `pb_`-prefixed keys let you script monitors from CI.
- **Built to scale.** Hourly rollups, raw-data retention, Redis caching and per-endpoint rate limits.
- **Frontend.** A React + TypeScript dashboard with dark mode, typed against the backend's OpenAPI schema.

## Quick start

**Prerequisites:** Docker with the Compose plugin.

```bash
git clone https://github.com/Minhaj225/PingBoard.git
cd PingBoard
cp .env.example .env
# Set a real JWT secret in .env:
#   JWT_SECRET=$(openssl rand -hex 32)
docker compose up --build
```

| Service   | URL                                  |
| --------- | ------------------------------------ |
| Frontend  | http://localhost:5173                |
| API       | http://localhost:8000                |
| API docs  | http://localhost:8000/docs           |
| Liveness  | http://localhost:8000/health         |
| Readiness | http://localhost:8000/health/ready   |

The frontend's landing page calls `/health` and shows the result, which confirms the whole chain (browser → Vite → API → CORS) is wired up.

For a step-by-step walkthrough with checks at each stage, see [STARTITUP.md](STARTITUP.md).

## Architecture

```
                ┌──────────────┐
  browser ─────▶│  web (Vite)  │
                └──────┬───────┘
                       │  HTTPS / JSON
                ┌──────▼───────┐        ┌────────────┐
                │ api (FastAPI)├───────▶│  Postgres  │
                └──────┬───────┘        └─────▲──────┘
                       │  enqueue              │
                ┌──────▼───────┐               │
                │    Redis     │               │
                └──────┬───────┘               │
                       │  dequeue              │
                ┌──────▼───────┐               │
                │ worker (ARQ) ├───────────────┘
                └──────┬───────┘
                       │  HTTP checks / webhooks
                       ▼
             monitored targets · Slack · Discord · SMTP
```

**Stack:** React 19 + TypeScript + Tailwind CSS 4 · FastAPI (async) · PostgreSQL 16 · Redis 7 · ARQ · Alembic · Docker Compose

The `api` and `worker` run the same image with different commands. The API never makes outbound checks, and the worker never serves HTTP.

## Configuration

All configuration comes from environment variables. `.env.example` documents every one of them. The ones you are most likely to change:

| Variable | Default | Purpose |
| --- | --- | --- |
| `JWT_SECRET` | *(placeholder)* | **Required.** Signs access tokens. Use `openssl rand -hex 32`. |
| `ENV` | `dev` | `dev`, `test` or `prod`. Controls cookie security defaults. |
| `DOCKER_UID` / `DOCKER_GID` | `1000` | Match your host user (`id -u`, `id -g`) so bind-mounted files stay writable. |
| `POSTGRES_PORT` / `REDIS_PORT` | `5433` / `6380` | Host-side ports, kept off the standard ones to avoid clashing with local installs. |
| `API_PORT` / `WEB_PORT` | `8000` / `5173` | Host-side ports for the API and frontend. |
| `CORS_ORIGINS`, `FRONTEND_URL`, `VITE_API_URL` | localhost URLs | Where the frontend and API find each other. |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | *(empty)* | Optional GitHub OAuth. If unset, those endpoints return 503. |
| `SMTP_*` | *(empty)* | Optional SMTP for invites and email alerts. |

Containers always reach each other on `db:5432` and `redis:6379`, whatever the host ports are.

## How it works

<details>
<summary><strong>Authentication</strong>: split tokens, rotating refresh, GitHub OAuth</summary>

Sessions use a split-token scheme:

| | Access token | Refresh token |
| --- | --- | --- |
| Form | Signed JWT (HS256) | Opaque 64-byte random string |
| Lifetime | 15 minutes | 30 days |
| Where it lives | Client memory only | httpOnly `SameSite=Lax` cookie scoped to `/auth` |
| Server-side | Nothing stored | SHA-256 digest row, revocable |

The access token is deliberately kept out of `localStorage`: anything JavaScript can read, injected script can read too. Because the token lives only in memory, a page reload starts without one. The SPA then silently calls `POST /auth/refresh`, which the browser answers from a cookie it cannot itself read.

Refresh tokens are **single-use**. Every refresh revokes the presented token and issues a new one, so a stolen cookie only works until the legitimate client next refreshes. Presenting a token that was already rotated is treated as theft: every outstanding session for that user is revoked and a warning is logged.

Passwords are bcrypt-hashed after a SHA-256 pre-hash. This sidesteps bcrypt's 72-byte truncation, so long passphrases keep their full entropy.

`GET /auth/github/login` starts the GitHub authorization-code flow. The callback sets the refresh cookie and redirects to the SPA, so a token is never placed in a URL.

</details>

<details>
<summary><strong>Organizations and roles</strong></summary>

Every resource belongs to an organization. Access is decided by the caller's membership, never by an `org_id` supplied in the request.

| Role | Can |
| --- | --- |
| `viewer` | Read the organization and its members |
| `admin` | …plus invite members (up to their own role) |
| `owner` | …plus everything else, including granting `owner` |

Non-members get **404**, not 403, because telling an outsider that an organization exists is itself a disclosure.

</details>

<details>
<summary><strong>Monitors and the worker</strong>: scheduling, flap protection, SSRF</summary>

The `worker` container runs an ARQ scheduler. Every 10s it claims the monitors whose `next_run_at` has passed, enqueues one job for each, and advances their schedule. Two details make this safe to run with more than one worker:

- The claim uses `SELECT … FOR UPDATE SKIP LOCKED`, so each due monitor goes to exactly one worker and contention never blocks.
- `next_run_at` advances **as part of the claim**, before the check runs. A worker that dies mid-check costs one missed data point. It never re-claims the same monitor in a tight loop against someone else's server.

After an outage the scheduler catches up in a single step rather than firing every slot it missed. A monitor on a 30s interval that went unchecked for an hour runs once, not 120 times.

**Flap protection.** A monitor flips to `down` only after `DEFAULT_FAILURE_THRESHOLD` (3) consecutive failures, so one blip doesn't raise an alarm. Recovery is immediate: the first success restores `up` and resets the counter. Both transitions are edge-triggered, which is what opens and resolves each incident exactly once.

**SSRF, checked twice.** User-supplied URLs are validated on create, on update, **and again inside the worker** just before each request. DNS can change between saving a monitor and checking it, and re-resolving at check time closes that rebinding hole.

</details>

<details>
<summary><strong>Incidents and alerting</strong></summary>

When a monitor crosses the failure threshold, the worker opens an `Incident`. When the monitor recovers, the same transition closes it and appends an automatic "resolved" entry. A partial unique index (`monitor_id WHERE resolved_at IS NULL`) means the database, not application logic, guarantees at most one open incident per monitor. Two workers racing each other cannot create duplicates.

Notifications are **queued, never sent inline**. The checker enqueues a job and moves on, so a webhook that hangs for 30 seconds can't slow down monitoring. Each alert goes to every active channel, and one broken channel doesn't stop the others. The one exception is `POST /channels/{id}/test`, which delivers immediately because someone setting up a webhook needs to know right away whether it works.

Webhook URLs are **bearer credentials**: anyone holding one can post into that workspace. They are stored as given but masked on every read, so `GET /channels` returns `https://hooks.slack.com/…` and never the secret path.

</details>

<details>
<summary><strong>Public status pages</strong></summary>

`GET /public/status/{slug}` has no auth dependency and returns a schema written for that endpoint alone, never `MonitorRead`. A visitor sees a display name, a traffic light and a 90-day bar. The target URL, every UUID, the assertions and the check interval all stay private, and any new monitor field is private by default rather than exposed by accident.

On the frontend, the route sits **outside** `AuthLayout`, so an anonymous visitor triggers no session bootstrap and no call to `/auth/refresh`.

A missing slug and an unpublished page return the same 404, so the endpoint can't be used to discover private slugs. Monitors added to a page are filtered through the owning org: a guessed ID from another tenant is silently dropped rather than published.

Uptime is aggregated in SQL. Raw checks are kept for only 30 days, so the 90-day bar reads closed hours from `rollups_hourly`, and raw rows only for the current hour and any hour that has no rollup yet. Each hour comes from exactly one source, so nothing is counted twice. Days with no checks show as explicit gaps instead of disappearing, so a monitoring outage never passes for uptime.

</details>

<details>
<summary><strong>Scale and safety</strong>: rollups, retention, caching, rate limits, API keys</summary>

**Rollups.** A worker job aggregates each closed hour of `check_results` into one `rollups_hourly` row per monitor. It upserts on `(monitor_id, hour)`, so a re-run after a crash recomputes the row instead of double-counting. `GET /monitors/{id}/uptime` reads those rollups plus the still-open hour. On a 30-day window over 43k raw rows, this cut buffer reads from 841 to 15.

Counts combine exactly; **percentiles do not**. The reported p95 is the worst hour's p95: a deliberate over-estimate, rather than a figure that looks exact and is quietly wrong. For a true p95, query the raw rows within the retention window.

The hourly job only covers the previous hour, so an hour it missed (say, because the worker was down) stays missing until the daily retention job backfills it. The backfill only inserts missing rollups and never overwrites one: the raw rows for an old hour may be incomplete, and recomputing from them would replace a correct figure with a smaller one.

**Partitions.** `check_results` is range-partitioned on `checked_at`, one partition per UTC day (`check_results_p20261223`). The worker creates partitions 7 days ahead, at startup and daily at 03:50, using plain SQL and an advisory lock so that several workers can run it at once.

- The primary key is `(id, checked_at)`, because PostgreSQL requires the partition key in it. The database no longer guarantees that `id` is unique by itself; that now rests on it being a random UUID.
- There is no DEFAULT partition. If partition creation stays broken for more than 7 days, **checks fail to save**. The worker logs an error as soon as the runway is short, so alert on `partition runway is short`. If the whole stack has been off for over a week, checks can be saved again once the worker has started.

**Retention.** A daily job at 04:20 drops partitions whose entire day is older than `RAW_RETENTION_DAYS` (30), so up to one extra day is kept. Before each drop it backfills missing rollups and checks again; if any are still missing, it logs an error and keeps the partition. Raw checks are never deleted before they have been summarized, and history beyond the window stays at hourly resolution.

The re-check and the drop share one transaction that briefly blocks reads and writes on `check_results`. It waits at most 2 seconds for the lock, tries up to 5 times, then leaves that day for the next run. `DETACH CONCURRENTLY` would avoid that pause, but it cannot share a transaction with the re-check and needs manual recovery if interrupted.

**Measured effect.** 5.43M rows (60 monitors every 30 seconds, 31 days plus the current day), PostgreSQL 16 in Docker with default settings on a local NVMe drive. Query times are medians of 9 warm runs, shown as execution + planning.

| | Plain table | Partitioned |
| --- | --- | --- |
| Hourly rollup | 236.8 + 0.1 ms, 56,738 buffers | **9.7 + 0.1 ms, 1,514 buffers** |
| 30-day uptime endpoint | **0.25 + 0.09 ms**, 84 buffers | 0.33 + 0.71 ms, 84 buffers |
| Latest 50 checks | **0.04 + 0.03 ms**, 35 buffers | 0.27 + 0.43 ms, 50 buffers |
| Prune one day (172,800 rows) | 2.10 s, 172,801 dead rows, 24 MB WAL | **0.38 s, 0 dead rows, 226 kB WAL** |
| Disk space after pruning | unchanged until vacuumed and reused | returned immediately |

Partitioning makes the rollup and pruning much cheaper. It makes the uptime endpoint and latest-checks queries slightly **slower**, because PostgreSQL has to plan across 39 partitions; the difference is under 1 ms. While pruning, the re-check and drop held the table lock for about 0.14 s.

The 90-day status page query went from about 234 ms to 4 ms per monitor. That comes from reading rollups instead of raw rows, not from partitioning: the new query takes about 3 ms on the plain table.

**Upgrading an existing install.** The migration copies every row in one transaction, so a failure leaves the original table untouched. On the dataset above it took 15.9 s: writes to `check_results` were blocked for 14.8 s, updates to `monitors` for 2.4 s, and reads for at most 0.03 s. Expect roughly proportional times for larger tables.

- Keep enough free disk space for a second copy of the table and its indexes (about 1 GB per 5M rows), plus WAL.
- Stop the worker first if you can. If it is still running, its writes wait and then go to the new table, but a check that waits over 90 s is lost. Avoid running it near five past the hour, when the hourly rollup runs.
- The API container's health check allows about 70 s. If the migration takes longer, `docker compose up` reports a failure while the migration carries on. Let it finish, then run the command again.
- `alembic downgrade` restores the plain table with all remaining rows. Days already dropped by retention cannot be recovered.

**Caching.** Public status pages (30s) and uptime figures (60s) are cached in Redis with a TTL and no invalidation. These aggregates change continuously, so a short window of staleness is invisible. A Redis outage makes things slower but never broken, because every path falls back to computing the value. Responses carry `X-Cache: HIT|MISS`.

**Rate limits.** Redis fixed-window counters per client IP, with three separate budgets:

- auth endpoints: 10/min, the tightest, since these are the ones worth brute-forcing
- the public status endpoint: 60/min
- authenticated writes: 120/min

If Redis fails, rate limiting fails *open* on purpose: losing a rate limiter must not lock users out of signing in.

**API keys.** Keys are `pb_`-prefixed, so they are easy to grep for and secret scanners can detect them. Each key is shown exactly once and stored only as a SHA-256 digest. A key acts as an admin of one organization and is refused by any other, so `POST /monitors` can be scripted from CI without a browser session. Revoking a key is a soft delete, which keeps the audit trail after the credential is dead.

</details>

<details>
<summary><strong>Frontend</strong></summary>

**One token system.** Every colour is a role defined once in `index.css`: `surface`, `ink`, `line`, plus the reserved status colours `up`/`down`/`degraded`/`unknown`. Dark mode is a second set of values for the same roles under `[data-theme="dark"]`, not a second set of components. The latency chart follows the theme through `var()` in its SVG fills. Status is always shown as a word plus a shape, never colour alone, so it works for colour-blind users and in forced-colours mode.

**Typed against the backend.** `src/api/schema.d.ts` is generated from the live OpenAPI document (`npm run generate:api`), and `types.ts` aliases those schemas instead of restating them. A backend field that changes shape fails `tsc` rather than breaking at runtime.

Loading states are skeletons shaped like the content they replace, and empty states name the next action. An error boundary catches render crashes, and actions raise toasts. The layout is checked at 390px with no horizontal overflow, and `prefers-reduced-motion` is honoured.

</details>

## Development

### Without Docker

```bash
# Backend
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
export $(grep -v '^#' ../.env | xargs)   # or use direnv
alembic upgrade head
uvicorn app.main:app --reload

# Frontend
cd frontend
npm install
npm run dev
```

### Checks

The same checks run in CI on every push and pull request to `main`.

```bash
# Backend
docker compose exec api ruff check .
docker compose exec api ruff format --check .
docker compose exec api mypy app
docker compose exec api pytest

# Frontend
docker compose exec web npm run lint
docker compose exec web npm run typecheck
docker compose exec web npm run test
docker compose exec web npm run build
```

### Migrations

`docker compose up` runs `alembic upgrade head` before starting the API. To run Alembic by hand:

```bash
docker compose exec api alembic upgrade head
docker compose exec api alembic revision --autogenerate -m "describe the change"
docker compose exec api alembic downgrade -1
```

### Troubleshooting

| Symptom | Fix |
| --- | --- |
| `PermissionError` reading files in `/app` | On SELinux hosts (Fedora, RHEL), bind mounts need the `:z` label. `docker-compose.yml` already sets it; label any mount you add. |
| Files created by containers are owned by root | Set `DOCKER_UID` / `DOCKER_GID` in `.env` to your own (`id -u`, `id -g`) and rebuild. |
| `port is already allocated` | Change `POSTGRES_PORT`, `REDIS_PORT`, `API_PORT` or `WEB_PORT` in `.env`. |

## Production deployment

`docker-compose.prod.yml` runs the stack in production mode:

| Service  | Role |
| -------- | ---- |
| `db`     | PostgreSQL 16 with a persistent volume |
| `redis`  | Redis 7 for caching, rate limits and the ARQ job queue |
| `api`    | FastAPI + Uvicorn from the built image, not published to the host |
| `worker` | ARQ worker for scheduled checks and notifications |
| `nginx`  | Built from `frontend/Dockerfile` (`prod` target): serves the SPA and proxies `/api/` to the API |

`.env` must exist before you run it (`docker compose` fails without the file), so copy the example first:

```bash
cp .env.example .env
# Set at least: a strong JWT_SECRET (openssl rand -hex 32), a real
# POSTGRES_PASSWORD, CORS_ORIGINS / FRONTEND_URL for your domain, and
# WEB_PORT if 80 is taken.
docker compose -f docker-compose.prod.yml up --build -d
```

The prod file forces `ENV=prod` (JSON logs, `Secure` refresh cookie) even though `.env.example` says `dev`. A `Secure` cookie only works over HTTPS (or `http://localhost`), so put TLS in front of nginx for a real deployment.

The SPA is built with `VITE_API_URL=/api` and nginx strips that prefix before proxying, so the API's own routes (`/auth`, `/monitors`, ...) are unchanged. For the same reason the prod file sets `REFRESH_COOKIE_PATH=/api/auth`. Everything is reached through nginx: `/` is the app, `/api/` the API (docs at `/api/docs`).

Every service uses `restart: unless-stopped` and has an explicit health check. `/health` is a liveness probe; `/health/ready` also pings Postgres and Redis. Both are reachable through nginx on `${WEB_PORT:-80}`.

Any host that can run Docker Compose (a VPS, or a VM on any cloud) can run this file as-is. Platforms that don't run Compose files directly (Render, Railway, Fly.io) need each service defined separately: `api` and `worker` from the backend image, with managed Postgres and Redis in place of `db` and `redis`, and the frontend `prod` image for nginx. That image proxies to the host `api:8000`, so point `proxy_pass` in `frontend/nginx.conf` at your API service's private address.

## Project layout

```
pingboard/
├─ backend/
│  ├─ app/
│  │  ├─ main.py            # app factory + ASGI entrypoint
│  │  ├─ health.py          # liveness / readiness
│  │  ├─ core/              # config, db, redis, logging, security
│  │  ├─ auth/ orgs/ monitors/ incidents/ channels/ status_pages/
│  │  └─ workers/           # ARQ scheduler + job handlers
│  ├─ alembic/              # async migration environment
│  └─ tests/
├─ frontend/
│  └─ src/{api,components,features,hooks,pages}
├─ docker-compose.yml       # development stack
└─ docker-compose.prod.yml  # production stack
```

## Roadmap

Ideas for running PingBoard at much larger scale:

- **Distributed edge probes.** Lightweight checkers in several regions, so latency and uptime are measured from where users actually are.
- **ClickHouse for metrics.** Move raw check storage from PostgreSQL to ClickHouse for high-cardinality, fast time-series queries.
- **Kafka event streaming.** Replace the Redis-based notification fan-out with Kafka topics for guaranteed delivery and backpressure.
- **Multi-region failover.** Replicated Postgres and Redis in separate regions with automatic failover (e.g. Patroni + PgBouncer).
- **Service mesh.** mTLS, canary deploys and cross-service observability (e.g. Istio or Linkerd).
- **SLA reporting.** Per-organization SLA percentages with configurable thresholds and alerts.
