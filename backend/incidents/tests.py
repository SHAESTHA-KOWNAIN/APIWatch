from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from alerts.models import AlertLog
from checks import sql, tasks
from checks.models import CheckAttempt, CheckRun
from monitors.models import Monitor
from monitors.services import delete_monitor, set_monitor_active, update_monitor
from .models import Incident

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def monitor(django_user_model):
    owner = django_user_model.objects.create_user(email="incident@example.invalid")
    return Monitor.objects.create(owner=owner, name="fixture", url="https://8.8.8.8")


def schedule(monitor):
    Monitor.objects.filter(pk=monitor.pk).update(next_check_at=timezone.now())
    pk = sql.execute(sql.DISPATCH)[0][0]
    return CheckRun.objects.get(pk=pk)


def pending(monitor):
    run = schedule(monitor)
    token = uuid4()
    assert tasks.claim(run.pk, token, 70)
    attempt = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, 1)[0][0]
    return run, token, attempt


def finish(args, code=503):
    tasks.finish(*args, code, 12, "HTTP_STATUS" if code != 204 else None)


def opened(monitor, **fields):
    return Incident.objects.create(
        monitor=monitor,
        started_at=timezone.now(),
        last_failure_at=timezone.now(),
        **fields,
    )


def test_migration_roundtrip():
    # Only pytest's disposable database may drop the incident table.
    assert connection.settings_dict["NAME"].startswith("test_")
    executor = MigrationExecutor(connection)
    targets = executor.loader.graph.leaf_nodes()
    executor.migrate([("incidents", None)])
    assert "incidents" not in connection.introspection.table_names()
    # Reversing incidents also reverses dependent apps such as alerts.
    MigrationExecutor(connection).migrate(targets)
    with connection.cursor() as cursor:
        assert (
            len(connection.introspection.get_table_description(cursor, "incidents"))
            == 13
        )
        indexes = connection.introspection.get_constraints(cursor, "incidents")
        assert indexes["uq_one_open_incident"]["unique"]
        assert indexes["idx_incidents_monitor_started"]["orders"] == ["ASC", "DESC"]


@pytest.mark.parametrize(
    "status,end,duration",
    [
        ("INVALID", False, None),
        ("OPEN", True, None),
        ("OPEN", False, 1),
        ("OPEN", True, 1),
        ("RESOLVED", False, None),
        ("RESOLVED", True, None),
        ("RESOLVED", False, 1),
    ],
)
def test_constraints(monitor, status, end, duration):
    with pytest.raises(IntegrityError):
        opened(
            monitor,
            status=status,
            ended_at=timezone.now() if end else None,
            duration_seconds=duration,
        )


def test_history(monitor):
    for _ in range(2):
        opened(monitor, status="RESOLVED", ended_at=timezone.now(), duration_seconds=1)
    opened(monitor)
    with pytest.raises(IntegrityError):
        opened(monitor)
    opened(Monitor.objects.create(owner=monitor.owner, name="other", url=monitor.url))
    assert Incident.objects.filter(status="OPEN").count() == 2


def test_lifecycle_and_native_deletion(monitor, monkeypatch):
    monkeypatch.setattr(tasks, "sleep", lambda _: None)

    def execute(*codes):
        run = schedule(monitor)
        observe = Mock(side_effect=[(code, None) for code in codes])
        monkeypatch.setattr(tasks.safe_http, "observe", observe)
        tasks.run_check(run.pk)
        run.refresh_from_db()
        monitor.refresh_from_db()
        assert monitor.current_status == run.status
        assert monitor.last_checked_at == run.finished_at
        assert observe.call_count == len(codes)
        return run

    assert execute(204).status == "UP"
    assert execute(503, 503, 204).status == "UP"
    assert not Incident.objects.exists()
    assert not AlertLog.objects.exists()
    first = execute(503, 503, 503)
    incident = Incident.objects.get()
    assert incident.failed_run_count == 1 and incident.cause == "HTTP 503"
    assert (
        incident.started_at == first.started_at
        and incident.last_failure_at == first.finished_at
    )
    second = execute(502, 502, 502)
    incident.refresh_from_db()
    assert incident.failed_run_count == 2 and incident.cause == "HTTP 502"
    assert incident.last_failure_at == second.finished_at
    update_monitor(owner=monitor.owner, pk=monitor.pk, changes={"timeout_seconds": 11})
    assert Incident.objects.get().status == "OPEN"
    Monitor.objects.filter(pk=monitor.pk).update(current_status="UNKNOWN")
    restored = execute(204)
    incident.refresh_from_db()
    assert incident.status == "RESOLVED" and incident.ended_at == restored.finished_at
    assert incident.started_at == first.started_at and incident.opened_by_run == first
    assert incident.resolved_by_run == restored
    assert incident.duration_seconds == round(
        (restored.finished_at - first.started_at).total_seconds()
    )
    execute(500, 500, 500)
    assert Incident.objects.get(status="OPEN").pk != incident.pk
    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM check_runs WHERE id IN (%s,%s)", [first.pk, restored.pk]
        )
        incident.refresh_from_db()
        assert incident.opened_by_run_id is None and incident.resolved_by_run_id is None
        cursor.execute("DELETE FROM monitors WHERE id=%s", [monitor.pk])
    assert not Incident.objects.exists()


@pytest.mark.parametrize(
    "action", ["timeout", "edit", "pause_up", "pause_down", "stale"]
)
def test_guards(monitor, action, monkeypatch):
    finish(pending(monitor))
    before = Incident.objects.values().get()
    alert = AlertLog.objects.values().get()
    monitor.refresh_from_db()
    checked = monitor.last_checked_at
    owner = dict(owner=monitor.owner, pk=monitor.pk)
    if action == "timeout":
        run = schedule(monitor)
        monkeypatch.setattr(
            tasks.safe_http, "observe", Mock(side_effect=tasks.SoftTimeLimitExceeded())
        )
        tasks.run_check(run.pk)
    else:
        run, token, attempt = pending(monitor)
        if action == "edit":
            update_monitor(**owner, changes={"max_redirects": 1})
        if action.startswith("pause"):
            set_monitor_active(**owner, active=False)
        finish(
            (run, uuid4() if action == "stale" else token, attempt),
            503 if action == "pause_down" else 204,
        )
        if action.startswith("pause"):
            set_monitor_active(**owner, active=True)
    run.refresh_from_db()
    assert (
        run.status
        == {
            "edit": "ABORTED",
            "timeout": "ABORTED",
            "pause_up": "UP",
            "pause_down": "DOWN",
            "stale": "RUNNING",
        }[action]
    )
    monitor.refresh_from_db()
    assert monitor.last_checked_at == checked and monitor.current_status == "DOWN"
    assert Incident.objects.values().get() == before
    assert AlertLog.objects.values().get() == alert


@pytest.mark.parametrize("statement", [sql.INCIDENT_OPEN, sql.MONITOR_STATUS])
def test_rollback(monitor, statement, monkeypatch):
    args = pending(monitor)
    execute = sql.execute

    def inject(query, *params):
        if query == statement:
            execute("INSERT INTO incidents (status) VALUES ('INVALID')")
        return execute(query, *params)

    monkeypatch.setattr(sql, "execute", inject)
    with pytest.raises(IntegrityError):
        finish(args)
    assert CheckRun.objects.get().status == "RUNNING"
    assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"
    assert Monitor.objects.get().current_status == "UNKNOWN"
    assert not Incident.objects.exists()


def contend(first, second):
    pid = Queue()

    def other():
        try:
            pid.put(sql.execute("SELECT pg_backend_pid()")[0][0])
            second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            first()
            future = pool.submit(other)
            backend = pid.get(timeout=3)
            end = monotonic() + 3
            while not sql.execute(
                "SELECT pg_backend_pid()=ANY(pg_blocking_pids(%(1)s))", backend
            )[0][0]:
                assert not future.done() and monotonic() < end
        future.result(timeout=6)


@pytest.mark.parametrize("action", ["pause", "edit", "delete"])
@pytest.mark.parametrize("finish_first", [True, False])
def test_serialization(monitor, action, finish_first):
    args = pending(monitor)
    owner = dict(owner=monitor.owner, pk=monitor.pk)

    def change():
        if action == "pause":
            set_monitor_active(**owner, active=False)
        elif action == "edit":
            update_monitor(**owner, changes={"timeout_seconds": 9})
        else:
            delete_monitor(**owner)

    def complete():
        finish(args)

    if finish_first:
        contend(complete, change)
    else:
        contend(change, complete)
    if action == "delete":
        assert not CheckRun.objects.exists() and not Incident.objects.exists()
        return
    monitor.refresh_from_db()
    assert Incident.objects.count() == int(finish_first)
    assert monitor.current_status == ("DOWN" if finish_first else "UNKNOWN")
    assert CheckRun.objects.get().status == (
        "ABORTED" if action == "edit" and not finish_first else "DOWN"
    )


@pytest.mark.parametrize("code", [503, 204])
def test_duplicate_finalisation(monitor, code):
    finish(pending(monitor))
    args = pending(monitor)
    contend(lambda: finish(args, code), lambda: finish(args, code))
    incident = Incident.objects.get()
    assert incident.failed_run_count == (1 if code == 204 else 2)
    assert incident.status == ("RESOLVED" if code == 204 else "OPEN")
    assert list(AlertLog.objects.order_by("pk").values_list("alert_type", flat=True)) == (
        ["DOWN", "UP"] if code == 204 else ["DOWN"]
    )


def test_concurrent_open(monitor):
    def insert():
        opened(monitor)

    with pytest.raises(IntegrityError) as error:
        contend(insert, insert)
    assert error.value.__cause__.diag.constraint_name == "uq_one_open_incident"
    assert Incident.objects.count() == 1
