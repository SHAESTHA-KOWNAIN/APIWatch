# APIWatch

APIWatch is an API and website monitoring platform.

## Project Overview

APIWatch is being developed as a modular monolith with a Django backend
and React frontend.

The project follows the APIWatch v1.2.1 specifications.

## Technology Stack

- Backend: Django and Django REST Framework
- Frontend: React and Vite
- Database: PostgreSQL 16
- Background processing: Celery and Celery Beat
- Message broker and caching: Redis
- Reverse proxy: nginx
- HTTP networking: httpcore
- DNS resolution: dnspython
- Containerization: Docker and Docker Compose
- Testing: pytest, pytest-django, and Locust or k6

## Repository Structure

    APIWatch/
    ├── backend/
    ├── frontend/
    ├── docs/
    ├── .gitignore
    └── README.md

## Specifications

The authoritative project specifications are maintained in `docs/`:

1. Product Requirements Document
2. Requirements Specification
3. Architecture
4. Database Schema
5. Development Plan

## Development Progress

See the [implementation progress record](docs/IMPLEMENTATION_PROGRESS.md) for the current milestone and verified results.

## Run the development app

From the repository root in PowerShell, start PostgreSQL.

```powershell
docker compose up -d --wait postgres
```

Use the project `.env` and start Django from the backend directory in Ubuntu WSL.

```bash
cd /mnt/c/Users/minha/Projects/APIWatch/backend
source ~/.venvs/apiwatch/bin/activate
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

In a separate PowerShell terminal at the repository root, start Vite.

```powershell
cd frontend
npm.cmd ci
npm.cmd run dev
```

Open [http://localhost:5173](http://localhost:5173). Vite forwards `/api/` to Django while preserving the browser-facing host.

## Verify the production build locally through nginx

Keep Docker Desktop, PostgreSQL, and the WSL Django server above running. Start Django on `127.0.0.1:8000`. Docker Desktop routes `host.docker.internal:8000` to the Windows loopback listener that WSL forwards to Django. Keep this verification stack on local HTTP. The separate Compose project publishes nginx on Windows loopback and mounts the built frontend and nginx configuration read-only.

From the repository root in PowerShell, build the frontend, validate nginx and start it.

```powershell
npm.cmd --prefix frontend run build
docker compose -f compose.nginx.yml config --quiet
docker compose -f compose.nginx.yml run --rm --no-deps nginx nginx -t
docker compose -f compose.nginx.yml up -d --wait nginx
```

Open [http://localhost:8080](http://localhost:8080). nginx serves the production assets and SPA routes, and forwards `/api/` to Django. The Vite development server remains available independently on port 5173. The nginx configuration is for local verification. Production deployment and HTTPS are covered by Phase 8.

```powershell
node tools/verify-nginx.mjs
docker compose -f compose.nginx.yml logs --tail 30 --follow nginx
```

The smoke script creates one clearly named disposable local account and logs out. Use it with the local development database. Watch the terminal running `manage.py runserver` for Django request logs.

## Run the CI checks locally

With PostgreSQL running, use Ubuntu WSL for the backend.

```bash
cd /mnt/c/Users/minha/Projects/APIWatch/backend
source ~/.venvs/apiwatch/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pip check
python -m ruff check .
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py migrate --noinput
python -m pytest -q
```

Run the frontend checks from the repository root in PowerShell. Run the clean install before starting Vite so Windows can replace native dependencies.

```powershell
Set-Location frontend
npm.cmd ci
npm.cmd run lint
npm.cmd test
npm.cmd run build
```

Validate the workflow syntax from the repository root.

```powershell
Get-Content .github/workflows/ci.yml | docker run --rm -i rhysd/actionlint:1.7.12 -
```

After pushing, open the repository's **Actions** tab and select the **CI** run for the pushed commit. Check the **Backend** and **Frontend** jobs separately.

## Phase 3 monitoring engine

PostgreSQL owns schedules, execution snapshots, claims and attempt outcomes. Redis carries task IDs. The Celery prefork worker retries failed GETs within the frozen execution budget and checks DNS and IPs on every hop. Beat dispatches every 15 seconds and sweeps every 30 seconds. Incident transitions commit together with monitor health and alert intent.

### Local notification delivery

From the repository root in PowerShell, start the local services and run the optional inbox demonstration.

```powershell
docker compose up -d --wait postgres redis mailpit
wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/backend && source ~/.venvs/apiwatch/bin/activate && python -u ../tools/verify-engine.py --mailpit'
```

Open [Mailpit](http://localhost:8025) and inspect the latest DOWN and UP messages for `engine@example.invalid`. In each message's raw source compare Message-ID with the terminal output. This explicit demonstration leaves the pair in the local inbox. Mailpit listens on loopback ports 1025 (SMTP) and 8025 (web), with forwarding disabled. See `.env.example` for the Django email defaults.

For automated delivery checks, run these commands sequentially from the repository root in Windows PowerShell. Each starts a fresh Mailpit container on loopback ports 11025 and 18025 and removes it in a finally block. Other engine modes use in-memory email.

```powershell
powershell.exe -NoProfile -File tools/verify-alerts.ps1 -Mode alert-crash
powershell.exe -NoProfile -File tools/verify-alerts.ps1 -Mode alerts
```

The `--alert-crash` experiment uses real SMTP and a controlled HTTP outage. After Django reports acceptance, the disposable worker pauses before Q:alert_sent. The verifier checks raw Mailpit headers and the PENDING row, verifies child ownership and sends SIGKILL through a Linux process descriptor. Expect Celery to report WorkerLostError. During the two-minute wait, inspect the first email at [disposable Mailpit](http://127.0.0.1:18025). Beat sweeps every 30 seconds. Allow about three minutes for the run.

On 22 December 2026 the replacement worker reclaimed the row after 132.565 s of natural elapsed time and recorded SENT after 132.925 s. Mailpit stored two distinct messages to `engine@example.invalid` with the same `<incident-1-DOWN@apiwatch.local>` Message-ID. Replay left one durable row, two attempts and two messages. Actual timings depend on the Beat schedule. A deterministic Message-ID helps identify duplicates but cannot guarantee provider-side deduplication. SMTP acceptance alone cannot prove delivery to the recipient's inbox.

The separate `--alerts` verifier uses a dropped publication, a refused SMTP connection and aged database timestamps to exercise retry and expiration. The production sweep recovers unpublished intents after 60 seconds and attempted deliveries after two minutes. A fifth failure or an expired abandoned fifth claim leaves the notification FAILED. Escalation is deferred to optional Phase 9.

Delivery is at least once. A prefork worker commits its claim before SMTP, with a 10-second socket timeout and 20/30-second soft/hard limits inside the two-minute claim window. The claim relies on the parent enforcing the hard limit. SENT records SMTP acceptance. Final inbox delivery depends on the mail system. A crash after acceptance can cause a duplicate with the same Message-ID. Deleting a monitor removes its records but cannot recall in-flight or accepted mail.

### Phase 6 backend contracts

All times are ISO 8601 UTC strings. Percentages are JSON numbers rounded to three decimal places with trailing zeroes optional. Missing percentages and unavailable response times are JSON null. The private routes require an authenticated session. POST and PATCH use JSON with the existing CSRF header. All these responses use no-store. Public reads ignore session cookies.

| Route | Request and response |
|---|---|
| GET `/api/monitors/{id}/metrics/?range=24h` | Omit range for 24h. Also supports 7d, 30d and 90d. Other values give 400. Returns `range`, creation-clipped `start`, exclusive `as_of`, `uptime_pct`, `coverage_pct`, `granularity` and ascending `response_time_series`. |
| GET `/api/monitors/{id}/runs/` | Array of up to 50 default-region runs ordered by scheduled time then ID descending. Each includes `id, scheduled_for, queued_at, started_at, finished_at, status, status_code, response_time_ms, error_type, abort_reason, slot_seconds, attempts`. Attempts ordered by `attempt_number` contain that number, `claim_number, started_at, finished_at, outcome, status_code, response_time_ms, error_type`. ABANDONED records stay visible. Protected configuration and error text are excluded. |
| GET `/api/dashboard/summary` | Object with `as_of, total_monitors, pending, operational, down, paused, unverified, open_incidents`. The five monitor counts partition the owner's monitors. Open incidents include paused monitors. |
| GET/POST `/api/status-pages/` | GET returns an ordered array. POST requires `title` (1–120), `slug` (1–64 ASCII letters, digits, hyphens or underscores, stored lowercase) and ordered unique `monitor_ids`. Explicit JSON `is_public: true` publishes. The API defaults to private, while direct SQL creation follows the schema default TRUE. Successful creation returns 201. Management objects contain `id, slug, title, is_public, created_at, monitor_ids`. |
| PATCH `/api/status-pages/{id}/` | Returns the updated management object. Omitted fields retain existing values. Passing an empty monitor list clears selection. The transaction locks the owned page, then the selected owned monitors in primary-key order, then writes associations. Missing and foreign selections give the same 400. Duplicate slugs give 400. |
| GET `/api/public/status/{slug}` | Anonymous. Private and missing pages both give 404. Returns only `title` and ordered `monitors`. Each entry contains `display_name, state, response_time_ms, uptime_pct, coverage_pct, incident_category`. Uses the latest successful default-region latency, 24h metrics and `outage` for an open incident or null. Selected monitor names are public unless a display alias is present. Keep labels suitable for public display. |

Foreign and unknown monitor or management page IDs return equivalent 404s. The dashboard and public page share derived states. Inactive monitors are paused, active UNKNOWN monitors are pending, and known health with a missing check or age strictly above three intervals is unverified. Fresh UP and DOWN map to operational and down.

For 24h and 7d, `granularity` is `run`. Each successful run supplies `at` (scheduled start) and nullable `response_time_ms`. Failed and missing slots have no sample. For 30d and 90d, `granularity` is `hour`. Each UTC hour supplies `at`, `partial` and nullable `avg_response_ms, p95_response_ms, min_response_ms, max_response_ms`. Missing history is a gap. Only the current partial hour uses raw data in these ranges. The first bucket can precede the requested start by less than one hour. Each percentile describes its own hour. The default-region slot constraint bounds short responses to 1,440 or 10,080 runs at one-minute cadence. Long series have at most 721 or 2,161 points.

From the repository root with development writes idle, run the HTTP verifier in PowerShell. It uses a disposable PostgreSQL database, independent session cookies, a loopback Django WSGI server and a synthetic anonymous visitor.

```powershell
wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/backend && source ~/.venvs/apiwatch/bin/activate && python -u ../tools/verify-api.py'
```

### Analytics rollups and rebuilding

Beat schedules rollups at the top of every UTC hour. Each execution recomputes the last 24 full hours of default-region results to pick up missed executions and late completions. Coverage sums each completed run's original slot length. Hourly latency uses successful runs with a latency sample. The hourly p95 represents its own bucket.

Short ranges use raw runs. The 30-day and 90-day ranges combine stored hourly counts with raw results from the current partial hour. The oldest complete bucket is included in full, even when the requested range starts partway through it. Coverage uses the elapsed duration clipped to the monitor's creation time.

Use `python manage.py rebuild_rollups --from <timestamp> --to <timestamp>` in the backend virtual environment to rebuild a positive range of complete UTC hours. Supply ISO 8601 timestamps with offsets aligned to UTC hour boundaries. The end is exclusive and can be at most the start of the current UTC hour. The start must fall within the 30-day raw retention window. Rebuilds can recover only the raw rows still present. A valid date range cannot establish completeness after an out-of-band purge.

Run the isolated verifier from Windows PowerShell with development writes idle.

```powershell
wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/backend && source ~/.venvs/apiwatch/bin/activate && python -u ../tools/verify-analytics.py'
```

The verifier uses disposable PostgreSQL and Redis resources and a two-second verifier-only Beat schedule. Expect 66.667% uptime, 60.000% coverage and a 150 ms mean in the raw fixture, then a stored bucket with hourly p95 of 177 ms. The verifier also checks late completion, rebuild parity, invalid-range rejection, cascade and cleanup.

For local acceptance, start services from PowerShell at the repository root.

```powershell
docker compose up -d --wait postgres redis
docker compose ps
```

Run in Ubuntu WSL with the existing backend environment and OpenSSL. Leave development writes idle during fingerprint checks.

```bash
cd /mnt/c/Users/minha/Projects/APIWatch/backend
source ~/.venvs/apiwatch/bin/activate
python manage.py migrate --check
python -m pytest -q checks/test_safe_http.py
python -u ../tools/verify-engine.py
python -u ../tools/verify-engine.py --recovery
python -u ../tools/verify-engine.py --security
```

Each verifier starts and stops its own Beat and prefork processes, creates a disposable PostgreSQL database and uses a unique Redis namespace in database 14. Expect two successful runs, then a real disposable child crash with natural lease recovery and soft timeout, then six security outcomes. The last mode exercises production HTTP over a controlled loopback server after checking the public dial argument. DNS wire and TLS certificate checks run in pytest. Do not manually signal workers.

Check for leftovers from PowerShell. The scan should be empty. A Redis restart from an older snapshot can restore transient binding keys. Investigate ownership before removing any keys.

```powershell
docker compose exec -T redis redis-cli -n 14 --scan --pattern 'apiwatch_verify_*'
```

For intentional live monitoring only, configure `CELERY_BROKER_URL` (default `redis://127.0.0.1:6379/0`) and `CELERY_TASK_DEFAULT_QUEUE` (default `apiwatch`) consistently. After migrations, run `celery -A config worker --pool=prefork -l INFO` and one `celery -A config beat -l INFO --schedule /tmp/apiwatch-beat` in separate activated backend terminals. These commands schedule existing monitors and contact their targets. Keep them off during isolated acceptance. Stop Beat first and then the worker with Ctrl+C.

## Development Principles

- Follow APIWatch v1.2.1 as the source of truth.
- Work through the approved implementation batch in development-plan order.
- Verify implementations through tests.
- Keep application responsibilities separated.
- Avoid unnecessary infrastructure and abstraction.
