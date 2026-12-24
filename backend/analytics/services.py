from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import connection, transaction
from django.utils import timezone

from checks.sql import execute
from . import sql

WINDOWS = {"24h": 1, "7d": 7, "30d": 30, "90d": 90}
# "APWT", "ROLL" in ASCII. Shared by Beat and rebuild_rollups.
ROLLUP_LOCK = (0x41505754, 0x524F4C4C)


@dataclass(frozen=True)
class Metrics:
    start: datetime
    as_of: datetime
    window_seconds: Decimal
    successful_runs: int
    completed_runs: int
    covered_seconds: int
    uptime_pct: Decimal | None
    coverage_pct: Decimal | None
    # Only short-window results include raw latency samples and their mean.
    latency_samples_ms: tuple[int, ...] | None = None
    avg_response_ms: Decimal | None = None


def utc(value):
    if timezone.is_naive(value):
        raise ValueError("A timezone-aware timestamp is required.")
    return value.astimezone(UTC)


def hour_floor(value):
    return value.replace(minute=0, second=0, microsecond=0)


def percentage(numerator, denominator):
    if not denominator:
        return None
    return (Decimal(numerator) * 100 / denominator).quantize(
        Decimal("0.001"), rounding=ROUND_HALF_UP
    )


def monitor_metrics(monitor, window, *, as_of=None):
    """Compute metrics for a monitor already selected by the caller."""
    if window not in WINDOWS:
        raise ValueError("Supported windows are 24h, 7d, 30d and 90d.")
    end = utc(as_of if as_of is not None else timezone.now())
    start = max(end - timedelta(days=WINDOWS[window]), utc(monitor.created_at))
    # Divide integer microseconds to preserve exact sub-second denominators.
    elapsed = max(end - start, timedelta(0)) // timedelta(microseconds=1)
    duration = Decimal(elapsed) / 1_000_000
    if not duration:
        return Metrics(start, end, duration, 0, 0, 0, None, None)

    if window in ("24h", "7d"):
        up, completed, covered, raw_samples, avg = execute(
            sql.RAW_METRICS, monitor.pk, start, end
        )[0]
        samples = tuple(raw_samples or ())
    else:
        split = hour_floor(end)
        up, completed, covered = execute(
            sql.LONG_METRICS,
            monitor.pk,
            hour_floor(start),
            split,
            max(start, split),
            end,
        )[0]
        samples, avg = None, None

    covered = int(covered)
    return Metrics(
        start,
        end,
        duration,
        int(up),
        int(completed),
        covered,
        percentage(up, completed),
        percentage(min(Decimal(covered), duration), duration),
        samples,
        avg,
    )


@dataclass(frozen=True)
class RollupResult:
    start: datetime
    end: datetime
    affected_rows: int


def rebuild_bounds(start, end, as_of):
    start, end = utc(start), utc(end)
    if start != hour_floor(start) or end != hour_floor(end):
        raise ValueError("Both bounds must align to full UTC hours.")
    if start >= end:
        raise ValueError("The range must have a positive duration.")
    if end > hour_floor(as_of):
        raise ValueError(
            "The end must be at or before the start of the current UTC hour."
        )
    if start < as_of - timedelta(days=30):
        raise ValueError(
            "The entire range must be within the 30-day raw retention window."
        )
    return start, end


def write_rollups(*, bounds=None, as_of=None):
    """Serialize writers before reading runs, including manual rebuilds."""
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        # The lock acquisition is its own statement. READ COMMITTED gives the
        # write a fresh snapshot after another writer releases the lock.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cursor.execute("SET LOCAL statement_timeout = '5s'")
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", ROLLUP_LOCK)
        now = utc(as_of if as_of is not None else timezone.now())
        if bounds is None:
            end = hour_floor(now)
            start = end - timedelta(hours=24)
        else:
            start, end = rebuild_bounds(*bounds, now)
        cursor.execute(sql.ROLLUP, (start, end))
        return RollupResult(start, end, cursor.rowcount)
