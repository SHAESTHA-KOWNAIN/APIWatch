"""Owner-scoped monitor writes. Always lock the monitor before future run rows."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from checks import sql

from .models import EDITABLE_FIELDS, EXECUTION_FIELDS, Monitor


def _locked(owner, pk):
    return Monitor.objects.select_for_update().get(owner=owner, pk=pk)


def update_monitor(*, owner, pk, changes):
    changes = dict(changes)
    if changes.keys() - EDITABLE_FIELDS:
        raise ValidationError("Only monitor configuration fields can be edited.")
    if "url" in changes:
        # Check ownership before DNS. Validate exactly the submitted string outside
        # the transaction, even if it currently matches a concurrently editable URL.
        candidate = Monitor.objects.only("id").get(owner=owner, pk=pk)
        candidate.url = changes["url"]
        candidate.validate_url()

    with transaction.atomic():
        monitor = _locked(owner, pk)
        changed = {key for key, value in changes.items() if getattr(monitor, key) != value}
        for key in changed:
            setattr(monitor, key, changes[key])
        monitor.validate_configuration()
        if changed & EXECUTION_FIELDS:
            sql.execute(sql.ABORT_QUEUED, pk, "CONFIG_CHANGED")
            monitor.config_version += 1
            monitor.next_check_at = timezone.now()
            changed.update({"config_version", "next_check_at"})
        if changed:
            monitor._save_locked_changes(changed)
        return monitor


@transaction.atomic
def set_monitor_active(*, owner, pk, active):
    monitor = _locked(owner, pk)
    if monitor.is_active != active:
        monitor.is_active = active
        fields = {"is_active"}
        if active:
            monitor.next_check_at = timezone.now()
            fields.add("next_check_at")
        else:
            sql.execute(sql.ABORT_QUEUED, pk, "PAUSED")
        monitor._save_locked_changes(fields)
    return monitor


@transaction.atomic
def delete_monitor(*, owner, pk):
    _locked(owner, pk).delete()
