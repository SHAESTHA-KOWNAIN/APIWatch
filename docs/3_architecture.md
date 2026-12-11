# APIWatch — Architecture

**Version:** 1.2.1 (errata 1) · see `1_PRD.md` §10 for the change log and §11 for trade-offs. Query names (`Q:claim`, …) refer to blocks in `4_database_schema.md` §3.

## 1. Technology Stack (unchanged, plus two libraries)

| Layer | Choice | Notes |
|---|---|---|
| Frontend | React (Vite) + Recharts | Dashboard, graphs, status page |
| Backend | Django + Django REST Framework | Session auth, ORM, admin |
| Database | PostgreSQL 16 | Partial unique indexes, `FOR UPDATE SKIP LOCKED` |
| Broker / cache | Redis | Celery broker, dashboard cache, rate limiting. **Not used for locks** |
| Jobs | Celery + Celery Beat (**prefork pool**) | Dispatch, check, sweep, alerts, rollups |
| HTTP | `httpcore` (already a dependency of httpx) | Custom network backend, see §3.9 |
| DNS | `dnspython` | Bounded lookups, see §3.9 |
| Containers | Docker + Docker Compose | One machine for the MVP |
| Testing | pytest, pytest-django, Locust or k6 | |

No new infrastructure. `httpcore` and `dnspython` are libraries.

## 2. High-Level Diagram

```mermaid
flowchart LR
    U[Browser: React SPA] -->|session cookie + CSRF| N[nginx: one origin]
    N -->|/api| API[Django + DRF]
    N -->|static| U
    P[Public visitor] --> N
    API --> DB[(PostgreSQL)]
    API <--> R[(Redis)]
    BEAT[Celery Beat<br/>dispatch 15 s, sweep 30 s] --> R
    R --> W[Celery workers<br/>run_check, send_alert]
    W -->|claim, attempts, results| DB
    W -->|SSRF-safe GET| T[Targets]
    W --> MAIL[SMTP / email provider]
```

Only PostgreSQL holds truth. Redis carries messages and caches. Losing Redis loses nothing that the sweeper cannot rebuild from the database.

## 3. Components

### 3.1 Django apps
`accounts`, `monitors` (CRUD, URL and budget validation), `checks` (dispatcher, claim, engine, sweeper), `incidents` (state machine), `alerts`, `analytics` (uptime, coverage, rollups), `status` (status pages).

### 3.2 Dispatch (Beat, every 15 s)

1. `Q:dispatch` runs in one transaction. It locks due monitors (`FOR UPDATE SKIP LOCKED`), inserts one `QUEUED` run per slot (`ON CONFLICT DO NOTHING` on `(monitor_id, region, scheduled_for)`), and advances `next_check_at`. In the same statement it **freezes the monitor's execution settings into the run** (`check_config`, `config_version`). Slots older than one interval are skipped, not back-filled.
2. After commit, the app enqueues `run_check(run_id)` for each new run, then stamps `last_enqueued_at`. If Redis is down, the enqueue fails and the run simply stays `QUEUED`.

Dispatch is **level-triggered**: it reads database state, not the Beat schedule, so a skipped, delayed or doubled tick is harmless. Two Beat instances would only waste work.

*Verified:* 6 concurrent dispatchers over 300 due monitors created exactly 300 runs.

### 3.3 Claim, lease and fencing

A run is owned by a worker only while it holds the current `lease_token` **and** `lease_expires_at > now()` (database clock, so no worker clock skew).

- **Claim** (`Q:claim`): one conditional `UPDATE` moves a `QUEUED` run, or a `RUNNING` run with an expired lease (and `claim_count < 3`, slot still open), to `RUNNING` with a new token and expiry. It also refuses while a sibling run of the same monitor and region is `RUNNING`. Zero rows means: duplicate delivery, run finished, a live worker holds it, the slot is over, or an earlier run is still running. The task exits quietly.
- **Resume claim:** same statement; the claim transaction also runs `Q:abandon_on_claim`, recording any `IN_PROGRESS` attempt as `ABANDONED`.
- **Fencing:** every later write (`Q:attempt_insert`, `Q:attempt_finish`, `Q:lock_run`) includes `lease_token = mine AND status = 'RUNNING'`. A worker that lost its lease gets zero rows, logs `lease_lost`, and stops. It can never overwrite a newer owner's result.
- **Mutual exclusion:** the claim refuses a run while a sibling is `RUNNING` (zero rows), and the partial unique index `uq_one_running_run` is the race guard. A raced claim raises a unique violation, after which PostgreSQL rejects every statement in that transaction until rollback. So the claim runs in its **own short transaction** and the `IntegrityError` is caught **outside** it. Both outcomes mean *blocked*, not *failed*: the run stays `QUEUED` and the sweeper re-enqueues it until its slot ends (then `ABORTED`, `NEVER_STARTED`). There is deliberately no task-level retry; one recovery path is easier to reason about, and a blocked claim is an anomaly because validation keeps a normal run and its lease inside one slot. Verified, including the raced case, in `4_database_schema.md` §3.2.

This is the **only** mutual-exclusion mechanism. The v1.1 Redis lock is removed: it duplicated this job with a weaker guarantee, because its TTL could expire during a slow task.

*Verified:* 8 racing workers over 300 runs produced exactly 300 winning claims, and 300 winning resumes after lease expiry.

### 3.4 Check engine (`run_check`) and attempt lifecycle

```
run_check(run_id):
  1  read the RUN's snapshot (check_config, config_version), never the monitor row;
     d = count of SUCCESS/FAILURE attempts already recorded for the run
  2  n_rem = (retry_count + 1) - d
     W     = n_rem*T + (n_rem - 1)*D          # T = timeout, D = retry delay; see §3.5
  3  claim(run_id, new_token, lease = W + 30)  # exit if no row; same txn abandons IN_PROGRESS attempts
  4  if a SUCCESS attempt exists  -> finalize UP;  if d >= retry_count+1 -> finalize DOWN
  5  loop while n_rem > 0:
       insert attempt (IN_PROGRESS), fenced             # BEFORE sending the request
       outcome = http_attempt(url, deadline = T)        # §3.9
       finish attempt (SUCCESS | FAILURE), fenced       # lease lost -> stop silently
       if SUCCESS: break
       n_rem -= 1; if n_rem > 0: sleep(D)
  6  finalize (§3.6): fenced, one transaction
```

- **Crash after the request was sent but before the response was saved:** the attempt row stays `IN_PROGRESS`. When the run is resumed (or aborted by the sweeper) it becomes `ABANDONED`: *result unknown*, error type `WORKER_LOST`. It is shown in the run's detail view, excluded from the retry budget (so the resumed run still gets its full set of determinate attempts), and excluded from uptime. The resumed run continues at the next attempt number.
- **Soft time limit** (`SoftTimeLimitExceeded`): the worker calls `Q:abort_run('TIME_LIMIT')`, which records the current attempt `ABANDONED` and aborts the run; it is fenced and best-effort.
- Retry delays are in-loop `sleep` calls. That is deliberate: delayed-task retries would need resume state between attempts. Revisit only if load testing shows retry sleeps are the bottleneck.

### 3.5 Lease sizing, and why the sweeper never recovers a live worker

**Budget.** With `n` determinate attempts still to run, timeout `T`, retry delay `D`:

```
W          = n*T + (n-1)*D        worst-case execution of the loop
soft limit = W + 10 s             Celery soft_time_limit, set per call
hard limit = W + 20 s             Celery time_limit, set per call (kills the child process)
lease      = W + 30 s             lease_expires_at = claim time + lease
```

Example (`T=10, D=5, retries=2` → `n=3`): `W=40`, soft 50 s, hard 60 s, lease 70 s.

**Why a legitimate worker is always inside its lease.** Every component of `W` is bounded, and the unbounded ones are cut off by something stronger:

| Component | Bound |
|---|---|
| DNS lookup | `dnspython` lifetime = remaining attempt time |
| Connect, TLS, send, receive headers, all redirect hops | One **wall-clock deadline `T`** per attempt. Every socket operation is clamped to the remaining time (verified: a server dribbling headers aborted at 1.00 s on a 1.0 s budget) |
| Retry delay | `D`, a fixed sleep, between attempts only |
| Database calls | `statement_timeout` and `lock_timeout` of 5 s; no transaction open during network I/O |
| Whole task | **Hard time limit `W + 20 s`.** The parent kills the child process, so even a hung call ends the task before the lease does |

The 20 s of overhead covers the claim, two writes per attempt and the finalisation transaction under normal database latency. A pathological database stall is not "absorbed"; it trips the hard limit and the run goes through recovery (resume or abort). The lease starts at claim, which is *after* Celery started the task's clock, so `lease expiry > hard-kill time` always holds. The extra 10 s of lease covers kill latency.

**Validation keeps this inside one slot.** `W + 30 s ≤ interval` is enforced at monitor creation and by a database CHECK, so a normal run, including its lease, never outlives its slot.

**Why the sweeper cannot take over a live worker.** The sweeper only considers rows with `lease_expires_at < now()` (database clock), and even then it only *re-enqueues* the run; the actual takeover is the atomic claim. A live worker holds an unexpired lease by the argument above, so there is nothing to take. Two sweepers or a sweeper plus a redelivered task cannot both win a claim.

**What if the argument is violated** (the process is frozen or suspended, a non-prefork pool was configured, the hard kill failed)? Then:
1. a second worker may claim and run the same slot (one extra GET to the target), and
2. the first worker, when it wakes, writes nothing, because every write is fenced on a token that no longer matches.

So the failure mode is "one wasted request", never "conflicting results". That residual risk is accepted and listed in `1_PRD.md` §11.

**Sweeper rules** (`Q:sweep_abort`, `Q:sweep_reenqueue`, every 30 s):

| Situation | Action |
|---|---|
| `QUEUED`, not enqueued for a quarter of its slot (max 120 s) | Re-enqueue (damped so an overloaded queue is not flooded) |
| `RUNNING`, lease expired, slot open, `claim_count < 3` | Re-enqueue **once per expiry**; the next claim resumes it |
| `QUEUED`/expired `RUNNING`, slot over or `claim_count ≥ 3` | `ABORTED` (`NEVER_STARTED` / `WORKER_LOST`), in-flight attempts `ABANDONED` |
| `RUNNING`, lease valid | **Nothing** |

If a re-enqueued message is itself lost, the run stays recoverable until its slot ends and is then aborted. It is never silently dropped.

*Verified:* the sweeper never touched a valid lease; re-enqueue happened once per expiry; aborts recorded `ABANDONED` attempts.

**Celery behaviour (spike: Celery 5.7, Redis, prefork, `acks_late`, `reject_on_worker_lost`, `reference/spike_celery/`).** These are the facts the lease argument depends on:

1. A per-call `time_limit` passed to `apply_async` kills the task at the limit (3.0 s on a 3 s limit), **including a task blocked in an uninterruptible `recv`**.
2. The soft limit raises inside the task, also while blocked in `recv` (about 2 s on a 2 s limit), so the cleanup handler (`Q:abort_run`) gets to run.
3. Limits count from when execution starts, not from enqueue time (a task queued for about 4.5 s with a 3 s limit succeeded).
4. A **hard-limit kill is not redelivered** (one execution). The lease simply expires and the sweeper takes over.
5. `kill -9` of the pool child **is redelivered** (two executions within the 14 s window). But the redelivered task arrives while the dead worker's lease is still valid, so its claim returns zero rows and it exits. Redelivery therefore only helps when a worker dies *before* claiming; recovery from a crash *after* claiming is always lease expiry plus sweeper.
6. A frozen (`SIGSTOP`) pool child was killed at the hard limit and reaped. The worker kept serving afterwards.

Not tested: a frozen or paused **parent** process or container (falls back to fencing), gevent/thread pools (unsupported by this design), Beat, Redis visibility-timeout redelivery, and long soak runs.

### 3.6 Incident state machine (the open incident decides)

Finalisation is one transaction with a fixed lock order, **monitor row first, then run row** (`Q:lock_monitor`, `Q:lock_run`; zero rows from the latter means the lease was lost, so roll back and stop). Before any incident logic it applies four guards (`4_database_schema.md` §3.3): monitor deleted → stop; lease lost → stop; the run's `config_version` differs from the monitor's → `Q:abort_run('CONFIG_CHANGED')` and stop; monitor paused → record the run with `Q:finish_run` and stop. Otherwise it records the result with `Q:finish_run` and applies:

| Run result | Open incident? | Action |
|---|---|---|
| `UP` | no | update `last_checked_at`, `current_status = UP` |
| `UP` | yes | resolve it (`ended_at` = this run's finish) and create the `UP` alert row |
| `DOWN` | no | open an incident and create the `DOWN` alert row |
| `DOWN` | yes | update it (`last_failure_at`, counter, cause); no alert |
| `ABORTED` | any | nothing |

`monitors.current_status` is then recomputed from the open incident (`Q:monitor_status`). The previous status plays no part, which removes the v1.1 bug in which `UNKNOWN → UP` left an incident open forever.

- **Pause** (`is_active = false`) aborts the monitor's `QUEUED` runs (`PAUSED`) and changes nothing else. An open incident stays open silently. A run already in flight finishes and is **recorded** (it counts toward uptime and coverage, because its slot was scheduled while active) but opens or resolves nothing and sends no alert. Pause and finalisation are serialised by the monitor row lock. **Resume** sets `next_check_at = now()`; the first successful check resolves the incident.
- **Monitoring outage:** with workers down, no run completes, so nothing resolves and nothing opens. The dashboard derives "Unverified" from `last_checked_at` older than 3× the interval; stored state is untouched.
- The partial unique index `uq_one_open_incident` and `ON CONFLICT … DO NOTHING` make a racing double-open impossible.

*Verified:* open once, update, pause, resume, resolve, replay blocked by fencing, a second `OPEN` incident refused by the database.

### 3.7 Alerts (at-least-once)

1. The alert row (`PENDING`, unique `dedup_key = incident:<id>:<TYPE>`, deterministic `Message-ID`) is inserted **in the incident transaction**, so intent and incident cannot diverge.
2. After commit, `send_alert(alert_id)` is enqueued. It runs `Q:alert_claim` (a short claim so two tasks cannot send at once), sends over SMTP with a 10 s per-operation timeout, then `Q:alert_sent`. `send_alert` has a Celery hard time limit of 30 s (soft 20 s), far below the 2-minute claim window, so a live sender always finishes before its claim can be re-taken. Failures call `Q:alert_fail` (retry up to 5 times, then `FAILED`).
3. The sweeper enqueues `PENDING` rows whose last attempt is older than 2 minutes (`Q:alert_sweep`), so a crash between steps never loses an alert. It also marks rows left `PENDING` at the fifth attempt by a crashed worker as `FAILED` (`Q:alert_expire`); without that step such a row is invisible to the sweep, unclaimable, and stuck forever (reproduced in the test suite).

**What this guarantees and what it does not.** An alert is never lost while the database survives. A duplicate email is possible if a crash happens after the provider accepted the message and before `SENT` was recorded; the retry sends again about two minutes later. The fixed `Message-ID` lets mail clients and providers collapse many such duplicates, but plain SMTP gives no delivery proof and no exactly-once semantics. Use a provider's idempotency key if one is adopted later.

### 3.8 Analytics

- Raw runs serve 24h and 7d; hourly rollups serve 30d and 90d plus the current partial hour from raw runs.
- **Uptime** and **coverage** follow `4_database_schema.md` §4: coverage sums each completed run's own `slot_seconds`, so a monitor whose interval changed is measured correctly, and paused or missed time is uncovered.
- The rollup job (hourly, `Q:rollup`) recomputes the last **24** full hours (idempotent upsert); `rebuild_rollups --from --to` covers longer outages within the 30-day raw retention.
- Dashboard summary and public status responses are cached in Redis (30–60 s) and invalidated on state change. Cache loss only costs latency.
- The dashboard shows, beside the numbers, the plain-language explanation in `4_database_schema.md` §4, and a notice when coverage drops below 95%.

### 3.9 SSRF defence and the HTTP client

Requirements are in `2_requirements.md` NFR-6. The design is one reviewed module, `safe_http`, with its own test file.

1. **Scheme and shape:** only `http`/`https`, a host is required, **no userinfo**.
2. **Resolve ourselves.** `dnspython` resolves A and AAAA with a lifetime equal to the remaining attempt time. Names are never handed to the OS resolver, so decimal/octal/hex IP spellings can never turn into addresses.
3. **Validate every address, all-or-nothing.** If any returned address is restricted, the whole name is rejected. `ipaddress.is_global` is the base test, plus explicit blocks for the IPv4-mapped (`::ffff:0:0/96`, blocked outright), NAT64, 6to4 and Teredo ranges, and multicast. Pin the Python version and keep the address table as a test, because `is_global` has changed between releases.
4. **Connect to a validated IP, keep the hostname.** A custom `httpcore` network backend replaces `connect_tcp`: it receives the hostname, resolves and validates, then connects to a literal validated IP. `httpcore` then performs TLS with `server_hostname` set to the URL's hostname, so SNI and certificate/hostname verification are unchanged. Validation and use are the same step, so a DNS answer cannot change between check and connect (rebinding).
5. **Redirects** are followed manually; each hop goes through the same backend, so a redirect to an internal name, an IP literal or `file://` is rejected.
6. **Proxies:** `httpcore` reads no proxy environment variables; if httpx is ever used instead, set `trust_env=False`.
7. **One wall-clock deadline** per attempt, enforced by wrapping each stream so every read, write, connect and TLS call is clamped to the remaining time.
8. A fresh connection pool per attempt, so no connection is reused across monitors or users. Only headers are read; the connection is then closed.

**Verification status.** The reference implementation (Appendix A) was exercised against local HTTP and TLS servers, with 30 checks: the 27-address block table and public-address allow list; SNI equals the original hostname and the certificate is verified for it; a wrong hostname on the same IP fails verification; blocked names, IP literals, IPv4-mapped IPv6, mixed public/private answers; rebinding (first lookup public → connected to the literal IP; second lookup private → blocked with no connection attempt); redirects to private names, the metadata address and `file://`; redirect loops; proxy variables ignored (stock httpx *did* honour them in the same test); and the slow-drip deadline.

**Not verified:** the real `dnspython` resolver adapter (the tests inject a resolver), behaviour behind a real corporate or cloud network, IPv6-only paths, and the `is_global` table on future Python versions. Treat Appendix A as a verified reference for the connection mechanism, not as finished production code.

### 3.10 Authentication, status pages and ownership

- **Auth:** Django sessions with CSRF; React sends `X-CSRFToken` (token from a bootstrap `GET /api/auth/csrf`). nginx serves the SPA and proxies `/api` from **one origin**; Vite's dev proxy mimics this, so CORS stays off.
- **Ownership:** every queryset is filtered by `owner = request.user`.
- **Status pages:** creating or updating one validates the submitted monitor IDs with `Monitor.objects.filter(owner=request.user, id__in=ids)`; any mismatch returns the same 400 for "not yours" and "does not exist", and the writes happen in one transaction. The public endpoint (`GET /api/public/status/{slug}`, no session) uses an allow-list serializer (FR-4a). Cross-user tests are mandatory.

### 3.11 Edits, pause and delete while runs exist

| Action | `QUEUED` runs | `RUNNING` run |
|---|---|---|
| Edit `url`, `timeout_seconds`, `retry_count`, `retry_delay_seconds`, `expected_status_codes` or `max_redirects` (bumps `config_version`) | `ABORTED` (`CONFIG_CHANGED`); a fresh check is scheduled immediately | Finishes its request; at finalisation the result is discarded (`ABORTED`, `CONFIG_CHANGED`): no uptime or coverage effect, no incident effect |
| Edit name or interval | Unaffected (`slot_seconds` is snapshotted) | Unaffected |
| Pause | `ABORTED` (`PAUSED`) | Finishes; result recorded; no incident, alert or status effect |
| Resume | Fresh check scheduled immediately | – |
| Delete (permanent) | Removed by cascade | Stops at its next fenced write; at most one wasted request |

Decisions:
- **Snapshot:** a scheduled run behaves predictably even if the monitor is edited afterwards, and a result can never be attributed to a configuration it was not produced under.
- **Hard delete for the MVP.** The UI must warn that monitoring history, incidents, alert logs and rollups are permanently deleted. Soft delete is deferred (it needs a `deleted_at` filter on every query, including dispatch and public pages).
- **Open incidents survive edits.** It is resolved by the first successful run of the current configuration, and its duration spans the edit. A simplification, flagged in `1_PRD.md` §11.
- **`config_version` is bumped by application code** in one service function that performs every edit of the six execution fields, and a test iterates those fields and fails if any can change without a bump. If monitors will also be edited through the Django admin or shell, use a database trigger instead.

## 4. API Surface

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/auth/csrf` | Set CSRF cookie |
| POST | `/api/auth/register`, `/login`, `/logout` | Session auth |
| GET/POST | `/api/monitors/` | List, create (budget rule enforced) |
| GET/PATCH/DELETE | `/api/monitors/{id}/` | Detail, update, delete |
| POST | `/api/monitors/{id}/pause`, `/resume` | Pause / resume |
| GET | `/api/monitors/{id}/runs/` | Recent runs with attempts, including `ABANDONED` |
| GET | `/api/monitors/{id}/metrics/?range=24h\|7d\|30d\|90d` | Uptime, **coverage**, response-time series |
| GET | `/api/incidents/`, `/api/monitors/{id}/incidents/` | Incident history |
| GET | `/api/dashboard/summary` | Counts and derived states (cached) |
| GET/POST/PATCH | `/api/status-pages/` | Manage status pages (ownership-validated) |
| GET | `/api/public/status/{slug}` | Public, allow-listed |
| GET | `/healthz` | PostgreSQL and Redis checks |

## 5. Frontend

Pages: Login/Register, Dashboard, Monitor Detail (graphs, runs, incidents, uptime **and** coverage with the explanation), Incidents, Status Page Settings, Public Status Page. React Query for data, Recharts for graphs. States shown as in PRD §6.

## 6. Deployment

Docker Compose on one machine: `nginx`, `web` (gunicorn), `postgres`, `redis`, `worker`, `beat`. Phase 2 adds workers consuming region-specific queues, with the region passed to `run_check` and stored in `check_runs.region` (the unique and running indexes already include it).

## 7. Observability

JSON logs (NFR-10) and the metrics in NFR-11. Alert on: sweeper aborts rising, `lease_lost` events, `QUEUED` age beyond 60 s, and `PENDING` alerts older than 10 minutes. A nightly job compares `monitors.current_status` with open incidents and logs any drift.

## 8. Failure Modes

| Failure | What happens | State damage |
|---|---|---|
| Duplicate task delivery | Claim fails; task exits | none |
| Worker `kill -9` mid-request | Lease expires; sweeper re-enqueues once; resume claim abandons the in-flight attempt and continues at the next attempt number. If the slot is over → `ABORTED` | none; one `ABANDONED` attempt; slot may be uncovered |
| Worker frozen past its lease | Second worker may run the slot; the frozen worker's writes are fenced | one stray GET |
| Redis down | Beat and enqueues fail; no new runs start; `QUEUED` rows accumulate; later re-enqueued if their slot is open, otherwise aborted | uncovered time; no state change |
| Beat down or doubled | Down: no dispatch (level-triggered, recovers on restart). Doubled: idempotent | uncovered time / none |
| PostgreSQL down | Everything pauses; in-flight writes fail; leases expire; recovery on return | uncovered time |
| SMTP down | Alert rows stay `PENDING`; retried 5 times; then `FAILED` and visible | delayed or missing email, never a missing row |
| DNS failure of the target | Determinate `DNS_ERROR` → normal retry and `DOWN` path | none |
| DNS rebinding / redirect to internal | `BLOCKED_URL` failure → `DOWN` with a clear cause | none |
| Monitor edited, paused or deleted while runs exist | See §3.11 | none: stale results are discarded or recorded without incident effect |
| All workers stopped | Nothing completes; no incident opens or resolves; dashboard shows "Unverified" | coverage drops |

## 9. Limitations of This Design

See `1_PRD.md` §11 for the consolidated list. The ones specific to this document: the lease argument assumes the prefork pool and a running parent process (§3.5); the DNS adapter and real-network behaviour of the SSRF layer are untested (§3.9); Celery's per-call time limits, redelivery and frozen-child behaviour were verified in a spike (§3.5), but a frozen or paused *parent*, gevent/thread pools, Beat and Redis visibility-timeout behaviour were not, and the sweeper is deliberately the only recovery path relied upon; retry sleeps occupy worker processes; and `statement_timeout` protects worker queries but not the web tier.

---

## Appendix A — Verified reference implementation of the SSRF-safe client

This is the file used in the 30-check test run (`reference/safe_http.py` and `reference/test_ssrf.py`). It uses an injected `resolve(host, lifetime_seconds) -> list[str]`; the production adapter would wrap `dnspython` and map NXDOMAIN, timeouts and so on to `httpcore.ConnectError` with a `DNS_ERROR` message.

```python
import ipaddress, time, urllib.parse
import httpcore

class BlockedAddress(Exception):
    """Hostname resolved to (or URL points at) an address APIWatch must not contact."""

class TooManyRedirects(Exception): pass
class BadURL(Exception): pass

_EXTRA_BLOCKED = [ipaddress.ip_network(n) for n in (
    "::ffff:0:0/96",                    # IPv4-mapped IPv6 (blocked outright; never needed for public sites)
    "64:ff9b::/96", "64:ff9b:1::/48",   # NAT64
    "2002::/16",                        # 6to4
    "2001::/32",                        # Teredo
)]

def is_allowed_ip(ip) -> bool:
    ip = ipaddress.ip_address(ip)
    if not ip.is_global or ip.is_multicast:          # loopback, private, link-local, CGNAT, reserved, unspecified
        return False
    return not any(ip.version == n.version and ip in n for n in _EXTRA_BLOCKED)

class _DeadlineStream(httpcore.NetworkStream):
    """Clamps every socket operation to the attempt's remaining time."""
    def __init__(self, inner, deadline):
        self._inner, self._deadline = inner, deadline
    def _left(self, t, exc):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise exc("attempt deadline exceeded")
        return left if t is None else min(t, left)
    def read(self, max_bytes, timeout=None):
        return self._inner.read(max_bytes, timeout=self._left(timeout, httpcore.ReadTimeout))
    def write(self, buffer, timeout=None):
        return self._inner.write(buffer, timeout=self._left(timeout, httpcore.WriteTimeout))
    def close(self):
        self._inner.close()
    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        t = self._left(timeout, httpcore.ConnectTimeout)
        return _DeadlineStream(self._inner.start_tls(ssl_context, server_hostname, timeout=t), self._deadline)
    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)

class SafeBackend(httpcore.SyncBackend):
    """Resolve, validate every address, connect to a validated IP. The URL's hostname is untouched,
    so httpcore still uses it for SNI and certificate verification."""
    def __init__(self, resolve, deadline, is_allowed=is_allowed_ip):
        super().__init__()
        self._resolve, self._deadline, self._is_allowed = resolve, deadline, is_allowed

    def _left(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ConnectTimeout("attempt deadline exceeded")
        return left

    def _connect_ip(self, ip, port, timeout, local_address, socket_options):   # seam for tests
        return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                   socket_options=socket_options)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addrs = self._resolve(host, self._left())            # resolved here, once per connection
        if not addrs:
            raise httpcore.ConnectError("DNS_ERROR: no addresses")
        for a in addrs:                                      # any restricted address rejects the whole name
            if not self._is_allowed(a):
                raise BlockedAddress(f"{host} resolves to a blocked address")
        last = None
        for a in addrs:
            left = self._left()
            try:
                stream = self._connect_ip(a, port, left if timeout is None else min(timeout, left),
                                          local_address, socket_options)
                return _DeadlineStream(stream, self._deadline)
            except httpcore.ConnectError as e:
                last = e
        raise last

REDIRECTS = (301, 302, 303, 307, 308)

def fetch_status(url, *, resolve, deadline_seconds, max_redirects, ssl_context, is_allowed=is_allowed_ip,
                 backend_factory=SafeBackend):
    """Returns (final_status, hops). One hard wall-clock budget covers DNS, connect, TLS and all hops.
    Only the response headers are read; the body is never downloaded."""
    deadline = time.monotonic() + deadline_seconds
    backend = backend_factory(resolve, deadline, is_allowed)
    with httpcore.ConnectionPool(ssl_context=ssl_context, network_backend=backend,
                                 max_connections=1, keepalive_expiry=0.0) as pool:
        for hop in range(max_redirects + 1):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
                raise BadURL(f"rejected URL (scheme/credentials): {parts.scheme}://{parts.hostname}")
            left = deadline - time.monotonic()
            if left <= 0:
                raise httpcore.ConnectTimeout("attempt deadline exceeded")
            t = {"connect": left, "read": left, "write": left, "pool": left}
            with pool.stream("GET", url, headers=[(b"User-Agent", b"APIWatch/1.2")], extensions={"timeout": t}) as r:
                status = r.status
                loc = next((v.decode() for k, v in r.headers if k.lower() == b"location"), None)
            if status in REDIRECTS and loc and hop < max_redirects:
                url = urllib.parse.urljoin(url, loc)
                continue
            if status in REDIRECTS and loc:
                raise TooManyRedirects(f"more than {max_redirects} redirects")
            return status, hop
```
