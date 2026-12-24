from django.db import models
from django.db.models import F, Q


class HourlyRollup(models.Model):
    pk = models.CompositePrimaryKey("monitor_id", "bucket_start")
    monitor = models.ForeignKey(
        "monitors.Monitor", on_delete=models.CASCADE, db_index=False
    )
    bucket_start = models.DateTimeField()
    total_runs = models.IntegerField()
    successful_runs = models.IntegerField()
    covered_seconds = models.IntegerField()
    avg_response_ms = models.IntegerField(null=True)
    p95_response_ms = models.IntegerField(null=True)
    min_response_ms = models.IntegerField(null=True)
    max_response_ms = models.IntegerField(null=True)

    class Meta:
        db_table = "monitor_rollups_hourly"
        constraints = [
            models.CheckConstraint(
                condition=Q(total_runs__gte=0),
                name="monitor_rollups_hourly_total_runs_check",
            ),
            models.CheckConstraint(
                condition=Q(successful_runs__gte=0),
                name="monitor_rollups_hourly_successful_runs_check",
            ),
            models.CheckConstraint(
                condition=Q(covered_seconds__gte=0),
                name="monitor_rollups_hourly_covered_seconds_check",
            ),
            models.CheckConstraint(
                condition=Q(successful_runs__lte=F("total_runs")),
                name="monitor_rollups_hourly_check",
            ),
        ]
