# APIWatch implementation progress

## Phase 1 — Foundation

- Tasks 1.1–1.6 were completed before the current batch.
- Task 1.7, **React and Vite application shell**, and Task 1.8, **Vite proxy and authentication integration**, are **Approved and committed**. The user passed 15/15 manual checks and independently confirmed 54 backend tests, six frontend tests, lint with zero warnings, and the production build. Local and remote `main` matched at `a9e8db8` at the start of this batch.
- Task 1.9, **nginx single-origin configuration**, and Task 1.10, **CI skeleton and Phase 1 review**, are **Approved, awaiting manual commit and push**. Agent verification and human acceptance passed. Phase 1 remains open until the user pushes the milestone and both hosted CI jobs (**Backend** and **Frontend**) pass.
- Earlier milestones include Django and app setup (`ff24671`), PostgreSQL configuration (`2683ac8`), the custom user and migration (`cde882d`), and session authentication with API tests (`9f74b91`). At orientation, `main` and the local `origin/main` reference both pointed to `9f74b91`.
- All five authoritative specifications are v1.2.1 (Errata 1).

## Tasks 1.9–1.10 Stage A — Agent verification on 12 December 2026

- **Backend:** WSL Python 3.14.4, Django 5.2.20, PostgreSQL 16.16 in UTC. Dependency installation, `pip check`, Ruff, Django checks, migration drift checks, and `migrate --noinput` passed. The full pytest suite passed all 54 tests.
- **Frontend:** Windows Node 26.13.1 and npm 11.20.0. Clean `npm ci`, lint, all six tests, and the production build passed.
- **nginx:** Both Compose configurations and nginx 1.30.9 syntax passed. A container probe reached loopback-bound WSL Django via `host.docker.internal:8000`. At `http://localhost:8080`, the smoke script verified production assets, direct SPA routes, preserved API errors, registration, login, profile, HttpOnly/SameSite cookies, CSRF rejection with missing or stale tokens or an untrusted Origin, and logout. Headless Chrome verified the signed-in empty dashboard, refresh and logout. Login, profile and logout also passed in Chrome through the existing Vite origin on port 5173.
- **CI:** actionlint 1.7.12 accepted the workflow. The jobs run independently on Ubuntu with Python 3.14 and PostgreSQL 16, or Node 26 and the npm lockfile. Hosted execution awaits the user's push.
- **Phase 1 review:** The repository has all seven Django apps, environment-backed settings, the PostgreSQL Compose service, custom user and migrations, the session API with CSRF, React/Vite auth, nginx, CI, tests, and startup documentation. The agent verified the single-origin acceptance flow.

## Tasks 1.9–1.10 Stage B — Human verification passed on 12 December 2026

- The user personally passed **10/10 manual acceptance checks** and approved both tasks for manual commit and push.
- The user independently confirmed healthy PostgreSQL, both Compose configurations, nginx syntax, and the nginx smoke flow for registration, login, profile, CSRF rejection, cookie flags, and logout.
- Independent checks also passed for **54 backend tests**, **6 frontend tests**, Ruff, ESLint, Python dependency integrity, Django system checks, migration drift, the Vite production build, and actionlint.
- **Hosted GitHub Actions is pending.** After the user's push, verify both jobs for that commit using the [CI instructions](../README.md#run-the-ci-checks-locally).

## Decisions and remaining work

- The Vite proxy preserves the browser's Host and Origin for Django CSRF validation. The frontend keeps the CSRF token in memory, adopts the token returned by login, and consults `/api/auth/me` on page load. React Context owns session state. React Query and charting remain part of the later data and analytics work.
- The separate nginx Compose project binds to Windows loopback and reads the production build from a read-only mount. HTTPS and production deployment remain in Phase 8. Ruff checks syntax and undefined names without reformatting scaffolded apps.
- Next batch after Phase 1 closes and the user authorizes it is Phase 2, Monitor Management.
- The Phase 3 reference scripts named in `5_development_plan.md` §3 are absent from this checkout. Obtain them before the required Phase 3 verification spikes.
