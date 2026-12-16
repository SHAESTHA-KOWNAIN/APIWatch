from django.db import models
from django.db.models import Q


class Incident(models.Model):
    monitor = models.ForeignKey(
        "monitors.Monitor", on_delete=models.CASCADE, db_index=False
    )
    status = models.CharField(
        max_length=8,
        default="OPEN",
        db_default="OPEN",
        choices=[("OPEN", "OPEN"), ("RESOLVED", "RESOLVED")],
    )
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True)
    duration_seconds = models.IntegerField(null=True)
    cause = models.CharField(max_length=255, null=True)
    last_failure_at = models.DateTimeField()
    failed_run_count = models.IntegerField(default=1, db_default=1)
    opened_by_run = models.ForeignKey(
        "checks.CheckRun",
        on_delete=models.SET_NULL,
        null=True,
        db_index=False,
        related_name="+",
    )
    resolved_by_run = models.ForeignKey(
        "checks.CheckRun",
        on_delete=models.SET_NULL,
        null=True,
        db_index=False,
        related_name="+",
    )
    escalation_stage = models.SmallIntegerField(default=0, db_default=0)
    escalated_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "incidents"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=("OPEN", "RESOLVED")),
                name="incidents_status_check",
            ),
            models.CheckConstraint(
                condition=Q(
                    status="OPEN", ended_at__isnull=True, duration_seconds__isnull=True
                )
                | Q(
                    status="RESOLVED",
                    ended_at__isnull=False,
                    duration_seconds__isnull=False,
                ),
                name="chk_resolved_has_end",
            ),
            models.UniqueConstraint(
                fields=["monitor"],
                condition=Q(status="OPEN"),
                name="uq_one_open_incident",
            ),
        ]
        indexes = [
            models.Index(
                fields=["monitor", "-started_at"], name="idx_incidents_monitor_started"
            )
        ]
