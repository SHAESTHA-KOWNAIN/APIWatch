import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, connection, models, transaction
from django.utils import timezone

from .models import Monitor
from .validation import required_budget


pytestmark = pytest.mark.django_db
PUBLIC_URL = "https://8.8.8.8/health"


def database_writes():
    # Exercise PostgreSQL directly through Django's plain SQL compiler, bypassing
    # the application manager's edit and bulk insert guards only in these tests.
    return models.QuerySet(Monitor)


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(email="owner@example.invalid")


def assert_defaults(monitor, owner):
    assert monitor.pk is not None
    assert monitor.owner == owner
    assert monitor.http_method == "GET"
    assert monitor.interval_minutes == 5
    assert monitor.timeout_seconds == 10
    assert monitor.expected_status_codes == "200-299"
    assert monitor.max_redirects == 5
    assert monitor.retry_count == 2
    assert monitor.retry_delay_seconds == 5
    assert monitor.escalation_after_minutes is None
    assert monitor.is_active is True
    assert monitor.config_version == 1
    assert monitor.current_status == Monitor.Status.UNKNOWN
    assert monitor.last_checked_at is None
    for timestamp in (monitor.created_at, monitor.updated_at, monitor.next_check_at):
        assert timezone.is_aware(timestamp)
        assert timestamp.utcoffset().total_seconds() == 0


def test_monitor_creation(owner):
    monitor = Monitor(owner=owner, name="Health", url=PUBLIC_URL)
    monitor.full_clean()
    monitor.save()
    monitor.refresh_from_db()
    assert_defaults(monitor, owner)
    assert not admin.site.is_registered(Monitor)


def test_sql_insert_uses_database_defaults(owner):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO monitors (owner_id, name, url) VALUES (%s, %s, %s) RETURNING id",
            [owner.pk, "Health", PUBLIC_URL],
        )
        monitor = Monitor.objects.get(pk=cursor.fetchone()[0])
    assert_defaults(monitor, owner)
    assert monitor.created_at == monitor.updated_at == monitor.next_check_at


@pytest.mark.parametrize("use_sql", [True, False])
def test_owner_cascade(owner, django_user_model, use_sql):
    other = django_user_model.objects.create_user(email="other@example.invalid")
    Monitor.objects.create(owner=owner, name="First", url=PUBLIC_URL)
    survivor = Monitor.objects.create(owner=other, name="Second", url=PUBLIC_URL)
    if use_sql:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM users WHERE id = %s", [owner.pk])
    else:
        owner.delete()
    assert list(Monitor.objects.all()) == [survivor]


@pytest.mark.parametrize("owner_id", [None, -1])
def test_sql_requires_existing_owner(owner_id):
    with pytest.raises(IntegrityError), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO monitors (owner_id, name, url) VALUES (%s, %s, %s)",
                [owner_id, "Health", PUBLIC_URL],
            )


@pytest.mark.parametrize(
    "field,value,constraint",
    [
        ("http_method", "POST", "chk_monitor_method"),
        ("interval_minutes", 2, "chk_monitor_interval"),
        ("timeout_seconds", 0, "chk_monitor_timeout_seconds"),
        ("timeout_seconds", 31, "chk_monitor_timeout_seconds"),
        ("max_redirects", -1, "chk_monitor_max_redirects"),
        ("max_redirects", 11, "chk_monitor_max_redirects"),
        ("retry_count", -1, "chk_monitor_retry_count"),
        ("retry_count", 6, "chk_monitor_retry_count"),
        ("retry_delay_seconds", 0, "chk_monitor_retry_delay_seconds"),
        ("retry_delay_seconds", 61, "chk_monitor_retry_delay_seconds"),
        ("current_status", "PAUSED", "chk_monitor_status"),
    ],
)
def test_database_rejects_invalid_update(owner, field, value, constraint):
    monitor = Monitor.objects.create(owner=owner, name="Health", url=PUBLIC_URL)
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        database_writes().filter(pk=monitor.pk).update(**{field: value})
    assert error.value.__cause__.diag.constraint_name == constraint


@pytest.mark.parametrize("field,length", [("name", 121), ("expected_status_codes", 101)])
def test_database_enforces_lengths(owner, field, length):
    monitor = Monitor.objects.create(owner=owner, name="Health", url=PUBLIC_URL)
    with pytest.raises(DataError), transaction.atomic():
        database_writes().filter(pk=monitor.pk).update(**{field: "x" * length})


@pytest.mark.parametrize(
    "interval,timeout,retries,delay,seconds,valid",
    [
        (5, 10, 2, 5, 70, True),
        (1, 10, 1, 5, 55, True),
        (1, 10, 2, 5, 70, False),
        (1, 5, 2, 5, 55, True),
        (1, 10, 1, 10, 60, True),
        (1, 10, 1, 11, 61, False),
        (1, 30, 0, 60, 60, True),
        (1, 1, 0, 1, 31, True),
        (10, 30, 5, 60, 510, True),
        (5, 30, 5, 60, 510, False),
    ],
)
def test_budget_across_application_and_postgres(
    owner, interval, timeout, retries, delay, seconds, valid,
):
    monitor = Monitor(
        owner=owner, name="Health", url=PUBLIC_URL,
        interval_minutes=interval, timeout_seconds=timeout,
        retry_count=retries, retry_delay_seconds=delay,
    )
    assert required_budget(timeout, retries, delay) == seconds
    if valid:
        monitor.full_clean()
        database_writes().bulk_create([monitor])
        assert Monitor.objects.filter(pk=monitor.pk).exists()
    else:
        with pytest.raises(ValidationError, match=f"require {seconds}s"):
            monitor.clean()
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            database_writes().bulk_create([monitor])
        assert error.value.__cause__.diag.constraint_name == "chk_budget_fits_interval"


def test_creation_checks_all_dns_answers_before_insert(owner, monkeypatch):
    monkeypatch.setattr(
        "monitors.ssrf.resolve_addresses", lambda host, lifetime: ["8.8.8.8", "::1"],
    )
    with pytest.raises(ValidationError) as error:
        Monitor.objects.create(owner=owner, name="Health", url="https://api.example")
    assert "url" in error.value.message_dict
    assert not Monitor.objects.exists()


@pytest.mark.parametrize("status", ["UP", "DOWN"])
def test_status_updates_do_not_repeat_creation_dns(owner, status, monkeypatch):
    monkeypatch.setattr("monitors.ssrf.resolve_addresses", lambda *_: ["8.8.8.8"])
    monitor = Monitor.objects.create(owner=owner, name="Health", url="https://api.example")
    monkeypatch.setattr("monitors.ssrf.resolve_addresses", lambda *_: pytest.fail("DNS repeated"))
    monitor.current_status = status
    monitor.save(update_fields=["current_status"])
    monitor.refresh_from_db()
    assert monitor.current_status == status
