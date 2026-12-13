from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from .models import Monitor
from .services import delete_monitor


pytestmark = pytest.mark.django_db
ROOT = "/api/monitors/"
DATA = {"name": "Health", "url": "https://8.8.8.8/health"}
DETAIL = [
    ("get", "{}/"), ("patch", "{}/"), ("delete", "{}/"),
    ("post", "{}/pause"), ("post", "{}/resume"),
]
ENDPOINTS = [("get", ""), ("post", ""), *DETAIL]


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    resolver = Mock(return_value=["8.8.8.8"])
    monkeypatch.setattr("monitors.ssrf.resolve_addresses", resolver)
    return resolver


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(email="a@example.invalid")


@pytest.fixture
def monitor(owner):
    return Monitor.objects.create(owner=owner, **DATA)


@pytest.fixture
def other(django_user_model):
    user = django_user_model.objects.create_user(email="b@example.invalid")
    return Monitor.objects.create(owner=user, **DATA)


@pytest.fixture
def client(owner):
    session = APIClient(enforce_csrf_checks=True)
    session.force_login(owner)
    token = session.get("/api/auth/csrf").json()["csrfToken"]
    session.credentials(HTTP_X_CSRFTOKEN=token)
    return session


def send(client, method, suffix, pk):
    url = ROOT + suffix.format(pk)
    if method in ("get", "delete"):
        return getattr(client, method)(url)
    data = {} if suffix.endswith(("pause", "resume")) else DATA
    return getattr(client, method)(url, data, format="json")


@pytest.mark.parametrize("method,suffix", ENDPOINTS)
def test_anonymous_denied(method, suffix, monitor):
    assert send(APIClient(enforce_csrf_checks=True), method, suffix, monitor.pk).status_code == 403


@pytest.mark.parametrize("method,suffix", [pair for pair in ENDPOINTS if pair[0] != "get"])
@pytest.mark.parametrize("headers", [{}, {"HTTP_X_CSRFTOKEN": "x" * 64}])
def test_csrf_required(client, monitor, method, suffix, headers):
    client.credentials(**headers)
    assert send(client, method, suffix, monitor.pk).status_code == 403


@pytest.mark.parametrize("method,suffix", DETAIL)
def test_foreign_monitor_indistinguishable(client, other, method, suffix):
    before = Monitor.objects.values().get(pk=other.pk)
    foreign = send(client, method, suffix, other.pk)
    missing = send(client, method, suffix, other.pk + 100)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.content == missing.content
    assert Monitor.objects.values().get(pk=other.pk) == before


def test_creation_detail_and_order(client, owner, monitor, other):
    start = timezone.now()
    response = client.post(ROOT, DATA, format="json")
    assert response.status_code == 201
    data = response.json()
    created = Monitor.objects.get(pk=data["id"])
    assert created.owner == owner
    assert start <= created.next_check_at <= timezone.now()
    assert data["config_version"] == 1 and data["current_status"] == "UNKNOWN"
    assert data["http_method"] == "GET" and data["is_active"]
    assert data["expected_status_codes"] == "200-299" and data["interval_minutes"] == 5
    assert "owner" not in data and "escalation_after_minutes" not in data
    assert client.get(f"{ROOT}{created.pk}/").json() == data
    assert [m["id"] for m in client.get(ROOT).json()] == [monitor.pk, created.pk]
    assert client.put(f"{ROOT}{created.pk}/", DATA, format="json").status_code == 405
    assert client.post(f"{ROOT}{created.pk}/pause/").status_code == 404


@pytest.mark.parametrize("field", [
    "owner", "owner_id", "user_id", "id", "config_version", "is_active", "current_status",
    "last_checked_at", "next_check_at", "created_at", "updated_at", "escalation_after_minutes",
])
def test_managed_fields_rejected(client, monitor, other, field):
    before = list(Monitor.objects.order_by("id").values())
    payload = DATA | {field: other.owner_id}
    assert client.post(ROOT, payload, format="json").status_code == 400
    assert client.patch(f"{ROOT}{monitor.pk}/", payload, format="json").status_code == 400
    assert list(Monitor.objects.order_by("id").values()) == before


@pytest.mark.parametrize("changes,key", [
    ({"name": " "}, "name"), ({"name": "a" * 121}, "name"),
    ({"http_method": "POST"}, "non_field_errors"), ({"url": "ftp://example.org"}, "url"),
    ({"timeout_seconds": 31}, "timeout_seconds"), ({"interval_minutes": 4}, "interval_minutes"),
    ({"retry_delay_seconds": 0}, "retry_delay_seconds"), ({"retry_count": 6}, "retry_count"),
    ({"max_redirects": 11}, "max_redirects"), ({"expected_status_codes": "204 "}, "expected_status_codes"),
    ({"expected_status_codes": "2xx"}, "expected_status_codes"),
    ({"interval_minutes": 1}, "non_field_errors"), ({"url": "http://127.0.0.1"}, "url"),
])
def test_invalid_create_and_patch(client, monitor, changes, key):
    before = Monitor.objects.values().get()
    response = client.post(ROOT, DATA | changes, format="json")
    assert response.status_code == 400 and key in response.json()
    response = client.patch(f"{ROOT}{monitor.pk}/", {"name": "New"} | changes, format="json")
    assert response.status_code == 400 and key in response.json()
    assert Monitor.objects.values().get() == before


def test_required_and_budget(client, monitor):
    assert set(client.post(ROOT, {}, format="json").json()) == {"name", "url"}
    url = f"{ROOT}{monitor.pk}/"
    exact = {"interval_minutes": 1, "retry_count": 1, "retry_delay_seconds": 10}
    assert client.patch(url, exact, format="json").status_code == 200
    before = Monitor.objects.values().get()
    response = client.patch(url, {"retry_delay_seconds": 11}, format="json")
    assert response.status_code == 400
    message = response.json()["non_field_errors"][0]
    assert "61s" in message and "60s" in message and "Maximums" in message
    assert Monitor.objects.values().get() == before


@pytest.mark.parametrize("body", [
    '{', 'null', '[]', '"text"', 'false', '{"url":null}', '{"name":[]}',
    '{"timeout_seconds":"12"}', '{"timeout_seconds":12.0}', '{"retry_count":true}',
])
def test_bad_write_body(client, monitor, body):
    before = Monitor.objects.values().get()
    assert client.post(ROOT, body, content_type="application/json").status_code == 400
    response = client.patch(f"{ROOT}{monitor.pk}/", body, content_type="application/json")
    assert response.status_code == 400
    assert Monitor.objects.values().get() == before


@pytest.mark.parametrize("value", ["12", 12.0, False, None, [], {}])
def test_create_rejects_non_integer(client, value):
    response = client.post(ROOT, DATA | {"timeout_seconds": value}, format="json")
    assert response.status_code == 400 and "timeout_seconds" in response.json()
    assert not Monitor.objects.exists()


@pytest.mark.parametrize("action", ["pause", "resume", "delete"])
@pytest.mark.parametrize("body", ['{', 'null', '[]', '{"is_active":true}'])
def test_bodyless_actions_reject_bad_input(client, monitor, action, body):
    before = Monitor.objects.values().get()
    path = f"{ROOT}{monitor.pk}/"
    if action == "delete":
        response = client.delete(path, body, content_type="application/json")
    else:
        response = client.post(path + action, body, content_type="application/json")
    assert response.status_code == 400
    assert Monitor.objects.values().get() == before


@pytest.mark.django_db(transaction=True)
def test_delete_during_dns_returns_not_found(client, owner, monitor, dns):
    def delete():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SET statement_timeout = '5s'")
            delete_monitor(owner=owner, pk=monitor.pk)
        finally:
            connections.close_all()

    def resolve(host, lifetime):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(delete).result(timeout=8)
        return ["8.8.8.8"]

    dns.side_effect = resolve
    path = f"{ROOT}{monitor.pk}/"
    response = client.patch(path, {"url": "https://api.example"}, format="json")
    assert response.status_code == 404
    assert response.content == client.get(path).content
    assert not Monitor.objects.exists()


@pytest.mark.parametrize("failure", [TimeoutError(), OSError(), ["8.8.8.8", "::1"], []])
def test_dns_failures_private_and_atomic(client, monitor, dns, failure, caplog):
    if isinstance(failure, list):
        dns.return_value = failure
    else:
        dns.side_effect = failure
    before = Monitor.objects.values().get()
    payload = DATA | {"url": "https://api.example/path?token=private-value"}
    for response in (client.post(ROOT, payload, format="json"),
                     client.patch(f"{ROOT}{monitor.pk}/", payload, format="json")):
        assert response.status_code == 400 and "url" in response.json()
        assert b"private-value" not in response.content
    assert "private-value" not in caplog.text
    assert Monitor.objects.values().get() == before


@pytest.mark.parametrize("changes", [
    {"url": "https://api.example"}, {"timeout_seconds": 11}, {"retry_count": 3},
    {"retry_delay_seconds": 6}, {"max_redirects": 2}, {"expected_status_codes": "204"},
    {"retry_count": 1, "timeout_seconds": 8, "expected_status_codes": "200-204"},
])
def test_version_once_and_noop(client, monitor, changes):
    later = timezone.now() + timedelta(hours=1)
    Monitor.objects.update(next_check_at=later, current_status="DOWN", last_checked_at=monitor.created_at)
    path = f"{ROOT}{monitor.pk}/"
    start = timezone.now()
    response = client.patch(path, changes, format="json")
    assert response.status_code == 200 and response.json()["config_version"] == 2
    monitor.refresh_from_db()
    assert all(getattr(monitor, key) == value for key, value in changes.items())
    assert start <= monitor.next_check_at <= timezone.now()
    assert monitor.current_status == "DOWN" and monitor.last_checked_at == monitor.created_at
    assert client.patch(path, changes, format="json").json() == response.json()


def test_metadata_and_actions(client, other, dns):
    data = client.post(ROOT, DATA | {"url": "https://api.example"}, format="json").json()
    dns.assert_called_once()
    dns.reset_mock()
    path = f"{ROOT}{data['id']}/"
    scheduled = timezone.now() + timedelta(hours=1)
    Monitor.objects.filter(pk=data["id"]).update(
        current_status="DOWN", last_checked_at=scheduled - timedelta(days=1), next_check_at=scheduled,
    )
    before = client.get(path).json()
    for patch in ({"name": "New"}, {"interval_minutes": 10}):
        result = client.patch(path, patch, format="json").json()
        assert result["config_version"] == 1 and result["next_check_at"] == before["next_check_at"]
        assert result["updated_at"] != before["updated_at"]
    paused = client.post(path + "pause").json()
    assert not paused["is_active"] and paused["next_check_at"] == before["next_check_at"]
    assert client.post(path + "pause").json() == paused
    start = timezone.now()
    resumed = client.post(path + "resume").json()
    assert resumed["is_active"] and client.post(path + "resume").json() == resumed
    assert start <= Monitor.objects.get(pk=data["id"]).next_check_at <= timezone.now()
    for field in ("config_version", "current_status", "last_checked_at"):
        assert paused[field] == resumed[field] == before[field]
    assert client.delete(path).status_code == 204
    assert client.get(path).status_code == 404
    assert Monitor.objects.get() == other
    dns.assert_not_called()
