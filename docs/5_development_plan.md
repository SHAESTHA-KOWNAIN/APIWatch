# APIWatch — Development Plan

**Version:** 1.2.1 (errata 1) · see `1_PRD.md` §10 for the change log and §11 for trade-offs.

## 1. Tech Stack

React · Django + DRF (session auth + CSRF) · PostgreSQL 16 · Redis · Celery + Beat (prefork) · Docker Compose · pytest · Locust/k6. Libraries added in v1.2: `httpcore`, `dnspython`. No new infrastructure.

## 2. Phase Overview

| # | Phase | Priority | Estimate (working days) | Outcome |
|---|---|---|---|---|
| 1 | Foundation | Essential | 4–6 | Django + React + PostgreSQL + session auth |
| 2 | Monitor management | Essential | 4–6 | CRUD, budget rule, URL validation, SSRF address policy |
| 3 | Monitoring engine | Essential | 9–13 | Dispatcher, claim/lease/fencing, sweeper, SSRF-safe client, attempts |
| 4 | Incident management | Essential | 5–7 | Retries, incident state machine, resume/abandon logic |
| 5 | Notifications | Essential | 4–6 | Transactional alert rows, at-least-once delivery |
| 6 | Analytics | Essential | 6–8 | Uptime + coverage, rollups, graphs, status pages |
| 7 | Reliability | Advanced | 5–7 | Caching, failure injection, structured logs, health |
| 8 | Production readiness | Advanced | 5–7 | Deploy, full test suite, load test, README |
| 9 | Extensions | Optional | – | Multi-region, escalation, maintenance windows |

**Total for phases 1–8: about 42–60 working days.** These are planning guesses for a first implementation with several unfamiliar technologies, not measurements. Time Phases 1 and 2, then rescale the rest. Phase 3 is the riskiest; if time is short, cut Phase 9 and part of Phase 7, never the claim/fencing or SSRF work.

---

## Phase 1 — Foundation
- [ ] Repo layout: `backend/`, `frontend/`, `docker-compose.yml`, `docs/` (these files).
- [ ] Django project and apps (`accounts`, `monitors`, `checks`, `incidents`, `alerts`, `analytics`, `status`).
- [ ] PostgreSQL in Compose, UTC timezone, settings from environment.
- [ ] Custom user model; register/login/logout with **session cookies and CSRF**; `GET /api/auth/csrf`.
- [ ] nginx single-origin config; Vite dev proxy; CORS disabled.
- [ ] React shell: routing, login/register, API client that sends `X-CSRFToken`.
- [ ] CI skeleton (lint, tests, PostgreSQL service).

**Done when:** a user can register, log in and see an empty dashboard through the single origin.

## Phase 2 — Monitor Management
- [ ] `Monitor` model with the schema's CHECK constraints, including `chk_budget_fits_interval`.
- [ ] API validation of the time-budget rule with a helpful error (maximum allowed values); UI presets for 1-minute monitors.
- [ ] URL validation: scheme, host, no userinfo.
- [ ] **SSRF address policy** (`is_allowed_ip`) with its full address-table test, and creation-time resolution check.
- [ ] CRUD scoped to the owner; pause/resume (pause touches nothing else; resume sets `next_check_at = now()`).
- [ ] React list/create/edit forms.
- [ ] **One** `update_monitor()` service function performs every edit and increments `config_version` when any of `url`, `timeout_seconds`, `retry_count`, `retry_delay_seconds`, `expected_status_codes`, `max_redirects` changes. Block admin/shell edits of those fields or add a trigger. (Aborting queued runs is wired in Phase 3, once runs exist.)
- [ ] Delete endpoint with a confirmation dialog stating that monitoring history, incidents, alert logs and rollups are **permanently deleted** (hard delete; no soft delete in the MVP).
- [ ] Tests: ownership isolation, budget rule (API and DB), URL cases, address table, and a test that fails if any of the six execution fields can change without a `config_version` bump.

**Done when:** monitors can be managed from the UI and unsafe or over-budget monitors are rejected.

## Phase 3 — Monitoring Engine
Start with a **spike day on your own machine**. Do not begin the engine until all three pass on your PostgreSQL, Celery and Redis versions: (1) load `4_database_schema.md` and run `reference/test_db.py` and `test_race.py`; (2) run `reference/test_ssrf.py`; (3) run `reference/spike_celery/run_spike.py` (per-call hard/soft limits, redelivery, `kill -9`, `SIGSTOP`). If the Celery spike fails, the lease argument in Arch §3.5 must be revisited before any engine code is written.

Build Phase 3 in three stages, each shippable:
- **3a:** dispatcher with snapshot, claim (own transaction, blocked-claim handling), single attempt with fenced writes, sweeper (abort and re-enqueue), the validated-IP connection backend.
- **3b:** resume after lease expiry, `ABANDONED` handling, soft-limit handler, `Q:abort_run`.
- **3c:** SSRF hardening: `dnspython` adapter, deadline streams, redirects, the full test file.
- [ ] `CheckRun`/`CheckAttempt` models matching the schema (lifecycle statuses, lease columns, `check_config`, `config_version`). Workers read the **run's snapshot**, never the monitor row.
- [ ] Wire `Q:abort_queued` into pause (`PAUSED`) and into `update_monitor()` when `config_version` bumps (`CONFIG_CHANGED`).
- [ ] Dispatcher (`Q:dispatch`) as a Beat task every 15 s; post-commit enqueue with failure tolerated.
- [ ] Claim, resume, abandon and fenced writes (`Q:claim`, `Q:abandon_on_claim`, `Q:attempt_*`, `Q:lock_run`), with lease/limit sizing from the monitor's budget (Arch §3.5).
- [ ] Celery configuration: prefork, `acks_late`, `prefetch_multiplier=1`, per-call `time_limit`/`soft_time_limit`; DB `statement_timeout`/`lock_timeout`.
- [ ] `safe_http` module: productionise Appendix A with a real `dnspython` resolver adapter, error-type mapping, and the full SSRF test file (NFR-6).
- [ ] Single-attempt `run_check` first; record run and attempt; expected-status parsing; redirect evaluation of the final response.
- [ ] Sweeper (`Q:sweep_abort`, `Q:sweep_reenqueue`) every 30 s.
- [ ] Claim conflict handling: claim in its own `transaction.atomic()`, `IntegrityError` caught outside it, blocked claims return quietly and leave the run `QUEUED`.
- [ ] Tests: concurrent dispatchers, racing claims, a claim blocked by a running sibling (zero rows) and a raced one (handled violation, rollback before reuse), resume after lease expiry, fencing, slot expiry, sweeper never touches a valid lease, broker-down leaves `QUEUED` rows, an edit while a run is queued/running.

**Done when:** monitors are checked on schedule, duplicates are impossible under a concurrency test, and `kill -9` of a worker leaves a recoverable run.

## Phase 4 — Incident Management
- [ ] Retry loop with in-loop delay; attempts counted by determinate outcome only.
- [ ] Resume logic: existing `SUCCESS` → finalise `UP`; budget exhausted → `DOWN`; otherwise continue at the next attempt number.
- [ ] Finalisation transaction in the fixed lock order (monitor, then run): guards first (monitor deleted → stop; lease lost → stop; `config_version` mismatch → `CONFIG_CHANGED`; paused → record only), then the incident decision table (Arch §3.6).
- [ ] `ABORTED` handling (no state change); soft-time-limit handler.
- [ ] Derived display states (Pending, Operational, Down, Paused, Unverified).
- [ ] Incident endpoints and UI (show "open, monitoring paused" where relevant).
- [ ] Tests: a stale result after an edit opens no incident; a result finishing under pause is recorded but resolves nothing; deleting a monitor mid-run produces no error; fail-fail-success is `UP` with 3 attempts; three failures open **one** incident; repeated failures update it; recovery closes it; **pause with an open incident**; **`UNKNOWN→UP` with an open incident**; `ABORTED` changes nothing; double finalisation is fenced.

**Done when:** you can kill a test server, see exactly one incident, pause and resume the monitor, bring the server back, and see it resolve correctly.

## Phase 5 — Notifications
- [ ] Alert rows created inside the incident transaction (`Q:alert_insert`); `dedup_key` and deterministic `Message-ID`.
- [ ] `send_alert` with `Q:alert_claim`, SMTP timeout 10 s, a **30 s hard time limit**, `Q:alert_sent`/`Q:alert_fail`; alert sweep (`Q:alert_sweep`) and `Q:alert_expire` for rows stuck at the fifth attempt.
- [ ] Email templates for DOWN and UP.
- [ ] Mailpit/MailHog for development.
- [ ] Tests: duplicate intent is a no-op; SMTP failure retried then `FAILED`; crash between send and `SENT` produces a documented duplicate rather than a lost alert.

**Done when:** one `DOWN` and one `UP` alert row per incident, delivered, with failure behaviour demonstrated.

## Phase 6 — Analytics
- [ ] Uptime and **coverage** queries (`Q:uptime_coverage`, `Q:uptime_rollups`), tested on a hand-calculated dataset with an **interval change**, a pause, aborted runs and a young monitor.
- [ ] Hourly rollup with a 24-hour lookback; `rebuild_rollups` command.
- [ ] Metrics endpoint returns uptime **and** coverage, plus response-time series.
- [ ] Dashboard summary endpoint.
- [ ] `StatusPage` with **backend ownership validation** and the allow-list public serializer; cross-user tests.
- [ ] React: response-time chart, uptime and coverage with the explanatory text, low-coverage notice (< 95%), public status page.

**Done when:** graphs, uptime and coverage match a seeded dataset and one user cannot place another's monitor on a page.

## Phase 7 — Reliability
- [ ] Redis caching for the dashboard summary and public status with invalidation on state change; before/after latency numbers.
- [ ] Idempotency audit: replay every task twice and confirm no duplicates.
- [ ] Failure injection: `kill -9` a worker mid-request; stop Redis; stop PostgreSQL; stop SMTP; stall the database beyond `statement_timeout`; stop all workers for 10 minutes. Compare outcomes with Arch §8.
- [ ] Structured JSON logging with the event names in NFR-10; URL redaction.
- [ ] Login and monitor-creation rate limiting.
- [ ] `/healthz`, stale-run and queue-lag metrics, nightly `current_status` vs incident drift check.

**Done when:** each failure-mode row in Arch §8 has been reproduced and the observed result matches or the document is corrected.

## Phase 8 — Production Readiness
- [ ] Production Dockerfiles and Compose (nginx, gunicorn, postgres, redis, worker, beat).
- [ ] Deploy on one machine with HTTPS; optional egress rules for the worker.
- [ ] Retention jobs (14 d / 30 d / 13 months).
- [ ] Full test suite in CI with coverage.
- [ ] Load test (§4) and a README that states measured results and the first bottleneck.

## Phase 9 — Extensions (optional)
Multi-region workers and aggregated status; escalation stages; maintenance windows (excluded from coverage's denominator only once they are modelled); Slack/webhook alerts; `check_runs` partitioning; HEAD support (needs a schema migration).

---

## 3. Verification Already Performed on the Design (v1.2)

The design's riskiest mechanisms were built and tested before the documents were finalised. The files are in `reference/`.

| Suite | What it covers | Result |
|---|---|---|
| `test_db.py` | Loads the schema from `4_database_schema.md` into PostgreSQL 16 and runs the labelled queries from the document: budget CHECK, dispatch idempotency and no back-fill, configuration snapshot and edit handling, claim, duplicate delivery, lease expiry and resume, abandoned attempts, fencing, claim limit, slot expiry, blocked and raced claims (including the failed-transaction behaviour), sweeper rules and slot-scaled damping, incident decision table, pause/resume semantics, delete mid-run, one open incident, coverage with an interval change, rollups (idempotent, late data), alert claim/retry/FAILED and the stuck-alert recovery | 81 checks pass |
| `test_race.py` | 6 concurrent dispatchers over 300 monitors; 8 racing workers claiming and resuming 300 runs | exactly one run per slot, one winner per claim and per resume |
| `test_ssrf.py` | The Appendix A client against local HTTP/TLS servers (see Arch §3.9) | 30 checks pass |
| `spike_celery/` | Celery 5.7 + Redis, prefork: per-call hard/soft limits (including a blocked `recv`), limits counted from execution start, redelivery after a hard kill (none) and after `kill -9` (yes, but harmless), frozen child killed | behaviour as documented in Arch §3.5 |

**Not covered by these suites:** Beat, a frozen or paused Celery *parent* process or container, gevent/thread pools, Redis visibility-timeout redelivery, the `dnspython` adapter, SMTP, Redis outages, real networks, the Django ORM/migration layer, and performance. Phase 3 and 7 must test those; do not assume them.

To reproduce: start PostgreSQL, create a database, adjust the connection settings and the doc path at the top of the scripts, create a self-signed certificate for `apiwatch-test.example` (see the comment in `test_ssrf.py`), and run `python test_db.py`, `python test_race.py`, `python test_ssrf.py`.

## 4. Load Testing Plan (Phase 8)

1. Build a **synthetic target** with configurable latency, error rate, and slow-drip mode.
2. Seed 100, 500, then 1,000 one-minute monitors (respecting the budget rule).
3. Measure: runs completed per minute, queue lag (`started_at − scheduled_for`), `QUEUED` age, worker CPU/memory, DB connections and write rate, sweeper actions, dashboard p95 with and without cache.
4. Find the first bottleneck. Expect process memory (prefork) or database connections before CPU; record the worker concurrency at which lag starts to grow.
5. Apply one fix, re-measure, and record both numbers. Switching pools (gevent/threads) requires re-validating the hard-limit argument in Arch §3.5.

## 5. Interview Talking Points Checklist

- [ ] Concurrent throughput and its measured ceiling.
- [ ] Duplicate prevention: unique slot + conditional claim + fenced lease + partial unique indexes, and why the Redis lock was removed.
- [ ] How the lease is sized and why the sweeper cannot take a live worker's run (and the residual frozen-process case).
- [ ] Crash handling: `ABANDONED` attempts, resume at the next attempt, aborted slots, effect on coverage.
- [ ] Why the incident, not the previous status, decides state; what pausing and monitoring outages do.
- [ ] Why coverage exists next to uptime, and how interval changes are handled.
- [ ] Alert delivery: at-least-once, why not exactly-once, what the dedup key and Message-ID do.
- [ ] SSRF: validated-IP connect with preserved SNI, rebinding, redirects, proxies, deadline.
- [ ] Redis cache before/after; `EXPLAIN ANALYZE` on incident history; load-test results.

## 6. Review Checklist (all addressed in v1.2)

- [x] CheckRun and CheckAttempt entities, with a lifecycle and lease
- [x] Uptime formula, coverage and missing/paused policy
- [x] UNKNOWN means "never checked"; display states derived
- [x] GET-only, redirect and URL-privacy behaviour defined
- [x] SSRF: validated IP, SNI, rebinding, redirects, IPv4-mapped IPv6, proxies, deadline
- [x] Authentication (sessions + CSRF) and ownership, including status pages
- [x] Overlap prevention (single mechanism) and lost-dispatch recovery
- [x] Data retention policy
- [ ] Automated tests (specified; written phase by phase)
- [ ] Structured logs and worker health (specified; built in Phase 7)
