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

## Development Principles

- Follow APIWatch v1.2.1 as the source of truth.
- Work through the approved implementation batch in development-plan order.
- Verify implementations through tests.
- Keep application responsibilities separated.
- Avoid unnecessary infrastructure and abstraction.
