"""Observe the SMTP/commit boundary in the disposable prefork worker only."""

import json
import os
import time
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path

from celery import current_task, signals
from django.conf import settings
from django.utils import timezone

from alerts import tasks
from alerts.models import AlertLog
from checks.models import CheckRun
from incidents.models import Incident
from monitors.models import Monitor
from verify_alerts import inbox


def install_barrier(record):
    execute = tasks.execute

    def observe(statement, *args):
        if statement == tasks.sql.ALERT_SENT and not Path("accepted").exists():
            # Reached only when EmailMessage.send returned 1. The replacement
            # child inherits the same directory and passes through on retry.
            Path("accepted").touch(exist_ok=False)
            record("accepted", current_task)
            time.sleep(15)
            raise RuntimeError("Verifier missed the SMTP acceptance barrier")
        result = execute(statement, *args)
        if statement == tasks.sql.ALERT_CLAIM:
            record("claimed" if result else "excluded", current_task)
        return result

    tasks.execute = observe

    @signals.after_task_publish.connect(sender=tasks.send_alert.name, weak=False)
    def published(headers, **kwargs):
        if current_task and current_task.name == "checks.tasks.sweep":
            with open("events", "a") as stream:
                print(
                    json.dumps(
                        [
                            "swept",
                            headers["id"],
                            os.getpid(),
                            current_task.request.id,
                            timezone.now().isoformat(),
                        ]
                    ),
                    file=stream,
                )


def messages():
    return json.loads(inbox("messages"))["messages"]


def verify_crash(alert, events, wait, kill):
    assert settings.EMAIL_TIMEOUT == 10
    assert (tasks.send_alert.soft_time_limit, tasks.send_alert.time_limit) == (20, 30)
    assert settings.CELERY_BEAT_SCHEDULE["sweep"]["schedule"] == 30
    assert alert.monitor.current_status == "DOWN" and alert.incident.status == "OPEN"

    def snapshot():
        return [
            list(model.objects.order_by("pk").values())
            for model in (Monitor, Incident, CheckRun)
        ]

    before = snapshot()

    def state():
        row = AlertLog.objects.get()
        assert (
            row.pk == alert.pk and row.dedup_key == f"incident:{alert.incident_id}:DOWN"
        )
        assert snapshot() == before
        return row.delivery_status, row.attempts, row.last_attempt_at, row.sent_at

    def until(label, predicate, seconds):
        try:
            wait(predicate, seconds)
        except TimeoutError as exc:
            raise TimeoutError(
                f"{label}: state={state()}, starts={events('start')}, sweeps={events('swept')}"
            ) from exc

    def check_mail(count):
        items = messages()
        assert len({item["ID"] for item in items}) == len(items) == count
        for item in items:
            mail = BytesParser(policy=policy.default).parsebytes(
                inbox(f"message/{item['ID']}/raw")
            )
            assert str(mail["Message-ID"]) == alert.message_id
            assert str(mail["To"]) == alert.recipient
        print("Mailpit", count, alert.message_id, alert.recipient, flush=True)

    until("SMTP acceptance", lambda: events("accepted"), 12)
    _, task_id, pid, _, accepted = events("accepted")[0]
    assert events("claimed")[0][1:3] == [task_id, pid]
    until("first Mailpit message", lambda: messages(), 4)
    check_mail(1)
    initial = state()
    claimed = initial[2]
    assert initial == ("PENDING", 1, claimed, None) and claimed
    print("SMTP accepted", accepted, initial, flush=True)
    kill(task_id, pid)
    until("child exit", lambda: not Path(f"/proc/{pid}").exists(), 10)

    def replay():
        task = tasks.send_alert.delay(alert.pk)
        until(
            "duplicate task completion",
            lambda: any(e[1] == task.id for e in events("done")),
            15,
        )
        rejected = next(e for e in events("excluded") if e[1] == task.id)
        assert rejected[2] != pid
        print("PASS excluded", rejected, flush=True)

    replay()
    assert state() == initial and timezone.now() < claimed + timedelta(seconds=120)
    check_mail(1)
    print("Waiting for natural claim expiry and Beat sweep", flush=True)
    until("scheduled publication", lambda: events("swept"), 165)
    swept = events("swept")[0]
    until("SENT persistence", lambda: state()[0] == "SENT", 15)
    assert len(events("claimed")) == 2
    replacement = events("claimed")[1]
    assert replacement[1] == swept[1] and replacement[2] != pid
    final = state()
    status, attempts, retry, sent = final
    assert status == "SENT" and attempts == 2 and sent and sent >= retry
    assert retry - claimed > timedelta(seconds=120)
    print("PASS sweep", swept, "replacement", replacement, flush=True)
    print("PASS SENT", final, "elapsed", sent - claimed, flush=True)
    check_mail(2)
    replay()
    assert state() == final
    check_mail(2)
    print("PASS one durable alert, two SMTP messages, stable health and incident")
