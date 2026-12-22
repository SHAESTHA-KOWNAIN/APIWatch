"""Isolated engine checks. Only explicit --mailpit writes to the development inbox."""

import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from contextlib import contextmanager
import dns.resolver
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
if sys.argv[1:] == ["--security"]:
    os.environ["VERIFY_SECURITY"] = "1"
    sys.argv.pop()
security = os.getenv("VERIFY_SECURITY") == "1"
if sys.argv[1:] == ["--recovery"]:
    os.environ["VERIFY_RECOVERY"] = "1"
    sys.argv.pop()
recovery = os.getenv("VERIFY_RECOVERY") == "1"
if sys.argv[1:] == ["--retry"]:
    os.environ["VERIFY_RETRY"] = "1"
    sys.argv.pop()
retry = os.getenv("VERIFY_RETRY") == "1"
if sys.argv[1:] not in (["worker"], ["beat"], ["trial"]):
    os.environ.pop("VERIFY_MAIL", None)
if sys.argv[1:] in (["--alerts"], ["--mailpit"], ["--alert-crash"]):
    os.environ["VERIFY_MAIL"] = sys.argv[1]
    sys.argv[1] = "--incidents"
mail_mode = os.getenv("VERIFY_MAIL")
if sys.argv[1:] == ["--incidents"]:
    os.environ["VERIFY_INCIDENTS"] = "1"
    sys.argv.pop()
incidents = os.getenv("VERIFY_INCIDENTS") == "1"
if sys.argv[1:] in (["--dashboard"], ["--demo"]):
    os.environ["VERIFY_DASHBOARD"] = sys.argv.pop()
dashboard_mode = os.getenv("VERIFY_DASHBOARD")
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
if mail_mode in ("--alerts", "--mailpit", "--alert-crash") and incidents:
    settings.EMAIL_HOST = "127.0.0.1"
    settings.EMAIL_PORT = 1025 if mail_mode == "--mailpit" else 11025
    settings.EMAIL_USE_TLS = settings.EMAIL_USE_SSL = False
    settings.EMAIL_HOST_USER = settings.EMAIL_HOST_PASSWORD = ""
else:
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
app.conf.update(
    worker_enable_remote_control=False,
    broker_transport_options=settings.CELERY_BROKER_TRANSPORT_OPTIONS,
)


def record(kind, task):
    if ((recovery or retry) and task.name == "checks.tasks.run_check") or (
        mail_mode == "--alert-crash" and task.name == "alerts.tasks.send_alert"
    ):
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


def event_helpers(worker, tmp):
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

    return events, wait


def kill_child(worker, run, task_id, pid):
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
            timezone.now() if run is None else (run.started_at, run.lease_expires_at),
            flush=True,
        )
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)


def verify_recovery(worker, tmp, owner):
    events, wait = event_helpers(worker, tmp)
    wait(lambda: events("blocked"), 40)
    run = CheckRun.objects.get()
    old = run.lease_token
    assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"
    assert run.claim_count == 1 and run.lease_expires_at - run.started_at == timedelta(
        seconds=31
    )
    _, task_id, pid, _, _ = events("blocked")[0]
    kill_child(worker, run, task_id, pid)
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


# Simulate DNS changes after creation. Only the worker sees the changed answers.
CASES = {
    "relative": (204, None),
    "failure": (503, "HTTP_STATUS"),
    "dns": (None, "DNS_ERROR"),
    "blocked": (None, "BLOCKED_URL"),
    "redirect": (None, "BLOCKED_URL"),
    "slow": (None, "TIMEOUT"),
}


def answers(host, remaining):
    if host == "dns.example":
        raise dns.resolver.NXDOMAIN
    if host == "blocked.example":
        return ["8.8.8.8", "::1"]
    if host != "public.example":
        raise AssertionError("Unexpected lookup")
    return ["8.8.8.8"]


RETRY_CASES = {
    "sequence": ([503, 503, 204], "UP"),
    "exhaust": ([503, 503, 503], "DOWN"),
    "crash": ([503, 503], "DOWN"),
    "delay": ([503], "ABORTED"),
}
requests = {case: 0 for case in RETRY_CASES}


def retry_sleep(seconds):
    run = CheckRun.objects.select_related("monitor").get(
        pk=current_task.request.args[0]
    )
    assert seconds == run.check_config["retry_delay_seconds"]
    if run.monitor.name in ("crash", "delay"):
        # Hold the child in the delay until SIGKILL or Celery's actual soft limit.
        record(run.monitor.name, current_task)
        time.sleep(40)
        raise AssertionError("Expected interruption during retry delay")
    time.sleep(seconds)


def verify_retry(worker, tmp):
    events, wait = event_helpers(worker, tmp)
    wait(lambda: events("crash"), 55)
    run = CheckRun.objects.get(monitor__name="crash")
    first = CheckAttempt.objects.filter(check_run=run).values().get()
    expiry = run.lease_expires_at
    assert first["outcome"] == "FAILURE" and first["claim_number"] == 1
    assert expiry - run.started_at == timedelta(seconds=37)
    _, task_id, pid, _, _ = events("crash")[0]
    kill_child(worker, run, task_id, pid)
    wait(lambda: CheckRun.objects.filter(finished_at__isnull=False).count() == 4, 95)
    for name, (codes, expected) in RETRY_CASES.items():
        result = CheckRun.objects.get(monitor__name=name)
        attempts = list(
            CheckAttempt.objects.filter(check_run=result)
            .order_by("attempt_number")
            .values()
        )
        assert result.status == expected and requests[name] == len(codes)
        assert [a["attempt_number"] for a in attempts] == list(range(1, len(codes) + 1))
        assert [a["status_code"] for a in attempts] == codes
        outcomes = [a["outcome"] for a in attempts]
        assert outcomes == ["SUCCESS" if c == 204 else "FAILURE" for c in codes]
        assert result.claim_count == (2 if name == "crash" else 1)
        if name == "crash":
            assert attempts[0] == first and attempts[1]["claim_number"] == 2
            assert (
                attempts[1]["started_at"] >= expiry
                and run.lease_token != result.lease_token
            )
        if name == "delay":
            assert events("delay") and result.abort_reason == "TIME_LIMIT"
        print(
            "PASS",
            name,
            outcomes,
            result.status,
            result.abort_reason,
            "claims",
            result.claim_count,
            "elapsed",
            result.finished_at - result.started_at,
            flush=True,
        )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        assert self.headers["Host"] == "public.example"
        path = self.path.split("?")[0]
        if dashboard_mode:
            pause = fixture.pop("pause", None)
            if pause:
                try:
                    pause()
                finally:
                    connection.close()
            codes = fixture.get("sequence")
            self.send_response(codes.pop(0) if codes else fixture["code"])
            self.end_headers()
            return
        if incidents:
            self.send_response(503 if outage.is_set() else 204)
            self.end_headers()
            return
        if retry:
            name = path[1:]
            index = requests[name]
            requests[name] += 1
            self.send_response(RETRY_CASES[name][0][index])
            self.end_headers()
            return
        if path == "/slow":
            try:
                for byte in b"HTTP/1.1 200 OK\r\n\r\n":
                    self.connection.sendall(bytes([byte]))
                    time.sleep(0.11)
            except OSError:
                pass
            return
        if path in ("/relative", "/redirect"):
            self.send_response(302)
            self.send_header(
                "Location",
                "/final"
                if path == "/relative"
                else "http://blocked.example/?private=fixture",
            )
        else:
            self.send_response(204 if path == "/final" else 503)
        self.end_headers()


@contextmanager
def fixture_server():
    if not (security or retry or incidents or dashboard_mode):
        yield
        return
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        os.environ["VERIFY_PORT"] = str(server.server_port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(3)
            assert not thread.is_alive()


def verify_security():
    for run in CheckRun.objects.select_related("monitor"):
        case = run.monitor.name
        code, error = CASES[case]
        attempt = CheckAttempt.objects.get(check_run=run)
        assert (
            run.check_config["url"] == run.monitor.url
            and run.config_version == run.monitor.config_version
        )
        assert (
            run.status == ("DOWN" if error else "UP")
            and run.claim_count == attempt.claim_number == 1
        )
        assert attempt.outcome == ("FAILURE" if error else "SUCCESS")
        assert (
            run.error_type == attempt.error_type == error
            and run.status_code == attempt.status_code == code
        )
        assert attempt.error_message is None
        if case == "slow":
            assert 950 <= attempt.response_time_ms < 1800
        print(case, run.status, code, error, attempt.response_time_ms, flush=True)
    print("PASS Stage 3c production transport and persisted outcomes", flush=True)


original_dial = safe_http.SafeBackend._connect_ip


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
    if security or retry or incidents or dashboard_mode:
        return original_dial(self, "127.0.0.1", int(os.environ["VERIFY_PORT"]), *args)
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


fixture = {"code": 204}
outage = threading.Event()


def verify_incidents(worker, tmp, owner):
    from alerts.models import AlertLog
    from checks.tasks import dispatch
    from incidents.models import Incident
    from monitors.services import set_monitor_active

    monitor = Monitor.objects.get()
    events, wait = event_helpers(worker, tmp)

    def check(number, status):
        if number > 1:
            # Make only this disposable monitor due. Beat handles the initial slot.
            if number != 4:
                Monitor.objects.filter(pk=monitor.pk).update(
                    next_check_at=timezone.now()
                )
            dispatch()
        wait(
            lambda: (
                CheckRun.objects.filter(finished_at__isnull=False).count() == number
            ),
            40,
        )
        run = CheckRun.objects.latest("id")
        monitor.refresh_from_db()
        assert run.status == monitor.current_status == status
        assert monitor.last_checked_at == run.finished_at
        outcomes = list(run.checkattempt_set.values_list("outcome", flat=True))
        assert outcomes == (["SUCCESS"] if status == "UP" else ["FAILURE"] * 3)
        print("Run", run.pk, status, outcomes, flush=True)
        return run

    check(1, "UP")
    assert not Incident.objects.exists()
    assert not AlertLog.objects.exists()
    outage.set()
    first = check(2, "DOWN")
    incident = Incident.objects.get()
    assert incident.status == "OPEN" and incident.failed_run_count == 1
    down = AlertLog.objects.get()
    assert down.incident_id == incident.pk and down.alert_type == "DOWN"
    if mail_mode == "--alert-crash":
        from verify_alert_crash import verify_crash

        return verify_crash(down, events, wait, lambda task, pid: kill_child(worker, None, task, pid))
    assert (
        incident.started_at == first.started_at
        and incident.last_failure_at == first.finished_at
    )
    assert incident.opened_by_run_id == first.pk and incident.cause == "HTTP 503"
    second = check(3, "DOWN")
    assert Incident.objects.get().pk == incident.pk
    incident.refresh_from_db()
    assert (
        incident.failed_run_count == 2
        and incident.last_failure_at == second.finished_at
    )
    before = Incident.objects.values().get()
    for active in (False, True):
        if active:
            outage.clear()
        set_monitor_active(owner=owner, pk=monitor.pk, active=active)
        monitor.refresh_from_db()
        assert monitor.is_active == active and monitor.current_status == "DOWN"
        assert (
            monitor.last_checked_at == second.finished_at
            and Incident.objects.values().get() == before
        )
    assert AlertLog.objects.get().pk == down.pk
    restored = check(4, "UP")
    incident.refresh_from_db()
    assert incident.status == "RESOLVED" and incident.resolved_by_run_id == restored.pk
    assert (
        incident.ended_at == restored.finished_at
        and incident.started_at == first.started_at
    )
    assert incident.duration_seconds == round(
        (incident.ended_at - incident.started_at).total_seconds()
    )
    wait(lambda: AlertLog.objects.filter(delivery_status="SENT").count() == 2, 15)
    intents = list(AlertLog.objects.order_by("pk"))
    assert [row.alert_type for row in intents] == ["DOWN", "UP"]
    for row in intents:
        assert row.incident_id == incident.pk and row.monitor_id == monitor.pk
        assert row.recipient == owner.email and row.delivery_status == "SENT"
        assert row.attempts == 1 and row.sent_at is not None
        assert row.dedup_key == f"incident:{incident.pk}:{row.alert_type}"
        assert row.message_id == f"<incident-{incident.pk}-{row.alert_type}@apiwatch.local>"
    print("PASS one SENT DOWN and one SENT UP", [r.message_id for r in intents], flush=True)
    if mail_mode == "--mailpit":
        return
    if mail_mode == "--alerts":
        from verify_alerts import verify_delivery

        return verify_delivery(wait, check, outage, intents, Path(tmp))
    outage.set()
    last = check(5, "DOWN")
    new = Incident.objects.get(status="OPEN")
    assert new.pk != incident.pk and new.opened_by_run_id == last.pk
    assert new.failed_run_count == 1 and Incident.objects.count() == 2
    assert AlertLog.objects.count() == 3
    assert AlertLog.objects.get(incident=new).alert_type == "DOWN"
    print(
        "PASS incident",
        incident.pk,
        "failed runs",
        incident.failed_run_count,
        "duration",
        incident.duration_seconds,
        "seconds, new incident",
        new.pk,
        flush=True,
    )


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
    if security or retry or incidents or dashboard_mode:
        safe_http.ssrf.resolve_addresses = lambda *_: ["8.8.8.8"]
    if incidents:
        Monitor.objects.create(
            owner=owner,
            name="incident",
            url="http://public.example/check",
            retry_delay_seconds=1,
        )
    if retry:
        for name in RETRY_CASES:
            Monitor.objects.create(
                owner=owner,
                name=name,
                url=f"http://public.example/{name}",
                timeout_seconds=1,
                expected_status_codes="204",
                retry_count=1 if name in ("crash", "delay") else 2,
                retry_delay_seconds=5 if name == "crash" else 1,
            )
    if security:
        for case in CASES:
            host = case if case in ("dns", "blocked") else "public"
            Monitor.objects.create(
                owner=owner,
                name=case,
                url=f"http://{host}.example/{case}?private=fixture",
                expected_status_codes="204",
                timeout_seconds=1,
                retry_count=0,
            )
    for name in (
        ()
        if recovery or security or retry or incidents or dashboard_mode
        else ("lost", "scheduled")
    ):
        Monitor.objects.create(owner=owner, name=name, url="http://8.8.8.8/")
        if name == "lost":
            queries.execute(queries.DISPATCH)
            CheckRun.objects.update(queued_at=timezone.now() - timedelta(minutes=2))
    processes = []
    with fixture_server(), tempfile.TemporaryDirectory() as tmp:
        try:
            for mode in ("worker", "beat"):
                processes.append(
                    subprocess.Popen(
                        [sys.executable, str(Path(__file__).resolve()), mode],
                        cwd=tmp,
                        start_new_session=True,
                    )
                )
            if dashboard_mode:
                from incident_demo import dashboard

                _, wait = event_helpers(processes[0], tmp)
                return dashboard(wait, fixture, dashboard_mode == "--demo")
            if incidents:
                return verify_incidents(processes[0], tmp, owner)
            if recovery:
                return verify_recovery(processes[0], tmp, owner)
            if retry:
                return verify_retry(processes[0], tmp)
            end = time.monotonic() + 65
            while time.monotonic() < end:
                assert all(p.poll() is None for p in processes)
                if security:
                    if CheckRun.objects.filter(
                        status__in=["UP", "DOWN"]
                    ).count() == len(CASES):
                        return verify_security()
                    time.sleep(0.25)
                    continue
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
            if any(p.returncode not in (0, -signal.SIGTERM) for p in processes):
                raise RuntimeError("Abnormal verifier shutdown")


def cleanup(admin, broker, namespace):
    # A failed database drop must not prevent independent broker cleanup.
    try:
        admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(namespace)))
    finally:
        pattern = namespace + ":*"
        for k in broker.scan_iter(match=pattern):
            broker.delete(k)
        if list(broker.scan_iter(match=pattern)):
            raise RuntimeError("Verification namespace still present")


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
            if fingerprint(admin) != before:
                raise RuntimeError("Development fingerprint changed")
            print(
                "Removed disposable database and broker namespace, development fingerprints unchanged"
            )


if not child:
    main()
elif sys.argv[1] == "trial":
    trial()
elif sys.argv[1] == "worker":
    if mail_mode == "--alert-crash":
        from verify_alert_crash import install_barrier

        install_barrier(record)
    if mail_mode == "--alerts":
        from verify_alerts import install_faults

        install_faults()
    if retry:
        from checks import tasks

        tasks.sleep = retry_sleep
    if security or retry or incidents or dashboard_mode:
        safe_http.ssrf.resolve_addresses = answers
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
