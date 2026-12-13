# APIWatch implementation progress

The five authoritative specifications are v1.2.1 (Errata 1). The user owns Git staging, commits and pushes.

## Phase 1 — Foundation

**Approved and committed.** Tasks 1.1–1.10 are complete. The user confirmed the push and successful hosted GitHub Actions CI #1 (58 seconds). Batch A started on a clean `main` matching `origin/main` at `1b165c4`.

- Tasks 1.1–1.6 established Django and seven apps (`ff24671`), Compose PostgreSQL in UTC (`2683ac8`), the custom user and migration (`cde882d`), and the session API with CSRF (`9f74b91`).
- Tasks 1.7–1.8 added the React/Vite shell, route guards and same-origin authentication (`a9e8db8`). Human acceptance passed 15/15 checks.
- Tasks 1.9–1.10 added loopback-only local nginx and backend/frontend CI (`1b165c4`). The nginx smoke test, human acceptance (10/10), 54 backend tests, six frontend tests, lint, migrations and production build passed. See [local verification](../README.md#verify-the-production-build-locally-through-nginx).

## Phase 2 — Monitor Management

- **Batch A — Approved and committed.** 2.1 Monitor model, database constraints and migrations. 2.2 Time-budget and execution configuration validation. 2.3 URL validation and SSRF address policy. The user confirmed push and hosted CI success. Batch B started on clean `main` matching `origin/main` at `836c9e3`.
- **Batch B — Approved and committed.** 2.4 Owner-scoped monitor CRUD API. 2.5 Monitor update service, configuration versioning, pause/resume. 2.6 Backend integration and security regression tests. Batch C started from clean `main` at `92c016b`, matching `origin/main`. The user confirmed hosted CI #3 passed.
- **Batch C — Approved, awaiting manual commit and push.** 2.7 React monitor list, create/edit forms and management actions. 2.8 End-to-end verification and Phase 2 review. Both tasks passed human verification.

## Batch A verification on 13 December 2026

- Stage A passed on WSL Python 3.14.4, Django 5.2.20 and PostgreSQL 16.16 in UTC. Live inspection confirmed all 19 columns including the bigint identity, defaults, eight CHECKs, owner index, partial active due index and owner FK with `ON DELETE CASCADE`. Applied, reversed and reapplied `monitors.0001_initial` in a disposable database only for the reversal test. Both forward schemas matched development and raw SQL cascades passed. Development remained migrated.
- After review, **265 backend tests** passed (54 existing and 211 Batch A), plus Ruff, pip integrity, Django and migration checks. Earlier Batch A verification passed frontend lint, all six frontend tests, the production build and the nginx smoke test with a disposable PostgreSQL database.
- Application validation matched the PostgreSQL budget expression across 32,400 configurations, including the 30-second overhead. Independent maxima matched for all 9,847 rejected combinations. The specifications leave the status grammar open. Batch A accepts one ASCII three-digit code or one inclusive, nondecreasing range within 100–599.
- Review fixed ambiguous hexadecimal hosts and international hostname normalization with nontransitional UTS #46 (`idna==3.22`). Creation checks use cancellable `dnspython==2.9.2` lookups under one five-second deadline and reject late results. Only a missing record type allows single-family success. Socket auditing recorded zero network attempts across 134 SSRF tests. No HTTP requests are made to monitor targets.
- **Stage B — Human verification passed.** The user confirmed 15/15 acceptance checks, Django shell tests A–E, the PostgreSQL schema and resolution of all three security review findings. Independent verification passed 265 backend tests (including 134 SSRF tests), six frontend tests, migration consistency, dependency integrity, Ruff, ESLint and the production build.

## Batch B — API and service decisions

- After focused review on 13 December 2026, **375 backend tests** passed (265 existing, 90 API, 20 service). Four tests confirmed lock contention through PostgreSQL. A separate connection deleted a monitor during DNS validation and PATCH returned 404. Ruff, pip integrity, Django checks, migration checks and the two-session HTTP script passed. Earlier Batch B checks passed ESLint, six frontend tests, Vite build, nginx syntax and authentication smoke.
- Review fixed reverse FK ownership transfers and base-manager writes. Applied state-only migration `0002_guard_base_manager` (no table changes). For non-bulk reverse adds or insert conflicts, catch errors outside an explicit savepoint if continuing an outer transaction. Numeric settings require JSON integers. Pause, resume and delete accept no body or an empty object. The acceptance script attempts fixture cleanup and logout on assertion failures.
- **Stage B — Human verification passed.** The user independently confirmed all 18 acceptance checks, 375 backend tests (23.31 seconds), four focused PostgreSQL concurrency tests (3.39 seconds), both monitor migrations applied without drift, and passing dependency, Ruff and Django checks. PostgreSQL was healthy, nginx configuration was valid, anonymous monitor access returned 403, and both nginx authentication and two-session monitor HTTP checks passed. Database inspection confirmed zero remaining monitors. Frontend lint, six tests and the production build passed. All six focused review findings were resolved.

## Batch C — Monitor dashboard

- The authenticated dashboard uses a fresh React Query client per mounted account, with account-keyed list and detail queries, no polling and no unsafe retries. The existing session client supplies CSRF. Mutations update cached rows after server confirmation and invalidate the list.
- Forms send only writable fields and changed PATCH values. Both one-minute presets fit within 55 seconds and change only budget settings. The list shows the destination without its query or fragment. Editing loads the complete saved URL for its owner.
- Active UNKNOWN monitors show Pending first check until any health result is confirmed. Paused takes precedence. Confirmed health older than three intervals or missing a completion timestamp shows Unverified. Exactly three intervals is still fresh. The client changes no stored health.
- Stage A passed. All 375 backend tests and 18 frontend tests passed, including six existing frontend tests. Dependency integrity, Ruff, Django checks, both applied migrations, `npm ci`, ESLint and Vite build passed. PostgreSQL was healthy, nginx syntax and both HTTP smoke scripts passed, and nginx served the current production shell at `/` and `/dashboard`.
- Focused review passed with **21 frontend tests**, ESLint and Vite build. Offline writes fail without reconnect replay, Edit loads a fresh draft baseline, and create confirmation deduplicates by ID. The list omits URL userinfo, queries and fragments and falls back for malformed timestamps. Tests cover account isolation after a late write and session expiry during a write. Both nginx smoke scripts passed again, and nginx served byte-identical production HTML, JavaScript and CSS. The backend suite remains at the previously verified 375 tests.
- Phase 2 review verified the monitor schema and budget CHECK, shared validators, owner-scoped API, guarded configuration edits, versioning and concurrency, plus the React forms, both presets and permanent deletion dialog. All five focused review findings were resolved.
- **Stage B — Human verification passed.** The user confirmed all 25 Chrome checks at `http://localhost:8080`, including creation, editing, pause, resume and permanent deletion. Budget validation accepted exactly 60 seconds and rejected 61 seconds. Destination security, validation feedback, account and logout cache isolation, network failure and retry, absence of offline mutation replay, fresh configuration on reopening Edit, responsive layout and keyboard accessibility all passed.
- **Phase 2 implementation and human acceptance are complete.** Hosted CI is pending manual commit and push. Engine work and its reference spikes remain deferred.
- Non-blocking UI polish for later includes clearing stale success notifications when a new operation begins, improving submit-button feedback for invalid forms, and improving field alignment when inline validation errors appear.
- Session-authenticated, CSRF-protected routes follow Architecture §4. Lists are unpaginated, ascending by ID. FR-5's eight inputs are writable. GET is fixed, owner comes from the session and escalation is deferred. Unsupported and managed inputs return 400 on create and PATCH. Missing and unowned objects return the same 404.
- Creation is due immediately. PATCH validates submitted URLs before locking, including repeated URLs. Omitted URLs skip DNS. Under a PostgreSQL row lock, `update_monitor()` merges the patch, validates the budget and bumps the version once for actual execution changes, scheduling an immediate check. Interval and name edits preserve the schedule.
- Pause and resume return 200 with the monitor. Repeats are no-ops. Only a paused-to-active transition schedules a fresh check. Deletion is permanent. Model and manager guards prevent ordinary direct configuration edits and bulk inserts. Admin remains unregistered. Privileged SQL, private ORM paths and manually constructed plain querysets bypass application guards. Existing database tests use the latter to retain direct constraint coverage.
- Phase 3 must abort queued runs in the locked edit/pause transactions (`CONFIG_CHANGED` / `PAUSED`). Finalization must discard stale versions and record paused results without changes to health, incidents or alerts. Login and creation rate limiting remain scheduled for Phase 7 under NFR-9.

## Later dependencies

The Phase 3 reference scripts named in `5_development_plan.md` §3 are absent from this checkout. The new address tests are project tests. Obtain the originals before the required Phase 3 spikes. Creation-time validation alone cannot prevent rebinding. Phase 3 must validate every connection and redirect and connect to a validated IP with the original TLS hostname.
