"""Schema §3 statements. Positional parameters use Django named binding."""

from django.db import connection

DISPATCH = """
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
"""

CLAIM = """
UPDATE check_runs c
SET status = 'RUNNING',
    started_at = COALESCE(c.started_at, now()),
    lease_token = %(2)s::uuid,
    lease_expires_at = now() + make_interval(secs => %(3)s),
    claim_count = c.claim_count + 1
WHERE c.id = %(1)s
  AND now() < c.scheduled_for + c.slot_seconds * interval '1 second'
  AND (c.status = 'QUEUED'
       OR (c.status = 'RUNNING' AND c.claim_count < 3 AND c.lease_expires_at < now()))
  AND NOT EXISTS (SELECT 1 FROM check_runs o
                  WHERE o.monitor_id = c.monitor_id AND o.region = c.region
                    AND o.status = 'RUNNING' AND o.id <> c.id)
RETURNING c.claim_count;
"""

ABANDON_ON_CLAIM = """
UPDATE check_attempts
SET outcome = 'ABANDONED', finished_at = now(), error_type = 'WORKER_LOST'
WHERE check_run_id = %(1)s AND outcome = 'IN_PROGRESS';
"""

ATTEMPT_INSERT = """
INSERT INTO check_attempts (check_run_id, attempt_number, claim_number)
SELECT r.id, %(3)s, r.claim_count
FROM check_runs r
WHERE r.id = %(1)s AND r.lease_token = %(2)s::uuid AND r.status = 'RUNNING'
RETURNING id;
"""

ATTEMPT_FINISH = """
UPDATE check_attempts a
SET outcome = %(3)s, finished_at = now(), status_code = %(4)s,
    response_time_ms = %(5)s, error_type = %(6)s, error_message = %(7)s
FROM check_runs r
WHERE a.id = %(1)s AND a.outcome = 'IN_PROGRESS'
  AND r.id = a.check_run_id AND r.lease_token = %(2)s::uuid AND r.status = 'RUNNING'
RETURNING a.id;
"""

LOCK_MONITOR = """
SELECT is_active, config_version FROM monitors WHERE id = %(1)s FOR UPDATE;
"""

LOCK_RUN = """
SELECT id, config_version FROM check_runs
WHERE id = %(1)s AND lease_token = %(2)s::uuid AND status = 'RUNNING'
FOR UPDATE;
"""

FINISH_RUN = """
UPDATE check_runs
SET status = %(2)s, finished_at = now(), status_code = %(3)s,
    response_time_ms = %(4)s, error_type = %(5)s
WHERE id = %(1)s
RETURNING finished_at;
"""

ABORT_RUN = """
WITH marked AS (
    UPDATE check_attempts
    SET outcome = 'ABANDONED', finished_at = now(),
        error_type = CASE WHEN %(3)s::text = 'TIME_LIMIT' THEN 'TIME_LIMIT' ELSE 'WORKER_LOST' END
    WHERE check_run_id = %(1)s AND outcome = 'IN_PROGRESS'
      AND EXISTS (SELECT 1 FROM check_runs
                  WHERE id = %(1)s AND lease_token = %(2)s::uuid AND status = 'RUNNING')
    RETURNING id
)
UPDATE check_runs
SET status = 'ABORTED', finished_at = now(), abort_reason = %(3)s
WHERE id = %(1)s AND lease_token = %(2)s::uuid AND status = 'RUNNING'
RETURNING id;
"""

ABORT_QUEUED = """
UPDATE check_runs
SET status = 'ABORTED', finished_at = now(), abort_reason = %(2)s
WHERE monitor_id = %(1)s AND status = 'QUEUED'
RETURNING id;
"""

INCIDENT_OPEN = """
INSERT INTO incidents (monitor_id, started_at, cause, last_failure_at, opened_by_run_id)
SELECT %(1)s, r.started_at, %(3)s, r.finished_at, r.id
FROM check_runs r WHERE r.id = %(2)s
ON CONFLICT (monitor_id) WHERE status = 'OPEN' DO NOTHING
RETURNING id;
"""

INCIDENT_UPDATE = """
UPDATE incidents i
SET last_failure_at = r.finished_at, failed_run_count = i.failed_run_count + 1, cause = %(3)s
FROM check_runs r
WHERE r.id = %(2)s AND i.monitor_id = %(1)s AND i.status = 'OPEN'
RETURNING i.id;
"""

INCIDENT_RESOLVE = """
UPDATE incidents i
SET status = 'RESOLVED', ended_at = r.finished_at,
    duration_seconds = GREATEST(0, EXTRACT(EPOCH FROM (r.finished_at - i.started_at))::int),
    resolved_by_run_id = r.id
FROM check_runs r
WHERE r.id = %(2)s AND i.monitor_id = %(1)s AND i.status = 'OPEN'
RETURNING i.id;
"""

ALERT_INSERT = """
INSERT INTO alert_logs (incident_id, monitor_id, alert_type, dedup_key, message_id, recipient)
VALUES (%(1)s, %(2)s, %(3)s, 'incident:' || %(1)s::text || ':' || %(3)s,
        '<incident-' || %(1)s::text || '-' || %(3)s || '@apiwatch.local>', %(4)s)
ON CONFLICT (dedup_key) DO NOTHING
RETURNING id;
"""

MONITOR_STATUS = """
UPDATE monitors
SET current_status = CASE WHEN EXISTS (SELECT 1 FROM incidents
                                       WHERE monitor_id = %(1)s AND status = 'OPEN')
                          THEN 'DOWN' ELSE 'UP' END,
    last_checked_at = now(),
    updated_at = now()
WHERE id = %(1)s;
"""

SWEEP_ABORT = """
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
"""

SWEEP_REENQUEUE = """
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
"""


def execute(statement, *args):
    with connection.cursor() as cursor:
        cursor.execute(
            statement, {str(i): value for i, value in enumerate(args, 1)} or None
        )
        return cursor.fetchall() if cursor.description else []
