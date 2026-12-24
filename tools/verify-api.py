"""Phase 6B HTTP acceptance against a disposable PostgreSQL database."""

import json
import os
import secrets
import subprocess
import sys
from datetime import timedelta
from http.client import HTTPConnection
from http.cookies import SimpleCookie
from pathlib import Path
from threading import Thread
from uuid import uuid4
from wsgiref.simple_server import make_server

import django
import psycopg
from psycopg import sql

from spikes.spike_db import fingerprint

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parents[1] / "backend"))
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
PREFIX = "apiwatch_verify_api_"
django.setup()

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.wsgi import get_wsgi_application
from django.db import connection
from django.utils import timezone

from analytics.services import write_rollups
from checks.models import CheckAttempt, CheckRun
from monitors.models import Monitor
from status.models import StatusPageMonitor


def main():
    db = settings.DATABASES["default"]
    if db["HOST"] not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("Local PostgreSQL required")
    key = PREFIX + uuid4().hex
    with psycopg.connect(
        host=db["HOST"],
        port=db["PORT"],
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        autocommit=True,
    ) as admin:
        before = fingerprint(admin)
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(key))
        )
        try:
            subprocess.run(
                [sys.executable, str(SCRIPT), "trial", key],
                env=dict(
                    os.environ,
                    POSTGRES_DB=key,
                    DJANGO_ALLOWED_HOSTS="127.0.0.1",
                    DJANGO_DEBUG="True",
                ),
                check=True,
                timeout=120,
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(key)))
            assert admin.execute(
                "SELECT count(*) FROM pg_database WHERE datname=%s", [key]
            ).fetchone() == (0,)
            assert fingerprint(admin) == before
            print(
                "PASS disposable database removed and development fingerprint matched"
            )


class Session:
    def __init__(self, port):
        self.port = port
        self.cookies = SimpleCookie()
        self.csrf = None

    def request(self, method, path, expected=200, payload=None):
        headers = {
            "Accept": "application/json",
            "Cookie": self.cookies.output(header="", sep="; ").strip(),
        }
        if self.csrf:
            headers["X-CSRFToken"] = self.csrf
        if payload is not None:
            headers["Content-Type"] = "application/json"
        client = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            client.request(
                method,
                "/api/" + path,
                body=json.dumps(payload) if payload is not None else None,
                headers=headers,
            )
            response = client.getresponse()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    self.cookies.load(value)
            body = response.read()
            if response.status != expected:
                raise AssertionError(
                    f"{method} {path} expected {expected}, observed {response.status}"
                )
            return json.loads(body) if body else None
        finally:
            client.close()

    def login(self, user, password):
        self.csrf = self.request("GET", "auth/csrf")["csrfToken"]
        response = self.request(
            "POST", "auth/login", 200, {"email": user.email, "password": password}
        )
        self.csrf = response["csrfToken"]
        assert self.request("GET", "auth/me")["id"] == user.pk


def verify(port):
    accounts = []
    for label in ["alice", "bob"]:
        password = secrets.token_urlsafe(32)
        user = get_user_model().objects.create_user(
            email=label + "@example.invalid", password=password
        )
        session = Session(port)
        session.login(user, password)
        accounts.append((user, session))
    (owner, alice), (other, bob) = accounts
    guest = Session(port)
    print("PASS two independent authenticated sessions and anonymous client")
    end = timezone.now()
    start = end - timedelta(minutes=20)

    def create(user, name, **kwargs):
        return Monitor.objects.create(
            owner=user,
            name=name,
            created_at=start,
            url="https://8.8.8.8/?secret=fixture",
            **kwargs,
        )

    target = create(owner, "Checkout", current_status="UP", last_checked_at=end)
    create(owner, "Pending")
    create(owner, "Paused", is_active=False)
    create(owner, "Unverified", current_status="UP", last_checked_at=start)
    create(owner, "Down", current_status="DOWN", last_checked_at=end)
    foreign = create(other, "Hidden")
    config = {
        "url": target.url,
        "timeout_seconds": 5,
        "retry_count": 2,
        "retry_delay_seconds": 5,
        "expected_status_codes": "200-299",
        "max_redirects": 5,
    }
    for offset, state, slot, latency in [
        (0, "UP", 600, 120),
        (10, "DOWN", 60, 999),
        (12, "UP", 60, 180),
    ]:
        slot_time = start + timedelta(minutes=offset)
        run = CheckRun.objects.create(
            monitor=target,
            scheduled_for=slot_time,
            slot_seconds=slot,
            check_config=config,
            config_version=1,
            status=state,
            response_time_ms=latency,
            finished_at=slot_time + timedelta(seconds=2),
        )
    CheckAttempt.objects.create(
        check_run=run,
        attempt_number=1,
        claim_number=1,
        outcome="ABANDONED",
        finished_at=end,
        error_message="fixture",
    )
    write_rollups()
    root = f"monitors/{target.pk}/"
    for window in ("24h", "7d", "30d", "90d"):
        metrics = alice.request("GET", root + "metrics/?range=" + window)
        assert metrics["uptime_pct"] == 66.667 and 59 < metrics["coverage_pct"] <= 60
        assert metrics["response_time_series"]
        print("PASS", window, metrics["uptime_pct"], metrics["coverage_pct"])
    recent = alice.request("GET", root + "runs/")
    assert len(recent) == 3 and recent[0]["attempts"][0]["outcome"] == "ABANDONED"
    assert "fixture" not in json.dumps(recent)
    summary = alice.request("GET", "dashboard/summary")
    assert summary["total_monitors"] == 5 and all(
        summary[k] == 1
        for k in ("paused", "pending", "down", "unverified", "operational")
    )
    assert bob.request("GET", "dashboard/summary")["total_monitors"] == 1
    for resource in ("metrics/", "runs/"):
        assert bob.request("GET", root + resource, 404) == bob.request(
            "GET", "monitors/999999/" + resource, 404
        )
    print(
        "PASS abandoned attempt, five dashboard states (one each), foreign reads rejected"
    )
    pages = "status-pages/"
    page = alice.request(
        "POST",
        pages,
        201,
        {"slug": "store", "title": "Store", "monitor_ids": [target.pk]},
    )
    path = f"{pages}{page['id']}/"
    public = "public/status/store"
    assert not page["is_public"]
    missing = guest.request("GET", public, 404)
    assert bob.request("GET", pages) == []
    bob.request("PATCH", path, 404, {"title": "Changed"})
    invalid = alice.request(
        "PATCH", path, 400, {"title": "Changed", "monitor_ids": [target.pk, foreign.pk]}
    )
    assert invalid == alice.request("PATCH", path, 400, {"monitor_ids": [999999]})
    assert alice.request("GET", pages) == [page]
    print(
        "PASS explicit private selection, owner isolation, identical 400s and atomic rejection"
    )
    alice.request("PATCH", path, 200, {"is_public": True})
    published = guest.request("GET", public)
    assert set(published) == {"title", "monitors"} and len(published["monitors"]) == 1
    item = published["monitors"][0]
    assert set(item) == {
        "display_name",
        "state",
        "response_time_ms",
        "uptime_pct",
        "coverage_pct",
        "incident_category",
    }
    assert item["display_name"] == "Checkout" and item["state"] == "operational"
    assert (
        item["response_time_ms"] == 180
        and item["uptime_pct"] == 66.667
        and 59 < item["coverage_pct"] <= 60
    )
    assert "fixture" not in json.dumps(published)
    print("PASS public allow-list", published)
    alice.request("PATCH", path, 200, {"is_public": False})
    assert guest.request("GET", public, 404) == missing
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM monitors WHERE id=%s", [target.pk])
    assert not StatusPageMonitor.objects.exists()
    print("PASS immediate unpublish and native monitor cascade")


def trial(key):
    if (
        not key.startswith(PREFIX)
        or connection.settings_dict["NAME"] != key
        or key != os.environ["POSTGRES_DB"]
    ):
        raise RuntimeError("Disposable trial required")
    call_command("migrate", verbosity=0)
    with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            verify(server.server_port)
        finally:
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()
            connection.close()


if __name__ == "__main__":
    if sys.argv[1:] == []:
        main()
    elif len(sys.argv) == 3 and sys.argv[1] == "trial":
        trial(sys.argv[2])
    else:
        raise SystemExit("Unexpected arguments")
