# APIWatch — Product Requirements Document (PRD)

**Version:** 1.2.1 (errata 1 to v1.2; supersedes v1.1) · **Type:** Backend-focused portfolio project
**Goal:** An automated website/API monitoring platform that checks endpoint health, tracks latency and uptime, confirms outages with retries, sends email alerts, and exposes incident history, graphs and a public status page.

Companion documents: `2_requirements.md`, `3_architecture.md`, `4_database_schema.md`, `5_development_plan.md`.

---

## 1. Problem Statement

Website and API owners cannot check endpoints around the clock. APIWatch schedules automated health checks, records response time and availability, confirms outages with retries, notifies the owner, and shows current status and history.

## 2. Success Criteria

- Users can add, edit, pause/resume and delete monitors with intervals of **1, 5 or 10 minutes**.
- Checks run in the background, never block web requests, and never run concurrently for the same monitor.
- A scheduled check is never silently lost: if the broker, a worker or the process dies, the check is recovered or explicitly recorded as aborted.
- Transient blips are separated from real outages by retry logic before alerting.
- Uptime is reported together with **coverage**, so a gap in monitoring can never read as perfect health.
- One incident and one `DOWN`/`UP` alert per transition. A crash can cause, at worst, a rare duplicate email, and never a missing one.
- The system is measured by load test, and bottlenecks are understood and documented.

## 3. Target Users

1. **Developer / indie maker:** monitors a portfolio or side-project API and wants an email when it goes down.
2. **Backend / full-stack engineer:** tracks latency over weeks, reviews incident timelines after deployments, shares a public status page.

## 4. Scope

### In scope (MVP)
1. Registration/login (session cookie + CSRF); every monitor belongs to one user.
2. Monitor CRUD and pause/resume.
3. Scheduled **GET** checks over HTTP(S) at 1/5/10 minute intervals.
4. Failure detection: unexpected status, timeout, DNS/TLS/connection errors, redirect problems, blocked destinations.
5. Response-time tracking (time to response headers, in ms).
6. Retry logic before declaring `DOWN`.
7. Uptime % **and coverage %** over 24h / 7d / 30d / 90d.
8. Incidents and deduplicated email alerts.
9. Dashboard, performance graphs, and a public status page with explicit monitor selection.

### Phase 2 (advanced)
Redis caching and rate limiting, multi-region checks, alert escalation, maintenance windows.

### Out of scope
HEAD and other HTTP methods, non-HTTP checks, custom request headers or auth secrets, SMS/Slack, billing, Kubernetes.

## 5. Key Product Decisions

| Topic | Decision |
|---|---|
| Scheduled check vs. HTTP requests | `CheckRun` (one scheduled slot) vs. `CheckAttempt` (one HTTP request) |
| Execution ownership | The run row is the work item; workers claim it with a fenced lease |
| Crashed run | Resumed from the next attempt; the interrupted attempt is recorded `ABANDONED` |
| Source of truth for "down" | The **open incident**, not the previous status |
| Pausing a `DOWN` monitor | Incident stays open silently; only a real successful check after resumption resolves it. A check finishing *during* the pause is recorded but cannot resolve it |
| Monitor edits | `config_version` bump; each run executes a frozen `check_config` snapshot; a stale result is discarded and never touches an incident |
| Deleting a monitor | Permanent hard delete (cascade) with a clear UI warning; no soft delete in the MVP |
| Uptime | `successful completed runs / completed runs` |
| Coverage | `Σ slot_seconds of completed runs / window`; paused and missed time is uncovered |
| HTTP method | GET only |
| Redirects | Followed up to 5 hops (configurable 0–10); the **final** response is evaluated |
| Regions | One (`default`) in the MVP |
| Auth | Session cookies + CSRF, one origin behind nginx |
| Deployment | Single machine, Docker Compose |

## 6. Monitor State Model

Stored `current_status` is **last confirmed endpoint health**: `UNKNOWN` (never checked), `UP` or `DOWN`. It is a cache of the open incident and is never overwritten because a monitor was paused or APIWatch itself was unhealthy.

Shown state is derived at read time:

| Shown as | When |
|---|---|
| Pending first check | `UNKNOWN`, active |
| Operational / Down | `UP` / `DOWN`, active, checks fresh |
| Paused (last known: …) | `is_active = false` |
| Unverified (last known: …) | active, but no completed check within 3× the interval |

A monitoring outage can therefore never be displayed as a recovery, and can never resolve an incident.

## 7. Release Phases

See `5_development_plan.md` (9 phases, Phases 1–6 essential).

## 8. Interview-Readiness Goals

Be able to demonstrate, with measurements: concurrent throughput; how duplicate checks are prevented (claim + lease + fencing + unique indexes); timeout and retry handling; duplicate-email handling and its honest limits; cache effect on dashboard latency; index effect on incident queries; what happens when a worker is killed mid-request; and load-test results with the first bottleneck found.

## 9. Open Items

- Email provider (SMTP vs. a free-tier API provider).
- Whether to expose the 95% low-coverage notice threshold as a setting.
- Region list for Phase 2.

---

## 10. Change Log: v1.1 → v1.2

| # | Change | Where |
|---|---|---|
| 1 | Retries no longer conflict with the unique run key. The unique key now only makes **dispatch** idempotent; a task redelivery is handled by a conditional **claim**, which resumes an expired run | Arch §3.3–3.4, Schema §3.2 |
| 2 | Lost-dispatch recovery: the dispatcher inserts a `QUEUED` run in the same transaction that advances the schedule, and a sweeper re-enqueues it. The run row *is* the outbox (no extra table) | Arch §3.2, §3.5; Schema §3.1, §3.4 |
| 3 | Overlap prevention is one mechanism: a database lease with **fencing** plus a partial unique index (one `RUNNING` run per monitor). The Redis lock was **removed** | Arch §3.3, §3.5 |
| 4 | Run lifecycle `QUEUED → RUNNING → UP/DOWN/ABORTED`; `started_at` nullable; lease columns added | Schema §1–2 |
| 5 | Endpoint health is separated from monitoring health with **derived** display states; no stored monitoring-health enum. `UNKNOWN` now means only "never checked" | PRD §6, Arch §3.6 |
| 6 | Coverage added and defined from per-run `slot_seconds`, so interval changes cannot distort history | Schema §4 |
| 7 | SSRF: the connection is made to a validated IP while the hostname is preserved for SNI and certificate verification; redirects, rebinding, IPv4-mapped IPv6, proxies and a hard wall-clock deadline covered, with a verified reference implementation | Arch §3.9 |
| 8 | Alerts are created in the incident transaction and delivered **at-least-once**. "Exactly one email" wording removed | Arch §3.7, Req FR-25 |
| 9 | Rollups recompute the last 24 hours and gain a rebuild command | Schema §3.6 |
| 10 | Status-page ownership validated at the backend; public output uses an allow-list serializer | Arch §3.10, Req FR-4 |
| 11 | Attempts are written *before* the request is sent; unreported attempts become `ABANDONED` (indeterminate), excluded from uptime | Schema §1, Arch §3.4 |
| 12 | Incident logic keyed on the open incident, not the previous status. Fixes a bug where `UNKNOWN → UP` left an incident open forever | Arch §3.6 |
| 13 | GET-only; final redirect response evaluated; one region; session auth; URL-privacy rules; in-loop retries kept | Req §1 |
| 14 | Beat dispatch every **15 s** (v1.1 said 60 s, inconsistent with the "start within 30 s" target) | Arch §3.2 |
| 15 | Per-monitor time-budget constraint (attempts + delays + 30 s must fit one interval) enforced in the database | Schema §2 |
| 16 | Timeline re-estimated from 33–48 to 41–59 working days | Plan |
| 17 | **Errata 1:** each run freezes the monitor's execution settings (`check_config`, `config_version`); stale results are discarded (`CONFIG_CHANGED`) | Schema §2, §3.1, §3.3; Arch §3.11 |
| 18 | Pause semantics made consistent: queued runs aborted (`PAUSED`); an in-flight result is recorded but cannot open or resolve an incident | Schema §3.3; Arch §3.6 |
| 19 | Blocked-claim handling specified: `NOT EXISTS` pre-check, claim in its own transaction, `IntegrityError` caught outside it, no task-level retry | Schema §3.2; Arch §3.3 |
| 20 | Sweeper re-enqueue delay scales with the slot (`LEAST(120, slot/4)`); the flat 120 s defeated lost-dispatch recovery for 1-minute monitors | Schema §3.4 |
| 21 | Alert stuck-state fixed (`Q:alert_expire`); `send_alert` gets a 30 s hard time limit | Schema §3.5; Arch §3.7 |
| 22 | Hard delete decided and specified, including a run in flight at deletion | Schema §5; Arch §3.11 |
| 23 | Celery per-call time-limit behaviour verified in a spike and documented, including that redelivery only helps pre-claim crashes | Arch §3.5 |
| 24 | Timeline 41–59 → 42–60 days (snapshot, abort paths, staged Phase 3) | Plan |

## 11. Known Trade-offs and Limitations (not fully solved)

1. **Lease timing is a bounded guarantee, not an absolute one.** It holds because every phase has a deadline and Celery's hard time limit kills the task before the lease expires. This relies on the **prefork** pool and on the process not being frozen. A suspended process can wake after expiry and send one stray GET; its writes are rejected by fencing. See Arch §3.5.
2. **Prefork concurrency is memory-heavy for I/O-bound work.** Switching to gevent or threads would void the hard-limit argument and must be re-validated. The ceiling is unmeasured until the load test.
3. **Indeterminate attempts reduce coverage, not uptime.** A short outage coinciding with a worker crash can go unobserved. This is deliberate, and visible through coverage.
4. **Coverage is approximate** at window edges (±1 slot). Paused time counts as uncovered; incident duration includes paused time and starts at the confirming run, not at the true outage start.
5. **Email is at-least-once.** A crash after the provider accepts a message but before the database update can cause a duplicate. SMTP gives no delivery proof.
6. **Response time = time to response headers.** The body is never read, so a 200 with a broken body counts as UP.
7. **Single PostgreSQL, Redis, Beat and region.** Each is a single point of failure. Failures degrade into uncovered time and recovery on restart, not into false states.
8. **DNS uses dnspython** (a library, not infrastructure) to bound lookup time. It bypasses `/etc/hosts` and search domains. The resolver adapter is specified but not yet exercised.
9. **Extra stray requests are possible** after a crash (an abandoned attempt may have reached the target). GET-only keeps this harmless to targets.
10. **Open incidents survive edits.** If a monitor's URL changes while an incident is open, the first success of the new configuration resolves it and sends a recovery alert, and its duration spans the edit.
11. **Hard delete is irreversible.** There is no undo and no retained history after a delete.
12. **A result finishing during a pause counts toward uptime and coverage** (its slot was scheduled while active) even though it changes no incident.
13. **`config_version` relies on application discipline** (one service function plus a test); direct edits through the Django admin or shell would bypass it unless a trigger is added.
14. **For 1-minute monitors, lost-dispatch recovery is best-effort:** the sweeper runs every 30 s, so some slots end `ABORTED` (lower coverage).
15. **Estimates are guesses** for a first implementation with several unfamiliar technologies; re-estimate after Phase 2.
