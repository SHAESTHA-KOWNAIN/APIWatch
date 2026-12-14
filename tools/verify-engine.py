"""Stage 3a by default. Use --recovery for Stage 3b. Run with WSL backend Python and local Compose services."""

import os
import json
import signal
from celery import current_task, signals
from spikes.spike_db import fingerprint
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
if sys.argv[1:] == ["--recovery"]:
    os.environ["VERIFY_RECOVERY"] = "1"
    sys.argv.pop()
recovery = os.getenv("VERIFY_RECOVERY") == "1"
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


def record(kind, task):
    if recovery and task.name == "checks.tasks.run_check":
        with open("events", "a") as f:
            print(
                json.dumps(
                    [
                        kind,
                        task.request.id,
                        os.getpid(),
                        bool(task.request.delivery_info.get("redelivered")),
                        timezone.now().isoformat(),
                    ]
                ),
                file=f,
            )


@signals.task_prerun.connect
def started(task, **kwargs):
    record("start", task)


@signals.task_postrun.connect
def done(task, **kwargs):
    record("done", task)


def verify_recovery(worker, tmp, owner):
    path = Path(tmp) / "events"

    def events(kind):
        if not path.exists():
            return []
        return [
            row
            for line in path.read_bytes().splitlines(keepends=True)
            if line.endswith(b"\n") and (row := json.loads(line))[0] == kind
        ]

    def wait(predicate, limit):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            assert worker.poll() is None
            if predicate():
                return
            time.sleep(0.1)
        raise TimeoutError(str(events("start")))

    wait(lambda: events("blocked"), 40)
    run = CheckRun.objects.get()
    old = run.lease_token
    assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"
    assert run.claim_count == 1 and run.lease_expires_at - run.started_at == timedelta(
        seconds=31
    )
    _, task_id, pid, _, _ = events("blocked")[0]
    fd = os.pidfd_open(pid)
    try:
        proc = Path(f"/proc/{pid}")
        if (
            worker.poll() is not None
            or os.getpgid(pid) != worker.pid
            or int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
            != worker.pid
            or f"CELERY_TASK_DEFAULT_QUEUE={key}".encode()
            not in (proc / "environ").read_bytes().split(b"\0")
        ):
            raise RuntimeError("Unverified worker child")
        print(
            "Verified SIGKILL",
            pid,
            "parent",
            worker.pid,
            task_id,
            run.started_at,
            "expiry",
            run.lease_expires_at,
            flush=True,
        )
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)
    wait(lambda: events("done"), 18)
    delivery = events("done")[0]
    assert delivery[1] == task_id and delivery[3] and delivery[2] != pid
    run.refresh_from_db()
    assert (
        run.claim_count == 1
        and run.lease_token == old
        and run.lease_expires_at > timezone.now()
    )
    print("Duplicate rejected", delivery, flush=True)
    expiry = run.lease_expires_at
    wait(lambda: events("resumed"), 70)
    run.refresh_from_db()
    assert run.status == "RUNNING" and run.last_enqueued_at > expiry
    second = CheckAttempt.objects.get(outcome="IN_PROGRESS", attempt_number=2)
    assert not queries.execute(queries.ATTEMPT_INSERT, run.pk, old, 3)
    assert not queries.execute(
        queries.ATTEMPT_FINISH, second.pk, old, "SUCCESS", 204, 1, None, None
    )
    assert not queries.execute(queries.ABORT_RUN, run.pk, old, "TIME_LIMIT")
    assert not queries.execute(queries.LOCK_RUN, run.pk, old)
    print(
        "Stale insert/finish/abort/lock rejected while replacement RUNNING", flush=True
    )
    (Path(tmp) / "release").touch()
    wait(lambda: CheckRun.objects.filter(status="UP").exists(), 8)
    run.refresh_from_db()
    assert run.claim_count == 2 and run.lease_token != old and run.last_enqueued_at
    attempts = list(CheckAttempt.objects.order_by("attempt_number"))
    assert [
        (a.attempt_number, a.claim_number, a.outcome, a.error_type) for a in attempts
    ] == [(1, 1, "ABANDONED", "WORKER_LOST"), (2, 2, "SUCCESS", None)]
    assert attempts[1].started_at > expiry
    print(
        "Recovered",
        run.last_enqueued_at,
        attempts[1].started_at,
        run.finished_at,
        "UP claims=2 ABANDONED SUCCESS stale rejected",
        flush=True,
    )
    Monitor.objects.create(
        owner=owner,
        name="soft",
        url="http://8.8.8.8/",
        timeout_seconds=1,
        retry_count=0,
    )
    wait(lambda: CheckRun.objects.filter(abort_reason="TIME_LIMIT").exists(), 45)
    soft = CheckRun.objects.get(status="ABORTED")
    assert (
        soft.claim_count == 1
        and CheckAttempt.objects.filter(
            check_run=soft, outcome="ABANDONED", error_type="TIME_LIMIT"
        ).exists()
    )
    starts = events("start")
    print("Deliveries", starts, flush=True)
    assert len(starts) == 4 and len({e[1] for e in starts}) == 3
    print(
        "PASS SIGKILL recovery and soft TIME_LIMIT ABORTED claim=1 ABANDONED",
        soft.finished_at - soft.started_at,
        flush=True,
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
    if recovery:
        run = CheckRun.objects.get(pk=current_task.request.args[0])
        if run.claim_count == 1:
            record("blocked", current_task)
            time.sleep(35)
            raise AssertionError("Expected kill or soft interruption")
        record("resumed", current_task)
        end = time.monotonic() + 6
        while not Path("release").exists():
            if time.monotonic() > end:
                raise TimeoutError("No fencing confirmation")
            time.sleep(0.03)
    return FixtureStream()


def trial():
    from django.core.management import call_command

    assert connection.settings_dict["NAME"] == key
    call_command("migrate", verbosity=0)
    owner = get_user_model().objects.create_user(email="engine@example.invalid")
    if recovery:
        Monitor.objects.create(
            owner=owner,
            name="crash",
            url="http://8.8.8.8/",
            timeout_seconds=1,
            retry_count=0,
        )
    for name in () if recovery else ("lost", "scheduled"):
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
                        [sys.executable, str(Path(__file__).resolve()), mode],
                        cwd=tmp,
                        start_new_session=True,
                    )
                )
            if recovery:
                return verify_recovery(processes[0], tmp, owner)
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


def cleanup(admin, broker, namespace):
    # A failed database drop must not prevent independent broker cleanup.
    try:
        admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(namespace)))
    finally:
        pattern = namespace + ":*"
        for k in broker.scan_iter(match=pattern):
            broker.delete(k)
        assert not list(broker.scan_iter(match=pattern))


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
        before = fingerprint(admin)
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
            cleanup(admin, broker, key)
            assert fingerprint(admin) == before
            print(
                "Removed disposable database and broker namespace, development fingerprints unchanged"
            )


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
