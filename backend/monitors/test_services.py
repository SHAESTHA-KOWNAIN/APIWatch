from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from time import monotonic

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.db.models import F

from .models import EXECUTION_FIELDS, Monitor
from .services import delete_monitor, set_monitor_active, update_monitor


CHANGES = {
    "url": "https://1.1.1.1", "timeout_seconds": 12, "retry_count": 1,
    "retry_delay_seconds": 6, "expected_status_codes": "204", "max_redirects": 3,
}


@pytest.fixture
def monitor(django_user_model):
    owner = django_user_model.objects.create_user(email="owner@example.invalid")
    return Monitor.objects.create(owner=owner, name="Health", url="https://8.8.8.8")


@pytest.mark.django_db
@pytest.mark.parametrize("field", sorted(EXECUTION_FIELDS))
def test_guard_execution_writes(monitor, field):
    before = Monitor.objects.values().get()
    setattr(monitor, field, CHANGES[field])
    with pytest.raises(ValueError):
        monitor.save()
    with pytest.raises(ValueError):
        monitor.save(update_fields=[field])
    with pytest.raises(ValueError):
        Monitor.objects.filter(pk=monitor.pk).update(**{field: CHANGES[field]})
    with pytest.raises(ValueError):
        Monitor.objects.bulk_update([monitor], [field])
    with pytest.raises(ValueError):
        Monitor.objects.bulk_create(
            [monitor], update_conflicts=True, unique_fields=["id"], update_fields=[field],
        )
    with pytest.raises(ValueError):
        Monitor.objects.update_or_create(pk=monitor.pk, defaults={field: CHANGES[field]})
    assert Monitor.objects.values().get() == before


@pytest.mark.django_db
def test_no_insert_overwrite_or_stale_save(monitor):
    with pytest.raises(IntegrityError), transaction.atomic():
        Monitor.objects.create(pk=monitor.pk, owner=monitor.owner, name="New", url="https://1.1.1.1")
    update_monitor(owner=monitor.owner, pk=monitor.pk, changes=CHANGES)
    monitor.current_status = "UP"
    with pytest.raises(ValueError):
        monitor.save()
    monitor.save(update_fields=["current_status"])
    monitor.refresh_from_db()
    assert monitor.current_status == "UP"
    assert monitor.config_version == 2
    assert all(getattr(monitor, key) == value for key, value in CHANGES.items())


@pytest.mark.django_db
def test_service_ownership_and_permissions(monitor, django_user_model, monkeypatch):
    other = django_user_model.objects.create_user(email="other@example.invalid")
    monkeypatch.setattr("monitors.ssrf.resolve_addresses", lambda *_: pytest.fail("Unexpected DNS"))
    with pytest.raises(Monitor.DoesNotExist):
        update_monitor(owner=other, pk=monitor.pk, changes={"url": "https://api.example"})
    with pytest.raises(Monitor.DoesNotExist):
        set_monitor_active(owner=other, pk=monitor.pk, active=False)
    with pytest.raises(Monitor.DoesNotExist):
        delete_monitor(owner=other, pk=monitor.pk)
    with pytest.raises(ValidationError):
        update_monitor(owner=monitor.owner, pk=monitor.pk, changes={"config_version": 6})


@pytest.mark.django_db(transaction=True)
def test_dns_outside_transaction(monitor, monkeypatch):
    def resolve(host, lifetime):
        assert not connection.in_atomic_block
        assert host == "api.example"
        return ["8.8.8.8"]

    monkeypatch.setattr("monitors.ssrf.resolve_addresses", resolve)
    result = update_monitor(owner=monitor.owner, pk=monitor.pk, changes={"url": "https://api.example"})
    assert result.config_version == 2


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["add", "set"])
def test_reverse_manager_cannot_transfer_monitor(monitor, django_user_model, operation):
    other = django_user_model.objects.create_user(email="other@example.invalid")
    with pytest.raises(ValueError):
        if operation == "add":
            other.monitor_set.add(monitor)
        else:
            other.monitor_set.set([monitor])
    assert Monitor.objects.get().owner_id != other.pk


@pytest.mark.django_db
def test_nonbulk_reverse_save_is_rejected(monitor, django_user_model):
    other = django_user_model.objects.create_user(email="other@example.invalid")
    original = monitor.owner_id
    # Django's bulk=False branch opens an atomic block without a savepoint.
    # Catch outside an explicit savepoint when continuing the caller's work.
    with pytest.raises(ValueError), transaction.atomic():
        other.monitor_set.add(monitor, bulk=False)
    monitor.refresh_from_db()
    assert monitor.owner_id == original


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["timeout_seconds", "owner_id", "config_version", "is_active"])
def test_managers_reject_expression_writes(monitor, field):
    before = Monitor.objects.values().get()
    for manager in (Monitor.objects, Monitor._default_manager, Monitor._base_manager,
                    monitor.owner.monitor_set):
        with pytest.raises(ValueError):
            manager.filter(pk=monitor.pk).update(**{field: F(field)})
        assert Monitor.objects.values().get() == before
    Monitor.objects.update(last_checked_at=F("created_at"))
    monitor.refresh_from_db()
    assert monitor.last_checked_at == monitor.created_at


def run_contended(first, second):
    """Keep the first service transaction open until PostgreSQL confirms a waiter."""
    backend = Queue()

    def contender():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '8s'")
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend.put(cursor.fetchone()[0])
            return second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic(), connection.cursor() as cursor:
            first()
            future = pool.submit(contender)
            try:
                pid = backend.get(timeout=5)
            except Empty:
                if future.done():
                    future.result()
                raise
            deadline = monotonic() + 5
            while True:
                cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                if cursor.fetchone()[0]:
                    break
                if future.done():
                    # Even an expected validation error must follow observed contention.
                    raise AssertionError("Worker finished before lock contention") from future.exception()
                if monotonic() >= deadline:
                    pytest.fail("Expected second transaction to wait for the monitor lock")
        return future.result(timeout=12)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scenario", ["edits", "budget", "pause", "resume"])
def test_concurrent_service_calls(monitor, scenario):
    key = {"owner": monitor.owner, "pk": monitor.pk}

    def edit(**changes):
        return update_monitor(**key, changes=changes)

    def active(value):
        return set_monitor_active(**key, active=value)

    if scenario == "budget":
        edit(interval_minutes=1, retry_count=1, timeout_seconds=5, retry_delay_seconds=5)
        # Either edit alone fits in 60s. Together they require 61s.
        with pytest.raises(ValidationError, match="61s"):
            run_contended(lambda: edit(timeout_seconds=10), lambda: edit(retry_delay_seconds=11))
        monitor.refresh_from_db()
        assert monitor.timeout_seconds == 10 and monitor.retry_delay_seconds == 5
        assert monitor.config_version == 3
    elif scenario == "edits":
        run_contended(lambda: edit(timeout_seconds=12), lambda: edit(retry_count=1))
        monitor.refresh_from_db()
        assert monitor.timeout_seconds == 12 and monitor.retry_count == 1
        assert monitor.config_version == 3
    else:
        if scenario == "resume":
            active(False)
            run_contended(lambda: edit(timeout_seconds=12), lambda: active(True))
        else:
            run_contended(lambda: active(False), lambda: edit(timeout_seconds=12))
        monitor.refresh_from_db()
        assert monitor.is_active == (scenario == "resume")
        assert monitor.timeout_seconds == 12 and monitor.config_version == 2
