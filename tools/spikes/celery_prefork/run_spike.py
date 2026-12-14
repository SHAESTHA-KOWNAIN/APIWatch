"""Reconstructed §3.5 experiment. Run only through the isolated broker launcher."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import celery
import psycopg
import redis
from celery.exceptions import SoftTimeLimitExceeded

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from spike_db import claim, database, query, seed

port = int(os.environ["APIWATCH_SPIKE_PORT"])
password = os.environ["APIWATCH_SPIKE_PASSWORD"]
broker = f"redis://:{password}@127.0.0.1:{port}/0"
channel = os.environ.setdefault("SPIKE_CHANNEL", "spike_" + uuid4().hex)
app = celery.Celery("spike", broker=broker)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue=channel,
    task_ignore_result=True,
    broker_connection_retry_on_startup=False,
    broker_transport_options={
        "max_retries": 0,
        "socket_timeout": 3,
        "socket_connect_timeout": 3,
    },
)
bus = redis.Redis.from_url(
    broker, socket_timeout=3, socket_connect_timeout=3, decode_responses=True
)


@app.task(bind=True, name="spike.probe")
def probe(self, mode):
    task_id = self.request.id

    def emit(kind):
        event = [kind, os.getpid(), time.monotonic(), datetime.now(UTC).isoformat()]
        bus.rpush(task_id, json.dumps(event))

    emit("start")
    if mode == "kill":
        params = json.loads(os.environ["SPIKE_CONNECTION"])
        assert params["dbname"].startswith("apiwatch_spike_")
        with psycopg.connect(**params) as db:
            won = claim(db, int(os.environ["SPIKE_RUN"]), uuid4())
        if not won:
            assert self.request.delivery_info["redelivered"]
            emit("redelivered-blocked")
            return
        emit("claimed")
    if mode == "delay":
        time.sleep(4.5)
    elif mode != "ok":
        with_receiver, sender = socket.socketpair()
        with with_receiver, sender:
            try:
                emit("blocking")
                with_receiver.recv(1)
            except SoftTimeLimitExceeded:
                emit("soft")
                return
    emit("done")


def signal_child(parent, child, sig):
    # Pin the PID before checking live parentage and our random worker marker.
    fd = os.pidfd_open(child)
    try:
        proc = Path(f"/proc/{child}")
        if (
            parent.poll() is not None
            or int((proc / "stat").read_text().rsplit(")", 1)[1].split()[1])
            != parent.pid
            or os.getpgid(child) != parent.pid
            or f"SPIKE_CHANNEL={channel}".encode()
            not in (proc / "environ").read_bytes().split(b"\0")
        ):
            raise RuntimeError("Unverified worker child")
        signal.pidfd_send_signal(fd, sig)
        print(sig.name, child, datetime.now(UTC).isoformat())
    finally:
        os.close(fd)


def wait_for(predicate, seconds, description):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := predicate():
            return value
        time.sleep(0.04)
    raise AssertionError("Deadline exceeded: " + description)


class Trial:
    def __init__(self, mode, hard=3, soft=None):
        self.sent = time.monotonic()
        self.id = probe.apply_async(
            args=[mode],
            time_limit=hard,
            soft_time_limit=soft,
            retry=False,
            queue=channel,
        ).id
        print(mode, self.id, datetime.now(UTC).isoformat(), "hard", hard, "soft", soft)

    def events(self, kind):
        return [e for e in map(json.loads, bus.lrange(self.id, 0, -1)) if e[0] == kind]

    def event(self, kind, timeout=8):
        event = wait_for(lambda: self.events(kind), timeout, kind)[0]
        print(kind, event[1], event[3], "since publish", round(event[2] - self.sent, 3))
        return event


def experiment(worker, db, run):
    warm = Trial("ok")
    warm.event("done", 15)
    soft = Trial("soft", 5, 2)
    elapsed = soft.event("soft")[2] - soft.event("start")[2]
    print("soft elapsed", round(elapsed, 3))
    assert 1.8 <= elapsed < 3
    delay = Trial("delay", 8)
    delay.event("start")
    queued = Trial("ok")
    assert queued.event("start")[2] - queued.sent > 3
    queued.event("done")
    delay.event("done")

    def hard_kill(mode):
        trial = Trial(mode)
        _, pid, started, _ = trial.event("blocking")
        if mode == "stop":
            signal_child(worker, pid, signal.SIGSTOP)
        wait_for(lambda: not Path(f"/proc/{pid}").exists(), 9, "reap")
        elapsed = time.monotonic() - started
        print("reaped", pid, datetime.now(UTC).isoformat(), "after", round(elapsed, 3))
        assert 2.6 <= elapsed < 9
        assert not trial.events("done")
        Trial("ok").event("done", 10)
        return trial

    hard = hard_kill("hard")
    killed = Trial("kill", 25)
    _, pid, start, _ = killed.event("blocking")
    killed.event("claimed")
    signal_child(worker, pid, signal.SIGKILL)
    result = killed.event("redelivered-blocked", 14)
    assert result[2] - start <= 14 and result[1] != pid
    assert db.execute(
        "SELECT claim_count,lease_expires_at>now() FROM check_runs WHERE id=%s", (run,)
    ).fetchone() == (1, True)
    stopped = hard_kill("stop")
    time.sleep(max(0, killed.sent + 14 - time.monotonic()))
    counts = [len(trial.events("start")) for trial in (hard, killed, stopped)]
    print("deliveries hard/kill/stop", counts)
    assert counts == [1, 2, 1]
    Trial("ok").event("done")


def main():
    assert celery.__version__ == "5.7.0"

    def ready():
        try:
            return bus.ping()
        except redis.ConnectionError:
            return False

    wait_for(ready, 10, "isolated broker startup")
    assert bus.info("server")["redis_version"] == "7.4.12"
    assert bus.dbsize() == 0
    with database() as (db, _), tempfile.TemporaryFile(mode="w+") as log:
        seed(db)
        (run,) = query(db, "dispatch").fetchone()
        params = db.info.get_parameters()
        params["password"] = db.info.password
        env = dict(os.environ, SPIKE_CONNECTION=json.dumps(params), SPIKE_RUN=str(run))
        worker = subprocess.Popen(
            [sys.executable, __file__, "worker"],
            env=env,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        print("prefork parent", worker.pid, channel)
        try:
            experiment(worker, db, run)
        finally:
            if worker.poll() is None:
                for child in (
                    Path(f"/proc/{worker.pid}/task/{worker.pid}/children")
                    .read_text()
                    .split()
                ):
                    try:
                        signal_child(worker, int(child), signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                worker.terminate()
                try:
                    worker.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    for child in (
                        Path(f"/proc/{worker.pid}/task/{worker.pid}/children")
                        .read_text()
                        .split()
                    ):
                        signal_child(worker, int(child), signal.SIGKILL)
                    worker.kill()
                    worker.wait(timeout=5)
            log.seek(0)
            events = [
                line
                for line in log
                if any(
                    word in line
                    for word in (
                        "time limit",
                        "SIGKILL",
                        "SIGSTOP",
                        "WorkerLostError",
                        " ready.",
                    )
                )
            ]
            for line in events:
                if "redis://" not in line and password not in line:
                    print(line.strip()[:220])
            print("parent exited", worker.returncode)
        assert sum("Hard time limit" in line for line in events) >= 2
        assert any("Soft time limit" in line for line in events)
        assert bus.llen(channel) == 0
        print("PASS prefork matrix")


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        app.worker_main(
            [
                "worker",
                "--pool=prefork",
                "--concurrency=1",
                "-l",
                "INFO",
                "--without-gossip",
                "--without-mingle",
                "--without-heartbeat",
                "-n",
                channel + "@%h",
                "-Q",
                channel,
            ]
        )
    else:
        main()
