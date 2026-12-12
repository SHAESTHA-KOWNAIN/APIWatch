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
npm ci
npm run dev
```

Open [http://localhost:5173](http://localhost:5173). Vite forwards `/api/` to Django while preserving the browser-facing host.

## Development Principles

- Follow APIWatch v1.2.1 as the source of truth.
- Work through the approved implementation batch in development-plan order.
- Verify implementations through tests.
- Keep application responsibilities separated.
- Avoid unnecessary infrastructure and abstraction.
