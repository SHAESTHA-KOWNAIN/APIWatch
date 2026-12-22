from datetime import timedelta
from smtplib import SMTPException

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.core import mail
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from checks import sql as engine
from incidents.tests import contend, finish, pending
from monitors.services import update_monitor
from . import sql, tasks
from .models import AlertLog
from .tests import monitor as monitor

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def alert(monitor):
    finish(pending(monitor))
    return AlertLog.objects.get()


def age(alert):
    AlertLog.objects.filter(pk=alert.pk).update(
        last_attempt_at=timezone.now() - timedelta(minutes=3)
    )


def test_delayed_notifications(alert):
    monitor = alert.monitor
    monitor.name = "sample\r\nBcc: leak@example.invalid"
    update_monitor(owner=monitor.owner, pk=monitor.pk, changes={"name": monitor.name})
    monitor.owner.email = "other@example.invalid"
    monitor.owner.save(update_fields=["email"])
    finish(pending(monitor), 204)
    up = AlertLog.objects.get(alert_type="UP")
    type(alert.incident).objects.filter(pk=alert.incident_id).update(
        cause="https://user:secret@example.invalid/?secret#fragment"
    )
    for row in (alert, up):
        tasks.send_alert(row.pk)
        tasks.send_alert(row.pk)
        row.refresh_from_db()
        assert row.delivery_status == "SENT" and row.sent_at and row.attempts == 1
        message = mail.outbox[-1]
        assert message.to == [row.recipient]
        assert message.message()["Message-ID"] == row.message_id
        assert row.alert_type in message.subject and "UTC" in message.body
        assert f"Incident #{row.incident_id}" in message.body
        assert not message.message().get("Bcc")
        assert "secret" not in message.body and "leak" not in message.body
    assert len(mail.outbox) == 2
    assert "Resolved" not in mail.outbox[0].body and "Duration" in mail.outbox[1].body


def test_claim_race_and_expiry(alert):
    results = []

    def claim():
        results.append(tasks.execute(sql.ALERT_CLAIM, alert.pk))

    contend(claim, claim)
    assert results == [[(alert.recipient, alert.message_id, "DOWN")], []]
    tasks.send_alert(alert.pk)
    assert not mail.outbox
    age(alert)
    tasks.send_alert(alert.pk)
    alert.refresh_from_db()
    assert alert.attempts == 2 and alert.delivery_status == "SENT"


def test_retry_limit(alert, monkeypatch):
    ids = []

    def send(message, fail_silently):
        assert not connection.in_atomic_block and not fail_silently
        ids.append(message.extra_headers["Message-ID"])
        if len(ids) == 1:
            return 0
        if len(ids) == 2:
            raise SoftTimeLimitExceeded()
        raise SMTPException("secret")

    monkeypatch.setattr(mail.EmailMessage, "send", send)
    for n in range(1, 6):
        tasks.send_alert(alert.pk)
        alert.refresh_from_db()
        assert alert.attempts == n and alert.sent_at is None
        assert alert.delivery_status == ("FAILED" if n == 5 else "PENDING")
        assert alert.last_error and "secret" not in alert.last_error
        age(alert)
    tasks.send_alert(alert.pk)
    assert ids == [alert.message_id] * 5


def test_accepted_persistence_failure(alert, monkeypatch):
    execute = tasks.execute

    def fail(statement, *params):
        if statement == sql.ALERT_SENT:
            raise DatabaseError()
        return execute(statement, *params)

    monkeypatch.setattr(tasks, "execute", fail)
    with pytest.raises(DatabaseError):
        tasks.send_alert(alert.pk)
    alert.refresh_from_db()
    assert (
        len(mail.outbox) == 1
        and alert.delivery_status == "PENDING"
        and alert.last_error is None
    )
    assert alert.attempts == 1 and alert.sent_at is None
    monkeypatch.setattr(tasks, "execute", execute)
    tasks.send_alert(alert.pk)
    assert len(mail.outbox) == 1
    # Only this database regression test advances eligibility artificially.
    age(alert)
    tasks.send_alert(alert.pk)
    tasks.send_alert(alert.pk)
    row = AlertLog.objects.get()
    assert row.pk == alert.pk and row.attempts == 2
    assert row.delivery_status == "SENT" and row.sent_at
    assert [msg.extra_headers["Message-ID"] for msg in mail.outbox] == [
        alert.message_id, alert.message_id
    ]
    assert row.monitor.current_status == "DOWN" and row.incident.status == "OPEN"


def test_deleted_during_send(alert, monkeypatch):
    pk = alert.pk

    def send(*args, **kwargs):
        alert.delete()
        return 1

    monkeypatch.setattr(mail.EmailMessage, "send", send)
    tasks.send_alert(pk)
    tasks.send_alert(pk)
    assert not AlertLog.objects.exists()


def test_publication_boundaries(monitor, alert_broker):
    args = pending(monitor)
    with transaction.atomic():
        finish(args)
        transaction.set_rollback(True)
    alert_broker.assert_not_called()
    alert_broker.side_effect = OSError()
    with transaction.atomic():
        finish(args)
        alert_broker.assert_not_called()
    row = AlertLog.objects.get()
    alert_broker.assert_called_once_with(args=(row.pk,), retry=False)
    assert row.incident.status == "OPEN" and row.monitor.current_status == "DOWN"
    assert row.delivery_status == "PENDING"


def test_duplicate_intent_does_not_publish(monitor, monkeypatch, alert_broker):
    execute = engine.execute

    def duplicate(statement, *params):
        if statement == engine.ALERT_INSERT:
            execute(statement, *params)
        return execute(statement, *params)

    monkeypatch.setattr(engine, "execute", duplicate)
    finish(pending(monitor))
    assert AlertLog.objects.count() == 1
    alert_broker.assert_not_called()


def test_sweep_recovery(alert, alert_broker):
    alert_broker.reset_mock()
    tasks.sweep_alerts()
    alert_broker.assert_not_called()
    AlertLog.objects.update(created_at=timezone.now() - timedelta(seconds=61))
    alert_broker.side_effect = OSError()
    tasks.sweep_alerts()
    alert_broker.side_effect = None
    tasks.sweep_alerts()
    assert alert_broker.call_count == 2
    tasks.execute(sql.ALERT_CLAIM, alert.pk)
    tasks.sweep_alerts()
    assert alert_broker.call_count == 2
    age(alert)
    tasks.sweep_alerts()
    assert alert_broker.call_count == 3


@pytest.mark.parametrize("error", [None, "prior failure"])
def test_abandoned_fifth(alert, error):
    AlertLog.objects.update(
        attempts=5, last_attempt_at=timezone.now(), last_error=error
    )
    tasks.sweep_alerts()
    alert.refresh_from_db()
    assert alert.delivery_status == "PENDING"
    age(alert)
    tasks.send_alert(alert.pk)
    tasks.sweep_alerts()
    alert.refresh_from_db()
    assert alert.delivery_status == "FAILED" and alert.attempts == 5
    assert alert.last_error == (error or "worker lost during final attempt")
    assert not mail.outbox


def test_sweep_order_and_limit(alert):
    old = timezone.now() - timedelta(minutes=3)
    rows = AlertLog.objects.bulk_create(
        [
            AlertLog(
                incident_id=alert.incident_id,
                monitor_id=alert.monitor_id,
                alert_type="DOWN",
                dedup_key=str(i),
                message_id=str(i),
                recipient=alert.recipient,
                created_at=old,
            )
            for i in range(201)
        ]
    )
    assert tasks.execute(sql.ALERT_SWEEP) == [(row.pk,) for row in rows[:200]]
