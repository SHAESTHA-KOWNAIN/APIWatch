from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from checks.models import CheckAttempt
from incidents.models import Incident
from .models import HourlyRollup
from .tests import AS_OF, HOUR, MINUTE, monitor, owner as owner, run

pytestmark = pytest.mark.django_db


@pytest.fixture
def api(owner, monkeypatch):
    monkeypatch.setattr("analytics.views.timezone.now", lambda: AS_OF)
    client = APIClient()
    client.force_login(owner)
    return client


@pytest.mark.parametrize("window", [None, "24h", "7d", "30d", "90d"])
def test_metrics(api, owner, window):
    target = monitor(owner, HOUR)
    run(target, HOUR, "UP", seconds=600, latency=120)
    run(target, HOUR + 10 * MINUTE, "DOWN", latency=999)
    run(target, HOUR + 11 * MINUTE, "ABORTED")
    run(target, HOUR + 12 * MINUTE, "UP", latency=180)
    run(target, AS_OF, "UP", latency=999)
    response = api.get(
        f"/api/monitors/{target.pk}/metrics/", {"range": window} if window else {}
    )
    assert response.status_code == 200
    result = response.json()
    assert set(result) == {
        "range",
        "start",
        "as_of",
        "uptime_pct",
        "coverage_pct",
        "granularity",
        "response_time_series",
    }
    assert result["range"] == (window or "24h")
    assert (result["uptime_pct"], result["coverage_pct"]) == (66.667, 60)
    series = result["response_time_series"]
    if result["granularity"] == "hour":
        assert (
            len(series) == 1
            and series[0]["partial"]
            and series[0]["p95_response_ms"] == 177
        )
    else:
        assert [point["response_time_ms"] for point in series] == [120, 180]
        assert series[0]["at"] < series[1]["at"]


def test_missing_data_and_long_boundaries(api, owner):
    target = monitor(owner, HOUR - timedelta(hours=3), is_active=False)
    endpoint = f"/api/monitors/{target.pk}/metrics/"
    before = api.get(endpoint).json()
    assert before["uptime_pct"] is None and before["coverage_pct"] == 0
    assert api.get(endpoint, {"range": "1h"}).status_code == 400
    HourlyRollup.objects.create(
        monitor=target,
        bucket_start=HOUR - timedelta(hours=2),
        total_runs=2,
        successful_runs=1,
        covered_seconds=120,
        avg_response_ms=17,
    )
    run(target, HOUR, "UP")
    assert (
        api.get(endpoint).json()["response_time_series"][0]["response_time_ms"] is None
    )
    result = api.get(endpoint, {"range": "90d"}).json()
    assert result["uptime_pct"] == 66.667
    series = result["response_time_series"]
    assert len(series) == 4 and series[0]["avg_response_ms"] is None
    assert series[1]["avg_response_ms"] == 17 and not series[1]["partial"]
    assert series[-1]["avg_response_ms"] is None and series[-1]["partial"]
    born_now = monitor(owner, AS_OF)
    empty = api.get(f"/api/monitors/{born_now.pk}/metrics/").json()
    assert empty["coverage_pct"] is empty["uptime_pct"] is None


@pytest.mark.parametrize("suffix", ["metrics", "runs"])
def test_auth_and_identical_lookup(api, django_user_model, suffix):
    foreign = monitor(
        django_user_model.objects.create_user(email="foreign@example.invalid")
    )
    scope = f"/api/monitors/{foreign.pk}/{suffix}/"
    assert APIClient().get(scope).status_code == 403
    a, b = api.get(scope), api.get(f"/api/monitors/999999/{suffix}/")
    assert a.status_code == b.status_code == 404 and a.json() == b.json()


def test_recent_runs_bounded_and_safe(api, owner):
    target = monitor(owner)
    rows = [run(target, HOUR + i * MINUTE, "QUEUED") for i in range(52)]
    for number, outcome in [(2, "IN_PROGRESS"), (1, "ABANDONED")]:
        CheckAttempt.objects.create(
            check_run=rows[-1],
            attempt_number=number,
            claim_number=1,
            outcome=outcome,
            finished_at=AS_OF if number == 1 else None,
            error_type="WORKER_LOST" if number == 1 else "private",
            error_message="private",
        )
    with CaptureQueriesContext(connection) as queries:
        response = api.get(f"/api/monitors/{target.pk}/runs/")
    assert len(queries) <= 5
    data = response.json()
    assert [r["id"] for r in data] == [r.pk for r in rows[2:][::-1]]
    assert data[0]["status"] == "QUEUED"
    assert set(data[0]) == {
        "id",
        "scheduled_for",
        "queued_at",
        "started_at",
        "finished_at",
        "status",
        "status_code",
        "response_time_ms",
        "error_type",
        "abort_reason",
        "slot_seconds",
        "attempts",
    }
    attempts = data[0]["attempts"]
    assert [a["outcome"] for a in attempts] == ["ABANDONED", "IN_PROGRESS"]
    assert set(attempts[0]) == {
        "attempt_number",
        "claim_number",
        "started_at",
        "finished_at",
        "outcome",
        "status_code",
        "response_time_ms",
        "error_type",
    }
    assert (
        attempts[1]["error_type"] is None and "private" not in response.content.decode()
    )


def test_dashboard_state_boundaries(api, owner, django_user_model):
    url = "/api/dashboard/summary"
    assert api.get(url).json()["total_monitors"] == 0
    monitor(owner)
    boundary = AS_OF - 15 * MINUTE
    monitor(owner, current_status="UP", last_checked_at=boundary)
    monitor(
        owner,
        current_status="DOWN",
        last_checked_at=boundary + timedelta(microseconds=1),
    )
    monitor(
        owner, current_status="UP", last_checked_at=boundary - timedelta(microseconds=1)
    )
    monitor(owner, current_status="UP", last_checked_at=None)
    monitor(
        owner,
        interval_minutes=10,
        current_status="UP",
        last_checked_at=boundary - MINUTE,
    )
    paused = monitor(owner, is_active=False, current_status="DOWN")
    Incident.objects.create(
        monitor=paused, started_at=boundary, last_failure_at=boundary
    )
    monitor(django_user_model.objects.create_user(email="foreign@example.invalid"))
    with CaptureQueriesContext(connection) as queries:
        result = api.get(url).json()
    assert len(queries) <= 4
    assert {
        key: result[key]
        for key in (
            "total_monitors",
            "pending",
            "operational",
            "down",
            "paused",
            "unverified",
            "open_incidents",
        )
    } == {
        "total_monitors": 7,
        "pending": 1,
        "operational": 2,
        "down": 1,
        "paused": 1,
        "unverified": 2,
        "open_incidents": 1,
    }


def test_dashboard_auth_and_foreign_incidents(api, django_user_model):
    endpoint = "/api/dashboard/summary"
    assert APIClient().get(endpoint).status_code == 403
    other = monitor(
        django_user_model.objects.create_user(email="isolated@example.invalid")
    )
    Incident.objects.create(monitor=other, started_at=HOUR, last_failure_at=HOUR)
    result = api.get(endpoint).json()
    assert result["open_incidents"] == result["total_monitors"] == 0


def test_raw_empty_and_ordered_terminal_history(api, owner):
    target = monitor(owner)
    url = f"/api/monitors/{target.pk}/"
    assert api.get(url + "runs/").json() == []
    assert api.get(url + "metrics/").json()["response_time_series"] == []
    for n, state in enumerate(("ABORTED", "RUNNING", "DOWN")):
        run(target, HOUR + n * MINUTE, state)
    aborted, running, failed = reversed(api.get(url + "runs/").json())
    assert aborted["abort_reason"] == "WORKER_LOST"
    assert running["status"] == "RUNNING" and running["finished_at"] is None
    assert failed["status"] == "DOWN"
    assert api.get(url + "metrics/").json()["response_time_series"] == []
