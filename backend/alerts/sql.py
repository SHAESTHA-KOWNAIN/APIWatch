ALERT_CLAIM = """
UPDATE alert_logs
SET attempts = attempts + 1, last_attempt_at = now()
WHERE id = %(1)s
  AND delivery_status = 'PENDING'
  AND attempts < 5
  AND (last_attempt_at IS NULL OR last_attempt_at < now() - interval '2 minutes')
RETURNING recipient, message_id, alert_type;
"""

ALERT_SENT = """
UPDATE alert_logs SET delivery_status = 'SENT', sent_at = now()
WHERE id = %(1)s AND delivery_status = 'PENDING'
RETURNING id;
"""

ALERT_FAIL = """
UPDATE alert_logs
SET last_error = %(2)s,
    delivery_status = CASE WHEN attempts >= 5 THEN 'FAILED' ELSE 'PENDING' END
WHERE id = %(1)s AND delivery_status = 'PENDING'
RETURNING delivery_status;
"""

ALERT_SWEEP = """
SELECT id FROM alert_logs
WHERE delivery_status = 'PENDING' AND attempts < 5
  AND ((last_attempt_at IS NULL AND created_at < now() - interval '60 seconds')
       OR last_attempt_at < now() - interval '2 minutes')
ORDER BY id
LIMIT 200;
"""

ALERT_EXPIRE = """
UPDATE alert_logs
SET delivery_status = 'FAILED',
    last_error = COALESCE(last_error, 'worker lost during final attempt')
WHERE delivery_status = 'PENDING' AND attempts >= 5
  AND last_attempt_at < now() - interval '2 minutes'
RETURNING id;
"""
