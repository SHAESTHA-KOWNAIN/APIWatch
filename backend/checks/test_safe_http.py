"""Production NFR-6 and §3.9 tests adapted from the reconstructed Appendix A spike. Synthetic DNS and fixture-owned sockets only."""

import socket
import ssl
import subprocess
import tempfile
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import dns.exception
import dns.resolver
import httpcore
import pytest

import dns.asyncresolver
import dns.message
import dns.rrset
from celery.exceptions import SoftTimeLimitExceeded
from . import safe_http as ref

PUBLIC = "8.8.8.8"
BASE = "https://fixture.example"


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "127.0.0.1",
        "10.1.2.3",
        "172.16.1.1",
        "192.168.0.1",
        "100.64.0.1",
        "169.254.169.254",
        "192.0.2.1",
        "198.18.0.1",
        "198.51.100.1",
        "203.0.113.1",
        "224.1.1.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fd00::1",
        "fe80::1",
        "ff02::1",
        "2001:db8::1",
        "::ffff:8.8.8.8",
        "64:ff9b::808:808",
        "64:ff9b:1::1",
        "2002:0808:0808::1",
        "2001:0:1234::1",
        "::ffff:127.0.0.1",
        "fc00::1",
    ],
)
def test_blocked(ip):
    host = f"[{ip}]" if ":" in ip else ip
    assert observe("http://" + host) == (None, "BLOCKED_URL")


@pytest.mark.parametrize("ip", [PUBLIC, "1.1.1.1", "2606:4700:4700::1111"])
def test_public(ip, monkeypatch):
    dial = Mock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", dial)
    assert observe("http://" + (f"[{ip}]" if ":" in ip else ip)) == (
        None,
        "CONNECTION_REFUSED",
    )
    assert dial.call_args.args[0] == ip


def observe(url=BASE, seconds=2, redirects=2, resolver=None):
    return ref.observe(
        dict(url=url, timeout_seconds=seconds, max_redirects=redirects),
        resolver=resolver,
    )


@pytest.fixture(autouse=True)
def guard(monkeypatch):
    original = socket.socket.connect

    def connect(sock, addr):
        assert addr[0] == "127.0.0.1"
        return original(sock, addr)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(
        socket, "getaddrinfo", Mock(side_effect=AssertionError("system lookup"))
    )
    monkeypatch.setattr(
        dns.asyncresolver, "resolve", Mock(side_effect=AssertionError("unexpected DNS"))
    )


@pytest.fixture(scope="module")
def tls():
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        key, cert = directory / "key", directory / "cert"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=fixture.example",
                "-addext",
                "subjectAltName=DNS:fixture.example",
                "-keyout",
                key,
                "-out",
                cert,
            ],
            check=True,
            timeout=10,
            stderr=subprocess.PIPE,
        )
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, key)
        client = ssl.create_default_context(cafile=cert)
        return server, client


@pytest.fixture
def fixture(tls, monkeypatch):
    server, client = tls
    state = SimpleNamespace(
        addresses=[PUBLIC],
        connections=[],
        hosts=[],
        sni=[],
        answers=[],
        redirect=None,
        slow=False,
        threads=[],
        errors=[],
    )
    server.set_servername_callback(lambda sock, name, ctx: state.sni.append(name))

    def serve(listener, secure):
        try:
            with listener:
                listener.settimeout(3)
                stream, _ = listener.accept()
            stream.settimeout(3)
            with stream:
                if secure:
                    stream = server.wrap_socket(stream, server_side=True)
                with stream:
                    request = b""
                    while b"\r\n\r\n" not in request:
                        chunk = stream.recv(2048)
                        if not chunk:
                            return
                        request += chunk
                    state.request = request.splitlines()[0]
                    state.hosts.append(
                        next(
                            line.split(b": ", 1)[1]
                            for line in request.splitlines()
                            if line.lower().startswith(b"host:")
                        )
                    )
                    if state.slow:
                        for byte in b"HTTP/1.1 200 OK\r\n\r\n":
                            stream.sendall(bytes([byte]))
                            time.sleep(0.11)
                    elif state.redirect:
                        stream.sendall(
                            b"HTTP/1.1 302 Found\r\nLocation: "
                            + state.redirect.encode()
                            + b"\r\nConnection: close\r\n\r\n"
                        )
                    else:
                        stream.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n"
                        )
        except BrokenPipeError, ConnectionResetError, ssl.SSLError:
            pass
        except (OSError, StopIteration) as exc:
            state.errors.append(exc)

    original = ref.SafeBackend._connect_ip

    class FixtureBackend(ref.SafeBackend):
        def _connect_ip(self, ip, port, timeout, local_address, socket_options):
            assert ip == PUBLIC
            state.connections.append((ip, port, timeout))
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            worker = threading.Thread(
                target=serve, args=(listener, port == 443), daemon=True
            )
            state.threads.append(worker)
            worker.start()
            return original(
                self, "127.0.0.1", listener.getsockname()[1], timeout, None, None
            )

    def resolve(host, remaining):
        state.answers.append((host, remaining))
        if callable(state.addresses):
            return state.addresses(host)
        return state.addresses

    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", FixtureBackend._connect_ip)
    monkeypatch.setattr(ref.ssl, "create_default_context", lambda: client)
    monkeypatch.setattr(ref.ssrf, "resolve_addresses", resolve)
    monkeypatch.setenv("HTTP_PROXY", "http://unused.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "http://unused.invalid")
    yield state
    for worker in state.threads:
        worker.join(timeout=4)
        assert not worker.is_alive()
    assert not state.errors


def test_tls_rebinding(fixture):
    assert observe() == (200, None)
    assert fixture.hosts == [b"fixture.example"] and fixture.sni == ["fixture.example"]
    fixture.addresses = ["127.0.0.1"]
    assert observe() == (None, "BLOCKED_URL")
    assert len(fixture.connections) == 1 and len(fixture.answers) == 2


def test_wrong_certificate(fixture):
    assert observe("https://wrong.example") == (None, "TLS_ERROR")
    assert fixture.sni == ["wrong.example"] and not fixture.hosts


def test_idna(fixture):
    assert observe("http://Faß.Example.:8080/é?q=1#hide") == (200, None)
    assert fixture.hosts == [b"xn--fa-hia.example:8080"]
    assert fixture.request == b"GET /%C3%A9?q=1 HTTP/1.1"


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254",
        "http://127.1",
        "file:///secret",
        "//user:pass@fixture.example",
        "//[::1]",
        "http:///bad",
        "///bad",
        "https://bad:99999",
        "https://bad%41",
        "http://0x7f000001",
        "http://2130706433",
        "http://0177.0.0.1",
    ],
)
def test_reject(fixture, target, caplog):
    fixture.redirect = target + "?secret=private"
    assert observe(BASE + "/?secret=private") == (None, "BLOCKED_URL")
    assert len(fixture.connections) == 1 and "private" not in caplog.text


def test_relative(fixture):
    fixture.redirect = "../next"

    def resolve(host):
        if len(fixture.answers) == 2:
            fixture.redirect = None
        return [PUBLIC]

    fixture.addresses = resolve
    assert observe(BASE + "/a/b", redirects=1) == (200, None)
    assert fixture.request == b"GET /next HTTP/1.1"
    assert fixture.answers[0][1] > fixture.answers[1][1] > 0


def test_loop(fixture):
    fixture.redirect = "/again"
    assert observe(redirects=0) == (302, None)
    assert observe() == (None, "TOO_MANY_REDIRECTS")
    assert len(fixture.connections) == 4


def test_redirect_mixed(fixture):
    fixture.redirect = "//next.example/"
    fixture.addresses = lambda host: (
        [PUBLIC] if host == "fixture.example" else [PUBLIC, "::1"]
    )
    assert observe() == (None, "BLOCKED_URL")
    assert len(fixture.connections) == 1


def test_drip(fixture):
    fixture.slow = True
    start = time.monotonic()
    assert observe("http://fixture.example", seconds=1) == (None, "TIMEOUT")
    elapsed = time.monotonic() - start
    print("TCP drip", round(elapsed, 3))
    assert 0.95 <= elapsed < 1.6


@pytest.mark.parametrize("answer", [[], None, [PUBLIC, "garbage"], [None]])
def test_invalid_dns(answer):
    assert observe(resolver=lambda *_: answer) == (None, "DNS_ERROR")


@pytest.mark.parametrize(
    "mode", ["success", "mixed", "empty", "nxdomain", "servfail", "timeout"]
)
def test_dns_wire(mode, monkeypatch):
    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = ["127.0.0.1"]
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(0.1)
    resolver.port = server.getsockname()[1]
    seen = []
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                data, addr = server.recvfrom(2048)
            except TimeoutError:
                continue
            query = dns.message.from_wire(data)
            q = query.question[0]
            family = q.rdtype.name
            seen.append(family)
            answer = dns.message.make_response(query)
            if mode == "timeout" and family == "AAAA":
                continue
            if mode == "nxdomain":
                answer.set_rcode(dns.rcode.NXDOMAIN)
            elif mode == "servfail" and family == "AAAA":
                answer.set_rcode(dns.rcode.SERVFAIL)
            elif mode != "empty":
                ip = (
                    PUBLIC
                    if family == "A"
                    else ("::1" if mode == "mixed" else "2606:4700:4700::1111")
                )
                answer.answer.append(dns.rrset.from_text(q.name, 10, "IN", family, ip))
            server.sendto(answer.to_wire(), addr)

    thread = threading.Thread(target=serve)
    thread.start()
    dial = Mock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", dial)
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolver.resolve)
    try:
        outcome = observe(seconds=1)
    finally:
        stop.set()
        thread.join(2)
        server.close()
    assert seen and seen[0] == "A" and not thread.is_alive()
    if mode != "nxdomain":
        assert "AAAA" in seen
    if mode == "success":
        assert [call.args[0] for call in dial.call_args_list] == [
            PUBLIC,
            "2606:4700:4700::1111",
        ]
        assert dial.call_args_list[0].args[2] > dial.call_args_list[1].args[2]
    else:
        dial.assert_not_called()
        assert outcome == (None, "BLOCKED_URL" if mode == "mixed" else "DNS_ERROR")


def test_cancel(monkeypatch):
    with pytest.raises(SoftTimeLimitExceeded):
        observe(resolver=Mock(side_effect=SoftTimeLimitExceeded))
    raw = Mock()
    raw.start_tls.side_effect = SoftTimeLimitExceeded
    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", Mock(return_value=raw))
    with pytest.raises(SoftTimeLimitExceeded):
        observe(resolver=lambda *_: [PUBLIC])
    raw.close.assert_called()


def test_deadline(monkeypatch):
    clock = Mock(return_value=1)
    monkeypatch.setattr(ref, "time", SimpleNamespace(monotonic=clock))

    def resolve(host, remaining):
        assert remaining == 5
        clock.return_value = 2
        return [PUBLIC]

    backend = ref.SafeBackend(resolve, 6)
    raw = Mock()
    backend._connect_ip = Mock(return_value=raw)
    stream = backend.connect_tcp("fixture.example", 443)
    backend._connect_ip.assert_called_once_with(PUBLIC, 443, 4, None, None)
    clock.return_value = 3
    secure = stream.start_tls(None, "fixture.example")
    raw.start_tls.assert_called_once_with(None, "fixture.example", timeout=3)
    clock.return_value = 4
    secure.write(b"GET")
    raw.start_tls.return_value.write.assert_called_once_with(b"GET", timeout=2)
    clock.return_value = 5
    secure.read(10)
    raw.start_tls.return_value.read.assert_called_once_with(10, timeout=1)
    clock.return_value = 6
    with pytest.raises(httpcore.ReadTimeout):
        secure.read(10)
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("fixture.example", 443)


def test_resolver_exhausts_budget(monkeypatch):
    clock = Mock(return_value=1)
    monkeypatch.setattr(ref, "time", SimpleNamespace(monotonic=clock))

    def resolve(host, remaining):
        assert remaining == 1
        clock.return_value += remaining
        return [PUBLIC]

    backend = ref.SafeBackend(resolve, 2)
    backend._connect_ip = Mock()
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("fixture.example", 443)
    backend._connect_ip.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://user:secret@fixture.example/",
        "http://%66ixture.example",
        "http://[fe80::1%25eth0]",
        "http://fixture.example:0",
        "http://fixture.example:",
        "http://fixture.example:abc",
        "http://[::1]bad",
        "https://@fixture.example",
        "ftp://fixture.example/",
    ],
)
def test_bad_initial(fixture, url):
    assert observe(url) == (None, "BLOCKED_URL")
    assert not fixture.answers and not fixture.connections


def test_late_dns(monkeypatch):
    clock = Mock(return_value=10)
    monkeypatch.setattr(ref, "time", SimpleNamespace(monotonic=clock))

    def answer(*args):
        clock.return_value = 13
        return [PUBLIC]

    dial = Mock()
    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", dial)
    assert observe(resolver=answer) == (None, "TIMEOUT")
    dial.assert_not_called()


def test_closes_on_read_failure(monkeypatch, caplog):
    raw = Mock()
    raw.get_extra_info.return_value = None
    raw.read.side_effect = OSError("sensitive-value")
    monkeypatch.setattr(ref.SafeBackend, "_connect_ip", Mock(return_value=raw))
    assert observe("http://8.8.8.8/?secret=sensitive-value") == (
        None,
        "CONNECTION_REFUSED",
    )
    raw.close.assert_called()
    assert "sensitive-value" not in caplog.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "mode,expected",
    [
        ("wrong", "TLS_ERROR"),
        ("redirect", "BLOCKED_URL"),
        ("loop", "TOO_MANY_REDIRECTS"),
        ("status", "HTTP_STATUS"),
    ],
)
def test_recording(fixture, django_user_model, mode, expected, caplog):
    from . import sql, tasks
    from .models import CheckAttempt, CheckRun
    from monitors.models import Monitor

    owner = django_user_model.objects.create_user(email="test@fixture.invalid")
    url = "https://wrong.example" if mode == "wrong" else BASE
    Monitor.objects.create(
        owner=owner,
        name="test",
        url=url + "/?secret=sensitive-value",
        expected_status_codes="204",
        retry_count=0,
        max_redirects=1,
    )
    if mode == "redirect":
        fixture.redirect = "http://user:sensitive-value@fixture.example/"
    if mode == "loop":
        fixture.redirect = "/next?secret=sensitive-value"
    pk = sql.execute(sql.DISPATCH)[0][0]
    tasks.run_check(pk)
    run = CheckRun.objects.get()
    attempt = CheckAttempt.objects.get()
    assert run.status == "DOWN" and attempt.outcome == "FAILURE"
    assert (
        run.error_type == attempt.error_type == expected
        and attempt.error_message is None
    )
    assert "sensitive-value" not in caplog.text
