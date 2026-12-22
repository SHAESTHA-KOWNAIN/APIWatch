"""Disposable Mailpit only. The trial and worker share a temporary directory."""

import json
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection
from pathlib import Path

from celery import signals
from django.conf import settings
from django.utils import timezone

from alerts import tasks
from alerts.models import AlertLog
from checks.tasks import sweep
from incidents.models import Incident


def install_faults():
    publish = tasks.publish

    def controlled_publish(pk):
        if Path("lost").exists():
            Path("dropped").touch()
        else:
            publish(pk)

    tasks.publish = controlled_publish

    @signals.task_prerun.connect(
        weak=False, sender=tasks.send_alert._get_current_object()
    )
    def smtp_port(**kwargs):
        settings.EMAIL_PORT = 1 if Path("offline").exists() else 11025


def inbox(path):
    client = HTTPConnection("127.0.0.1", 18025, timeout=5)
    try:
        client.request("GET", "/api/v1/" + path)
        response = client.getresponse()
        assert response.status == 200
        return response.read()
    finally:
        client.close()


def verify_delivery(wait, check, outage, intents, tmp):
    def messages():
        return json.loads(inbox("messages"))["messages"]

    def verify_mail(rows):
        wait(lambda: len(messages()) == len(rows), 5)
        for item, row in zip(reversed(messages()), rows, strict=True):
            mail = BytesParser(policy=policy.default).parsebytes(
                inbox(f"message/{item['ID']}/raw")
            )
            assert str(mail["To"]) == row.recipient
            assert str(mail["Message-ID"]) == row.message_id
            assert row.alert_type in mail["Subject"]

    verify_mail(intents)
    tasks.send_alert.delay(intents[0].pk)
    (tmp / "lost").touch()
    outage.set()
    check(5, "DOWN")
    wait(lambda: (tmp / "dropped").exists(), 5)
    (tmp / "lost").unlink()
    row = AlertLog.objects.get(incident__status="OPEN")
    assert row.attempts == 0 and row.delivery_status == "PENDING"
    assert len(messages()) == 2
    print(
        "PASS Mailpit recipient and Message-ID, duplicate SENT delivery, dropped publication"
    )
    stale = timezone.now() - timedelta(minutes=3)
    (tmp / "offline").touch()
    AlertLog.objects.filter(pk=row.pk).update(created_at=stale)
    sweep.delay()

    def status(state, attempts):
        row.refresh_from_db()
        return row.delivery_status == state and row.attempts == attempts

    wait(lambda: status("PENDING", 1) and row.last_error, 10)
    assert row.last_error == "SMTP transport failure"
    assert row.monitor.current_status == "DOWN" and row.incident.status == "OPEN"
    (tmp / "offline").unlink()
    AlertLog.objects.filter(pk=row.pk).update(last_attempt_at=stale)
    sweep.delay()
    wait(lambda: status("SENT", 2), 10)
    verify_mail([*intents, row])
    print(
        "PASS swept lost publication, connection failure and successful retry with aged timestamps"
    )
    (tmp / "offline").touch()
    outage.clear()
    check(6, "UP")
    recovery = AlertLog.objects.get(incident=row.incident, alert_type="UP")
    wait(
        lambda: AlertLog.objects.filter(
            pk=recovery.pk, last_error__isnull=False
        ).exists(),
        10,
    )
    AlertLog.objects.filter(pk=recovery.pk).update(attempts=4, last_attempt_at=stale)
    sweep.delay()
    wait(
        lambda: AlertLog.objects.filter(
            pk=recovery.pk, attempts=5, delivery_status="FAILED"
        ).exists(),
        10,
    )
    assert (
        recovery.monitor.current_status == "UP"
        and recovery.incident.status == "RESOLVED"
    )
    (tmp / "dropped").unlink()
    (tmp / "lost").touch()
    outage.set()
    check(7, "DOWN")
    wait(lambda: (tmp / "dropped").exists(), 5)
    final = AlertLog.objects.get(incident=Incident.objects.get(status="OPEN"))
    AlertLog.objects.filter(pk=final.pk).update(attempts=5, last_attempt_at=stale)
    sweep.delay()
    wait(
        lambda: AlertLog.objects.filter(pk=final.pk, delivery_status="FAILED").exists(),
        10,
    )
    assert len(messages()) == 3
    print(
        "PASS simulated fifth attempt failure and abandoned fifth expiry, health preserved"
    )
