from django.contrib.postgres.functions import TransactionNow
from django.db import models
from django.utils import timezone


class AlertLog(models.Model):
    incident = models.ForeignKey(
        "incidents.Incident", on_delete=models.CASCADE, db_index=False
    )
    monitor = models.ForeignKey(
        "monitors.Monitor", on_delete=models.CASCADE, db_index=False
    )
    alert_type = models.CharField(
        max_length=12, choices=[(v, v) for v in ("DOWN", "UP", "ESCALATION")]
    )
    dedup_key = models.CharField(max_length=120)
    message_id = models.CharField(max_length=255)
    recipient = models.EmailField()
    delivery_status = models.CharField(
        max_length=8,
        choices=[(v, v) for v in ("PENDING", "SENT", "FAILED")],
        default="PENDING",
        db_default="PENDING",
    )
    attempts = models.SmallIntegerField(default=0, db_default=0)
    last_attempt_at = models.DateTimeField(null=True)
    last_error = models.TextField(null=True)
    created_at = models.DateTimeField(default=timezone.now, db_default=TransactionNow())
    sent_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "alert_logs"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(alert_type__in=["DOWN", "UP", "ESCALATION"]),
                name="alert_logs_alert_type_check",
            ),
            models.CheckConstraint(
                condition=models.Q(delivery_status__in=["PENDING", "SENT", "FAILED"]),
                name="alert_logs_delivery_status_check",
            ),
            models.UniqueConstraint(fields=["dedup_key"], name="uq_alert_dedup"),
        ]
        indexes = [
            models.Index(fields=["incident"], name="idx_alerts_incident"),
            models.Index(
                fields=["created_at"],
                condition=models.Q(delivery_status="PENDING"),
                name="idx_alerts_pending",
            ),
        ]
