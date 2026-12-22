"""PostgreSQL owns slots and leases. Only committed IDs cross the broker."""

import logging
import time
from time import sleep
from uuid import uuid4

from celery import current_task, shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.db.models import Count, Q
from django.db import DatabaseError, IntegrityError, transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from alerts import tasks as alerts
from monitors.models import Monitor
from monitors.validation import parse_expected_status_codes, required_budget
from . import sql, safe_http
from .models import CheckRun, CheckAttempt

logger = logging.getLogger(__name__)


def lease(config, completed=0, succeeded=False):
    remaining = config["retry_count"] + 1 - completed
    if succeeded or remaining <= 0:
        return 30  # Finalization only. No negative delay for an empty loop.
    return required_budget(
        config["timeout_seconds"], remaining - 1, config["retry_delay_seconds"]
    )


def pending_runs():
    return CheckRun.objects.filter(status__in=("QUEUED", "RUNNING")).annotate(
        completed=Count(
            "checkattempt", filter=Q(checkattempt__outcome__in=("SUCCESS", "FAILURE"))
        ),
        successes=Count("checkattempt", filter=Q(checkattempt__outcome="SUCCESS")),
    )


def publish(ids):
    runs = pending_runs().filter(pk__in=ids)
    for pk, config, completed, successes in runs.values_list(
        "pk", "check_config", "completed", "successes"
    ):
        seconds = lease(config, completed, successes > 0)
        try:
            run_check.apply_async(
                args=(pk,),
                soft_time_limit=seconds - 20,
                time_limit=seconds - 10,
                retry=False,
            )
        except OperationalError, RedisError, OSError:
            logger.warning(
                "Publication failed for run %s. PostgreSQL retains lifecycle state.", pk
            )
            continue


def enqueue(statement):
    ids = [row[0] for row in sql.execute(statement)]
    if ids:
        transaction.on_commit(lambda: publish(ids))


@shared_task
@transaction.atomic
def dispatch():
    enqueue(sql.DISPATCH)


@shared_task
@transaction.atomic
def sweep():
    sql.execute(sql.SWEEP_ABORT)
    enqueue(sql.SWEEP_REENQUEUE)
    transaction.on_commit(alerts.sweep_alerts)


def claim(pk, token, seconds):
    try:
        with transaction.atomic():
            if not sql.execute(sql.CLAIM, pk, token, seconds):
                return False
            sql.execute(sql.ABANDON_ON_CLAIM, pk)
            return True
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
            != "uq_one_running_run"
        ):
            raise
        return False


@transaction.atomic
def finish(run, token, attempt, code, elapsed, error, *, recorded_outcome=None):
    monitor = sql.execute(sql.LOCK_MONITOR, run.monitor_id)
    if not monitor or not sql.execute(sql.LOCK_RUN, run.pk, token):
        return
    outcome = recorded_outcome or ("FAILURE" if error else "SUCCESS")
    if attempt is not None and not sql.execute(
        sql.ATTEMPT_FINISH, attempt, token, outcome, code, elapsed, error, None
    ):
        return
    active, version = monitor[0]
    if version != run.config_version:
        sql.execute(sql.ABORT_RUN, run.pk, token, "CONFIG_CHANGED")
        return
    sql.execute(
        sql.FINISH_RUN,
        run.pk,
        "UP" if outcome == "SUCCESS" else "DOWN",
        code,
        elapsed,
        error,
    )
    if not active:
        return
    if outcome == "SUCCESS":
        transition = sql.execute(sql.INCIDENT_RESOLVE, run.monitor_id, run.pk)
        alert_type = "UP"
    else:
        # Persist the transport category and numeric status only.
        cause = f"HTTP {code}" if error == "HTTP_STATUS" else error
        transition = sql.execute(sql.INCIDENT_OPEN, run.monitor_id, run.pk, cause)
        alert_type = "DOWN"
        if not transition:
            sql.execute(sql.INCIDENT_UPDATE, run.monitor_id, run.pk, cause)
    sql.execute(sql.MONITOR_STATUS, run.monitor_id)
    if transition:
        recipient = Monitor.objects.values_list("owner__email", flat=True).get(
            pk=run.monitor_id
        )
        inserted = sql.execute(
            sql.ALERT_INSERT, transition[0][0], run.monitor_id, alert_type, recipient
        )
        if inserted:
            transaction.on_commit(lambda: alerts.publish(inserted[0][0]))


def execute_attempts(run, token):
    config = run.check_config
    history = list(
        CheckAttempt.objects.filter(check_run=run).order_by("attempt_number")
    )
    completed = [a for a in history if a.outcome in ("SUCCESS", "FAILURE")]
    success = next((a for a in completed if a.outcome == "SUCCESS"), None)
    remaining = config["retry_count"] + 1 - len(completed)
    if success or remaining <= 0:
        result = success or completed[-1]
        finish(
            run,
            token,
            None,
            result.status_code,
            result.response_time_ms,
            result.error_type,
            recorded_outcome=result.outcome,
        )
        return

    expected = parse_expected_status_codes(config["expected_status_codes"])
    number = history[-1].attempt_number + 1 if history else 1
    while remaining:
        # Serialize each write with takeover. HTTP and delay run outside both locks.
        with transaction.atomic():
            if not sql.execute(sql.LOCK_RUN, run.pk, token):
                return
            rows = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, number)
            if not rows:
                return
        attempt = rows[0][0]
        start = time.monotonic()
        code, error = safe_http.observe(config)
        elapsed = round((time.monotonic() - start) * 1000)
        if not error and code not in expected:
            error = "HTTP_STATUS"
        remaining -= 1
        if not error or not remaining:
            finish(run, token, attempt, code, elapsed, error)
            return

        with transaction.atomic():
            if not sql.execute(sql.LOCK_RUN, run.pk, token):
                return
            if not sql.execute(
                sql.ATTEMPT_FINISH,
                attempt,
                token,
                "FAILURE",
                code,
                elapsed,
                error,
                None,
            ):
                return
        number += 1
        # Only between attempts in this claim. Resume has no initial delay.
        if config["retry_delay_seconds"]:
            sleep(config["retry_delay_seconds"])


@shared_task
def run_check(pk):
    token = uuid4()
    try:
        run = pending_runs().filter(pk=pk).first()
        if not run:
            return
        seconds = lease(run.check_config, run.completed, run.successes > 0)
        # A delayed duplicate may carry an earlier, longer per-call hard limit.
        hard, _ = current_task.request.timelimit or (None, None)
        if hard:
            seconds = max(seconds, hard + 10)
        if claim(pk, token, seconds):
            execute_attempts(run, token)
    except SoftTimeLimitExceeded:
        # The signal may arrive just after COMMIT. Only our fresh token can match.
        try:
            with transaction.atomic():
                if sql.execute(sql.LOCK_RUN, pk, token):
                    sql.execute(sql.ABORT_RUN, pk, token, "TIME_LIMIT")
        except DatabaseError:
            logger.warning(
                "Timeout cleanup failed for run %s. Awaiting lease expiry.", pk
            )
