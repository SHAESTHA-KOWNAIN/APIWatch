# APIWatch — Database Schema (PostgreSQL)

**Version:** 1.2.1 (errata 1) · see `1_PRD.md` §10 for the change log and §11 for known trade-offs.

## 1. Entity Overview

```mermaid
erDiagram
    USERS ||--o{ MONITORS : owns
    USERS ||--o{ STATUS_PAGES : owns
    MONITORS ||--o{ CHECK_RUNS : "has (one per slot)"
    CHECK_RUNS ||--o{ CHECK_ATTEMPTS : contains
    MONITORS ||--o{ INCIDENTS : has
    INCIDENTS ||--o{ ALERT_LOGS : triggers
    MONITORS ||--o{ MONITOR_ROLLUPS_HOURLY : aggregates
    STATUS_PAGES ||--o{ STATUS_PAGE_MONITORS : lists
    MONITORS ||--o{ STATUS_PAGE_MONITORS : shown_on
```

### Design points

- **`check_runs` is the work queue as well as the history.** The dispatcher inserts a run as `QUEUED` in the same transaction that advances `monitors.next_check_at`. If the broker is down, the row still exists and the sweeper re-enqueues it. No separate outbox table is needed.
- **A run is claimed with a lease.** A worker owns a run only while `lease_token` matches and `lease_expires_at` is in the future (database clock). Every worker write is *fenced* on the token, so a worker that lost its lease cannot overwrite anything.
- **A run executes a frozen copy of the monitor's settings.** `check_config` (JSONB) and `config_version` are copied from the monitor at dispatch, in the same statement that creates the run. Workers and resumed runs read only the snapshot. If the monitor's `config_version` has changed by the time the run finishes, the result is discarded (`ABORTED`, `CONFIG_CHANGED`) and cannot touch the monitor's incident.
- **`UNIQUE (monitor_id, region, scheduled_for)`** makes dispatch idempotent. It is no longer used to detect task retries; the claim does that.
- **Partial unique indexes** enforce *one `RUNNING` run per monitor/region* and *one `OPEN` incident per monitor* in the database itself.
- **Attempts are written before the request is sent** (`IN_PROGRESS`). An attempt that never reports back is recorded as `ABANDONED`, never silently dropped.
- **The open incident is the source of truth** for whether an endpoint is down. `monitors.current_status` is a cache updated in the same transaction.
- **`slot_seconds` on every run** records the interval in force when the slot was created. Coverage is computed from it, so interval changes never distort history.
- Alerts are created in the same transaction as the incident change and delivered at-least-once.
- Set the database timezone to UTC.
- In Django, `users` is the custom user model; the SQL below is for clarity and review. Django migrations generate the real DDL (partial indexes and CHECK constraints are expressed with `Meta.indexes`/`constraints`).

### Run lifecycle

| Status | Meaning | `started_at` | `finished_at` | Lease |
|---|---|---|---|---|
| `QUEUED` | Created by the dispatcher, waiting for a worker | NULL | NULL | none |
| `RUNNING` | Claimed by a worker (or being resumed after a lost lease) | set at first claim | NULL | valid until `lease_expires_at` |
| `UP` | Completed; at least one attempt succeeded | set | set | kept for audit |
| `DOWN` | Completed; all allowed attempts failed determinately | set | set | kept for audit |
| `ABORTED` | No determinate result (see `abort_reason`) | set or NULL | set | kept for audit |

`abort_reason` values: `NEVER_STARTED` (slot ended while still queued), `WORKER_LOST` (lease expired and the run could not be resumed), `TIME_LIMIT` (worker hit its soft time limit), `CONFIG_CHANGED` (the monitor's execution settings changed after dispatch), `PAUSED` (monitor paused while the run was still queued). `ABORTED` runs never change monitor state, never raise alerts, and are excluded from uptime and coverage.

### Attempt outcomes

| Outcome | Meaning | Counts toward the retry budget? |
|---|---|---|
| `IN_PROGRESS` | Row written just before the request is sent | – |
| `SUCCESS` | Response matched the expected status codes | yes |
| `FAILURE` | Determinate failure (timeout, bad status, DNS, TLS, refused, blocked, redirects) | yes |
| `ABANDONED` | Worker lost before the result was saved. The request may or may not have reached the target and its result is **unknown** | no |

A run's result is derived only from `SUCCESS`/`FAILURE` attempts: `UP` if any attempt succeeded; `DOWN` if `retry_count + 1` attempts failed determinately.

## 2. DDL

```sql
CREATE TABLE users (
    id            BIGSERIAL PRIMARY KEY,
    email         VARCHAR(254) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE monitors (
    id                       BIGSERIAL PRIMARY KEY,
    owner_id                 BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name                     VARCHAR(120) NOT NULL,
    url                      TEXT NOT NULL,
    http_method              VARCHAR(4) NOT NULL DEFAULT 'GET'
                             CHECK (http_method IN ('GET')),          -- MVP: GET only
    interval_minutes         SMALLINT NOT NULL DEFAULT 5
                             CHECK (interval_minutes IN (1, 5, 10)),
    timeout_seconds          SMALLINT NOT NULL DEFAULT 10
                             CHECK (timeout_seconds BETWEEN 1 AND 30),
    expected_status_codes    VARCHAR(100) NOT NULL DEFAULT '200-299',
    max_redirects            SMALLINT NOT NULL DEFAULT 5
                             CHECK (max_redirects BETWEEN 0 AND 10),
    retry_count              SMALLINT NOT NULL DEFAULT 2
                             CHECK (retry_count BETWEEN 0 AND 5),
    retry_delay_seconds      SMALLINT NOT NULL DEFAULT 5
                             CHECK (retry_delay_seconds BETWEEN 1 AND 60),
    escalation_after_minutes SMALLINT,
    is_active                BOOLEAN NOT NULL DEFAULT TRUE,
    -- Incremented by the service layer whenever url, timeout_seconds, retry_count,
    -- retry_delay_seconds, expected_status_codes or max_redirects change.
    config_version           INTEGER NOT NULL DEFAULT 1,
    -- Last confirmed endpoint health. Never changed by pausing or by monitoring outages.
    current_status           VARCHAR(8) NOT NULL DEFAULT 'UNKNOWN'
                             CHECK (current_status IN ('UP', 'DOWN', 'UNKNOWN')),
    last_checked_at          TIMESTAMPTZ,      -- last COMPLETED (UP/DOWN) run
    next_check_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Worst-case execution time (all attempts + delays) plus 30 s lease overhead
    -- must fit inside one check interval.
    CONSTRAINT chk_budget_fits_interval CHECK (
        (retry_count + 1) * timeout_seconds + retry_count * retry_delay_seconds + 30
        <= interval_minutes * 60
    )
);

CREATE INDEX idx_monitors_owner ON monitors (owner_id);
-- Dispatcher query: due, active monitors
CREATE INDEX idx_monitors_due ON monitors (next_check_at) WHERE is_active;

CREATE TABLE check_runs (
    id               BIGSERIAL PRIMARY KEY,
    monitor_id       BIGINT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    region           VARCHAR(32) NOT NULL DEFAULT 'default',
    scheduled_for    TIMESTAMPTZ NOT NULL,
    slot_seconds     INTEGER NOT NULL CHECK (slot_seconds > 0),   -- interval in force when the slot was created
    config_version   INTEGER NOT NULL,                            -- monitors.config_version at dispatch
    check_config     JSONB NOT NULL,                              -- frozen execution settings; workers use ONLY this
    status           VARCHAR(8) NOT NULL DEFAULT 'QUEUED'
                     CHECK (status IN ('QUEUED', 'RUNNING', 'UP', 'DOWN', 'ABORTED')),
    queued_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_enqueued_at TIMESTAMPTZ,
    started_at       TIMESTAMPTZ,               -- first claim by a worker; NULL while only queued
    finished_at      TIMESTAMPTZ,
    lease_token      UUID,
    lease_expires_at TIMESTAMPTZ,
    claim_count      SMALLINT NOT NULL DEFAULT 0,
    status_code      SMALLINT,
    response_time_ms INTEGER CHECK (response_time_ms >= 0),
    error_type       VARCHAR(32),
    abort_reason     VARCHAR(32),
    CONSTRAINT uq_run_per_slot UNIQUE (monitor_id, region, scheduled_for),
    CONSTRAINT chk_running_has_lease CHECK (
        status <> 'RUNNING'
        OR (started_at IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CONSTRAINT chk_terminal_has_finish CHECK (
        status IN ('QUEUED', 'RUNNING') OR finished_at IS NOT NULL
    ),
    CONSTRAINT chk_abort_reason CHECK ((status = 'ABORTED') = (abort_reason IS NOT NULL)),
    CONSTRAINT chk_config_shape CHECK (check_config ?& ARRAY['url', 'timeout_seconds', 'retry_count',
        'retry_delay_seconds', 'expected_status_codes', 'max_redirects'])
);

-- At most one RUNNING run per monitor and region: the final guard against overlap
CREATE UNIQUE INDEX uq_one_running_run ON check_runs (monitor_id, region) WHERE status = 'RUNNING';
-- Time-series reads per monitor
CREATE INDEX idx_runs_monitor_time ON check_runs (monitor_id, scheduled_for DESC);
-- Retention cleanup
CREATE INDEX idx_runs_scheduled ON check_runs (scheduled_for);
-- Sweeper: stale queued runs and expired leases
CREATE INDEX idx_runs_queued ON check_runs (queued_at) WHERE status = 'QUEUED';
CREATE INDEX idx_runs_lease ON check_runs (lease_expires_at) WHERE status = 'RUNNING';

CREATE TABLE check_attempts (
    id               BIGSERIAL PRIMARY KEY,
    check_run_id     BIGINT NOT NULL REFERENCES check_runs(id) ON DELETE CASCADE,
    attempt_number   SMALLINT NOT NULL CHECK (attempt_number >= 1),
    claim_number     SMALLINT NOT NULL CHECK (claim_number >= 1),   -- which claim of the run executed it
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at      TIMESTAMPTZ,               -- for ABANDONED: when it was recorded as abandoned
    outcome          VARCHAR(12) NOT NULL DEFAULT 'IN_PROGRESS'
                     CHECK (outcome IN ('IN_PROGRESS', 'SUCCESS', 'FAILURE', 'ABANDONED')),
    status_code      SMALLINT,
    response_time_ms INTEGER CHECK (response_time_ms >= 0),
    error_type       VARCHAR(32),
    error_message    TEXT,
    CONSTRAINT uq_attempt_number UNIQUE (check_run_id, attempt_number),
    CONSTRAINT chk_attempt_done CHECK (outcome = 'IN_PROGRESS' OR finished_at IS NOT NULL)
);

CREATE INDEX idx_attempts_started ON check_attempts (started_at);

CREATE TABLE incidents (
    id                 BIGSERIAL PRIMARY KEY,
    monitor_id         BIGINT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    status             VARCHAR(8) NOT NULL DEFAULT 'OPEN'
                       CHECK (status IN ('OPEN', 'RESOLVED')),
    started_at         TIMESTAMPTZ NOT NULL,     -- start of the run that confirmed the failure
    ended_at           TIMESTAMPTZ,              -- finish of the first successful run after it
    duration_seconds   INTEGER,
    cause              VARCHAR(255),
    last_failure_at    TIMESTAMPTZ NOT NULL,
    failed_run_count   INTEGER NOT NULL DEFAULT 1,
    opened_by_run_id   BIGINT REFERENCES check_runs(id) ON DELETE SET NULL,
    resolved_by_run_id BIGINT REFERENCES check_runs(id) ON DELETE SET NULL,
    escalation_stage   SMALLINT NOT NULL DEFAULT 0,
    escalated_at       TIMESTAMPTZ,
    CONSTRAINT chk_resolved_has_end CHECK (
        (status = 'OPEN' AND ended_at IS NULL AND duration_seconds IS NULL)
        OR (status = 'RESOLVED' AND ended_at IS NOT NULL AND duration_seconds IS NOT NULL)
    )
);

-- The open incident is the source of truth: at most one per monitor
CREATE UNIQUE INDEX uq_one_open_incident ON incidents (monitor_id) WHERE status = 'OPEN';
-- Incident history per monitor, newest first
CREATE INDEX idx_incidents_monitor_started ON incidents (monitor_id, started_at DESC);

CREATE TABLE alert_logs (
    id              BIGSERIAL PRIMARY KEY,
    incident_id     BIGINT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    monitor_id      BIGINT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    alert_type      VARCHAR(12) NOT NULL
                    CHECK (alert_type IN ('DOWN', 'UP', 'ESCALATION')),
    dedup_key       VARCHAR(120) NOT NULL,       -- e.g. 'incident:42:DOWN'
    message_id      VARCHAR(255) NOT NULL,       -- deterministic Message-ID header
    recipient       VARCHAR(254) NOT NULL,
    delivery_status VARCHAR(8) NOT NULL DEFAULT 'PENDING'
                    CHECK (delivery_status IN ('PENDING', 'SENT', 'FAILED')),
    attempts        SMALLINT NOT NULL DEFAULT 0,
    last_attempt_at TIMESTAMPTZ,
    last_error      TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at         TIMESTAMPTZ,
    CONSTRAINT uq_alert_dedup UNIQUE (dedup_key)
);

CREATE INDEX idx_alerts_incident ON alert_logs (incident_id);
CREATE INDEX idx_alerts_pending ON alert_logs (created_at) WHERE delivery_status = 'PENDING';

CREATE TABLE monitor_rollups_hourly (
    monitor_id      BIGINT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    bucket_start    TIMESTAMPTZ NOT NULL,
    total_runs      INTEGER NOT NULL CHECK (total_runs >= 0),       -- completed (UP/DOWN) runs
    successful_runs INTEGER NOT NULL CHECK (successful_runs >= 0),
    covered_seconds INTEGER NOT NULL CHECK (covered_seconds >= 0),  -- sum of slot_seconds of completed runs
    avg_response_ms INTEGER,
    p95_response_ms INTEGER,
    min_response_ms INTEGER,
    max_response_ms INTEGER,
    PRIMARY KEY (monitor_id, bucket_start),
    CHECK (successful_runs <= total_runs)
);

CREATE TABLE status_pages (
    id         BIGSERIAL PRIMARY KEY,
    owner_id   BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug       VARCHAR(64) NOT NULL UNIQUE,
    title      VARCHAR(120) NOT NULL,
    is_public  BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE status_page_monitors (
    status_page_id BIGINT NOT NULL REFERENCES status_pages(id) ON DELETE CASCADE,
    monitor_id     BIGINT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    display_name   VARCHAR(120),
    sort_order     SMALLINT NOT NULL DEFAULT 0,
    PRIMARY KEY (status_page_id, monitor_id)
);
```

## 3. Key Queries

`$n` marks a bound parameter. Every query below is executed against PostgreSQL 16 by the verification suite described in `5_development_plan.md` §3. Blocks starting with `-- Q:<name>` are referenced by name from `3_architecture.md`.

### 3.1 Dispatch (runs on every Beat tick, every 15 s)

Level-triggered: it reads the database, not the Beat schedule, so a missed or doubled tick is harmless. Slots older than one interval are not back-filled (they remain uncovered).

```sql
-- Q:dispatch
WITH due AS (
    SELECT id, interval_minutes, next_check_at, config_version,
           url, timeout_seconds, retry_count, retry_delay_seconds,
           expected_status_codes, max_redirects
    FROM monitors
    WHERE is_active AND next_check_at <= now()
    ORDER BY next_check_at
    LIMIT 500
    FOR UPDATE SKIP LOCKED
), slots AS (
    SELECT due.*,
           GREATEST(next_check_at, now() - interval_minutes * interval '1 minute') AS slot_start
    FROM due
), created AS (
    INSERT INTO check_runs (monitor_id, scheduled_for, slot_seconds, config_version, check_config)
    SELECT id, slot_start, interval_minutes * 60, config_version,
           jsonb_build_object('url', url,
                              'timeout_seconds', timeout_seconds,
                              'retry_count', retry_count,
                              'retry_delay_seconds', retry_delay_seconds,
                              'expected_status_codes', expected_status_codes,
                              'max_redirects', max_redirects)
    FROM slots
    ON CONFLICT (monitor_id, region, scheduled_for) DO NOTHING
    RETURNING id
), advanced AS (
    UPDATE monitors m
    SET next_check_at = s.slot_start + s.interval_minutes * interval '1 minute'
    FROM slots s
    WHERE m.id = s.id
    RETURNING m.id
)
SELECT id FROM created;
```

After commit, the application enqueues `run_check(run_id)` for each returned id and then sets `last_enqueued_at = now()`. If the enqueue fails, the rows simply stay `QUEUED`.

The monitor row is locked while the snapshot is read, and an edit needs that same row lock, so a snapshot is always a consistent committed configuration: an edit is either fully before the dispatch or fully after it.

### 3.2 Claim, resume and fencing

```sql
-- Q:claim   ($1 run id, $2 new lease token, $3 lease seconds)
UPDATE check_runs c
SET status = 'RUNNING',
    started_at = COALESCE(c.started_at, now()),
    lease_token = $2::uuid,
    lease_expires_at = now() + make_interval(secs => $3),
    claim_count = c.claim_count + 1
WHERE c.id = $1
  AND now() < c.scheduled_for + c.slot_seconds * interval '1 second'
  AND (c.status = 'QUEUED'
       OR (c.status = 'RUNNING' AND c.claim_count < 3 AND c.lease_expires_at < now()))
  AND NOT EXISTS (SELECT 1 FROM check_runs o
                  WHERE o.monitor_id = c.monitor_id AND o.region = c.region
                    AND o.status = 'RUNNING' AND o.id <> c.id)
RETURNING c.claim_count;
```

**Blocked claims.** The `NOT EXISTS` makes the common case ("an earlier run of this monitor is still `RUNNING`") return **zero rows** with no error. The partial unique index `uq_one_running_run` remains the race guard: two claims for different runs of one monitor can pass the `NOT EXISTS` simultaneously, and the loser gets a unique violation. Application rules:

1. The claim runs in its **own short transaction** (`transaction.atomic()`), containing only the claim and `Q:abandon_on_claim`.
2. Catch `IntegrityError` **outside** that block. After a constraint violation PostgreSQL marks the transaction as failed and every further statement errors until it is rolled back; never catch it inside a larger transaction without a savepoint.
3. Zero rows and a unique violation both mean **blocked**, not failure: the task returns without error, the run stays `QUEUED`, and the sweeper re-enqueues it (§3.4). If its slot ends first, it becomes `ABORTED` (`NEVER_STARTED`), which shows up as uncovered time.
4. There is no task-level retry. One recovery path (the sweeper) is easier to reason about, and a blocked claim is an anomaly: validation guarantees a normal run and its lease fit inside one slot.

```sql
-- Q:abandon_on_claim   ($1 run id) — same transaction as the claim
UPDATE check_attempts
SET outcome = 'ABANDONED', finished_at = now(), error_type = 'WORKER_LOST'
WHERE check_run_id = $1 AND outcome = 'IN_PROGRESS';
```

```sql
-- Q:attempt_insert   ($1 run id, $2 lease token, $3 attempt number) — fenced
INSERT INTO check_attempts (check_run_id, attempt_number, claim_number)
SELECT r.id, $3, r.claim_count
FROM check_runs r
WHERE r.id = $1 AND r.lease_token = $2::uuid AND r.status = 'RUNNING'
RETURNING id;
```

```sql
-- Q:attempt_finish   ($1 attempt id, $2 lease token, $3 outcome, $4 status code,
--                     $5 response ms, $6 error type, $7 error message) — fenced
UPDATE check_attempts a
SET outcome = $3, finished_at = now(), status_code = $4,
    response_time_ms = $5, error_type = $6, error_message = $7
FROM check_runs r
WHERE a.id = $1 AND a.outcome = 'IN_PROGRESS'
  AND r.id = a.check_run_id AND r.lease_token = $2::uuid AND r.status = 'RUNNING'
RETURNING a.id;
```

### 3.3 Finalising a run and the incident state machine

All of 3.3 runs in **one transaction**, locking in the fixed order *monitor, then run*. Zero rows from `Q:lock_monitor` (monitor deleted) or from `Q:lock_run` (lease lost) means: roll back and stop.

```sql
-- Q:lock_monitor   ($1 monitor id) — zero rows: the monitor was deleted mid-run
SELECT is_active, config_version FROM monitors WHERE id = $1 FOR UPDATE;
```

```sql
-- Q:lock_run   ($1 run id, $2 lease token) — zero rows: the lease was lost
SELECT id, config_version FROM check_runs
WHERE id = $1 AND lease_token = $2::uuid AND status = 'RUNNING'
FOR UPDATE;
```

```sql
-- Q:finish_run   ($1 run id, $2 final status UP|DOWN, $3 status code, $4 response ms, $5 error type)
UPDATE check_runs
SET status = $2, finished_at = now(), status_code = $3,
    response_time_ms = $4, error_type = $5
WHERE id = $1
RETURNING finished_at;
```

```sql
-- Q:abort_run   ($1 run id, $2 lease token, $3 reason) — fenced; CONFIG_CHANGED at finalisation, TIME_LIMIT from the soft-limit handler
WITH marked AS (
    UPDATE check_attempts
    SET outcome = 'ABANDONED', finished_at = now(),
        error_type = CASE WHEN $3::text = 'TIME_LIMIT' THEN 'TIME_LIMIT' ELSE 'WORKER_LOST' END
    WHERE check_run_id = $1 AND outcome = 'IN_PROGRESS'
      AND EXISTS (SELECT 1 FROM check_runs
                  WHERE id = $1 AND lease_token = $2::uuid AND status = 'RUNNING')
    RETURNING id
)
UPDATE check_runs
SET status = 'ABORTED', finished_at = now(), abort_reason = $3
WHERE id = $1 AND lease_token = $2::uuid AND status = 'RUNNING'
RETURNING id;
```

```sql
-- Q:abort_queued   ($1 monitor id, $2 reason PAUSED|CONFIG_CHANGED) — same transaction as the pause or edit
UPDATE check_runs
SET status = 'ABORTED', finished_at = now(), abort_reason = $2
WHERE monitor_id = $1 AND status = 'QUEUED'
RETURNING id;
```

```sql
-- Q:incident_open   ($1 monitor id, $2 run id, $3 cause) — failed run; inserts only if none is open
INSERT INTO incidents (monitor_id, started_at, cause, last_failure_at, opened_by_run_id)
SELECT $1, r.started_at, $3, r.finished_at, r.id
FROM check_runs r WHERE r.id = $2
ON CONFLICT (monitor_id) WHERE status = 'OPEN' DO NOTHING
RETURNING id;
```

```sql
-- Q:incident_update   ($1 monitor id, $2 run id, $3 cause) — failed run, incident already open
UPDATE incidents i
SET last_failure_at = r.finished_at, failed_run_count = i.failed_run_count + 1, cause = $3
FROM check_runs r
WHERE r.id = $2 AND i.monitor_id = $1 AND i.status = 'OPEN'
RETURNING i.id;
```

```sql
-- Q:incident_resolve   ($1 monitor id, $2 run id) — successful run; resolves only an existing open incident
UPDATE incidents i
SET status = 'RESOLVED', ended_at = r.finished_at,
    duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (r.finished_at - i.started_at))::int),
    resolved_by_run_id = r.id
FROM check_runs r
WHERE r.id = $2 AND i.monitor_id = $1 AND i.status = 'OPEN'
RETURNING i.id;
```

```sql
-- Q:alert_insert   ($1 incident id, $2 monitor id, $3 type, $4 recipient)
INSERT INTO alert_logs (incident_id, monitor_id, alert_type, dedup_key, message_id, recipient)
VALUES ($1, $2, $3, 'incident:' || $1 || ':' || $3,
        '<incident-' || $1 || '-' || $3 || '@apiwatch.local>', $4)
ON CONFLICT (dedup_key) DO NOTHING
RETURNING id;
```

```sql
-- Q:monitor_status   ($1 monitor id) — cache the incident-derived status
UPDATE monitors
SET current_status = CASE WHEN EXISTS (SELECT 1 FROM incidents
                                       WHERE monitor_id = $1 AND status = 'OPEN')
                          THEN 'DOWN' ELSE 'UP' END,
    last_checked_at = now(),
    updated_at = now()
WHERE id = $1;
```

**Before** the incident logic, the finalisation transaction applies these guards in order:

| Condition | Action |
|---|---|
| `Q:lock_monitor` returns no row (monitor deleted) | Roll back and stop |
| `Q:lock_run` returns no row (lease lost) | Roll back and stop |
| run's `config_version` ≠ monitor's | `Q:abort_run('CONFIG_CHANGED')` and stop. The result belongs to a configuration that no longer exists, so it does not count toward uptime or coverage and changes no incident |
| monitor is paused (`is_active = false`) | `Q:finish_run` and stop. The observation is recorded and counts toward uptime and coverage, because its slot was scheduled while the monitor was active. It opens or resolves **no** incident, creates no alert, and changes neither `current_status` nor `last_checked_at` |
| otherwise | `Q:finish_run`, then the decision table below |

Pause and edit are serialised with finalisation by the monitor row lock: whichever transaction takes the lock first wins, and the other sees its effect.

Decision table (the open incident decides, never the previous `current_status`):

| Run result | Open incident exists? | Action |
|---|---|---|
| `UP` | no | `Q:monitor_status` only |
| `UP` | yes | `Q:incident_resolve` + `Q:alert_insert('UP')` |
| `DOWN` | no | `Q:incident_open` + `Q:alert_insert('DOWN')` |
| `DOWN` | yes | `Q:incident_update` (no alert) |
| `ABORTED` | any | nothing |

An open incident survives configuration edits: it is resolved by the first successful run of whatever configuration is current, and its duration spans the edit. That is a deliberate MVP simplification.

### 3.4 Sweeper (every 30 s)

```sql
-- Q:sweep_abort — runs that can no longer be (re)started: slot over, or resumed too often
WITH doomed AS (
    SELECT id, status
    FROM check_runs
    WHERE (status = 'QUEUED' OR (status = 'RUNNING' AND lease_expires_at < now()))
      AND (now() >= scheduled_for + slot_seconds * interval '1 second' OR claim_count >= 3)
    ORDER BY id
    LIMIT 200
    FOR UPDATE SKIP LOCKED
), abandoned AS (
    UPDATE check_attempts a
    SET outcome = 'ABANDONED', finished_at = now(), error_type = 'WORKER_LOST'
    FROM doomed d
    WHERE a.check_run_id = d.id AND a.outcome = 'IN_PROGRESS'
    RETURNING a.id
)
UPDATE check_runs r
SET status = 'ABORTED', finished_at = now(),
    abort_reason = CASE WHEN d.status = 'QUEUED' THEN 'NEVER_STARTED' ELSE 'WORKER_LOST' END
FROM doomed d
WHERE r.id = d.id
RETURNING r.id, r.abort_reason;
```

```sql
-- Q:sweep_reenqueue — queued runs not enqueued for a quarter of their slot (max 120 s);
--                     expired leases not yet re-enqueued once
UPDATE check_runs
SET last_enqueued_at = now()
WHERE id IN (
    SELECT id FROM check_runs
    WHERE (status = 'QUEUED'
           AND COALESCE(last_enqueued_at, queued_at)
               < now() - LEAST(120, slot_seconds / 4) * interval '1 second')
       OR (status = 'RUNNING' AND lease_expires_at < now()
           AND COALESCE(last_enqueued_at, '-infinity'::timestamptz) < lease_expires_at)
    ORDER BY id
    LIMIT 500
    FOR UPDATE SKIP LOCKED
)
RETURNING id;
```

The sweeper never touches a run whose lease is still valid. See `3_architecture.md` §3.5 for why that holds. The re-enqueue delay scales with the slot (15 s for a 1-minute monitor, 75 s for 5 minutes, capped at 120 s); with a 30 s sweep cadence, recovery of a lost dispatch for a 1-minute monitor is best-effort and some slots will end `ABORTED` (visible as lower coverage).

### 3.5 Alert delivery

```sql
-- Q:alert_claim   ($1 alert id) — short claim so two tasks cannot send at once
UPDATE alert_logs
SET attempts = attempts + 1, last_attempt_at = now()
WHERE id = $1
  AND delivery_status = 'PENDING'
  AND attempts < 5
  AND (last_attempt_at IS NULL OR last_attempt_at < now() - interval '2 minutes')
RETURNING recipient, message_id, alert_type;
```

```sql
-- Q:alert_sent   ($1 alert id)
UPDATE alert_logs SET delivery_status = 'SENT', sent_at = now()
WHERE id = $1 AND delivery_status = 'PENDING'
RETURNING id;
```

```sql
-- Q:alert_fail   ($1 alert id, $2 error) — stays PENDING (retried) until 5 attempts, then FAILED
UPDATE alert_logs
SET last_error = $2,
    delivery_status = CASE WHEN attempts >= 5 THEN 'FAILED' ELSE 'PENDING' END
WHERE id = $1 AND delivery_status = 'PENDING'
RETURNING delivery_status;
```

```sql
-- Q:alert_sweep — alerts due for (re)delivery; the sweeper enqueues send_alert for each
SELECT id FROM alert_logs
WHERE delivery_status = 'PENDING' AND attempts < 5
  AND ((last_attempt_at IS NULL AND created_at < now() - interval '60 seconds')
       OR last_attempt_at < now() - interval '2 minutes')
ORDER BY id
LIMIT 200;
```

```sql
-- Q:alert_expire — a worker died during the final attempt, so nothing else will ever finish this row
UPDATE alert_logs
SET delivery_status = 'FAILED',
    last_error = COALESCE(last_error, 'worker lost during final attempt')
WHERE delivery_status = 'PENDING' AND attempts >= 5
  AND last_attempt_at < now() - interval '2 minutes'
RETURNING id;
```

Recovery rule for a crash after an alert was claimed: the claim (`last_attempt_at`) acts as a short lease. A competing task cannot claim for 2 minutes, and `send_alert` has a Celery hard time limit of 30 s and an SMTP timeout of 10 s per operation, so a live sender is always done long before the claim window ends. After the window, the sweeper re-enqueues the row. If that crash consumed the fifth attempt, `Q:alert_expire` marks it `FAILED` so it is visible instead of stuck. If the time-limit argument is violated, the result is a duplicate email, which is the accepted at-least-once behaviour.

### 3.6 Uptime, coverage and rollups

```sql
-- Q:uptime_coverage   ($1 monitor id, $2 window in days) — raw runs
WITH win AS (
    SELECT id, GREATEST(now() - $2::int * interval '1 day', created_at) AS from_ts
    FROM monitors WHERE id = $1
)
SELECT
    COUNT(*) FILTER (WHERE r.status = 'UP')            AS successful_runs,
    COUNT(*) FILTER (WHERE r.status IN ('UP', 'DOWN')) AS completed_runs,
    ROUND(100.0 * COUNT(*) FILTER (WHERE r.status = 'UP')
          / NULLIF(COUNT(*) FILTER (WHERE r.status IN ('UP', 'DOWN')), 0), 3) AS uptime_pct,
    COALESCE(SUM(r.slot_seconds) FILTER (WHERE r.status IN ('UP', 'DOWN')), 0) AS covered_seconds,
    LEAST(100.0, ROUND(100.0
          * COALESCE(SUM(r.slot_seconds) FILTER (WHERE r.status IN ('UP', 'DOWN')), 0)
          / NULLIF(EXTRACT(EPOCH FROM (now() - win.from_ts)), 0), 3)) AS coverage_pct
FROM win
LEFT JOIN check_runs r ON r.monitor_id = win.id AND r.scheduled_for >= win.from_ts
GROUP BY win.from_ts;
```

```sql
-- Q:uptime_rollups   ($1 monitor id, $2 window start) — long windows; add the current partial hour from raw runs
SELECT SUM(successful_runs) AS successful_runs,
       SUM(total_runs)      AS completed_runs,
       SUM(covered_seconds) AS covered_seconds
FROM monitor_rollups_hourly
WHERE monitor_id = $1
  AND bucket_start >= date_trunc('hour', $2::timestamptz)
  AND bucket_start <  date_trunc('hour', now());
```

```sql
-- Q:rollup — hourly job; recomputes the last 24 full hours, so a missed job self-heals
INSERT INTO monitor_rollups_hourly
    (monitor_id, bucket_start, total_runs, successful_runs, covered_seconds,
     avg_response_ms, p95_response_ms, min_response_ms, max_response_ms)
SELECT monitor_id,
       date_trunc('hour', scheduled_for),
       COUNT(*),
       COUNT(*) FILTER (WHERE status = 'UP'),
       SUM(slot_seconds),
       (AVG(response_time_ms) FILTER (WHERE status = 'UP'))::int,
       (percentile_cont(0.95) WITHIN GROUP (ORDER BY response_time_ms)
            FILTER (WHERE status = 'UP'))::int,
       MIN(response_time_ms) FILTER (WHERE status = 'UP'),
       MAX(response_time_ms) FILTER (WHERE status = 'UP')
FROM check_runs
WHERE status IN ('UP', 'DOWN')
  AND scheduled_for >= date_trunc('hour', now()) - interval '24 hours'
  AND scheduled_for <  date_trunc('hour', now())
GROUP BY monitor_id, date_trunc('hour', scheduled_for)
ON CONFLICT (monitor_id, bucket_start) DO UPDATE
SET total_runs = EXCLUDED.total_runs,
    successful_runs = EXCLUDED.successful_runs,
    covered_seconds = EXCLUDED.covered_seconds,
    avg_response_ms = EXCLUDED.avg_response_ms,
    p95_response_ms = EXCLUDED.p95_response_ms,
    min_response_ms = EXCLUDED.min_response_ms,
    max_response_ms = EXCLUDED.max_response_ms;
```

A management command `rebuild_rollups --from <ts> --to <ts>` runs the same statement over an explicit range. It can only rebuild what raw runs still exist for (30 days).

## 4. Uptime and Coverage Policy

**Uptime** (is the endpoint healthy when we looked?):

```
uptime % = successful completed runs / completed runs × 100        (completed = status UP or DOWN)
```

`ABORTED`, `RUNNING` and `QUEUED` runs are excluded. With no completed runs, uptime is *not available* (shown as "—"), never 100%.

**Coverage** (how much of the period did we actually look?):

```
covered_seconds = Σ slot_seconds over completed runs in the window
coverage %      = covered_seconds / window_seconds × 100        (capped at 100)
window          = from max(window start, monitor.created_at) to now
```

- Each completed run covers the slot length it was scheduled under (`slot_seconds`), so an interval change mid-window is handled automatically: runs from the 10-minute era count 600 s each, runs from the 1-minute era count 60 s each. The current interval is never assumed for history.
- **Paused time counts as uncovered** (MVP decision). A paused monitor creates no runs, so the time simply is not covered. No pause history is stored.
- Missed slots (dispatcher or worker outage), `ABORTED` runs and un-back-filled slots are uncovered for the same reason.
- Both numbers are always returned together. Dashboard copy: *"Uptime: share of completed checks that succeeded. Coverage: share of this period APIWatch actually verified. Time while a monitor is paused, or while checks were missed, counts as not covered."* The UI shows a notice when coverage falls below 95% (a UI constant).

Worked example: a day with 50 of 100 expected checks completed, all successful → uptime 100%, coverage 50%.

Accuracy limits: at the window edges coverage can be off by up to one slot; a run completing late still covers its own slot; the rollup path is accurate to the hour.

**Incident duration** is `ended_at − started_at` (start of the run that confirmed the failure → finish of the first successful run). It therefore **includes any paused time**, and the true outage start lies somewhere between the last successful run and `started_at`. Both are documented trade-offs.

## 5. Retention and Cleanup

| Table | Keep | Mechanism |
|---|---|---|
| `check_attempts` | 14 days | Nightly batched delete on `started_at` |
| `check_runs` | 30 days | Nightly batched delete on `scheduled_for`; rollups preserve history |
| `monitor_rollups_hourly` | 13 months | Nightly delete on `bucket_start` |
| `incidents`, `alert_logs` | Indefinite | None. Run references on incidents become NULL when runs are deleted |

At larger scale, partition `check_runs` by month and drop old partitions instead of running large deletes.

**Deleting a monitor is permanent (MVP decision).** Cascades remove its runs, attempts, incidents, alert logs, rollups and status-page entries. The UI must say so before confirming. A run in flight at deletion time stops on its own: `Q:lock_monitor` returns no row and its fenced attempt writes match zero rows; at most one request to the target is wasted. Soft delete is deferred; adding it later requires a `deleted_at` filter on every query, including dispatch and the public status page. A one-shot cascade over a 1-minute monitor (about 43,000 runs after 30 days plus their attempts) is acceptable for the MVP; batch it if it ever becomes slow.

## 6. Indexing Notes (for `EXPLAIN ANALYZE` demos)

- `idx_monitors_due`, a partial index, keeps the dispatcher query fast.
- `uq_one_running_run` and `uq_one_open_incident` are correctness guards and double as fast lookups.
- `idx_runs_monitor_time` serves graphs and recent-run lists.
- `idx_runs_queued` / `idx_runs_lease` keep the sweeper cheap, because they cover only the rows it cares about.
- `idx_incidents_monitor_started` serves incident history. Capture before/after `EXPLAIN ANALYZE` on a seeded table (for example 1M runs) for the README.

## 7. Limitations of This Schema

- Interval changes are tracked only through `slot_seconds`, with no history table. That is sufficient for coverage but not for auditing configuration changes.
- Paused time is not recorded, so incident duration cannot exclude it.
- `monitors.current_status` is a cache. The open incident is authoritative; a reconciliation job (nightly) should compare the two and log drift.
- The `chk_budget_fits_interval` constraint hard-codes the 30 s lease overhead. Changing that constant requires a migration.
- `config_version` is incremented by application code, not by the database. A single service function must perform every edit of the six execution fields, and a test must fail if any of them can change without a bump. A trigger is the stronger option if the Django admin or shell will be used to edit monitors.
- `check_config` keeps an old URL for up to 30 days inside run rows. That is intended (it is what the run actually checked) but means the URL is retained after an edit.
