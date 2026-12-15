from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import httpcore
import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.utils import timezone
from monitors.models import Monitor
from monitors.services import set_monitor_active, update_monitor, delete_monitor
from . import sql, tasks, safe_http
from .models import CheckRun, CheckAttempt

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def send(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(tasks.run_check, "apply_async", mock)
    return mock


@pytest.fixture
def monitor(send, django_user_model):
    owner = django_user_model.objects.create_user(email="test@fixture.invalid")
    return Monitor.objects.create(owner=owner, name="test", url="https://8.8.8.8")


@pytest.fixture
def run(monitor):
    tasks.dispatch()
    return CheckRun.objects.get()


def test_commit(monitor, send):
    with transaction.atomic():
        tasks.dispatch()
        tasks.dispatch()
        assert not send.called
    run = CheckRun.objects.get()
    send.assert_called_once_with(
        args=(run.pk,), soft_time_limit=50, time_limit=60, retry=False
    )
    assert run.scheduled_for == monitor.next_check_at
    monitor.refresh_from_db()
    assert monitor.next_check_at == run.scheduled_for + timedelta(minutes=5)
    assert run.check_config == {
        k: getattr(monitor, k)
        for k in (
            "url",
            "timeout_seconds",
            "retry_count",
            "retry_delay_seconds",
            "max_redirects",
            "expected_status_codes",
        )
    }
    with pytest.raises(IntegrityError):
        run.pk = None
        run.save()


@pytest.mark.parametrize(
    "change",
    [
        dict(status="RUNNING"),
        dict(status="UP"),
        dict(check_config={}),
        dict(slot_seconds=0),
        dict(abort_reason="PAUSED"),
        dict(status="INVALID"),
    ],
)
def test_run_constraints(run, change):
    with pytest.raises(IntegrityError):
        CheckRun.objects.update(**change)


@pytest.mark.parametrize(
    "change",
    [
        dict(attempt_number=0),
        dict(claim_number=0),
        dict(outcome="FAILURE"),
        dict(response_time_ms=-1),
    ],
)
def test_attempt_constraints(run, change):
    with pytest.raises(IntegrityError):
        CheckAttempt.objects.create(
            check_run=run, **({"attempt_number": 1, "claim_number": 1} | change)
        )


def test_fenced(run):
    token = uuid4()
    assert tasks.claim(run.pk, token, 70)
    run.refresh_from_db()
    assert run.lease_expires_at - run.started_at == timedelta(seconds=70)
    assert not tasks.claim(run.pk, uuid4(), 70)
    assert not sql.execute(sql.ATTEMPT_INSERT, run.pk, uuid4(), 1)
    attempt = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, 1)[0][0]
    tasks.finish(run, uuid4(), attempt, 200, 1, None)
    assert not sql.execute(
        sql.ATTEMPT_FINISH, attempt, uuid4(), "SUCCESS", 200, 1, None, None
    )
    assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"
    with connection.cursor() as c:
        c.execute("DELETE FROM monitors WHERE id=%s", [run.monitor_id])
    assert not CheckAttempt.objects.exists() and not CheckRun.objects.exists()


def independent(fn):
    try:
        return fn()
    finally:
        connections.close_all()


def test_race(monitor):
    with ThreadPoolExecutor(2) as pool:
        for fn in (
            tasks.dispatch,
            lambda: tasks.claim(CheckRun.objects.get().pk, uuid4(), 70),
        ):
            gate = Barrier(2, timeout=5)

            def compete():
                gate.wait()
                return fn()

            futures = [pool.submit(independent, compete) for _ in range(2)]
            results = [f.result(timeout=10) for f in futures]
            assert CheckRun.objects.count() == 1
        assert sorted(results) == [False, True]


def test_sibling_race(run):
    Monitor.objects.update(next_check_at=timezone.now())
    tasks.dispatch()
    sibling = CheckRun.objects.exclude(pk=run.pk).get()

    def contender():
        with connection.cursor() as c:
            c.execute("SET lock_timeout='5s'")
        assert not tasks.claim(sibling.pk, uuid4(), 70)
        return CheckRun.objects.get(pk=sibling.pk).status

    with ThreadPoolExecutor(1) as pool:
        with transaction.atomic():
            assert tasks.claim(run.pk, uuid4(), 70)
            future = pool.submit(independent, contender)
            end = monotonic() + 4
            with connection.cursor() as c:
                while True:
                    c.execute(
                        "SELECT EXISTS(SELECT FROM pg_locks WHERE pg_backend_pid()=ANY(pg_blocking_pids(pid)))"
                    )
                    if c.fetchone()[0]:
                        break
                    assert monotonic() < end
        assert future.result(timeout=8) == "QUEUED"
    assert not tasks.claim(sibling.pk, uuid4(), 70)


@pytest.mark.parametrize(
    "changes,reason",
    [
        (None, "PAUSED"),
        ({"timeout_seconds": 11}, "CONFIG_CHANGED"),
        ({"timeout_seconds": 10}, None),
        ({"name": "other"}, None),
        ({"interval_minutes": 10}, None),
    ],
)
def test_edits(run, monitor, changes, reason):
    if changes is None:
        set_monitor_active(owner=monitor.owner, pk=monitor.pk, active=False)
    else:
        update_monitor(owner=monitor.owner, pk=monitor.pk, changes=changes)
    run.refresh_from_db()
    assert run.abort_reason == reason
    assert run.status == ("ABORTED" if reason else "QUEUED")


@pytest.mark.parametrize(
    "action,expected",
    [
        ("ok", "UP"),
        ("error", "DOWN"),
        ("edit", "ABORTED"),
        ("pause", "UP"),
        ("delete", None),
    ],
)
def test_worker(monitor, monkeypatch, action, expected):
    update_monitor(owner=monitor.owner, pk=monitor.pk, changes={"retry_count": 0})
    tasks.dispatch()
    run = CheckRun.objects.get()

    def observe(config):
        assert config == run.check_config
        assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"
        assert not connection.in_atomic_block
        args = dict(owner=monitor.owner, pk=monitor.pk)
        if action == "edit":
            update_monitor(**args, changes={"timeout_seconds": 12})
        if action == "pause":
            set_monitor_active(**args, active=False)
        if action == "delete":
            delete_monitor(**args)
        return (500 if action == "error" else 204), None

    mock = Mock(side_effect=observe)
    monkeypatch.setattr(safe_http, "observe", mock)
    tasks.run_check(run.pk)
    tasks.run_check(run.pk)
    mock.assert_called_once()
    if not expected:
        assert not CheckRun.objects.exists() and not CheckAttempt.objects.exists()
        return
    run.refresh_from_db()
    assert run.status == expected
    assert CheckAttempt.objects.get().error_type == (
        "HTTP_STATUS" if expected == "DOWN" else None
    )
    if action == "pause":
        monitor.refresh_from_db()
        assert monitor.current_status == "UNKNOWN" and monitor.last_checked_at is None
    if action == "edit":
        assert run.abort_reason == "CONFIG_CHANGED"


def test_sweep(monitor, send):
    send.side_effect = OSError()
    tasks.dispatch()
    run = CheckRun.objects.get(status="QUEUED")
    CheckRun.objects.update(queued_at=timezone.now() - timedelta(seconds=80))
    tasks.sweep()
    tasks.sweep()
    assert send.call_count == 2
    CheckRun.objects.update(scheduled_for=timezone.now() - timedelta(hours=1))
    tasks.sweep()
    assert CheckRun.objects.get().abort_reason == "NEVER_STARTED"


def test_live(run, send):
    assert tasks.claim(run.pk, uuid4(), 70)
    CheckRun.objects.update(scheduled_for=timezone.now() - timedelta(hours=1))
    tasks.sweep()
    assert CheckRun.objects.get().status == "RUNNING"
    CheckRun.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    tasks.sweep()
    assert CheckRun.objects.get().abort_reason == "WORKER_LOST"
    assert send.call_count == 1


@pytest.mark.parametrize(
    "addresses,error",
    [
        (["127.0.0.1"], "BLOCKED_URL"),
        (["8.8.8.8", "::1"], "BLOCKED_URL"),
        ([], "DNS_ERROR"),
        (["8.8.8.8"], "TIMEOUT"),
    ],
)
def test_transport(monkeypatch, addresses, error):
    monkeypatch.setattr(safe_http.ssrf, "resolve_addresses", lambda *args: addresses)
    dial = Mock(side_effect=httpcore.ConnectTimeout())
    monkeypatch.setattr(safe_http.SafeBackend, "_connect_ip", dial)
    assert safe_http.observe(
        dict(url="https://fixture.example", timeout_seconds=2, max_redirects=1)
    ) == (None, error)
    if error == "TIMEOUT":
        assert dial.call_args.args[:2] == ("8.8.8.8", 443)
    else:
        dial.assert_not_called()


def test_tls(monkeypatch):
    raw = Mock()
    monkeypatch.setattr(safe_http.SafeBackend, "_connect_ip", Mock(return_value=raw))
    backend = safe_http.SafeBackend(lambda *_: ["8.8.8.8"], monotonic() + 3)
    backend.connect_tcp("fixture.example", 443).start_tls(None, "fixture.example")
    assert raw.start_tls.call_args.args[1] == "fixture.example"


@pytest.mark.parametrize(
    "limit,location,result",
    [
        (0, b"/next", (302, None)),
        (1, b"/next", (204, None)),
        (1, b"http://127.0.0.1", (None, "BLOCKED_URL")),
        (1, b"file:///invalid", (None, "BLOCKED_URL")),
    ],
)
def test_redirects(monkeypatch, limit, location, result):
    def stream(response):
        sock = Mock()
        sock.get_extra_info.return_value = None
        sock.read.return_value = response
        return sock

    dial = Mock(
        side_effect=[
            stream(b"HTTP/1.1 302 Found\r\nLocation: " + location + b"\r\n\r\n"),
            stream(b"HTTP/1.1 204 No Content\r\n\r\n"),
        ]
    )
    monkeypatch.setattr(safe_http.SafeBackend, "_connect_ip", dial)
    assert (
        safe_http.observe(
            dict(url="http://8.8.8.8/", timeout_seconds=2, max_redirects=limit)
        )
        == result
    )
    assert dial.call_count == (2 if result[0] == 204 else 1)


def test_expired_lease_recovery(run, send, monkeypatch):
    assert tasks.claim(run.pk, uuid4(), 70)
    expire(run)
    tasks.sweep()
    tasks.sweep()
    assert send.call_count == 2
    run.refresh_from_db()
    assert run.status == "RUNNING" and run.claim_count == 1 and run.last_enqueued_at
    monkeypatch.setattr(safe_http, "observe", lambda config: (204, None))
    tasks.run_check(run.pk)
    run.refresh_from_db()
    assert run.status == "UP" and run.claim_count == 2


def test_only_expected_race_handled(monkeypatch):
    monkeypatch.setattr(sql, "execute", Mock(side_effect=IntegrityError()))
    with pytest.raises(IntegrityError):
        tasks.claim(1, uuid4(), 70)


def expire(run):
    CheckRun.objects.filter(pk=run.pk).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )


def interrupted(run):
    token = uuid4()
    assert tasks.claim(run.pk, token, 70)
    attempt = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, 1)[0][0]
    expire(run)
    return token, attempt


def test_transfer(run):
    old, a = interrupted(run)
    token = uuid4()
    assert tasks.claim(run.pk, token, 70)
    assert not tasks.claim(run.pk, uuid4(), 70)
    current = CheckRun.objects.get()
    assert (
        current.check_config == run.check_config
        and current.config_version == run.config_version
    )
    assert current.lease_token == token != old and current.claim_count == 2
    assert not sql.execute(sql.ATTEMPT_INSERT, run.pk, old, 2)
    assert not sql.execute(sql.ATTEMPT_FINISH, a, old, "SUCCESS", 204, 1, None, None)
    assert not sql.execute(sql.ABORT_RUN, run.pk, old, "TIME_LIMIT")
    b = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, 2)[0][0]
    tasks.finish(run, old, b, 204, 1, None)
    assert CheckAttempt.objects.get(pk=b).outcome == "IN_PROGRESS"
    tasks.finish(run, token, b, 204, 1, None)
    assert CheckRun.objects.get().status == "UP"
    assert list(
        CheckAttempt.objects.order_by("pk").values_list("outcome", "error_type")
    ) == [("ABANDONED", "WORKER_LOST"), ("SUCCESS", None)]


def test_atomic_transfer(run, monkeypatch):
    old, _ = interrupted(run)
    original = sql.execute

    def fail(statement, *args):
        rows = original(statement, *args)
        if statement == sql.ABANDON_ON_CLAIM:
            raise IntegrityError()
        return rows

    monkeypatch.setattr(sql, "execute", fail)
    with pytest.raises(IntegrityError):
        tasks.claim(run.pk, uuid4(), 70)
    assert CheckRun.objects.get().lease_token == old
    assert CheckAttempt.objects.get().outcome == "IN_PROGRESS"


@pytest.mark.parametrize(
    "n,success,expected,seconds",
    [(1, True, "UP", 30), (3, False, "DOWN", 30), (1, False, "UP", 55)],
)
def test_remaining(run, send, monkeypatch, n, success, expected, seconds):
    token = uuid4()
    assert tasks.claim(run.pk, token, 70)
    for i in range(1, n + 1):
        a = sql.execute(sql.ATTEMPT_INSERT, run.pk, token, i)[0][0]
        sql.execute(
            sql.ATTEMPT_FINISH,
            a,
            token,
            "SUCCESS" if success else "FAILURE",
            204 if success else 503,
            4,
            None if success else "HTTP_STATUS",
            None,
        )
    before = list(CheckAttempt.objects.order_by("pk").values())
    expire(run)
    tasks.sweep()
    send.assert_called_with(
        args=(run.pk,),
        soft_time_limit=seconds - 20,
        time_limit=seconds - 10,
        retry=False,
    )
    observe = Mock(return_value=(204, None))
    monkeypatch.setattr(safe_http, "observe", observe)
    tasks.run_check(run.pk)
    assert observe.call_count == int(not success and n < 3)
    assert CheckRun.objects.get().status == expected
    assert list(CheckAttempt.objects.order_by("pk").values())[:n] == before


@pytest.mark.parametrize("closed", [True, False])
def test_exhaustion(run, closed):
    interrupted(run)
    if closed:
        CheckRun.objects.update(scheduled_for=timezone.now() - timedelta(hours=1))
    else:
        for number in (2, 3):
            token = uuid4()
            assert tasks.claim(run.pk, token, 70)
            sql.execute(sql.ATTEMPT_INSERT, run.pk, token, number)
            expire(run)
    assert not tasks.claim(run.pk, uuid4(), 70)
    tasks.sweep()
    assert CheckRun.objects.get().abort_reason == "WORKER_LOST"
    assert not CheckAttempt.objects.exclude(
        outcome="ABANDONED", error_type="WORKER_LOST"
    ).exists()


def test_repeat_expiry_and_broker_loss(run, send):
    interrupted(run)
    tasks.sweep()
    assert tasks.claim(run.pk, uuid4(), 70)
    # Model passage of the full second lease relative to the previous publication.
    CheckRun.objects.update(last_enqueued_at=timezone.now() - timedelta(minutes=2))
    expire(run)
    send.side_effect = OSError()
    tasks.sweep()
    tasks.sweep()
    assert send.call_count == 3
    assert CheckRun.objects.get().status == "RUNNING"
    CheckRun.objects.update(scheduled_for=timezone.now() - timedelta(hours=1))
    tasks.sweep()
    assert CheckRun.objects.get().abort_reason == "WORKER_LOST"


@pytest.mark.parametrize("scenario", ["claim", "sweep", "both"])
def test_recovery_races(run, send, scenario):
    interrupted(run)
    gate = Barrier(2, timeout=5)

    def compete(sweep):
        with connection.cursor() as c:
            c.execute("SET statement_timeout='5s'")
            pid = connection.connection.info.backend_pid
        gate.wait()
        return pid, tasks.sweep() if sweep else tasks.claim(run.pk, uuid4(), 70)

    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(independent, lambda sweep=s: compete(sweep))
            for s in (scenario != "claim", scenario == "sweep")
        ]
        results = [f.result(timeout=12) for f in futures]
    assert len({p for p, _ in results}) == 2
    if scenario == "sweep":
        assert send.call_count == 2 and CheckRun.objects.get().claim_count == 1
    else:
        assert sum(bool(won) for _, won in results) == 1
        assert CheckRun.objects.get().claim_count == 2
        assert CheckAttempt.objects.get().outcome == "ABANDONED"


@pytest.mark.parametrize(
    "mode", ["before", "network", "lost", "deleted", "cleanup_failure"]
)
def test_timeout(run, mode, monkeypatch):
    if mode == "before":
        assert tasks.claim(run.pk, uuid4(), 70)
        monkeypatch.setattr(
            tasks, "claim", Mock(side_effect=tasks.SoftTimeLimitExceeded())
        )

    def timeout(*args):
        if mode == "lost":
            expire(run)
            assert tasks.claim(run.pk, uuid4(), 70)
        if mode == "deleted":
            Monitor.objects.all().delete()
        if mode == "cleanup_failure":
            monkeypatch.setattr(sql, "execute", Mock(side_effect=tasks.DatabaseError()))
        raise tasks.SoftTimeLimitExceeded()

    monkeypatch.setattr(safe_http.SafeBackend, "_connect_ip", timeout)
    tasks.run_check(run.pk)
    if mode == "deleted":
        assert not CheckRun.objects.exists()
        return
    run.refresh_from_db()
    if mode == "network":
        assert run.status == "ABORTED" and run.abort_reason == "TIME_LIMIT"
        assert CheckAttempt.objects.get(outcome="ABANDONED").error_type == "TIME_LIMIT"
    else:
        assert run.status == "RUNNING" and run.claim_count == (
            2 if mode == "lost" else 1
        )
    assert Monitor.objects.get().current_status == "UNKNOWN"


def test_delayed_delivery_preserves_hard_margin(run, monkeypatch):
    old = uuid4()
    assert tasks.claim(run.pk, old, 70)
    a = sql.execute(sql.ATTEMPT_INSERT, run.pk, old, 1)[0][0]
    sql.execute(sql.ATTEMPT_FINISH, a, old, "FAILURE", 503, 1, "HTTP_STATUS", None)
    expire(run)
    monkeypatch.setattr(tasks, "current_task", Mock(request=Mock(timelimit=(60, 50))))
    monkeypatch.setattr(safe_http, "observe", lambda config: (204, None))
    start = timezone.now()
    tasks.run_check(run.pk)
    run.refresh_from_db()
    assert run.lease_expires_at > start + timedelta(seconds=69)
    assert run.status == "UP"


def test_exhausted_failure_is_determinate_without_error_label(run, monkeypatch):
    old = uuid4()
    assert tasks.claim(run.pk, old, 70)
    for n in range(1, 4):
        a = sql.execute(sql.ATTEMPT_INSERT, run.pk, old, n)[0][0]
        sql.execute(sql.ATTEMPT_FINISH, a, old, "FAILURE", 503, 1, None, None)
    expire(run)
    monkeypatch.setattr(safe_http, "observe", Mock(side_effect=AssertionError))
    tasks.run_check(run.pk)
    assert CheckRun.objects.get().status == "DOWN"


@pytest.mark.parametrize(
    "codes,delay,status",
    [
        ([204], 5, "UP"),
        ([503, 204], 5, "UP"),
        ([503, None, 204], 5, "UP"),
        ([503, 503, 503], 5, "DOWN"),
        ([503, 204], 0, "UP"),
    ],
)
def test_retry_order(run, monkeypatch, codes, delay, status):
    if delay == 0:
        # Synthetic snapshot only. The monitors table requires a positive delay.
        run.check_config["retry_delay_seconds"] = 0
        run.save(update_fields=["check_config"])
    events = []
    responses = iter(codes)

    def observe(config):
        assert connection.get_autocommit() and config == run.check_config
        current = CheckAttempt.objects.get(outcome="IN_PROGRESS")
        events.append(("http", current.attempt_number))
        code = next(responses)
        return code, None if code else "TIMEOUT"

    def delay_between(seconds):
        assert connection.get_autocommit()
        assert CheckAttempt.objects.latest("attempt_number").outcome == "FAILURE"
        events.append(("delay", seconds))

    monkeypatch.setattr(safe_http, "observe", observe)
    monkeypatch.setattr(tasks, "sleep", delay_between)
    tasks.run_check(run.pk)
    run.refresh_from_db()
    assert run.status == status and run.status_code == codes[-1]
    expected = []
    for i, code in enumerate(codes, 1):
        if i > 1 and delay:
            expected.append(("delay", delay))
        expected.append(("http", i))
        attempt = CheckAttempt.objects.get(attempt_number=i)
        assert attempt.status_code == code and attempt.response_time_ms >= 0
        assert attempt.outcome == ("SUCCESS" if code == 204 else "FAILURE")
        assert (
            attempt.error_type == {204: None, 503: "HTTP_STATUS", None: "TIMEOUT"}[code]
        )
    assert events == expected and run.response_time_ms == attempt.response_time_ms


def test_retry_resume_mixed_history(run, monkeypatch, send):
    old = uuid4()
    assert tasks.claim(run.pk, old, 70)
    a = sql.execute(sql.ATTEMPT_INSERT, run.pk, old, 1)[0][0]
    sql.execute(sql.ATTEMPT_FINISH, a, old, "FAILURE", 503, 4, "HTTP_STATUS", None)
    sql.execute(sql.ATTEMPT_INSERT, run.pk, old, 2)
    expire(run)
    tasks.sweep()
    send.assert_called_with(
        args=(run.pk,), soft_time_limit=35, time_limit=45, retry=False
    )
    calls = []

    def fail(config):
        calls.append("request")
        return 502, None

    monkeypatch.setattr(safe_http, "observe", fail)
    monkeypatch.setattr(tasks, "sleep", calls.append)
    tasks.run_check(run.pk)
    run.refresh_from_db()
    assert run.status == "DOWN" and calls == ["request", 5, "request"]
    assert list(
        CheckAttempt.objects.order_by("attempt_number").values_list(
            "attempt_number", "claim_number", "outcome", "status_code"
        )
    ) == [
        (1, 1, "FAILURE", 503),
        (2, 1, "ABANDONED", None),
        (3, 2, "FAILURE", 502),
        (4, 2, "FAILURE", 502),
    ]


@pytest.mark.parametrize("stage", ["sleep", "http"])
def test_retry_timeout(run, monkeypatch, stage):
    def interrupt(*args):
        raise tasks.SoftTimeLimitExceeded()

    observe = Mock(side_effect=[(503, None), tasks.SoftTimeLimitExceeded()])
    monkeypatch.setattr(safe_http, "observe", observe)
    monkeypatch.setattr(
        tasks, "sleep", interrupt if stage == "sleep" else lambda _: None
    )
    tasks.run_check(run.pk)
    run.refresh_from_db()
    assert (run.status, run.abort_reason) == ("ABORTED", "TIME_LIMIT")
    expected = [("FAILURE", "HTTP_STATUS")]
    if stage == "http":
        expected.append(("ABANDONED", "TIME_LIMIT"))
    assert (
        list(CheckAttempt.objects.order_by("pk").values_list("outcome", "error_type"))
        == expected
    )
    assert observe.call_count == len(expected)


@pytest.mark.parametrize("stage", ["sleep", "http", "final", "duplicate"])
def test_retry_fencing(run, monkeypatch, stage):
    replacement = uuid4()

    def compete():
        if stage == "duplicate":
            tasks.run_check(run.pk)
        else:
            expire(run)
            assert tasks.claim(run.pk, replacement, 55)

    def observe(config):
        if observe_mock.call_count == 1:
            return 503, None
        if stage in ("http", "final"):
            pool.submit(independent, compete).result(timeout=8)
        return (503 if stage == "http" else 204), None

    def sleep(seconds):
        if stage in ("sleep", "duplicate"):
            pool.submit(independent, compete).result(timeout=8)

    observe_mock = Mock(side_effect=observe)
    monkeypatch.setattr(safe_http, "observe", observe_mock)
    monkeypatch.setattr(tasks, "sleep", sleep)
    with ThreadPoolExecutor(max_workers=1) as pool:
        tasks.run_check(run.pk)
    run.refresh_from_db()
    assert observe_mock.call_count == (1 if stage == "sleep" else 2)
    if stage == "duplicate":
        assert run.status == "UP" and run.claim_count == 1
    else:
        assert run.status == "RUNNING" and run.lease_token == replacement
        assert CheckAttempt.objects.filter(outcome="ABANDONED").count() == int(
            stage != "sleep"
        )


@pytest.mark.parametrize("action", ["edit", "pause", "delete"])
def test_retry_guard(run, monitor, action, monkeypatch):
    def change(seconds):
        args = dict(owner=monitor.owner, pk=monitor.pk)
        if action == "edit":
            update_monitor(**args, changes={"retry_count": 0, "timeout_seconds": 1})
        elif action == "pause":
            set_monitor_active(**args, active=False)
        else:
            delete_monitor(**args)

    observe = Mock(side_effect=[(503, None), (204, None)])
    monkeypatch.setattr(safe_http, "observe", observe)
    monkeypatch.setattr(tasks, "sleep", change)
    tasks.run_check(run.pk)
    if action == "delete":
        assert observe.call_count == 1 and not CheckRun.objects.exists()
        return
    assert observe.call_count == 2 and all(
        c.args == (run.check_config,) for c in observe.call_args_list
    )
    run.refresh_from_db()
    monitor.refresh_from_db()
    assert monitor.current_status == "UNKNOWN" and monitor.last_checked_at is None
    if action == "edit":
        assert run.status == "ABORTED" and run.abort_reason == "CONFIG_CHANGED"
    else:
        assert run.status == "UP" and not monitor.is_active
