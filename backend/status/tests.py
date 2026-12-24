from concurrent.futures import ThreadPoolExecutor
from queue import Queue

import pytest
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from analytics.tests import (
    AS_OF,
    HOUR,
    MINUTE,
    independent,
    monitor,
    owner as owner,
    run,
    wait_blocked,
)
from incidents.models import Incident
from monitors.services import delete_monitor
from .models import StatusPage, StatusPageMonitor
from .views import save_page

pytestmark = pytest.mark.django_db(transaction=True)
ROOT = "/api/status-pages/"
PUBLIC = "/api/public/status/store"
DATA = {"title": "Store", "slug": "Store", "monitor_ids": []}


@pytest.fixture
def client(owner):
    api = APIClient()
    api.force_login(owner)
    return api


@pytest.fixture
def other(django_user_model):
    return django_user_model.objects.create_user(email="other@example.invalid")


def test_native_schema_and_cascades(owner):
    target = monitor(owner)
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT relname, contype, confdeltype, pg_get_constraintdef(c.oid)
            FROM pg_constraint c JOIN pg_class t ON c.conrelid=t.oid
            WHERE relname IN ('status_pages','status_page_monitors')
            AND contype IN ('p','f','u')
        """)
        constraints = cursor.fetchall()
        assert len(constraints) == 6
        assert (
            sum(kind == "f" and action == "c" for _, kind, action, _ in constraints)
            == 3
        )
        assert sorted(
            definition for _, kind, _, definition in constraints if kind in ("p", "u")
        ) == [
            "PRIMARY KEY (id)",
            "PRIMARY KEY (status_page_id, monitor_id)",
            "UNIQUE (slug)",
        ]
        cursor.execute("""
            SELECT table_name, column_name, data_type, character_maximum_length, is_nullable
            FROM information_schema.columns WHERE table_schema=current_schema()
            AND table_name IN ('status_pages','status_page_monitors')
        """)
        assert {
            (table, col): (kind, size, nullable)
            for table, col, kind, size, nullable in cursor
        } == {
            ("status_pages", "id"): ("bigint", None, "NO"),
            ("status_pages", "owner_id"): ("bigint", None, "NO"),
            ("status_pages", "slug"): ("character varying", 64, "NO"),
            ("status_pages", "title"): ("character varying", 120, "NO"),
            ("status_pages", "is_public"): ("boolean", None, "NO"),
            ("status_pages", "created_at"): ("timestamp with time zone", None, "NO"),
            ("status_page_monitors", "status_page_id"): ("bigint", None, "NO"),
            ("status_page_monitors", "monitor_id"): ("bigint", None, "NO"),
            ("status_page_monitors", "display_name"): ("character varying", 120, "YES"),
            ("status_page_monitors", "sort_order"): ("smallint", None, "NO"),
        }
        cursor.execute(
            "SELECT count(*) FROM pg_indexes WHERE tablename IN ('status_pages', 'status_page_monitors')"
        )
        assert cursor.fetchone() == (3,)
        cursor.execute(
            "INSERT INTO status_pages(owner_id,title,slug) VALUES (%s,'Store','store') RETURNING id,is_public,created_at",
            [owner.pk],
        )
        pk, published, created = cursor.fetchone()
        assert published and created
        cursor.execute(
            "INSERT INTO status_page_monitors(status_page_id,monitor_id) VALUES (%s,%s) RETURNING display_name,sort_order",
            [pk, target.pk],
        )
        assert cursor.fetchone() == (None, 0)
        cursor.execute("DELETE FROM monitors WHERE id=%s", [target.pk])
        assert not StatusPageMonitor.objects.exists()
        StatusPageMonitor.objects.create(status_page_id=pk, monitor=monitor(owner))
        cursor.execute("DELETE FROM status_pages WHERE id=%s", [pk])
        assert not StatusPageMonitor.objects.exists()
        StatusPage.objects.create(owner=owner, title="Account", slug="account")
        cursor.execute("DELETE FROM users WHERE id=%s", [owner.pk])
        assert not StatusPage.objects.exists()


def test_migration_roundtrip():
    assert connection.settings_dict["NAME"].startswith("test_")
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("status", None)])
        assert not {"status_pages", "status_page_monitors"}.intersection(
            connection.introspection.table_names()
        )
    finally:
        MigrationExecutor(connection).migrate(leaves)
    assert {"status_pages", "status_page_monitors"} <= set(
        connection.introspection.table_names()
    )


def test_session_csrf_and_ownership(client, owner, other):
    foreign = StatusPage.objects.create(owner=other, slug="foreign", title="Foreign")
    assert client.get(ROOT).json() == []
    for pk in (foreign.pk, 999999):
        result = client.patch(f"{ROOT}{pk}/", {"title": "Changed"}, format="json")
        assert result.status_code == 404 and result.json() == {"detail": "Not found."}
    assert APIClient().get(ROOT).status_code == 403
    assert APIClient().post(ROOT, DATA, format="json").status_code == 403
    protected = APIClient(enforce_csrf_checks=True)
    protected.force_login(owner)
    assert protected.post(ROOT, DATA, format="json").status_code == 403
    token = protected.get("/api/auth/csrf").json()["csrfToken"]
    assert (
        protected.post(ROOT, DATA, format="json", HTTP_X_CSRFTOKEN=token).status_code
        == 201
    )
    pk = StatusPage.objects.get(owner=owner).pk
    assert (
        protected.patch(f"{ROOT}{pk}/", {"is_public": True}, format="json").status_code
        == 403
    )
    assert client.delete(f"{ROOT}{pk}/").status_code == 405


@pytest.mark.parametrize(
    "fields",
    [
        {"slug": "bad slug"},
        {"slug": "a" * 65},
        {"monitor_ids": None},
        {"monitor_ids": [True]},
        {"monitor_ids": [1, 1]},
        {"owner": 1},
        {"is_public": "yes"},
        {"title": ""},
    ],
)
def test_invalid_creation(client, fields):
    assert client.post(ROOT, DATA | fields, format="json").status_code == 400
    assert not StatusPage.objects.exists()


def test_management_is_atomic_and_private(client, owner, other):
    target, second, foreign = monitor(owner), monitor(owner), monitor(other)
    payload = DATA | {"monitor_ids": [second.pk, target.pk]}
    assert (
        client.post(
            ROOT, {"title": "Store", "slug": "store"}, format="json"
        ).status_code
        == 400
    )
    result = client.post(ROOT, payload, format="json")
    assert result.status_code == 201
    page = result.json()
    assert page["slug"] == "store" and page["is_public"] is False
    assert page["monitor_ids"] == [second.pk, target.pk]
    path = f"{ROOT}{page['id']}/"
    assert client.post(ROOT, DATA, format="json").status_code == 400
    errors = []
    for pk in [foreign.pk, 999999]:
        invalid = payload | {
            "monitor_ids": [second.pk, pk],
            "title": "Overwrite",
            "is_public": True,
        }
        for response in [
            client.post(ROOT, invalid | {"slug": "unused"}, format="json"),
            client.patch(path, invalid, format="json"),
        ]:
            assert response.status_code == 400
            errors.append(response.json())
    assert all(error == errors[0] for error in errors)
    assert client.get(ROOT).json() == [page]
    assert client.patch(path, {"title": "Updated"}, format="json").json()[
        "monitor_ids"
    ] == [second.pk, target.pk]
    assert (
        client.patch(path, {"monitor_ids": []}, format="json").json()["monitor_ids"]
        == []
    )


def test_public_allowlist_and_visibility(owner, other, client, monkeypatch):
    monkeypatch.setattr("status.views.timezone.now", lambda: AS_OF)
    target = monitor(owner, HOUR, is_active=False, current_status="DOWN")
    run(target, HOUR, "UP", seconds=600, latency=120)
    run(target, HOUR + 10 * MINUTE, "DOWN", latency=888)
    run(target, HOUR + 12 * MINUTE, "UP", latency=180)
    Incident.objects.create(
        monitor=target,
        started_at=HOUR,
        last_failure_at=HOUR,
        cause="https://secret.invalid/?private",
    )
    monitor(owner)
    page = client.post(ROOT, DATA | {"monitor_ids": [target.pk]}, format="json").json()
    anonymous = APIClient()
    missing = anonymous.get(PUBLIC + "x")
    assert missing.status_code == 404
    private = anonymous.get(PUBLIC)
    assert private.status_code == 404 and private.json() == missing.json()
    path = f"{ROOT}{page['id']}/"
    assert client.patch(path, {"is_public": True}, format="json").status_code == 200
    StatusPageMonitor.objects.create(status_page_id=page["id"], monitor=monitor(other))
    assert client.get(ROOT).json()[0]["monitor_ids"] == [target.pk]
    response = anonymous.get(PUBLIC)
    assert "no-store" in response["Cache-Control"]
    assert response.json() == {
        "title": "Store",
        "monitors": [
            {
                "display_name": "Analytics",
                "state": "paused",
                "response_time_ms": 180,
                "uptime_pct": 66.667,
                "coverage_pct": 60.0,
                "incident_category": "outage",
            }
        ],
    }
    assert client.get(PUBLIC).json() == response.json()
    assert client.patch(path, {"is_public": False}, format="json").status_code == 200
    assert anonymous.get(PUBLIC).status_code == 404


def test_concurrent_slug_conflict(owner, other):
    ids = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            StatusPage.objects.create(owner=owner, slug="store", title="Store")

            def create():
                api = APIClient()
                api.force_login(other)
                return api.post(ROOT, DATA, format="json")

            future = pool.submit(independent, ids, create)
            wait_blocked(ids.get(timeout=3))
        response = future.result(timeout=7)
    assert response.status_code == 400 and set(response.json()) == {"slug"}
    assert StatusPage.objects.get().owner_id == owner.pk


def test_concurrent_monitor_deletion(owner):
    target = monitor(owner)
    page = StatusPage.objects.create(owner=owner, title="Previous", slug="store")
    ids = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            delete_monitor(owner=owner, pk=target.pk)

            def edit():
                api = APIClient()
                api.force_login(owner)
                return api.patch(
                    f"{ROOT}{page.pk}/",
                    {"title": "Changed", "monitor_ids": [target.pk]},
                    format="json",
                )

            future = pool.submit(independent, ids, edit)
            wait_blocked(ids.get(timeout=3))
        assert future.result(timeout=7).status_code == 400
    page.refresh_from_db()
    assert page.title == "Previous" and not StatusPageMonitor.objects.exists()


def test_concurrent_edits_replace_selection(owner):
    a, b = monitor(owner), monitor(owner)
    page = StatusPage.objects.create(owner=owner, title="Page", slug="store")
    ids = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            StatusPage.objects.select_for_update().get(pk=page.pk)
            future = pool.submit(
                independent,
                ids,
                lambda: save_page(owner, {"monitor_ids": [b.pk]}, page.pk),
            )
            wait_blocked(ids.get(timeout=3))
            StatusPageMonitor.objects.create(status_page=page, monitor=a)
        assert future.result(timeout=7)["monitor_ids"] == [b.pk]
    assert StatusPageMonitor.objects.get().monitor_id == b.pk


def test_public_labels_and_query_budget(owner, monkeypatch):
    monkeypatch.setattr("status.views.timezone.now", lambda: AS_OF)
    page = StatusPage.objects.create(owner=owner, slug="store", title="Store")
    first = monitor(owner)
    second = monitor(owner, current_status="UP", last_checked_at=AS_OF - 16 * MINUTE)
    alias = "https://user:password@example.invalid/?private=secret"
    StatusPageMonitor.objects.create(
        status_page=page, monitor=first, display_name=alias
    )
    StatusPageMonitor.objects.create(
        status_page=page, monitor=second, display_name="API"
    )
    run(second, HOUR, "DOWN", latency=1200)
    guest = APIClient()
    with CaptureQueriesContext(connection) as queries:
        response = guest.get(PUBLIC)
    assert len(queries) == 3
    assert response.status_code == 200
    a, b = response.json()["monitors"]
    assert a["display_name"] == "Monitor" and a["state"] == "pending"
    assert a["uptime_pct"] is None and a["coverage_pct"] == 0
    assert b["display_name"] == "API" and b["state"] == "unverified"
    assert b["uptime_pct"] == 0 and b["response_time_ms"] is None
    assert "secret" not in response.content.decode()


def test_patch_slug_conflict_preserves_order_and_publication(owner, other, client):
    a, b = monitor(owner), monitor(owner)
    page = client.post(ROOT, DATA | {"monitor_ids": [a.pk, b.pk]}, format="json").json()
    StatusPage.objects.create(owner=other, slug="taken", title="Other")
    path = f"{ROOT}{page['id']}/"
    result = client.patch(
        path, {"slug": "TAKEN", "is_public": True, "monitor_ids": [b.pk]}, format="json"
    )
    assert result.status_code == 400 and set(result.json()) == {"slug"}
    assert client.get(ROOT).json() == [page]
    assert client.patch(path, {"monitor_ids": [b.pk, a.pk]}, format="json").json()[
        "monitor_ids"
    ] == [b.pk, a.pk]


def test_public_visibility_and_account_filter_after_delete(client, owner):
    target = monitor(owner)
    page = client.post(
        ROOT, DATA | {"monitor_ids": [target.pk], "is_public": True}, format="json"
    ).json()
    assert len(APIClient().get(PUBLIC).json()["monitors"]) == 1
    assert client.delete(f"/api/monitors/{target.pk}/").status_code == 204
    assert APIClient().get(PUBLIC).json() == {"title": "Store", "monitors": []}
    assert client.get(ROOT).json() == [page | {"monitor_ids": []}]
