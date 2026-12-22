"""At-least-once notification delivery. PostgreSQL owns the claim window."""

import logging
import re
from datetime import UTC
from smtplib import SMTPException

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.core.mail import EmailMessage
from django.db import transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from checks.sql import execute
from . import sql
from .models import AlertLog

logger = logging.getLogger(__name__)


def publish(alert_id):
    try:
        send_alert.apply_async(args=(alert_id,), retry=False)
    except OperationalError, RedisError, OSError:
        logger.warning(
            "Alert %s publication failed. Pending delivery retained.", alert_id
        )


def sweep_alerts():
    execute(sql.ALERT_EXPIRE)
    for (pk,) in execute(sql.ALERT_SWEEP):
        transaction.on_commit(lambda pk=pk: publish(pk))


def utc(value):
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def notification(row, recipient, message_id, kind):
    incident = row.incident
    # Keep user text out of headers. Omit the destination entirely.
    name = " ".join(row.monitor.name.split())
    if "://" in name or any(c in name for c in "?#@"):
        name = "Monitor"
    body = f"{name} (monitor #{row.monitor_id})\nIncident #{incident.pk}\nStarted: {utc(incident.started_at)}"
    if kind == "DOWN":
        subject = "DOWN — outage"
        cause = incident.cause or ""
        if not re.fullmatch(
            r"HTTP [1-5][0-9]{2}|TIMEOUT|DNS_ERROR|TLS_ERROR|CONNECTION_REFUSED|BLOCKED_URL|TOO_MANY_REDIRECTS|HTTP_STATUS",
            cause,
        ):
            cause = "Check failed"
        body += f"\nFailure: {cause}"
    elif kind == "UP":
        subject = "UP — recovery"
        body += f"\nResolved: {utc(incident.ended_at)}\nDuration: {incident.duration_seconds} seconds"
    else:
        raise ValueError("Unsupported notification type")
    return EmailMessage(
        f"APIWatch {subject} for monitor #{row.monitor_id}",
        body,
        to=[recipient],
        headers={"Message-ID": message_id},
    )


@shared_task(soft_time_limit=20, time_limit=30)
def send_alert(alert_id):
    with transaction.atomic(durable=True):
        claim = execute(sql.ALERT_CLAIM, alert_id)
    if not claim:
        return
    try:
        row = (
            AlertLog.objects.select_related("incident", "monitor")
            .filter(pk=alert_id)
            .first()
        )
        if row is None:
            return
        message = notification(row, *claim[0])
        accepted = message.send(fail_silently=False)
    except SoftTimeLimitExceeded:
        error = "Delivery time limit exceeded"
    except SMTPException, OSError:
        error = "SMTP transport failure"
    except ValueError:
        error = "Invalid notification data"
    else:
        if accepted == 1:
            # Persistence failure after acceptance leaves the original claim recoverable.
            execute(sql.ALERT_SENT, alert_id)
            return
        error = "Email backend reported no delivery"
    execute(sql.ALERT_FAIL, alert_id, error)
