"""Phase 3 replacement tests for Schema §§2–3.4."""

from uuid import uuid4

import psycopg
import pytest

from spike_db import claim, query


def dispatch(db):
    [(run,)] = query(db, "dispatch").fetchall()
    return run


@pytest.mark.parametrize(
    "change",
    [
        "status='RUNNING'",
        "status='UP'",
        "status='ABORTED',finished_at=now()",
        "abort_reason='TIME_LIMIT'",
        "check_config='{}'",
        "slot_seconds=0",
        "claim_count=NULL",
        "response_time_ms=-1",
        "status='INVALID'",
    ],
)
def test_lifecycle(db, change):
    dispatch(db)
    violation = (
        psycopg.errors.NotNullViolation
        if change == "claim_count=NULL"
        else psycopg.errors.CheckViolation
    )
    with pytest.raises(violation):
        db.execute("UPDATE check_runs SET " + change)


def test_snapshot(db):
    with db.transaction():
        run = dispatch(db)
        assert not query(db, "dispatch").fetchall()
        with pytest.raises(psycopg.errors.UniqueViolation) as exc, db.transaction():
            db.execute("""INSERT INTO check_runs(monitor_id,scheduled_for,slot_seconds,config_version,check_config)
                          SELECT monitor_id,scheduled_for,slot_seconds,config_version,check_config FROM check_runs""")
        assert exc.value.diag.constraint_name == "uq_run_per_slot"
        db.execute("UPDATE monitors SET config_version=2, timeout_seconds=12")
        assert db.execute(
            "SELECT config_version,check_config FROM check_runs"
        ).fetchone() == (
            1,
            {
                "url": "https://fixture.invalid",
                "timeout_seconds": 10,
                "retry_count": 2,
                "retry_delay_seconds": 5,
                "expected_status_codes": "200-299",
                "max_redirects": 5,
            },
        )
        assert query(db, "abort_queued", 1, "CONFIG_CHANGED").fetchall() == [(run,)]


def test_overdue_slot_boundary(db):
    with db.transaction():
        db.execute("UPDATE monitors SET next_check_at=now()-interval '1 day'")
        old = dispatch(db)
        assert not claim(db, old, uuid4())
        current = dispatch(db)
        assert (
            db.execute("SELECT scheduled_for-now() FROM check_runs ORDER BY id")
            .fetchall()[0][0]
            .total_seconds()
            == -300
        )
        assert current != old and claim(db, current, uuid4()) == [(1,)]
        assert not query(db, "dispatch").fetchall()
        assert query(db, "sweep_abort").fetchall() == [(old, "NEVER_STARTED")]


def test_fencing(db):
    run = dispatch(db)
    old, new = uuid4(), uuid4()
    assert claim(db, run, old) == [(1,)]
    assert claim(db, run, new) == []
    (attempt,) = query(db, "attempt_insert", run, old, 1).fetchone()
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE check_attempts SET outcome='SUCCESS'")
    with pytest.raises(psycopg.errors.UniqueViolation):
        query(db, "attempt_insert", run, old, 1)
    db.execute("UPDATE check_runs SET lease_expires_at=now()-interval '1 second'")
    assert claim(db, run, new) == [(2,)]
    assert db.execute("SELECT outcome,error_type FROM check_attempts").fetchone() == (
        "ABANDONED",
        "WORKER_LOST",
    )
    assert not query(db, "attempt_insert", run, old, 2).fetchall()
    assert not query(db, "abort_run", run, old, "TIME_LIMIT").fetchall()
    assert not query(db, "lock_run", run, old).fetchall()
    (current,) = query(db, "attempt_insert", run, new, 2).fetchone()
    assert current != attempt
    assert not query(
        db, "attempt_finish", current, old, "SUCCESS", 200, 12, None, None
    ).fetchall()
    assert query(
        db, "attempt_finish", current, new, "SUCCESS", 200, 12, None, None
    ).fetchall() == [(current,)]
    with db.transaction():
        assert query(db, "lock_monitor", 1).fetchone() == (True, 1)
        assert query(db, "lock_run", run, new).fetchone() == (run, 1)
        assert query(db, "finish_run", run, "UP", 200, 12, None).rowcount == 1
    assert not claim(db, run, old)


@pytest.mark.parametrize("slot,delay", [(60, 15), (300, 75), (600, 120)])
def test_damping(db, slot, delay):
    with db.transaction():
        run = dispatch(db)
        db.execute(
            "UPDATE check_runs SET slot_seconds=%s,queued_at=now()-make_interval(secs=>%s)",
            (slot, delay),
        )
        assert not query(db, "sweep_reenqueue").fetchall()
        db.execute("UPDATE check_runs SET queued_at=queued_at-interval '1 second'")
        assert query(db, "sweep_reenqueue").fetchall() == [(run,)]
        assert not query(db, "sweep_reenqueue").fetchall()


@pytest.mark.parametrize("expired_slot", [True, False])
def test_lease_sweeping(db, expired_slot):
    run = dispatch(db)
    for number in range(1, 4):
        token = uuid4()
        assert claim(db, run, token) == [(number,)]
        query(db, "attempt_insert", run, token, number)
        if expired_slot:
            db.execute("UPDATE check_runs SET scheduled_for=now()-interval '6 minutes'")
        assert not query(db, "sweep_abort").fetchall()
        assert not query(db, "sweep_reenqueue").fetchall()
        db.execute("UPDATE check_runs SET lease_expires_at=now()-interval '1 second'")
        if expired_slot or number == 3:
            break
        assert not query(db, "sweep_abort").fetchall()
        assert query(db, "sweep_reenqueue").fetchall() == [(run,)]
        assert not query(db, "sweep_reenqueue").fetchall()
        db.execute("UPDATE check_runs SET last_enqueued_at=now()-interval '2 seconds'")
    assert not claim(db, run, uuid4())
    assert query(db, "sweep_abort").fetchall() == [(run, "WORKER_LOST")]
    assert db.execute(
        "SELECT count(*) FROM check_attempts WHERE outcome='ABANDONED'"
    ).fetchone() == (number,)


def test_expired_queue(db):
    run = dispatch(db)
    db.execute("UPDATE check_runs SET scheduled_for=now()-interval '6 minutes'")
    assert not claim(db, run, uuid4())
    assert query(db, "sweep_abort").fetchall() == [(run, "NEVER_STARTED")]


def test_soft_abort(db):
    run = dispatch(db)
    token = uuid4()
    assert claim(db, run, token)
    query(db, "attempt_insert", run, token, 1)
    assert query(db, "abort_run", run, token, "TIME_LIMIT").fetchall() == [(run,)]
    assert db.execute("SELECT outcome,error_type FROM check_attempts").fetchone() == (
        "ABANDONED",
        "TIME_LIMIT",
    )


@pytest.mark.parametrize(
    "change",
    [
        "attempt_number=0",
        "claim_number=0",
        "response_time_ms=-1",
        "outcome='INVALID'",
    ],
)
def test_attempt_constraints(db, change):
    run, token = dispatch(db), uuid4()
    assert claim(db, run, token)
    query(db, "attempt_insert", run, token, 1)
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE check_attempts SET " + change)


@pytest.mark.parametrize("action", ["edit", "pause", "delete"])
def test_finalization_guards(db, action):
    run, token = dispatch(db), uuid4()
    assert claim(db, run, token)
    query(db, "attempt_insert", run, token, 1)
    if action == "delete":
        db.execute("DELETE FROM monitors WHERE id=1")
        assert not query(db, "lock_monitor", 1).fetchall()
        assert not query(db, "attempt_insert", run, token, 2).fetchall()
        assert not db.execute("SELECT 1 FROM check_attempts").fetchall()
        return
    db.execute("UPDATE monitors SET next_check_at=now()")
    queued = dispatch(db)
    with db.transaction():
        if action == "pause":
            db.execute("UPDATE monitors SET is_active=false")
            reason = "PAUSED"
        else:
            db.execute("UPDATE monitors SET config_version=2")
            reason = "CONFIG_CHANGED"
        assert query(db, "abort_queued", 1, reason).fetchall() == [(queued,)]
    with db.transaction():
        active, version = query(db, "lock_monitor", 1).fetchone()
        assert query(db, "lock_run", run, token).fetchone() == (run, 1)
        if action == "pause":
            assert not active and version == 1
            assert query(db, "finish_run", run, "UP", 200, 12, None).rowcount == 1
        else:
            assert version == 2
            assert query(db, "abort_run", run, token, reason).fetchall() == [(run,)]
        assert db.execute(
            "SELECT current_status,last_checked_at FROM monitors"
        ).fetchone() == ("UNKNOWN", None)
