"""Reconstructed Appendix A checks. Synthetic DNS and fixture-owned sockets only."""

import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import dns.exception
import dns.resolver
import httpcore
import pytest

import appendix_transport as ref

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from monitors import ssrf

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
    assert not ref.is_allowed_ip(ip) and not ssrf.is_allowed_ip(ip)


@pytest.mark.parametrize("ip", [PUBLIC, "1.1.1.1", "2606:4700:4700::1111"])
def test_public(ip):
    assert ref.is_allowed_ip(ip) and ssrf.is_allowed_ip(ip)


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tls")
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
    key.unlink()
    cert.unlink()
    directory.rmdir()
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
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass
        except (OSError, StopIteration) as exc:
            state.errors.append(exc)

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
            return super()._connect_ip(
                "127.0.0.1", listener.getsockname()[1], timeout, None, None
            )

    def resolve(host, remaining):
        # Phase 2 syntax policy on every hop, including ambiguous numeric names.
        try:
            parsed, literal = ssrf._parse_host(
                "http://" + (f"[{host}]" if ":" in host else host)
            )
        except ValueError:
            raise ref.BadURL("invalid authority") from None
        state.answers.append((parsed, remaining))
        if literal:
            return [parsed]
        if parsed == "internal.example":
            return ["10.0.0.1"]
        if isinstance(state.addresses, dns.exception.DNSException):
            raise httpcore.ConnectError("DNS_ERROR") from None
        return state.addresses

    def fetch(url=BASE, seconds=2, redirects=2):
        return ref.fetch_status(
            url,
            resolve=resolve,
            deadline_seconds=seconds,
            max_redirects=redirects,
            ssl_context=client,
            is_allowed=ssrf.is_allowed_ip,
            backend_factory=FixtureBackend,
        )

    state.fetch = fetch
    monkeypatch.setenv("HTTPS_PROXY", "http://unused.invalid")
    yield state
    for worker in state.threads:
        worker.join(timeout=4)
        assert not worker.is_alive()
    assert not state.errors


def test_real_tls_rebinding(fixture):
    assert fixture.fetch() == (200, 0)
    assert fixture.hosts == [b"fixture.example"] and fixture.sni == ["fixture.example"]
    assert fixture.connections[0][:2] == (PUBLIC, 443)
    fixture.addresses = ["127.0.0.1"]
    with pytest.raises(ref.BlockedAddress):
        fixture.fetch()
    assert len(fixture.connections) == 1 and len(fixture.answers) == 2


def test_wrong_certificate(fixture):
    with pytest.raises(httpcore.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        fixture.fetch("https://wrong.example")
    assert fixture.sni == ["wrong.example"] and not fixture.hosts


@pytest.mark.parametrize(
    "target",
    [
        "http://internal.example",
        "http://169.254.169.254",
        "file:///tmp/example",
        "http://127.1",
    ],
)
def test_redirect_recheck(fixture, target):
    fixture.redirect = target
    with pytest.raises((ref.BlockedAddress, ref.BadURL)):
        fixture.fetch()
    assert len(fixture.connections) == 1


def test_redirect_limit(fixture):
    fixture.redirect = "/again"
    with pytest.raises(ref.TooManyRedirects):
        fixture.fetch()
    assert len(fixture.connections) == 3
    times = [remaining for _, remaining in fixture.answers]
    assert times[0] > times[1] > times[2] > 0


@pytest.mark.parametrize(
    "host", ["127.1", "2130706433", "0177.0.0.1", "0x7f000001", "[::ffff:8.8.8.8]"]
)
def test_numeric(fixture, host):
    with pytest.raises((ref.BadURL, ref.BlockedAddress)):
        fixture.fetch("http://" + host)
    assert not fixture.connections


@pytest.mark.parametrize(
    "answers,kind",
    [
        ([PUBLIC, "::1"], ref.BlockedAddress),
        ([], httpcore.ConnectError),
        (dns.resolver.NXDOMAIN(), httpcore.ConnectError),
        (dns.exception.Timeout(), httpcore.ConnectError),
    ],
)
def test_dns_privacy(fixture, answers, kind):
    fixture.addresses = answers
    with pytest.raises(kind) as error:
        fixture.fetch(BASE + "/health?private=token#hidden")
    assert not fixture.connections
    if kind is httpcore.ConnectError:
        assert str(error.value).startswith("DNS_ERROR")
    assert "private" not in str(error.value) and "hidden" not in str(error.value)
    with pytest.raises(ref.BadURL) as credentials:
        fixture.fetch("http://user:secret@fixture.example/?token")
    assert "secret" not in str(credentials.value) and "token" not in str(
        credentials.value
    )


def test_drip(fixture):
    fixture.slow = True
    start = time.monotonic()
    with pytest.raises(httpcore.ReadTimeout):
        fixture.fetch("http://fixture.example", seconds=1)
    elapsed = time.monotonic() - start
    print("real TCP header timeout", round(elapsed, 3), "s")
    assert 0.95 <= elapsed < 1.5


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
