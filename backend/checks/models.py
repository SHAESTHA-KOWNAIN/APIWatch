from django.contrib.postgres.functions import TransactionNow
from django.db import models
from django.db.models import Q

RUN_STATES = ("QUEUED", "RUNNING", "UP", "DOWN", "ABORTED")
OUTCOMES = ("IN_PROGRESS", "SUCCESS", "FAILURE", "ABANDONED")


class CheckRun(models.Model):
    monitor = models.ForeignKey(
        "monitors.Monitor", on_delete=models.CASCADE, db_index=False
    )
    region = models.CharField(max_length=32, default="default", db_default="default")
    scheduled_for = models.DateTimeField()
    slot_seconds = models.IntegerField()
    config_version = models.IntegerField()
    check_config = models.JSONField()
    status = models.CharField(
        max_length=8,
        default="QUEUED",
        db_default="QUEUED",
        choices=[(s, s) for s in RUN_STATES],
    )
    queued_at = models.DateTimeField(db_default=TransactionNow())
    last_enqueued_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    claim_count = models.SmallIntegerField(default=0, db_default=0)
    status_code = models.SmallIntegerField(null=True)
    response_time_ms = models.IntegerField(null=True)
    error_type = models.CharField(max_length=32, null=True)
    abort_reason = models.CharField(max_length=32, null=True)

    class Meta:
        db_table = "check_runs"
        constraints = [
            models.UniqueConstraint(
                fields=["monitor", "region", "scheduled_for"], name="uq_run_per_slot"
            ),
            models.UniqueConstraint(
                fields=["monitor", "region"],
                condition=Q(status="RUNNING"),
                name="uq_one_running_run",
            ),
            models.CheckConstraint(
                condition=Q(slot_seconds__gt=0), name="check_runs_slot_seconds_check"
            ),
            models.CheckConstraint(
                condition=Q(status__in=RUN_STATES), name="check_runs_status_check"
            ),
            models.CheckConstraint(
                condition=Q(response_time_ms__gte=0),
                name="check_runs_response_time_ms_check",
            ),
            models.CheckConstraint(
                condition=~Q(status="RUNNING")
                | Q(
                    started_at__isnull=False,
                    lease_token__isnull=False,
                    lease_expires_at__isnull=False,
                ),
                name="chk_running_has_lease",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["QUEUED", "RUNNING"])
                | Q(finished_at__isnull=False),
                name="chk_terminal_has_finish",
            ),
            models.CheckConstraint(
                condition=Q(status="ABORTED", abort_reason__isnull=False)
                | (~Q(status="ABORTED") & Q(abort_reason__isnull=True)),
                name="chk_abort_reason",
            ),
            models.CheckConstraint(
                condition=Q(
                    check_config__has_keys=[
                        "url",
                        "timeout_seconds",
                        "retry_count",
                        "retry_delay_seconds",
                        "expected_status_codes",
                        "max_redirects",
                    ]
                ),
                name="chk_config_shape",
            ),
        ]
        indexes = [
            models.Index(
                fields=["monitor", "-scheduled_for"], name="idx_runs_monitor_time"
            ),
            models.Index(fields=["scheduled_for"], name="idx_runs_scheduled"),
            models.Index(
                fields=["queued_at"],
                condition=Q(status="QUEUED"),
                name="idx_runs_queued",
            ),
            models.Index(
                fields=["lease_expires_at"],
                condition=Q(status="RUNNING"),
                name="idx_runs_lease",
            ),
        ]


class CheckAttempt(models.Model):
    check_run = models.ForeignKey(CheckRun, on_delete=models.CASCADE, db_index=False)
    attempt_number = models.SmallIntegerField()
    claim_number = models.SmallIntegerField()
    started_at = models.DateTimeField(db_default=TransactionNow())
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(
        max_length=12,
        default="IN_PROGRESS",
        db_default="IN_PROGRESS",
        choices=[(s, s) for s in OUTCOMES],
    )
    status_code = models.SmallIntegerField(null=True)
    response_time_ms = models.IntegerField(null=True)
    error_type = models.CharField(max_length=32, null=True)
    error_message = models.TextField(null=True)

    class Meta:
        db_table = "check_attempts"
        constraints = [
            models.UniqueConstraint(
                fields=["check_run", "attempt_number"], name="uq_attempt_number"
            ),
            models.CheckConstraint(
                condition=Q(attempt_number__gte=1),
                name="check_attempts_attempt_number_check",
            ),
            models.CheckConstraint(
                condition=Q(claim_number__gte=1),
                name="check_attempts_claim_number_check",
            ),
            models.CheckConstraint(
                condition=Q(outcome__in=OUTCOMES), name="check_attempts_outcome_check"
            ),
            models.CheckConstraint(
                condition=Q(response_time_ms__gte=0),
                name="check_attempts_response_time_ms_check",
            ),
            models.CheckConstraint(
                condition=Q(outcome="IN_PROGRESS") | Q(finished_at__isnull=False),
                name="chk_attempt_done",
            ),
        ]
