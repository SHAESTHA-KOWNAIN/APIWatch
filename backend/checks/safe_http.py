"""Runtime destination policy and headers-only GET (Architecture §3.9, Appendix A)."""

import ipaddress
import logging
import socket
import ssl
import time
from urllib.parse import quote, urlsplit, urljoin

import dns.exception
import httpcore
from monitors import ssrf


# httpcore DEBUG traces include response headers (including Location).
for _name in ("httpcore.http11", "httpcore.connection"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class DNSFailure(Exception):
    pass


class BlockedAddress(Exception):
    pass


class _SocketStream(httpcore.NetworkStream):
    """A numeric socket only. sendall applies one timeout to the entire buffer."""

    def __init__(self, sock):
        self.sock = sock

    def read(self, max_bytes, timeout=None):
        self.sock.settimeout(timeout)
        return self.sock.recv(max_bytes)

    def write(self, buffer, timeout=None):
        self.sock.settimeout(timeout)
        self.sock.sendall(buffer)

    def start_tls(self, ssl_context, server_hostname, timeout=None):
        self.sock.settimeout(timeout)
        self.sock = ssl_context.wrap_socket(self.sock, server_hostname=server_hostname)
        return self

    def get_extra_info(self, info):
        if info == "ssl_object" and isinstance(self.sock, ssl.SSLSocket):
            return self.sock
        return None

    def close(self):
        self.sock.close()


class _DeadlineStream(httpcore.NetworkStream):
    """Clamps every socket operation to the attempt's remaining time."""

    def __init__(self, inner, deadline):
        self._inner, self._deadline = inner, deadline

    def _left(self, t, exc):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise exc("attempt deadline exceeded")
        return left if t is None else min(t, left)

    def read(self, max_bytes, timeout=None):
        return self._inner.read(
            max_bytes, timeout=self._left(timeout, httpcore.ReadTimeout)
        )

    def write(self, buffer, timeout=None):
        return self._inner.write(
            buffer, timeout=self._left(timeout, httpcore.WriteTimeout)
        )

    def close(self):
        self._inner.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        try:
            t = self._left(timeout, httpcore.ConnectTimeout)
            secure = self._inner.start_tls(ssl_context, server_hostname, timeout=t)
            return _DeadlineStream(secure, self._deadline)
        except BaseException:
            # A failed handshake has no pool-owned stream yet. Always propagate cancellation.
            self.close()
            raise

    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)


class SafeBackend(httpcore.NetworkBackend):
    """Resolve, validate every address, connect to a validated IP. The URL's hostname is untouched,
    so httpcore still uses it for SNI and certificate verification."""

    def __init__(self, resolve, deadline):
        super().__init__()
        self._resolve, self._deadline = resolve, deadline

    def _left(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ConnectTimeout("attempt deadline exceeded")
        return left

    def _connect_ip(
        self, ip, port, timeout, local_address, socket_options
    ):  # seam for tests
        address = ipaddress.ip_address(ip)
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(min(timeout, self._left()))
            sock.connect((str(address), port))
            return _SocketStream(sock)
        except BaseException:
            sock.close()
            raise

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        remaining = self._left()
        try:
            addrs = self._resolve(host, remaining)
            if not isinstance(addrs, (list, tuple)) or not addrs:
                raise DNSFailure
            for address in addrs:
                if not isinstance(address, str) or "%" in address:
                    raise DNSFailure
                ipaddress.ip_address(address)
        except dns.exception.DNSException, OSError, ValueError:
            raise DNSFailure from None
        if not all(ssrf.is_allowed_ip(address) for address in addrs):
            raise BlockedAddress
        last = None
        for a in addrs:
            left = self._left()
            try:
                stream = self._connect_ip(
                    a,
                    port,
                    left if timeout is None else min(timeout, left),
                    local_address,
                    socket_options,
                )
                return _DeadlineStream(stream, self._deadline)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as e:
                last = e
        self._left()
        raise last


REDIRECTS = (301, 302, 303, 307, 308)


def _destination(url):
    host, literal = ssrf._parse_host(url)
    parts = urlsplit(url)
    authority = f"[{host}]" if ":" in host else host
    port = parts.port
    if port and port != (443 if parts.scheme == "https" else 80):
        authority += f":{port}"
    target = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        target += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    request = httpcore.URL(scheme=parts.scheme, host=host, port=port, target=target)
    return host, literal, authority, request


def _redirect(base, location):
    value = location.decode("utf-8")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value):
        raise BlockedAddress
    parts = urlsplit(value)
    # urljoin would silently repair an empty authority or same-scheme "http:path".
    if (parts.scheme or value.startswith("//")) and not parts.netloc:
        raise BlockedAddress
    return urljoin(base, value)


def fetch_status(config, *, resolver=None):
    deadline = time.monotonic() + config["timeout_seconds"]
    url = config["url"]
    context = ssl.create_default_context()
    for hop in range(config["max_redirects"] + 1):
        if time.monotonic() >= deadline:
            raise httpcore.ConnectTimeout
        host, literal, authority, request = _destination(url)

        def resolve(name, remaining):
            if name != host:
                raise BlockedAddress
            if literal:
                return [name]
            return (resolver or ssrf.resolve_addresses)(host, remaining)

        backend = SafeBackend(resolve, deadline)
        with httpcore.ConnectionPool(
            network_backend=backend,
            ssl_context=context,
            max_connections=1,
            max_keepalive_connections=0,
        ) as pool:
            with pool.stream(
                "GET",
                request,
                headers=[
                    (b"Host", authority.encode("ascii")),
                    (b"User-Agent", b"APIWatch/1.2"),
                ],
            ) as response:
                status = response.status
                locations = [v for k, v in response.headers if k.lower() == b"location"]
        if time.monotonic() >= deadline:
            raise httpcore.ReadTimeout
        if status not in REDIRECTS or not config["max_redirects"] or not locations:
            return status, None
        if len(locations) != 1:
            raise BlockedAddress
        if not locations[0]:
            return status, None
        if hop == config["max_redirects"]:
            return None, "TOO_MANY_REDIRECTS"
        url = _redirect(url, locations[0])


def observe(config, *, resolver=None):
    try:
        return fetch_status(config, resolver=resolver)
    except DNSFailure:
        return None, "DNS_ERROR"
    except ssl.SSLError:
        return None, "TLS_ERROR"
    except BlockedAddress, ValueError, httpcore.LocalProtocolError:
        return None, "BLOCKED_URL"
    except httpcore.TimeoutException, TimeoutError:
        return None, "TIMEOUT"
    except httpcore.NetworkError, httpcore.ProtocolError, OSError:
        return None, "CONNECTION_REFUSED"
