"""PostgreSQL owns slots and leases. Only committed IDs cross the broker."""

import logging
import time
from uuid import uuid4

from celery import shared_task
from django.db import IntegrityError, transaction
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from monitors.validation import parse_expected_status_codes, required_budget
from . import sql, safe_http
from .models import CheckRun

logger = logging.getLogger(__name__)


def lease(config):
    return required_budget(
        config["timeout_seconds"], config["retry_count"], config["retry_delay_seconds"]
    )


def publish(ids):
    for pk, config in CheckRun.objects.filter(pk__in=ids, status="QUEUED").values_list(
        "pk", "check_config"
    ):
        seconds = lease(config)
        try:
            run_check.apply_async(
                args=(pk,),
                soft_time_limit=seconds - 20,
                time_limit=seconds - 10,
                retry=False,
            )
        except OperationalError, RedisError, OSError:
            logger.warning("Publication failed for run %s. Sweeper will retry.", pk)
            break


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
    # Stage 3a cannot resume expired leases. Only enqueue queued rows.
    enqueue(sql.SWEEP_REENQUEUE)


def claim(pk, token, seconds):
    try:
        with transaction.atomic():
            return bool(sql.execute(sql.CLAIM, pk, token, seconds))
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
            != "uq_one_running_run"
        ):
            raise
        return False


@transaction.atomic
def finish(run, token, attempt, code, elapsed, error):
    monitor = sql.execute(sql.LOCK_MONITOR, run.monitor_id)
    if not monitor or not sql.execute(sql.LOCK_RUN, run.pk, token):
        return
    outcome = "FAILURE" if error else "SUCCESS"
    if not sql.execute(
        sql.ATTEMPT_FINISH, attempt, token, outcome, code, elapsed, error, None
    ):
        return
    active, version = monitor[0]
    if version != run.config_version:
        sql.execute(sql.ABORT_RUN, run.pk, token, "CONFIG_CHANGED")
        return
    sql.execute(sql.FINISH_RUN, run.pk, "DOWN" if error else "UP", code, elapsed, error)
    if not active:
        return
    # Incident-derived monitor cache updates and retries belong to Phase 4.


@shared_task
def run_check(pk):
    run = CheckRun.objects.filter(pk=pk, status="QUEUED").first()
    token = uuid4()
    if not run or not claim(pk, token, lease(run.check_config)):
        return
    rows = sql.execute(sql.ATTEMPT_INSERT, pk, token, 1)
    if not rows:
        return
    start = time.monotonic()
    code, error = safe_http.observe(run.check_config)
    elapsed = round((time.monotonic() - start) * 1000)
    if not error and code not in parse_expected_status_codes(
        run.check_config["expected_status_codes"]
    ):
        error = "HTTP_STATUS"
    finish(run, token, rows[0][0], code, elapsed, error)
