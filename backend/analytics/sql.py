"""Analytics queries for the MVP default region."""

# Q:uptime_coverage. Return counts and historical seconds before percentages.
RAW_METRICS = """
SELECT COUNT(*) FILTER (WHERE status = 'UP'),
       COUNT(*),
       COALESCE(SUM(slot_seconds), 0),
       ARRAY_AGG(response_time_ms ORDER BY scheduled_for) FILTER (
           WHERE status = 'UP' AND response_time_ms IS NOT NULL
       ),
       AVG(response_time_ms) FILTER (WHERE status = 'UP')
FROM check_runs
WHERE monitor_id = %(1)s AND region = 'default' AND status IN ('UP', 'DOWN')
  AND scheduled_for >= %(2)s AND scheduled_for < %(3)s
"""

# Q:uptime_rollups. The two sources occupy disjoint UTC hour ranges.
LONG_METRICS = """
WITH stored AS (
    SELECT SUM(successful_runs) AS up, SUM(total_runs) AS completed,
           SUM(covered_seconds) AS covered
    FROM monitor_rollups_hourly
    WHERE monitor_id = %(1)s AND bucket_start >= %(2)s AND bucket_start < %(3)s
), partial AS (
    SELECT COUNT(*) FILTER (WHERE status = 'UP') AS up,
           COUNT(*) AS completed, SUM(slot_seconds) AS covered
    FROM check_runs
    WHERE monitor_id = %(1)s AND region = 'default' AND status IN ('UP', 'DOWN')
      AND scheduled_for >= %(4)s AND scheduled_for < %(5)s
)
SELECT COALESCE(stored.up, 0) + partial.up,
       COALESCE(stored.completed, 0) + partial.completed,
       COALESCE(stored.covered, 0) + COALESCE(partial.covered, 0)
FROM stored CROSS JOIN partial
"""

# Q:rollup. Lock surviving parents before inserting FK references. A deletion
# that wins the lock removes the parent from the write, even with an older
# aggregate snapshot. A deletion that waits cascades after this write commits.
ROLLUP = """
WITH aggregates AS MATERIALIZED (
    SELECT monitor_id, date_trunc('hour', scheduled_for, 'UTC') AS bucket_start,
           COUNT(*) AS total_runs,
           COUNT(*) FILTER (WHERE status = 'UP') AS successful_runs,
           SUM(slot_seconds) AS covered_seconds,
           (AVG(response_time_ms) FILTER (WHERE status = 'UP'))::int AS avg_response_ms,
           (percentile_cont(0.95) WITHIN GROUP (ORDER BY response_time_ms)
                FILTER (WHERE status = 'UP'))::int AS p95_response_ms,
           MIN(response_time_ms) FILTER (WHERE status = 'UP') AS min_response_ms,
           MAX(response_time_ms) FILTER (WHERE status = 'UP') AS max_response_ms
    FROM check_runs
    WHERE region = 'default' AND status IN ('UP', 'DOWN')
      AND scheduled_for >= %s AND scheduled_for < %s
    GROUP BY monitor_id, date_trunc('hour', scheduled_for, 'UTC')
), parents AS MATERIALIZED (
    SELECT m.id FROM monitors m
    JOIN (SELECT DISTINCT monitor_id FROM aggregates) a ON a.monitor_id = m.id
    ORDER BY m.id
    FOR KEY SHARE OF m
)
INSERT INTO monitor_rollups_hourly
    (monitor_id, bucket_start, total_runs, successful_runs, covered_seconds,
     avg_response_ms, p95_response_ms, min_response_ms, max_response_ms)
SELECT a.* FROM aggregates a JOIN parents p ON p.id = a.monitor_id
ON CONFLICT (monitor_id, bucket_start) DO UPDATE
SET total_runs = EXCLUDED.total_runs,
    successful_runs = EXCLUDED.successful_runs,
    covered_seconds = EXCLUDED.covered_seconds,
    avg_response_ms = EXCLUDED.avg_response_ms,
    p95_response_ms = EXCLUDED.p95_response_ms,
    min_response_ms = EXCLUDED.min_response_ms,
    max_response_ms = EXCLUDED.max_response_ms
"""
