from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from monitors.models import Monitor
from .models import Incident

pytestmark = pytest.mark.django_db
GLOBAL = "/api/incidents/"


def history(pk):
    return f"/api/monitors/{pk}/incidents/"


@pytest.fixture
def account(django_user_model):
    def create(name):
        owner = django_user_model.objects.create_user(email=f"{name}@example.invalid")
        monitor = Monitor.objects.create(
            owner=owner, name=name, url="https://8.8.8.8/?secret=hidden"
        )
        client = APIClient(enforce_csrf_checks=True)
        client.force_login(owner)
        return client, monitor

    return create


def open_incident(monitor, cause="TIMEOUT"):
    now = timezone.now()
    return Incident.objects.create(
        monitor=monitor, started_at=now, last_failure_at=now, cause=cause
    )


@pytest.mark.parametrize("url", [GLOBAL, history(1)])
def test_authenticated_read_only(account, url):
    assert APIClient().get(url).status_code == 403
    client, _ = account("first")
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(url).status_code == 403
    # Authenticated requests with CSRF satisfied still cannot write.
    token = client.get("/api/auth/csrf").json()["csrfToken"]
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(url, HTTP_X_CSRFTOKEN=token).status_code == 405


def test_isolation(account):
    client, monitor = account("first")
    other, foreign = account("second")
    incident = open_incident(foreign)
    assert client.get(GLOBAL).json() == client.get(history(monitor.pk)).json() == []
    missing = client.get(history(999999))
    assert missing.status_code == 404
    for pk in (foreign.pk, 2**63):
        denied = client.get(history(pk))
        assert denied.status_code == 404 and denied.content == missing.content
    assert other.get(GLOBAL).json()[0]["id"] == incident.pk


def test_lifecycle_privacy_and_delete(account):
    client, monitor = account("first")
    incident = open_incident(
        monitor, "Exception at https://user:password@example.invalid/?secret=hidden"
    )
    path = history(monitor.pk)
    response = client.get(path)
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    row = response.json()[0]
    assert set(row) == {
        "id",
        "monitor_id",
        "monitor_name",
        "is_active",
        "status",
        "started_at",
        "ended_at",
        "duration_seconds",
        "cause",
        "last_failure_at",
        "failed_run_count",
    }
    assert row["cause"] is None and row["status"] == "OPEN"
    assert b"hidden" not in response.content and b"password" not in response.content
    incident.status = "RESOLVED"
    incident.ended_at = incident.started_at + timedelta(seconds=4)
    incident.duration_seconds = 4
    incident.failed_run_count = 2
    incident.cause = "HTTP 503"
    incident.save()
    row = client.get(GLOBAL).json()[0]
    assert (
        row["status"] == "RESOLVED"
        and row["duration_seconds"] == 4
        and row["failed_run_count"] == 2
    )
    assert row["cause"] == "HTTP 503"
    monitor.delete()
    assert client.get(path).status_code == 404 and client.get(GLOBAL).json() == []


def test_order_and_query_count(account, django_assert_num_queries):
    client, monitor = account("first")
    other = Monitor.objects.create(owner=monitor.owner, name="other", url=monitor.url)
    now = timezone.now()
    rows = [
        Incident.objects.create(
            monitor=m,
            status="RESOLVED",
            started_at=now - timedelta(seconds=d),
            ended_at=now,
            last_failure_at=now,
            duration_seconds=d,
        )
        for m, d in [(monitor, 1), (other, 1), (monitor, 4)]
    ]
    with django_assert_num_queries(3):
        result = client.get(GLOBAL).json()
    assert [r["id"] for r in result] == [rows[i].pk for i in (1, 0, 2)]
    assert [r["id"] for r in client.get(history(monitor.pk)).json()] == [
        rows[i].pk for i in (0, 2)
    ]
