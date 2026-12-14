"""Real PostgreSQL contention from the Phase 3 replacement matrix."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic
from uuid import uuid4

import psycopg

from spike_db import claim, query, seed


def race(connect, size, operation):
    gate = Barrier(size, timeout=10)

    def contender(_):
        with connect() as db:
            gate.wait()
            return db.info.backend_pid, operation(db)

    with ThreadPoolExecutor(size) as pool:
        results = list(pool.map(contender, range(size), timeout=60))
    assert len({pid for pid, _ in results}) == size
    return [rows for _, rows in results]


def test_dispatch_claim_resume(fixture_db):
    db, connect = fixture_db
    seed(db, 300)
    start = monotonic()
    batches = race(connect, 6, lambda conn: query(conn, "dispatch").fetchall())
    runs = sorted(run for batch in batches for (run,) in batch)
    assert len(runs) == len(set(runs)) == 300
    assert db.execute(
        "SELECT count(*),count(distinct monitor_id) FROM check_runs"
    ).fetchone() == (300, 300)
    print(
        "dispatch",
        [len(batch) for batch in batches],
        round(monotonic() - start, 3),
        "s",
    )
    for count in (1, 2):
        if count == 2:
            db.execute(
                "UPDATE check_runs SET lease_expires_at=now()-interval '1 second'"
            )
        start = monotonic()
        gate = Barrier(8, timeout=10)

        def compete(conn, gate=gate, count=count):
            wins = []
            for run in runs:
                token = uuid4()
                gate.wait()
                if claim(conn, run, token):
                    wins.append((run, token, count))
            return wins

        results = race(connect, 8, compete)
        winners = sorted(row for batch in results for row in batch)
        assert [row[0] for row in winners] == runs
        assert (
            db.execute(
                "SELECT id,lease_token,claim_count FROM check_runs ORDER BY id"
            ).fetchall()
            == winners
        )
        print(
            "claim round",
            count,
            "wins",
            [len(batch) for batch in results],
            "rejected",
            8 * len(runs) - len(winners),
            round(monotonic() - start, 3),
            "s",
        )


def test_siblings(db, cluster):
    _, connect = cluster
    (first,) = query(db, "dispatch").fetchone()
    db.execute("UPDATE monitors SET next_check_at=now()-interval '1 second'")
    (second,) = query(db, "dispatch").fetchone()
    with connect() as other, ThreadPoolExecutor(1) as pool:
        other.autocommit = False

        def contender():
            try:
                query(other, "claim", second, uuid4(), 70)
            except psycopg.errors.UniqueViolation as exc:
                assert exc.diag.constraint_name == "uq_one_running_run"
                try:
                    other.execute("SELECT 1")
                except psycopg.errors.InFailedSqlTransaction:
                    other.rollback()
                    return other.execute("SELECT 1").fetchone()
            raise AssertionError("Expected unique violation and failed transaction")

        with db.transaction():
            assert claim(db, first, uuid4()) == [(1,)]
            future = pool.submit(contender)
            end = monotonic() + 3
            while not db.execute(
                "SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))",
                (other.info.backend_pid,),
            ).fetchone()[0]:
                assert monotonic() < end
        assert future.result(timeout=7) == (1,)
        assert claim(db, second, uuid4()) == []
        assert db.execute("SELECT status FROM check_runs ORDER BY id").fetchall() == [
            ("RUNNING",),
            ("QUEUED",),
        ]
        print(
            "siblings: 1 unique violation, failed transaction, rollback, reuse, blocked claim 0 rows"
        )
