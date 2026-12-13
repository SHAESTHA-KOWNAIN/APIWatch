from django.conf import settings
from django.contrib.postgres.functions import TransactionNow
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone

from .ssrf import validate_monitor_url
from .validation import INTERVALS, LIMITS, required_budget, validate_execution_config


class Monitor(models.Model):
    class Status(models.TextChoices):
        UNKNOWN = "UNKNOWN"
        UP = "UP"
        DOWN = "DOWN"

    id = models.BigAutoField(primary_key=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=False,
    )
    name = models.CharField(max_length=120)
    url = models.TextField()
    http_method = models.CharField(max_length=4, default="GET", db_default="GET")
    interval_minutes = models.SmallIntegerField(default=5, db_default=5)
    timeout_seconds = models.SmallIntegerField(default=10, db_default=10)
    expected_status_codes = models.CharField(
        max_length=100, default="200-299", db_default="200-299",
    )
    max_redirects = models.SmallIntegerField(default=5, db_default=5)
    retry_count = models.SmallIntegerField(default=2, db_default=2)
    retry_delay_seconds = models.SmallIntegerField(default=5, db_default=5)
    escalation_after_minutes = models.SmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True, db_default=True)
    config_version = models.IntegerField(default=1, db_default=1, editable=False)
    current_status = models.CharField(
        max_length=8, choices=Status, default=Status.UNKNOWN, db_default="UNKNOWN",
        editable=False,
    )
    last_checked_at = models.DateTimeField(null=True, blank=True, editable=False)
    next_check_at = models.DateTimeField(default=timezone.now, db_default=TransactionNow())
    created_at = models.DateTimeField(
        default=timezone.now, db_default=TransactionNow(), editable=False,
    )
    updated_at = models.DateTimeField(auto_now=True, db_default=TransactionNow())

    class Meta:
        db_table = "monitors"
        indexes = [
            models.Index(fields=["owner"], name="idx_monitors_owner"),
            models.Index(
                fields=["next_check_at"], condition=Q(is_active=True), name="idx_monitors_due",
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(http_method="GET"), name="chk_monitor_method"),
            models.CheckConstraint(
                condition=Q(interval_minutes__in=INTERVALS), name="chk_monitor_interval",
            ),
            *[
                models.CheckConstraint(
                    condition=Q(**{f"{field}__range": bounds}), name=f"chk_monitor_{field}",
                )
                for field, bounds in LIMITS.items()
            ],
            models.CheckConstraint(
                condition=Q(current_status__in=("UNKNOWN", "UP", "DOWN")),
                name="chk_monitor_status",
            ),
            models.CheckConstraint(
                condition=LessThanOrEqual(
                    required_budget(F("timeout_seconds"), F("retry_count"), F("retry_delay_seconds")),
                    F("interval_minutes") * 60,
                ),
                name="chk_budget_fits_interval",
            ),
        ]

    def clean(self):
        super().clean()
        validate_execution_config(
            http_method=self.http_method,
            interval_minutes=self.interval_minutes,
            timeout_seconds=self.timeout_seconds,
            expected_status_codes=self.expected_status_codes,
            max_redirects=self.max_redirects,
            retry_count=self.retry_count,
            retry_delay_seconds=self.retry_delay_seconds,
        )
        try:
            validate_monitor_url(self.url)
        except ValidationError as exc:
            raise ValidationError({"url": exc}) from None

    def save(self, *args, **kwargs):
        # Django does not call clean() on insert. Keep creation checks ahead of
        # the write, without doing DNS during later scheduling/status updates.
        if self._state.adding:
            self.clean()
        return super().save(*args, **kwargs)
