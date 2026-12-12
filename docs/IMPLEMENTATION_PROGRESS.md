# APIWatch implementation progress

## Phase 1 — Foundation

- Tasks 1.1–1.6 were completed before the current batch.
- Task 1.7, **React and Vite application shell**, and Task 1.8, **Vite proxy and authentication integration**, are **Approved, awaiting manual commit and push**. Agent and human verification passed. The React/Vite app, route guards, authentication pages, session restoration, logout and empty dashboard are in the uncommitted working tree.
- Earlier milestones include Django and app setup (`ff24671`), PostgreSQL configuration (`2683ac8`), the custom user and migration (`cde882d`), and session authentication with API tests (`9f74b91`). At orientation, `main` and the local `origin/main` reference both pointed to `9f74b91`.
- All five authoritative specifications are v1.2.1 (Errata 1).

## Stage A — Agent verification on 12 December 2026

- Backend in WSL with Python 3.14.4, Django 5.2.20 and Compose PostgreSQL 16.16. `python manage.py check`, `python manage.py makemigrations --check --dry-run`, and `python -m pip check` passed. `python -m pytest -q` passed all 54 tests.
- Frontend on Windows with Node 26.13.1 and npm 11.20.0. A clean `npm ci` succeeded from the lockfile, then `npm run lint`, `npm test` (6 passed), and `npm run build` passed.
- Headless Chrome at `http://localhost:5173` verified registration and field errors, login and invalid credentials, account retrieval, route guards, refresh with the session intact, logout before and after refresh, mobile layout at 360 px, connection retry, and the not-found page. A separate HTTP smoke test verified Django's same-origin acceptance and cross-origin CSRF rejection through Vite.

## Stage B — Human verification passed on 12 December 2026

- The user personally passed **15/15 manual acceptance checks**, including connection failure and recovery.
- The user independently verified **54 backend tests passed**, **6 frontend tests passed**, **ESLint passed with zero warnings**, and **the Vite production build passed**.
- The user approved the milestone and will personally stage, commit, and push the changes.

## Decisions and remaining work

- The Vite proxy preserves the browser's Host and Origin for Django CSRF validation. The frontend keeps the CSRF token in memory, adopts the token returned by login, and consults `/api/auth/me` on page load. React Context owns session state. React Query and charting remain part of the later data and analytics work.
- Tasks 1.9–1.10 are **Not started** and await explicit authorization. They cover nginx, the CI skeleton and the Phase 1 review.
- The Phase 3 reference scripts named in `5_development_plan.md` §3 are absent from this checkout. Obtain them before the required Phase 3 verification spikes.
