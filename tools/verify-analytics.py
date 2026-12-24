"""Disposable PostgreSQL, Redis and prefork verification for Phase 6 Batch A."""

import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import django
import psycopg
import redis
from psycopg import sql

from spikes.spike_db import fingerprint

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parents[1] / "backend"))
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
BROKER = "redis://127.0.0.1:6379/14"
PREFIX = "apiwatch_verify_analytics_"
MODE = sys.argv[1] if len(sys.argv) == 2 else "main"
if MODE not in ("main", "trial", "worker", "beat") or len(sys.argv) > 2:
    raise SystemExit("Invalid verification mode.")

if MODE != "main":
    namespace = os.environ["CELERY_TASK_DEFAULT_QUEUE"]
    if (
        not namespace.startswith(PREFIX)
        or os.environ["POSTGRES_DB"] != namespace
        or os.environ["CELERY_BROKER_URL"] != BROKER
    ):
        raise SystemExit("Disposable database and broker namespace required.")

django.setup()

from celery.signals import task_postrun
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone

from analytics.models import HourlyRollup
from analytics.services import hour_floor, monitor_metrics
from analytics.tasks import rollup_hourly
from checks.models import CheckRun
from config.celery import app
from monitors.models import Monitor

if MODE != "main":
    app.conf.update(
        broker_transport_options={
            **settings.CELERY_BROKER_TRANSPORT_OPTIONS,
            "global_keyprefix": namespace + ":",
        },
        worker_enable_remote_control=False,
        # Only the disposable Beat uses this schedule. No dispatch or sweep.
        beat_schedule={"verify-rollup": {"task": rollup_hourly.name, "schedule": 2.0}},
    )


def main():
    db = settings.DATABASES["default"]
    if db["HOST"] not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("Local PostgreSQL required")
    key = PREFIX + uuid4().hex
    broker = redis.Redis.from_url(BROKER, socket_timeout=3)
    broker.ping()
    with psycopg.connect(
        host=db["HOST"],
        port=db["PORT"],
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        autocommit=True,
    ) as admin:
        before = fingerprint(admin)
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(key))
        )
        try:
            subprocess.run(
                [sys.executable, str(SCRIPT), "trial"],
                env=dict(
                    os.environ,
                    POSTGRES_DB=key,
                    CELERY_TASK_DEFAULT_QUEUE=key,
                    CELERY_BROKER_URL=BROKER,
                ),
                check=True,
            )
        finally:
            try:
                admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(key)))
            finally:
                for entry in broker.scan_iter(match=key + ":*"):
                    broker.delete(entry)
                if list(broker.scan_iter(match=key + ":*")):
                    raise RuntimeError("Disposable broker namespace remains")
                if fingerprint(admin) != before:
                    raise RuntimeError("Development PostgreSQL fingerprint changed")
            print(
                "PASS disposable database and broker cleaned up, development fingerprint unchanged"
            )


def stop(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    if process.returncode not in (0, -15):
        raise RuntimeError(
            f"Verifier process {process.pid} exited with {process.returncode}"
        )


def record_result(sender, task_id, state, retval, **kwargs):
    if state == "SUCCESS":
        with Path("completed-rollups").open("a", encoding="utf-8") as stream:
            print(task_id, sender.name, retval, os.getpid(), file=stream)


def trial():
    assert connection.settings_dict["NAME"] == namespace
    call_command("migrate", verbosity=0)
    owner = get_user_model().objects.create_user(email="analytics@example.invalid")
    cut = hour_floor(timezone.now())
    start = cut - timedelta(hours=2)
    minute = timedelta(minutes=1)
    fixture = Monitor.objects.create(
        # A public IP literal avoids DNS. This verifier never dispatches HTTP checks.
        owner=owner,
        name="Analytics verification",
        url="https://8.8.8.8",
        created_at=start,
        interval_minutes=1,
        timeout_seconds=5,
        is_active=False,
    )
    config = {
        "url": fixture.url,
        "timeout_seconds": 5,
        "retry_count": 2,
        "retry_delay_seconds": 5,
        "expected_status_codes": "200-299",
        "max_redirects": 5,
    }

    def run(when, status, slot=60, latency=None, finish=None):
        return CheckRun.objects.create(
            monitor=fixture,
            scheduled_for=when,
            slot_seconds=slot,
            config_version=1,
            check_config=config,
            status=status,
            response_time_ms=latency,
            finished_at=None if status == "QUEUED" else finish or when + minute,
            abort_reason="WORKER_LOST" if status == "ABORTED" else None,
        )

    run(start, "UP", 600, 120)
    run(start + 10 * minute, "DOWN")
    run(start + 11 * minute, "ABORTED")
    run(start + 12 * minute, "UP", latency=180, finish=start + 14 * minute)
    got = monitor_metrics(fixture, "24h", as_of=start + 20 * minute)
    assert (
        got.successful_runs,
        got.completed_runs,
        got.covered_seconds,
        got.window_seconds,
    ) == (2, 3, 720, 1200)
    assert (
        got.uptime_pct,
        got.coverage_pct,
        got.latency_samples_ms,
        got.avg_response_ms,
    ) == (Decimal("66.667"), Decimal("60.000"), (120, 180), 150)
    print(f"PASS raw {got}", flush=True)
    late = run(start + 15 * minute, "QUEUED")
    run(cut, "UP", latency=330)
    # The sample at cut stays partial for normal runs. Crossing a UTC hour
    # during verification can roll it up too, so scope stored checks to start.
    with tempfile.TemporaryDirectory() as tmp:
        workers = []
        try:
            for mode in ("worker", "beat"):
                process = subprocess.Popen(
                    [sys.executable, str(SCRIPT), mode], cwd=tmp, start_new_session=True
                )
                workers.append(process)
            event_file = Path(tmp) / "completed-rollups"

            def wait_for_event(task_id=None):
                deadline = monotonic() + 25
                while monotonic() < deadline:
                    if workers[0].poll() is not None:
                        raise RuntimeError(
                            "Analytics worker exited before completing its task"
                        )
                    if event_file.exists():
                        for line in event_file.read_text().splitlines():
                            fields = line.split()
                            if len(fields) == 4 and (
                                task_id is None or fields[0] == task_id
                            ):
                                print("PASS worker completion", line, flush=True)
                                return
                    sleep(0.1)
                raise TimeoutError(
                    f"No successful rollup event for {task_id or 'Beat'}"
                )

            wait_for_event()
            stop(workers.pop())
            first = HourlyRollup.objects.values().get(pk=(fixture.pk, start))
            assert (
                first["successful_runs"],
                first["total_runs"],
                first["covered_seconds"],
            ) == (2, 3, 720)
            assert tuple(
                first[k]
                for k in (
                    "avg_response_ms",
                    "p95_response_ms",
                    "min_response_ms",
                    "max_response_ms",
                )
            ) == (150, 177, 120, 180)
            print("PASS stored bucket", first, flush=True)
            wait_for_event(rollup_hourly.delay().id)
            assert HourlyRollup.objects.values().get(pk=(fixture.pk, start)) == first
            CheckRun.objects.filter(pk=late.pk).update(
                status="DOWN", finished_at=timezone.now()
            )
            wait_for_event(rollup_hourly.delay().id)
            updated = HourlyRollup.objects.values().get(pk=(fixture.pk, start))
            assert (
                updated["successful_runs"],
                updated["total_runs"],
                updated["covered_seconds"],
            ) == (2, 4, 780)
            got = monitor_metrics(fixture, "30d", as_of=cut + minute)
            assert (got.successful_runs, got.completed_runs, got.covered_seconds) == (
                3,
                5,
                840,
            )
            assert got.uptime_pct == Decimal("60.000") and got.coverage_pct == Decimal(
                "11.570"
            )
            print(
                f"PASS idempotence, late completion and combined metrics {got}",
                flush=True,
            )

            def rebuild(end):
                out = StringIO()
                call_command(
                    "rebuild_rollups",
                    "--from",
                    start.isoformat(),
                    "--to",
                    end.isoformat(),
                    stdout=out,
                )
                return out.getvalue()

            assert "Affected aggregate rows: 1" in rebuild(start + timedelta(hours=1))
            assert HourlyRollup.objects.values().get(pk=(fixture.pk, start)) == updated
            before = list(HourlyRollup.objects.order_by("bucket_start").values())
            try:
                rebuild(cut + timedelta(hours=2))
            except CommandError as exc:
                print("PASS invalid rebuild:", exc, flush=True)
            else:
                raise AssertionError("Invalid rebuild succeeded")
            assert (
                list(HourlyRollup.objects.order_by("bucket_start").values()) == before
            )
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM monitors WHERE id = %s", [fixture.pk])
            assert not HourlyRollup.objects.exists()
            print(
                "PASS rebuild parity, invalid range preserved data and native cascade",
                flush=True,
            )
        finally:
            shutdown_errors = []
            for process in reversed(workers):
                try:
                    stop(process)
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    shutdown_errors.append(str(exc))
            if shutdown_errors:
                raise RuntimeError(" / ".join(shutdown_errors))


if MODE == "main":
    main()
elif MODE == "trial":
    trial()
elif MODE == "worker":
    task_postrun.connect(record_result, sender=rollup_hourly._get_current_object())
    app.worker_main(
        [
            "worker",
            "--pool=prefork",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "-n",
            namespace + "@%h",
        ]
    )
elif MODE == "beat":
    app.Beat(loglevel="INFO", pidfile=None).run()
