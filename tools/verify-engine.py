"""Stage 3a only. Run with WSL backend Python and local Compose services."""

import os
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import django
import psycopg
import redis
from psycopg import sql

backend = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(backend))
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
child = len(sys.argv) > 1
if not child:
    key = "apiwatch_verify_" + uuid4().hex
    os.environ.update(
        CELERY_TASK_DEFAULT_QUEUE=key, CELERY_BROKER_URL="redis://127.0.0.1:6379/14"
    )
else:
    key = os.environ["CELERY_TASK_DEFAULT_QUEUE"]
    if not key.startswith("apiwatch_verify_") or os.environ["POSTGRES_DB"] != key:
        raise RuntimeError("Disposable database required")
django.setup()
from django.conf import settings
from django.db import connection
from django.utils import timezone
from config.celery import app
from checks import safe_http, sql as queries
from checks.models import CheckAttempt, CheckRun
from monitors.models import Monitor
from django.contrib.auth import get_user_model

settings.CELERY_BROKER_TRANSPORT_OPTIONS["global_keyprefix"] = key + ":"
app.conf.update(
    worker_enable_remote_control=False,
    broker_transport_options=settings.CELERY_BROKER_TRANSPORT_OPTIONS,
)


class FixtureStream:
    def write(self, buffer, timeout=None):
        if buffer and buffer.startswith(b"GET"):
            assert b"Host: 8.8.8.8" in buffer

    def read(self, max_bytes, timeout=None):
        return b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"

    def get_extra_info(self, info):
        return None

    def close(self):
        pass


def fixture_dial(self, ip, port, *args):
    assert ip == "8.8.8.8" and port == 80
    with connection.cursor() as cursor:
        for name in ("statement_timeout", "lock_timeout"):
            cursor.execute("SHOW " + name)
            assert cursor.fetchone()[0] == "5s"
    print("Validated IP, fixture stream, 5s database timeouts", flush=True)
    return FixtureStream()


def trial():
    from django.core.management import call_command

    assert connection.settings_dict["NAME"] == key
    call_command("migrate", verbosity=0)
    owner = get_user_model().objects.create_user(email="engine@example.invalid")
    for name in ("lost", "scheduled"):
        Monitor.objects.create(owner=owner, name=name, url="http://8.8.8.8/")
        if name == "lost":
            queries.execute(queries.DISPATCH)
            CheckRun.objects.update(queued_at=timezone.now() - timedelta(minutes=2))
    processes = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for mode in ("worker", "beat"):
                processes.append(
                    subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), mode], cwd=tmp
                    )
                )
            end = time.monotonic() + 65
            while time.monotonic() < end:
                assert all(p.poll() is None for p in processes)
                if CheckRun.objects.filter(status="UP", claim_count=1).count() == 2:
                    assert (
                        CheckAttempt.objects.filter(
                            outcome="SUCCESS", status_code=204
                        ).count()
                        == 2
                    )
                    assert (
                        CheckRun.objects.filter(last_enqueued_at__isnull=False).count()
                        == 1
                    )
                    print(
                        "PASS Beat dispatch + swept lost publication, 2 UP, 2 SUCCESS/204",
                        flush=True,
                    )
                    return
                time.sleep(0.5)
            raise TimeoutError("Expected dispatch and sweep within 65s")
        finally:
            for p in reversed(processes):
                if p.poll() is None:
                    p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)


def main():
    db = settings.DATABASES["default"]
    assert db["HOST"] in ("localhost", "127.0.0.1", "::1")
    broker = redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=3)
    broker.ping()
    with psycopg.connect(
        host=db["HOST"],
        port=db["PORT"],
        dbname=db["NAME"],
        user=db["USER"],
        password=db["PASSWORD"],
        autocommit=True,
    ) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(key))
        )
        try:
            subprocess.run(
                [sys.executable, __file__, "trial"],
                env=dict(os.environ, POSTGRES_DB=key),
                check=True,
            )
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(key)))
            for k in broker.scan_iter(match=key + ":*"):
                broker.delete(k)
            print("Removed disposable database and broker namespace")


if not child:
    main()
elif sys.argv[1] == "trial":
    trial()
elif sys.argv[1] == "worker":
    safe_http.SafeBackend._connect_ip = fixture_dial
    app.worker_main(
        [
            "worker",
            "--pool=prefork",
            "--concurrency=1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "-n",
            key + "@%h",
            "-l",
            "INFO",
        ]
    )
elif sys.argv[1] == "beat":
    app.Beat(loglevel="INFO", pidfile=None).run()
