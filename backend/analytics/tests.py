from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from queue import Queue
from time import monotonic, sleep
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor

from checks.models import CheckRun
from monitors.models import Monitor
from . import services, sql
from .models import HourlyRollup
from .services import monitor_metrics, write_rollups

pytestmark = pytest.mark.django_db(transaction=True)
AS_OF = datetime(2026, 12, 24, 12, 20, tzinfo=UTC)
HOUR = AS_OF.replace(minute=0)
MINUTE = timedelta(minutes=1)
HOURS = timedelta(hours=1)
CONFIG = {
    "url": "https://8.8.8.8",
    "timeout_seconds": 10,
    "retry_count": 2,
    "retry_delay_seconds": 5,
    "expected_status_codes": "200-299",
    "max_redirects": 5,
}


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(email="analytics@example.invalid")


def monitor(owner, created_at=HOUR, **kwargs):
    return Monitor.objects.create(
        owner=owner,
        name="Analytics",
        url=CONFIG["url"],
        created_at=created_at,
        **kwargs,
    )


def run(
    target, slot, status, *, seconds=60, latency=None, region="default", finish=None
):
    fields = {}
    if status == "RUNNING":
        fields = {
            "started_at": slot,
            "lease_token": uuid4(),
            "lease_expires_at": slot + MINUTE,
        }
    elif status != "QUEUED":
        fields["finished_at"] = finish or slot + timedelta(seconds=1)
    if status == "ABORTED":
        fields["abort_reason"] = "WORKER_LOST"
    return CheckRun.objects.create(
        monitor=target,
        scheduled_for=slot,
        slot_seconds=seconds,
        config_version=1,
        check_config=CONFIG,
        status=status,
        region=region,
        response_time_ms=latency,
        **fields,
    )


def test_hand_calculated_fixture(owner):
    target = monitor(owner, interval_minutes=1, is_active=False, timeout_seconds=5)
    run(target, HOUR, "UP", seconds=600, latency=120)
    run(target, HOUR + 10 * MINUTE, "DOWN", latency=900)
    run(target, HOUR + 11 * MINUTE, "ABORTED")
    # The monitor was paused between dispatch and this run's completion.
    run(target, HOUR + 12 * MINUTE, "UP", latency=180, finish=HOUR + 14 * MINUTE)
    got = monitor_metrics(target, "24h", as_of=AS_OF)
    assert (got.successful_runs, got.completed_runs, got.covered_seconds) == (2, 3, 720)
    assert got.window_seconds == 1200
    assert got.uptime_pct == Decimal("66.667") and got.coverage_pct == Decimal("60.000")
    assert got.latency_samples_ms == (120, 180) and got.avg_response_ms == 150


@pytest.mark.parametrize(
    ("statuses", "expected_up", "expected_coverage"),
    [
        ([], None, "0.000"),
        (["ABORTED", "QUEUED", "RUNNING"], None, "0.000"),
        (["UP", "UP"], "100.000", "100.000"),
        (["DOWN"], "0.000", "100.000"),
    ],
)
def test_young_monitor_and_empty_or_uniform_statuses(
    owner, statuses, expected_up, expected_coverage
):
    start = AS_OF - MINUTE
    target = monitor(owner, start)
    for index, status in enumerate(statuses):
        run(target, start + timedelta(seconds=index), status)
    got = monitor_metrics(target, "7d", as_of=AS_OF)
    assert got.window_seconds == 60
    assert got.uptime_pct == (Decimal(expected_up) if expected_up else None)
    assert got.coverage_pct == Decimal(expected_coverage)
    assert got.latency_samples_ms == () and got.avg_response_ms is None
    assert got.completed_runs == sum(status in ("UP", "DOWN") for status in statuses)


@pytest.mark.parametrize("created_at", [AS_OF, AS_OF + MINUTE])
def test_nonpositive_window(owner, created_at):
    target = monitor(owner, created_at)
    got = monitor_metrics(target, "24h", as_of=AS_OF)
    assert got.window_seconds == 0
    assert got.coverage_pct is got.uptime_pct is None


def test_raw_bounds_and_monitor_and_region_isolation(owner):
    start = AS_OF - timedelta(days=1)
    target = monitor(owner, start - HOURS)
    other = monitor(owner)
    run(target, start - MINUTE, "DOWN")
    run(target, start, "UP", latency=0)
    run(target, AS_OF - MINUTE, "UP")
    run(target, AS_OF - MINUTE, "DOWN", region="other")
    run(target, AS_OF, "DOWN")
    run(target, AS_OF + MINUTE, "DOWN")
    run(other, HOUR, "DOWN")
    got = monitor_metrics(target, "24h", as_of=AS_OF)
    assert got.start == start and got.as_of == AS_OF
    assert (got.successful_runs, got.completed_runs, got.covered_seconds) == (2, 2, 120)
    assert got.latency_samples_ms == (0,) and got.avg_response_ms == 0
    assert monitor_metrics(other, "24h", as_of=AS_OF).uptime_pct == 0


def test_hourly_rollup_values_and_idempotence(owner):
    target = monitor(owner, HOUR - 25 * HOURS)
    bucket = HOUR - HOURS
    run(target, HOUR - 24 * HOURS - MINUTE, "UP")
    run(target, HOUR - 24 * HOURS, "DOWN", latency=999)
    run(target, bucket, "UP", seconds=600, latency=100)
    run(target, bucket + MINUTE, "DOWN", latency=999)
    run(target, bucket + 2 * MINUTE, "UP", latency=201)
    run(target, bucket + 3 * MINUTE, "UP")
    run(target, bucket + 4 * MINUTE, "UP", latency=999, region="other")
    late = run(target, bucket + 5 * MINUTE, "QUEUED")
    run(target, HOUR, "UP", latency=999)
    result = write_rollups(
        as_of=AS_OF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    )
    assert (result.start, result.end, result.affected_rows) == (
        HOUR - 24 * HOURS,
        HOUR,
        2,
    )
    rows = list(HourlyRollup.objects.order_by("bucket_start").values())
    assert write_rollups(as_of=AS_OF) == result
    assert list(HourlyRollup.objects.order_by("bucket_start").values()) == rows
    down, mixed = rows
    assert down["total_runs"] == 1 and down["successful_runs"] == 0
    assert all(
        down[key] is None
        for key in (
            "avg_response_ms",
            "p95_response_ms",
            "min_response_ms",
            "max_response_ms",
        )
    )
    assert mixed == {
        "monitor_id": target.pk,
        "bucket_start": bucket,
        "total_runs": 4,
        "successful_runs": 3,
        "covered_seconds": 780,
        "avg_response_ms": 151,
        "p95_response_ms": 196,
        "min_response_ms": 100,
        "max_response_ms": 201,
    }
    CheckRun.objects.filter(pk=late.pk).update(status="DOWN", finished_at=AS_OF)
    write_rollups(as_of=AS_OF)
    updated = HourlyRollup.objects.get(pk=(target.pk, bucket))
    assert (updated.total_runs, updated.covered_seconds, updated.avg_response_ms) == (
        5,
        840,
        151,
    )


@pytest.mark.parametrize("window", ["30d", "90d"])
def test_long_window_weights_counts_and_separates_sources(owner, window):
    days = int(window[:-1])
    oldest = HOUR - timedelta(days=days)
    target = monitor(owner, oldest - HOURS)
    for bucket, total, up, seconds in [
        (oldest - HOURS, 100, 100, 6000),
        (oldest, 1, 1, 600),
        (HOUR - HOURS, 8, 0, 480),
        (HOUR, 100, 100, 6000),
    ]:
        HourlyRollup.objects.create(
            monitor=target,
            bucket_start=bucket,
            total_runs=total,
            successful_runs=up,
            covered_seconds=seconds,
        )
    run(target, HOUR - MINUTE, "DOWN", seconds=600)
    run(target, HOUR, "UP", latency=123)
    run(target, HOUR + MINUTE, "UP", region="other")
    run(target, AS_OF, "DOWN")
    got = monitor_metrics(target, window, as_of=AS_OF)
    assert got.window_seconds == days * 86400
    assert (got.successful_runs, got.completed_runs, got.covered_seconds) == (
        2,
        10,
        1140,
    )
    assert got.uptime_pct == Decimal("20.000")
    assert got.coverage_pct == (Decimal(114000) / (days * 86400)).quantize(
        Decimal(".001")
    )
    assert got.latency_samples_ms is got.avg_response_ms is None


def test_long_young_monitor_filters_raw_at_creation(owner):
    target = monitor(owner, HOUR + MINUTE)
    run(target, HOUR, "DOWN")
    run(target, HOUR + MINUTE, "UP")
    got = monitor_metrics(target, "30d", as_of=AS_OF)
    assert got.window_seconds == 19 * 60
    assert (got.successful_runs, got.completed_runs, got.covered_seconds) == (1, 1, 60)


def test_postgres_schema_constraints_and_native_cascade(owner):
    target = monitor(owner)
    fields = dict(
        monitor=target,
        bucket_start=HOUR,
        total_runs=1,
        successful_runs=1,
        covered_seconds=60,
    )
    HourlyRollup.objects.create(**fields)
    for update, reason in (
        ({}, "p"),
        ({"total_runs": -1}, "c"),
        ({"successful_runs": -1}, "c"),
        ({"covered_seconds": -1}, "c"),
        ({"successful_runs": 2}, "c"),
    ):
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            HourlyRollup.objects.create(**(fields | update))
        assert error.value.__cause__.sqlstate == {"p": "23505", "c": "23514"}[reason]
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(
            cursor, "monitor_rollups_hourly"
        )
        assert [c["columns"] for c in constraints.values() if c["primary_key"]] == [
            ["monitor_id", "bucket_start"]
        ]
        cursor.execute("""
            SELECT column_name, data_type, is_nullable FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = 'monitor_rollups_hourly'
        """)
        columns = {name: (kind, nullable) for name, kind, nullable in cursor}
        assert columns == {
            "monitor_id": ("bigint", "NO"),
            "bucket_start": ("timestamp with time zone", "NO"),
            **{
                key: ("integer", "NO")
                for key in ("total_runs", "successful_runs", "covered_seconds")
            },
            **{
                key: ("integer", "YES")
                for key in (
                    "avg_response_ms",
                    "p95_response_ms",
                    "min_response_ms",
                    "max_response_ms",
                )
            },
        }
        cursor.execute("DELETE FROM monitors WHERE id = %s", [target.pk])
    assert not HourlyRollup.objects.exists()


def test_disposable_migration_roundtrip():
    assert connection.settings_dict["NAME"].startswith("test_")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("analytics", None)])
        assert "monitor_rollups_hourly" not in connection.introspection.table_names()
    finally:
        MigrationExecutor(connection).migrate(leaves)
    assert "monitor_rollups_hourly" in connection.introspection.table_names()


def rebuild(start, end):
    out = StringIO()
    call_command("rebuild_rollups", "--from", start, "--to", end, stdout=out)
    return out.getvalue()


def test_command_rebuild_repeat_late_and_preserve(owner, monkeypatch):
    monkeypatch.setattr(services.timezone, "now", lambda: AS_OF)
    target = monitor(owner, HOUR - 48 * HOURS)
    bucket = HOUR - 9 * HOURS
    run(target, bucket, "UP", latency=400)
    late = run(target, bucket + MINUTE, "QUEUED")
    held = HourlyRollup.objects.create(
        monitor=target,
        bucket_start=bucket - HOURS,
        total_runs=9,
        successful_runs=1,
        covered_seconds=540,
    )
    start, end = bucket.isoformat(), (bucket + HOURS).isoformat()
    assert "Affected aggregate rows: 1" in rebuild(start, end)
    before = list(HourlyRollup.objects.order_by("bucket_start").values())
    rebuild(start, end)
    assert list(HourlyRollup.objects.order_by("bucket_start").values()) == before
    CheckRun.objects.filter(pk=late.pk).update(status="UP", finished_at=AS_OF)
    rebuild(start, end)
    assert HourlyRollup.objects.get(pk=(target.pk, bucket)).total_runs == 2
    held.refresh_from_db()
    assert held.total_runs == 9
    assert "+00:00" in rebuild("2026-12-24T08:00:00+05:00", "2026-12-24T09:00:00+05:00")


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (None, None),
        ("broken", "2026-12-24T12:00Z"),
        ("2026-12-24T11:00", "2026-12-24T12:00Z"),
        ("2026-12-24T11:30Z", "2026-12-24T12:00Z"),
        ("2026-12-24T12:00Z", "2026-12-24T12:00Z"),
        ("2026-12-24T12:00Z", "2026-12-24T11:00Z"),
        ("2026-12-24T11:00Z", "2026-12-24T12:20Z"),
        ("2026-12-24T11:00Z", "2026-12-24T13:00Z"),
        ("2026-11-23T11:00Z", "2026-11-23T12:00Z"),
        ("2026-11-24T12:00Z", "2026-11-24T13:00Z"),
    ],
)
def test_command_rejects_invalid_range_before_writes(owner, monkeypatch, start, end):
    monkeypatch.setattr(services.timezone, "now", lambda: AS_OF)
    target = monitor(owner, HOUR - timedelta(days=31))
    run(target, HOUR - HOURS, "UP")
    HourlyRollup.objects.create(
        monitor=target,
        bucket_start=HOUR - HOURS,
        total_runs=9,
        successful_runs=1,
        covered_seconds=540,
    )
    before = list(HourlyRollup.objects.values())
    with pytest.raises(CommandError):
        if start is None:
            call_command("rebuild_rollups")
        else:
            rebuild(start, end)
    assert list(HourlyRollup.objects.values()) == before


def wait_blocked(pid):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
            if cursor.fetchone()[0]:
                return
        sleep(0.025)
    pytest.fail("Second connection never blocked on the first connection")


def independent(pid_queue, action):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid_queue.put(cursor.fetchone()[0])
        return action()
    finally:
        connections.close_all()


def test_scheduled_and_manual_writers_use_fresh_snapshot(owner, monkeypatch):
    monkeypatch.setattr(services.timezone, "now", lambda: AS_OF)
    target = monitor(owner, HOUR - 2 * HOURS)
    bucket = HOUR - HOURS
    run(target, bucket, "UP")
    late = run(target, bucket + MINUTE, "QUEUED")
    pids = Queue()

    def run_rebuild():
        return rebuild(bucket.isoformat(), HOUR.isoformat())

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = None

        def observe(execute, statement, params, many, context):
            nonlocal future
            result = execute(statement, params, many, context)
            if statement == sql.ROLLUP:
                future = pool.submit(independent, pids, run_rebuild)
                wait_blocked(pids.get(timeout=3))
                CheckRun.objects.filter(pk=late.pk).update(
                    status="DOWN", finished_at=AS_OF
                )
            return result

        with connection.execute_wrapper(observe):
            assert write_rollups(as_of=AS_OF).affected_rows == 1
        assert future is not None
        assert "Affected aggregate rows: 1" in future.result(timeout=8)
    saved = HourlyRollup.objects.get()
    assert (saved.total_runs, saved.successful_runs, saved.covered_seconds) == (
        2,
        1,
        120,
    )


def test_deletion_that_wins_parent_lock(owner):
    target = monitor(owner, HOUR - 2 * HOURS)
    run(target, HOUR - HOURS, "UP")
    pids = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("DELETE FROM monitors WHERE id = %s", [target.pk])
            future = pool.submit(independent, pids, lambda: write_rollups(as_of=AS_OF))
            wait_blocked(pids.get(timeout=3))
        assert future.result(timeout=8).affected_rows == 0
    assert not HourlyRollup.objects.exists()


def test_writer_error_rolls_back_and_releases_lock(owner):
    target = monitor(owner, HOUR - 2 * HOURS)
    run(target, HOUR - HOURS, "UP")

    def fail_after_insert(execute, statement, params, many, context):
        result = execute(statement, params, many, context)
        if statement == sql.ROLLUP:
            raise RuntimeError("Injected failure after aggregate write")
        return result

    with (
        connection.execute_wrapper(fail_after_insert),
        pytest.raises(RuntimeError, match="Injected"),
    ):
        write_rollups(as_of=AS_OF)
    assert not HourlyRollup.objects.exists()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(independent, Queue(), lambda: write_rollups(as_of=AS_OF))
        assert future.result(timeout=8).affected_rows == 1
