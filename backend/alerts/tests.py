import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from checks import sql
from checks.models import CheckAttempt, CheckRun
from incidents.models import Incident
from incidents.tests import contend, finish, opened, pending
from monitors.models import Monitor
from .models import AlertLog

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def monitor(django_user_model):
    owner = django_user_model.objects.create_user(email="owner@example.invalid")
    return Monitor.objects.create(owner=owner, name="fixture", url="https://8.8.8.8")


def test_migration_without_backfill(monitor):
    assert connection.settings_dict["NAME"].startswith("test_")
    MigrationExecutor(connection).migrate([("alerts", None)])
    try:
        assert "alert_logs" not in connection.introspection.table_names()
        history = opened(monitor)
    finally:
        MigrationExecutor(connection).migrate([("alerts", "0001_initial")])
    assert Incident.objects.get().pk == history.pk
    assert not AlertLog.objects.exists()


def test_database_defaults_constraints_and_cascades(monitor):
    incident = opened(monitor)
    fields = dict(
        incident=incident,
        monitor=monitor,
        alert_type="DOWN",
        dedup_key="fixture",
        message_id="<fixture@apiwatch.local>",
        recipient=monitor.owner.email,
    )
    row = AlertLog.objects.create(**fields)
    assert row.delivery_status == "PENDING" and row.attempts == 0
    assert timezone.is_aware(row.created_at)
    assert row.last_attempt_at is row.sent_at is row.last_error is None
    for changes, constraint in [
        ({"alert_type": "BAD"}, "alert_logs_alert_type_check"),
        ({"delivery_status": "BAD"}, "alert_logs_delivery_status_check"),
        ({"monitor_id": -1}, "alert_logs_monitor_id_fkey"),
        ({"incident_id": -1}, "alert_logs_incident_id_fkey"),
    ]:
        with pytest.raises(IntegrityError) as exc, transaction.atomic():
            AlertLog.objects.filter(pk=row.pk).update(**changes)
        assert exc.value.__cause__.diag.constraint_name == constraint
    with pytest.raises(IntegrityError) as exc, transaction.atomic():
        AlertLog.objects.create(**fields)
    assert exc.value.__cause__.diag.constraint_name == "uq_alert_dedup"
    assert sql.execute("""SELECT count(*) FROM pg_constraint WHERE conrelid='alert_logs'::regclass
                        AND contype='f' AND confdeltype='c'""") == [(2,)]
    sql.execute("DELETE FROM incidents WHERE id=%(1)s", incident.pk)
    assert not AlertLog.objects.exists()


def test_transition_identifiers_and_recipient_snapshot(monitor):
    finish(pending(monitor), 204)
    assert not AlertLog.objects.exists()
    finish(pending(monitor))
    down = AlertLog.objects.get()
    first = down.incident_id
    assert down.monitor_id == monitor.pk and down.recipient == monitor.owner.email
    assert down.delivery_status == "PENDING" and down.attempts == 0
    assert timezone.is_aware(down.created_at)
    finish(pending(monitor))
    assert Incident.objects.get().failed_run_count == 2
    assert AlertLog.objects.get().pk == down.pk
    monitor.owner.email = "updated@example.invalid"
    monitor.owner.save(update_fields=["email"])
    finish(pending(monitor), 204)
    assert Incident.objects.get().status == "RESOLVED"
    finish(pending(monitor))
    second = Incident.objects.get(status="OPEN").pk
    assert first != second
    assert list(
        AlertLog.objects.order_by("id").values_list(
            "incident_id", "alert_type", "dedup_key", "message_id", "recipient"
        )
    ) == [
        (
            pk,
            kind,
            f"incident:{pk}:{kind}",
            f"<incident-{pk}-{kind}@apiwatch.local>",
            email,
        )
        for pk, kind, email in [
            (first, "DOWN", down.recipient),
            (first, "UP", monitor.owner.email),
            (second, "DOWN", monitor.owner.email),
        ]
    ]
    args = pending(monitor)
    sql.execute("DELETE FROM monitors WHERE id=%(1)s", monitor.pk)
    finish(args, 204)
    assert not AlertLog.objects.exists()


def test_duplicate_insert_under_contention(monitor):
    incident = opened(monitor)

    def insert(email):
        return sql.execute(sql.ALERT_INSERT, incident.pk, monitor.pk, "DOWN", email)

    results = []
    contend(
        lambda: results.append(insert(monitor.owner.email)),
        lambda: results.append(insert("duplicate@example.invalid")),
    )
    row = AlertLog.objects.get()
    assert results == [[(row.pk,)], []]
    assert not insert("another@example.invalid")
    assert row.recipient == monitor.owner.email


@pytest.mark.parametrize("code", [503, 204])
def test_insert_error_rolls_back_transition(monitor, code, monkeypatch):
    if code == 204:
        finish(pending(monitor))
    args = pending(monitor)

    def snapshot():
        return [
            list(model.objects.order_by("pk").values())
            for model in (Monitor, Incident, CheckRun, CheckAttempt, AlertLog)
        ]

    before = snapshot()
    execute = sql.execute

    def reject_recipient(statement, *params):
        if statement == sql.ALERT_INSERT:
            params = (*params[:3], None)
        return execute(statement, *params)

    monkeypatch.setattr(sql, "execute", reject_recipient)
    with pytest.raises(IntegrityError) as exc:
        finish(args, code)
    assert exc.value.__cause__.diag.column_name == "recipient"
    assert snapshot() == before
