from django.conf import settings
from django.contrib.postgres.functions import TransactionNow
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone

from .ssrf import validate_monitor_url
from .validation import INTERVALS, LIMITS, required_budget, validate_execution_config


EXECUTION_FIELDS = frozenset({
    "url", "timeout_seconds", "retry_count", "retry_delay_seconds",
    "expected_status_codes", "max_redirects",
})
EDITABLE_FIELDS = EXECUTION_FIELDS | {"name", "interval_minutes"}
_OBSERVATION_FIELDS = {"current_status", "last_checked_at", "next_check_at", "updated_at"}


class MonitorQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if kwargs.keys() - _OBSERVATION_FIELDS:
            raise ValueError("Use the monitor service for configuration changes.")
        if kwargs:
            kwargs["updated_at"] = timezone.now()
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        # Reject before Django enters a savepoint-free bulk transaction.
        fields = tuple(fields)
        if set(fields) - _OBSERVATION_FIELDS:
            raise ValueError("Use the monitor service for configuration changes.")
        return super().bulk_update(objs, fields, batch_size)

    def bulk_create(self, *args, **kwargs):
        # Both inserts and ON CONFLICT updates would bypass save().
        raise ValueError("Create monitors individually with validation.")


class Monitor(models.Model):
    objects = MonitorQuerySet.as_manager()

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
        # Reverse FK add()/set() write through Django's base manager.
        base_manager_name = "objects"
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
        self.validate_configuration()
        self.validate_url()

    def validate_configuration(self):
        validate_execution_config(
            http_method=self.http_method,
            interval_minutes=self.interval_minutes,
            timeout_seconds=self.timeout_seconds,
            expected_status_codes=self.expected_status_codes,
            max_redirects=self.max_redirects,
            retry_count=self.retry_count,
            retry_delay_seconds=self.retry_delay_seconds,
        )

    def validate_url(self):
        try:
            validate_monitor_url(self.url)
        except ValidationError as exc:
            raise ValidationError({"url": exc}) from None

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if self._state.adding:
            self.clean()
            # An explicit primary key must never turn creation into an edit.
            force_insert = True
        else:
            if update_fields is None or set(update_fields) - _OBSERVATION_FIELDS:
                raise ValueError("Use the monitor service for configuration changes.")
            if update_fields:
                update_fields = set(update_fields) | {"updated_at"}
        return super().save(
            force_insert=force_insert, force_update=force_update,
            using=using, update_fields=update_fields,
        )

    def _save_locked_changes(self, fields):
        """Internal write for the service holding this monitor's row lock."""
        super().save(update_fields=set(fields) | {"updated_at"})
