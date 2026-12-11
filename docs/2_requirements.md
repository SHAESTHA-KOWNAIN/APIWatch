# APIWatch — Requirements

**Version:** 1.2.1 (errata 1) · see `1_PRD.md` §10 for the change log and §11 for trade-offs.
IDs: `FR` functional, `NFR` non-functional. Priority: **M** must (MVP), **S** should, **C** could (Phase 2+).

## 1. Functional Requirements

### 1.1 Authentication and Ownership
| ID | Requirement | Pri |
|---|---|---|
| FR-1 | Register, log in, log out using **Django session cookies with CSRF protection**. No JWT. | M |
| FR-2 | Every monitor, run, incident and alert belongs to one user; users only ever see their own. | M |
| FR-3 | Alerts go to the owning user's email. | M |
| FR-4 | A status page may include only monitors owned by its creator. The backend validates every submitted monitor ID against the user's own monitors, never trusting the client, and answers "not yours" and "doesn't exist" identically. | M |
| FR-4a | Public status output uses an allow-list: display name, derived state, latest response time, uptime/coverage, and a coarse incident category. It never exposes the URL, owner, error messages or IDs of other objects. | M |

### 1.2 Monitor Management
| ID | Requirement | Pri |
|---|---|---|
| FR-5 | Create a monitor: `name`, `url`, `interval_minutes` (1/5/10), `timeout_seconds` (1–30), `expected_status_codes` (default `200-299`), `max_redirects` (0–10, default 5), `retry_count` (0–5, default 2), `retry_delay_seconds` (1–60, default 5). **Method is GET.** | M |
| FR-6 | Edit, delete, pause, resume. Changing the interval applies from the next slot. Changing `url`, `timeout_seconds`, `retry_count`, `retry_delay_seconds`, `expected_status_codes` or `max_redirects` increments `config_version`, aborts the monitor's queued runs (`CONFIG_CHANGED`) and schedules an immediate check. Resuming schedules an immediate check. **Deleting is permanent**: the UI must state that all monitoring history, incidents, alert logs and rollups are deleted. | M |
| FR-7 | URL must be `http`/`https`, have a host, and contain **no embedded credentials**. | M |
| FR-8 | **Time-budget rule:** `(retry_count+1)·timeout + retry_count·retry_delay + 30 s ≤ interval`. Violations are rejected with the maximum allowed values (also enforced by a database CHECK). | M |
| FR-9 | Pausing aborts the monitor's queued runs (`PAUSED`) and lets a running check finish. A result that finishes while the monitor is paused is recorded, but it opens or resolves no incident, sends no alert and changes no status. An open incident stays open; the first successful check after resumption resolves it. | M |

Budget examples: 1-minute monitor with `timeout=10, retries=1, delay=5` → 25+30 = 55 s ✓; with `retries=2` → 70 s ✗ (use `timeout=5` → 25+30 = 55 s ✓). The default (`10/2/5`) needs a 5-minute interval or longer.

### 1.3 Scheduling and Execution
| ID | Requirement | Pri |
|---|---|---|
| FR-10 | A dispatcher (Beat, every 15 s) creates a `QUEUED` run for each due monitor **in the same transaction** that advances its schedule, then enqueues it after commit. | M |
| FR-10a | The dispatcher freezes the monitor's execution settings (`url`, `timeout_seconds`, `retry_count`, `retry_delay_seconds`, `expected_status_codes`, `max_redirects`) and `config_version` into the run. Workers and resumed runs use **only** this snapshot. If `config_version` differs when the run finishes, the result is discarded (`ABORTED`, `CONFIG_CHANGED`), does not count toward uptime or coverage, and cannot affect any incident. | M |
| FR-11 | One scheduled slot is one `CheckRun`; each HTTP request is one `CheckAttempt`. | M |
| FR-12 | A worker executes a run only after winning a **claim** (conditional update setting a lease token and expiry). Duplicate task delivery therefore exits harmlessly. | M |
| FR-13 | All worker writes to a run and its attempts are **fenced** on the lease token. | M |
| FR-14 | At most one `RUNNING` run per monitor and region (database-enforced). A claim blocked by a running sibling returns without error and leaves the run `QUEUED` for the sweeper; a raced claim's unique violation is caught outside the claim's own short transaction. | M |
| FR-15 | An attempt row is written (`IN_PROGRESS`) **before** the request is sent. | M |
| FR-16 | A run whose lease expires is resumed by another worker, at most 3 claims, and only while its slot is still open. Otherwise it becomes `ABORTED`. | M |
| FR-17 | When resuming, any `IN_PROGRESS` attempt becomes `ABANDONED` (result unknown); the run continues at the next attempt number with the remaining determinate-attempt budget. | M |
| FR-18 | A sweeper (every 30 s) re-enqueues stale `QUEUED` runs and expired-lease runs, and aborts runs that can no longer start. It never acts on a run with a valid lease. | M |
| FR-19 | Slots older than one interval are not back-filled. | M |

### 1.4 HTTP Behaviour
| ID | Requirement | Pri |
|---|---|---|
| FR-20 | One hard wall-clock deadline (`timeout_seconds`) covers DNS, connect, TLS and all redirect hops of an attempt. | M |
| FR-21 | Follow up to `max_redirects` hops; every hop is re-validated. The **final** response is matched against `expected_status_codes`. Use `max_redirects=0` to monitor a redirect itself. | M |
| FR-22 | Response time is measured to receipt of response headers. The body is not downloaded. | M |
| FR-23 | Attempt error types: `TIMEOUT`, `HTTP_STATUS`, `CONNECTION_REFUSED`, `DNS_ERROR`, `TLS_ERROR`, `TOO_MANY_REDIRECTS`, `BLOCKED_URL`; and for abandoned attempts `WORKER_LOST`. | M |

### 1.5 Retry Logic
| ID | Requirement | Pri |
|---|---|---|
| FR-24 | On a determinate failure, retry in-loop after `retry_delay_seconds` up to `retry_count` times. | M |
| FR-25 | Run result: `UP` if any attempt succeeded; `DOWN` if `retry_count+1` attempts failed determinately; `ABORTED` otherwise. Run response time is that of the successful attempt. | M |

### 1.6 Incidents (the open incident is the source of truth)
| ID | Requirement | Pri |
|---|---|---|
| FR-26 | A `DOWN` run opens an incident **only if none is open**; otherwise it updates the open incident. | M |
| FR-27 | An `UP` run resolves the open incident if one exists, and otherwise changes nothing but `last_checked_at`. | M |
| FR-28 | `ABORTED` runs never open, update or resolve incidents. | M |
| FR-29 | At most one `OPEN` incident per monitor (database-enforced). | M |
| FR-30 | `current_status` is derived from the open incident in the same transaction. | M |

### 1.7 Alerts
| ID | Requirement | Pri |
|---|---|---|
| FR-31 | Alert rows are created **in the same transaction** as the incident change (`DOWN` on open, `UP` on resolve) with a unique `dedup_key`. | M |
| FR-32 | Delivery is **at-least-once**: a task claims the alert, sends with a deterministic `Message-ID`, and marks it `SENT`; failures retry up to 5 times, then `FAILED`; the sweeper re-enqueues undelivered alerts and marks a row left `PENDING` at 5 attempts by a crashed worker as `FAILED`. `send_alert` has a 30 s hard time limit, below the 2-minute claim window. | M |
| FR-33 | Every alert has a delivery record. The documentation and UI never claim exactly-once delivery. | M |
| FR-34 | Escalation alert once per stage if an incident stays open past its threshold. | C |

### 1.8 Analytics and Status
| ID | Requirement | Pri |
|---|---|---|
| FR-35 | **Uptime** = `successful completed runs / completed runs × 100` (completed = `UP` or `DOWN`). Not available (shown "—") with no completed runs. | M |
| FR-36 | **Coverage** = `Σ slot_seconds of completed runs / window seconds × 100`, window clipped to the monitor's creation time, capped at 100. | M |
| FR-37 | Paused time, missed slots, `ABORTED` runs and un-back-filled slots are uncovered. The dashboard states this in plain words next to the metric. | M |
| FR-38 | Both numbers are always returned together, for 24h/7d/30d/90d. | M |
| FR-39 | Response-time series from raw runs (short ranges) and hourly rollups (long ranges), computed from `UP` runs only. | M |
| FR-40 | Hourly rollup job recomputes the last 24 full hours; a `rebuild_rollups` command rebuilds a range. | M |
| FR-41 | Incident list (global and per monitor); dashboard counts; public status page. | M |
| FR-42 | Derived display states: Pending, Operational, Down, Paused, Unverified (see PRD §6). | M |

## 2. Non-Functional Requirements

### 2.1 Reliability and Idempotency
- **NFR-1:** Duplicate dispatch, duplicate task delivery, sweeper re-enqueue and a lost/zombie worker must never create duplicate runs, incidents or alert rows. Mechanisms: unique slot, conditional claim, fenced writes, partial unique indexes, alert `dedup_key`.
- **NFR-2:** A worker crash leaves no stuck state: the lease expires; the run is resumed or aborted within `lease + 30 s`.
- **NFR-3:** Redis, PostgreSQL or SMTP outages degrade into uncovered time or delayed alerts, never into wrong states: monitoring failures must not change endpoint state or resolve incidents.
- **NFR-4:** Celery settings: **prefork pool**, `acks_late=True`, `reject_on_worker_lost=True`, `worker_prefetch_multiplier=1`, per-call `time_limit`/`soft_time_limit` derived from the run's budget. Redelivery is an optimisation (it only helps when a worker dies before claiming); correctness comes from the claim and the sweeper. Behaviour verified in a spike: `3_architecture.md` §3.5.
- **NFR-5:** Worker database sessions set `statement_timeout=5s`, `lock_timeout=5s`; no transaction is held open during network I/O.

### 2.2 Security
- **NFR-6 (SSRF):** The HTTP client must (a) allow only `http`/`https`; (b) resolve the hostname itself and validate **every** returned address (all-or-nothing); (c) connect to a validated IP while keeping the hostname for **SNI and certificate verification**; (d) re-validate every redirect hop; (e) block loopback, private, link-local (incl. metadata), CGNAT, multicast, reserved, IPv4-mapped IPv6, NAT64, 6to4 and Teredo ranges; (f) never read proxy environment variables; (g) never interpret decimal/octal/hex IP spellings; (h) reject credentials in URLs; (i) re-validate at check time, not only at creation.
- **NFR-7:** Where the host allows, add network-level egress rules for the worker container (defence in depth, not required for MVP).
- **NFR-8 (URL privacy):** Logs and stored error messages contain scheme, host and path only: no query string, fragment or userinfo. Public pages never show URLs.
- **NFR-9:** Session cookies `HttpOnly`, `Secure`, `SameSite=Lax`; CSRF enforced on all unsafe methods; CORS disabled (single origin); rate-limit login and monitor creation.

### 2.3 Observability
- **NFR-10:** Structured JSON logs with `monitor_id`, `run_id`, `attempt`, `claim`, `event`; events include `claimed`, `resumed`, `lease_lost`, `attempt_abandoned`, `aborted`, `incident_opened/resolved`, `alert_sent/failed`.
- **NFR-11:** `/healthz` checks PostgreSQL and Redis; metrics worth exposing: queue lag, runs by status, sweeper actions, `lease_lost` count.

### 2.4 Performance (targets, to be measured)
- **NFR-12:** Checks start within 30 s of their scheduled time under normal load.
- **NFR-13:** Cached dashboard summary p95 under 300 ms.
- **NFR-14:** Load test documents the throughput ceiling and first bottleneck.

### 2.5 Cost and Data
- **NFR-15:** Runs locally and on one low-cost machine with Docker Compose.
- **NFR-16 (retention):** `check_attempts` 14 d, `check_runs` 30 d, hourly rollups 13 months, incidents and alert logs indefinitely.

## 3. Test Requirements

| Area | What to test |
|---|---|
| Claim / lease | Two workers race on one run (exactly one wins); duplicate delivery exits; expired lease is resumed; claim limit of 3; slot-expired run is aborted; a claim blocked by a running sibling returns zero rows; a raced claim raises a unique violation that is handled, and the failed transaction is rolled back before reuse |
| Snapshot / edit / pause / delete | Dispatch freezes the configuration; an edit aborts queued runs and bumps the version; a running run finishing after an edit is discarded and opens no incident; a result finishing under pause is recorded but changes no incident; deleting a monitor mid-run leaves no error and no leftover rows; a test fails if any of the six execution fields can change without a `config_version` bump |
| Fencing | Zombie worker cannot insert/finish attempts, lock or finalise a run |
| Crash recovery | `kill -9` mid-request: attempt becomes `ABANDONED`, run resumes at the next attempt number, no attempt lost |
| Sweeper | Never touches a valid lease; one re-enqueue per expiry; aborts only unrecoverable runs |
| Dispatch | Concurrent dispatchers create one run per slot; broker down leaves `QUEUED` runs that are later recovered; stale schedules are not back-filled |
| Incidents | Open once, update while open, resolve on first success; pause keeps it open; `UNKNOWN→UP` with an open incident resolves it; ABORTED changes nothing |
| Alerts | Same-transaction creation; duplicate intent is a no-op; SMTP failure retried then `FAILED`; a row stuck `PENDING` at 5 attempts is expired to `FAILED`; a claimed alert cannot be re-claimed within the window; crash after send may duplicate (documented) |
| Uptime / coverage | Hand-calculated dataset including an **interval change**, a paused period, aborted runs, young monitors, no completed runs |
| Rollups | Idempotent; picks up late runs; rebuild command |
| SSRF | Every item of NFR-6: address table, SNI/cert verification, wrong-hostname failure, rebinding, redirect to internal/`file://`, redirect loop, IPv4-mapped IPv6, proxy env vars, credentials, slow-drip deadline |
| Time budget | API and database reject monitors that violate FR-8 |
| API | Auth, CSRF, ownership isolation, status-page ownership (cross-user monitor IDs), public allow-list output |
| Failure injection | Redis, PostgreSQL, SMTP down; DB stall beyond `statement_timeout` |
| Load | Throughput, queue lag, DB write rate, dashboard latency with/without cache |

## 4. Acceptance Criteria (MVP)

1. A new monitor shows "Pending" and becomes Operational within one interval.
2. Taking a test endpoint down produces **one** incident and **one** `DOWN` alert row after retries; bringing it back resolves it with a correct duration and one `UP` alert row.
3. Redelivering or double-dispatching the same slot creates no duplicate runs, incidents or alert rows.
4. Killing a worker mid-request leaves an `ABANDONED` attempt and a resumed or aborted run within `lease + 30 s`; endpoint state is unchanged.
5. Stopping all workers for 10 minutes changes no monitor state and resolves no incident; the dashboard shows "Unverified", and coverage drops.
6. Pausing a `DOWN` monitor keeps its incident open; a check that finishes during the pause is recorded but does not resolve it; resuming and a successful check resolves it.
7. URLs resolving to loopback, private, link-local or IPv4-mapped addresses are rejected at creation and at check time.
8. Uptime and coverage match a hand-calculated dataset that includes an interval change.
9. A user cannot place another user's monitor on a status page.
10. Editing a monitor's URL while a check is queued or running never lets the old URL's result open or resolve an incident.
11. Deleting a monitor warns first, removes its history, and a check in flight at that moment causes no error or leftover rows.
