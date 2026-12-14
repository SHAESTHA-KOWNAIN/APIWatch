"""Local connectivity only. Run through manage.py shell from backend/."""

from time import monotonic
from uuid import uuid4

from django.db import connection
from psycopg import connect, sql


def snapshot():
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_database(), (SELECT count(*) FROM users),
                   (SELECT count(*) FROM monitors), (SELECT count(*) FROM django_migrations)
        """)
        return cursor.fetchone()


def check_database():
    if connection.settings_dict["HOST"] not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("This preflight requires a local PostgreSQL server.")
    start = monotonic()
    before = snapshot()
    name = "apiwatch_spike_preflight_" + uuid4().hex
    if name == before[0] or not connection.get_autocommit():
        raise RuntimeError("Expected a distinct disposable database and autocommit.")
    identifier = sql.Identifier(name)
    params = connection.get_connection_params()
    params.update(
        dbname=name,
        connect_timeout=5,
        options="-c statement_timeout=5000 -c lock_timeout=5000",
    )
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier)
        )
        try:
            with connect(**params) as first, connect(**params) as second:
                for db in (first, second):
                    assert db.execute("SELECT current_database()").fetchone()[0] == name
                    assert (
                        db.execute(
                            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
                        ).fetchone()[0]
                        == 0
                    )
                assert first.info.backend_pid != second.info.backend_pid
                print(
                    "Independent PostgreSQL PIDs",
                    first.info.backend_pid,
                    second.info.backend_pid,
                )
        finally:
            cursor.execute(sql.SQL("DROP DATABASE {}").format(identifier))
    assert snapshot() == before
    print(
        "Disposable DB removed. Development user/monitor/migration counts", before[1:]
    )
    print("Elapsed seconds", round(monotonic() - start, 3))


check_database()
