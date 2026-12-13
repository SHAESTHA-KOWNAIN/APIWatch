# APIWatch implementation progress

The five authoritative specifications are v1.2.1 (Errata 1). The user owns Git staging, commits and pushes.

## Phase 1 — Foundation

**Approved and committed.** Tasks 1.1–1.10 are complete. The user confirmed the push and successful hosted GitHub Actions CI #1 (58 seconds). Batch A started on a clean `main` matching `origin/main` at `1b165c4`.

- Tasks 1.1–1.6 established Django and seven apps (`ff24671`), Compose PostgreSQL in UTC (`2683ac8`), the custom user and migration (`cde882d`), and the session API with CSRF (`9f74b91`).
- Tasks 1.7–1.8 added the React/Vite shell, route guards and same-origin authentication (`a9e8db8`). Human acceptance passed 15/15 checks.
- Tasks 1.9–1.10 added loopback-only local nginx and backend/frontend CI (`1b165c4`). The nginx smoke test, human acceptance (10/10), 54 backend tests, six frontend tests, lint, migrations and production build passed. See [local verification](../README.md#verify-the-production-build-locally-through-nginx).

## Phase 2 — Monitor Management

- **Batch A — Approved, awaiting manual commit and push.** 2.1 Monitor model, database constraints and migrations. 2.2 Time-budget and execution configuration validation. 2.3 URL validation and SSRF address policy.
- **Batch B — Not started.** 2.4 Owner-scoped monitor CRUD API. 2.5 Monitor update service, configuration versioning, pause/resume. 2.6 Backend integration and security regression tests.
- **Batch C — Not started.** 2.7 React monitor list, create/edit forms and management actions. 2.8 End-to-end verification and Phase 2 review.

## Batch A verification on 13 December 2026

- Stage A passed on WSL Python 3.14.4, Django 5.2.20 and PostgreSQL 16.16 in UTC. Live inspection confirmed all 19 columns including the bigint identity, defaults, eight CHECKs, owner index, partial active due index and owner FK with `ON DELETE CASCADE`. Applied, reversed and reapplied `monitors.0001_initial` in a disposable database only for the reversal test. Both forward schemas matched development and raw SQL cascades passed. Development remained migrated.
- After review, **265 backend tests** passed (54 existing and 211 Batch A), plus Ruff, pip integrity, Django and migration checks. Earlier Batch A verification passed frontend lint, all six frontend tests, the production build and the nginx smoke test with a disposable PostgreSQL database.
- Application validation matched the PostgreSQL budget expression across 32,400 configurations, including the 30-second overhead. Independent maxima matched for all 9,847 rejected combinations. The specifications leave the status grammar open. Batch A accepts one ASCII three-digit code or one inclusive, nondecreasing range within 100–599.
- Review fixed ambiguous hexadecimal hosts and international hostname normalization with nontransitional UTS #46 (`idna==3.22`). Creation checks use cancellable `dnspython==2.9.2` lookups under one five-second deadline and reject late results. Only a missing record type allows single-family success. Socket auditing recorded zero network attempts across 134 SSRF tests. No HTTP requests are made to monitor targets.
- **Stage B — Human verification passed.** The user confirmed 15/15 acceptance checks, Django shell tests A–E, the PostgreSQL schema and resolution of all three security review findings. Independent verification passed 265 backend tests (including 134 SSRF tests), six frontend tests, migration consistency, dependency integrity, Ruff, ESLint and the production build.
- Batch B requires separate authorization. Task 2.5 must route execution edits through `update_monitor()` and guard direct edits. Bulk writes bypass application validation.

## Later dependencies

The Phase 3 reference scripts named in `5_development_plan.md` §3 are absent from this checkout. The new address tests are project tests. Obtain the originals before the required Phase 3 spikes. Creation-time validation alone cannot prevent rebinding. Phase 3 must validate every connection and redirect and connect to a validated IP with the original TLS hostname.
