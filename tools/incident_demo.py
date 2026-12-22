"""Loopback-only dashboard acceptance against the disposable engine trial."""

import json
import threading
from time import monotonic
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.wsgi import get_wsgi_application
from django.utils import timezone

from rest_framework.test import APIClient

from checks.models import CheckRun
from checks.tasks import dispatch
from incidents.models import Incident
from monitors.models import Monitor
from monitors.services import set_monitor_active

START = b"""<!doctype html><title>APIWatch fixture</title>Signing into disposable account...
<script type="module">
const account = {email:'dashboard@example.invalid',password:crypto.randomUUID()+'aB!'}
const {csrfToken} = await (await fetch('/api/auth/csrf')).json()
for (const action of ['register','login']) {
 const response = await fetch('/api/auth/'+action,{method:'POST',
 headers:{'Content-Type':'application/json','X-CSRFToken':csrfToken},body:JSON.stringify(account)})
 if (!response.ok) throw Error(action)
}
location.replace('/dashboard')
</script>"""

# Observe the unmodified production bundle without substituting API responses.
OBSERVER = b"""<script>
let previous = '', sending = false
async function observe() {
 if (sending) return
 const monitor = document.querySelector('[aria-labelledby="monitors-title"]')
 const history = document.querySelector('[aria-labelledby="history-title"]')
 const text = history?.innerText || ''
 const state = monitor && history ? [monitor.innerText.includes('Operational'),monitor.innerText.includes('Down'),
 text.includes('No incidents recorded.'),text.includes('Open, monitoring paused'),
 text.includes('1 open'),text.includes('1 resolved'),monitor.innerText.includes('No monitors yet')] : []
 const body = JSON.stringify({flags:state, hidden:document.hidden, focused:document.hasFocus(),
   error:Boolean(document.querySelector('[role=alert]'))})
 if (body === previous) return
 sending = true
 try {
   const response = await fetch('/observed',{method:'POST',body,keepalive:true})
   if (response.ok) previous = body
 } finally {
   sending = false
 }
}
document.addEventListener('visibilitychange', observe)
setInterval(observe,250)
</script>"""

FLAGS = (
    "operational",
    "down",
    "empty_history",
    "open_paused",
    "one_open",
    "one_resolved",
    "empty_monitors",
)


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def dashboard(wait, fixture, manual):
    settings.ALLOWED_HOSTS = ["127.0.0.1", "testserver"]
    root = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    index = (root / "index.html").read_bytes()
    assets = {
        "/assets/" + p.name: p for p in (root / "assets").iterdir() if p.is_file()
    }
    settings.SESSION_COOKIE_NAME = "apiwatch_trial_session"
    settings.CSRF_COOKIE_NAME = "apiwatch_trial_csrf"
    app = get_wsgi_application()
    seen = []

    def serve(env, respond):
        path = env["PATH_INFO"]
        if path.startswith("/api/"):
            return app(env, respond)
        content = "text/html"
        if path == "/start":
            body = START
        elif path == "/observed" and not manual and env["REQUEST_METHOD"] == "POST":
            data = json.loads(
                env["wsgi.input"].read(min(256, int(env["CONTENT_LENGTH"])))
            )
            flags = data.get("flags")
            if (
                isinstance(flags, list)
                and len(flags) in (0, len(FLAGS))
                and all(
                    type(value) is bool
                    for value in flags
                    + [data.get(k) for k in ("hidden", "focused", "error")]
                )
            ):
                seen.append((flags, data["hidden"], data["focused"], data["error"]))
            body = b""
        elif path in assets:
            body = assets[path].read_bytes()
            content = "text/css" if path.endswith(".css") else "text/javascript"
        elif path == "/ready":
            body = b"ready"
        else:
            body = index if manual else index + OBSERVER
        respond("200 OK", [("Content-Type", content), ("Cache-Control", "no-store")])
        return [body]

    with make_server("127.0.0.1", 8094, serve, handler_class=Quiet) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            print("Open http://127.0.0.1:8094/start", flush=True)
            users = get_user_model().objects.filter(email="dashboard@example.invalid")
            try:
                wait(users.exists, 120)
            except TimeoutError:
                raise TimeoutError(
                    "Registration missing. Open http://127.0.0.1:8094/start in Chrome."
                ) from None
            owner = users.get()
            monitor = Monitor.objects.create(
                owner=owner,
                name="Checkout API",
                url="http://public.example/check",
                retry_delay_seconds=1,
            )
            if manual:
                print(
                    "Commands: down, up, check, quit. Pause and resume in Chrome.",
                    flush=True,
                )
                while True:
                    command = input("Fixture> ").strip()
                    if command == "quit":
                        return
                    if command not in ("down", "up", "check"):
                        continue
                    if command != "check":
                        fixture["code"] = 503 if command == "down" else 204
                    Monitor.objects.filter(pk=monitor.pk, is_active=True).update(
                        next_check_at=timezone.now()
                    )
                    dispatch()
            else:
                exercise(monitor, fixture, seen, wait)
        finally:
            server.shutdown()
            thread.join(3)


def exercise(monitor, fixture, seen, wait):
    owner = monitor.owner
    args = dict(owner=owner, pk=monitor.pk)

    def check(number, status, attempts, paused=False):
        if number not in (1, 6):
            Monitor.objects.filter(pk=monitor.pk).update(next_check_at=timezone.now())
            dispatch()
        wait(
            lambda: (
                CheckRun.objects.filter(finished_at__isnull=False).count() == number
            ),
            40,
        )
        run = CheckRun.objects.latest("id")
        monitor.refresh_from_db()
        assert run.status == status and run.checkattempt_set.count() == attempts
        assert monitor.current_status == ("DOWN" if paused else status)
        print("PASS worker", number, status, attempts, flush=True)
        return run

    def screen(*flags):
        expected = [FLAGS[i] for i in flags]
        previous = monotonic()
        visible = 0
        hidden = False

        def matched():
            nonlocal previous, visible, hidden
            now = monotonic()
            if not hidden:
                visible += now - previous
            previous = now
            if seen:
                values, background, _, _ = seen[-1]
                if background != hidden:
                    hidden = background
                    print(
                        "Dashboard hidden. Restore Chrome."
                        if hidden
                        else "Dashboard visible.",
                        flush=True,
                    )
                if not hidden and values and all(values[i] for i in flags):
                    return True
            if visible >= 35:
                raise TimeoutError
            return False

        try:
            # React Query suspends polling in a hidden document. Bound wall time too.
            wait(matched, 125)
        except TimeoutError:
            values, hidden, focused, error = (
                seen[-1] if seen else ([], None, None, None)
            )
            health = (
                Monitor.objects.filter(pk=monitor.pk)
                .values_list("current_status", flat=True)
                .first()
            )
            opened = Incident.objects.filter(monitor=monitor, status="OPEN").count()
            raise TimeoutError(
                f"Dashboard expected={expected} latest={dict(zip(FLAGS, values))} "
                f"hidden={hidden} focused={focused} alert={error} visible_seconds={visible:.1f} "
                f"health={health} open_incidents={opened}"
            ) from None
        print("PASS dashboard", expected, seen[-1], flush=True)

    check(1, "UP", 1)
    screen(0, 2)
    fixture["sequence"] = [503, 503, 204]
    check(2, "UP", 3)
    assert not Incident.objects.exists()
    fixture["code"] = 503
    first = check(3, "DOWN", 3)
    incident = Incident.objects.get()
    assert (
        incident.opened_by_run_id == first.pk
        and incident.started_at == first.started_at
    )
    screen(1, 4)
    second = check(4, "DOWN", 3)
    before = Incident.objects.values().get()
    assert (
        before["id"] == incident.pk
        and before["failed_run_count"] == 2
        and before["last_failure_at"] == second.finished_at
    )
    # Pause while the fixture is holding the successful response.
    fixture["code"] = 204
    fixture["pause"] = lambda: set_monitor_active(**args, active=False)
    check(5, "UP", 1, True)
    assert (
        Incident.objects.values().get() == before
        and monitor.last_checked_at == second.finished_at
    )
    screen(3, 4)
    start = timezone.now()
    resumed = set_monitor_active(**args, active=True)
    assert start <= resumed.next_check_at <= timezone.now()
    restored = check(6, "UP", 1)
    incident.refresh_from_db()
    assert (
        incident.resolved_by_run_id == restored.pk
        and incident.ended_at == restored.finished_at
    )
    assert incident.duration_seconds == round(
        (incident.ended_at - incident.started_at).total_seconds()
    )
    screen(0, 5)
    fixture["code"] = 503
    check(7, "DOWN", 3)
    assert Incident.objects.get(status="OPEN").pk != incident.pk
    screen(1, 4, 5)
    path = f"/api/monitors/{monitor.pk}/"
    client = APIClient(enforce_csrf_checks=True)
    client.force_login(get_user_model().objects.get(email="engine@example.invalid"))
    assert client.get("/api/incidents/").json() == []
    assert client.get(path + "incidents/").status_code == 404
    client.force_login(owner)
    rows = client.get("/api/incidents/").json()
    assert len(rows) == 2 and rows == client.get(path + "incidents/").json()
    token = client.get("/api/auth/csrf").json()["csrfToken"]
    assert client.delete(path, HTTP_X_CSRFTOKEN=token).status_code == 204
    assert not Incident.objects.exists() and not CheckRun.objects.exists()
    screen(2, 6)
    print("PASS dashboard lifecycle, ownership and deletion", flush=True)
