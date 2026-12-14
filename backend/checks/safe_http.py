"""Stage 3a validated dial and deadline wrapper from Architecture Appendix A."""

import ssl
import time
from urllib.parse import urlsplit, urljoin

import dns.exception
import httpcore
from monitors import ssrf


class BlockedAddress(Exception):
    pass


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
        t = self._left(timeout, httpcore.ConnectTimeout)
        return _DeadlineStream(
            self._inner.start_tls(ssl_context, server_hostname, timeout=t),
            self._deadline,
        )

    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)


class SafeBackend(httpcore.SyncBackend):
    """Resolve, validate every address, connect to a validated IP. The URL's hostname is untouched,
    so httpcore still uses it for SNI and certificate verification."""

    def __init__(self, resolve, deadline, is_allowed=ssrf.is_allowed_ip):
        super().__init__()
        self._resolve, self._deadline, self._is_allowed = resolve, deadline, is_allowed

    def _left(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ConnectTimeout("attempt deadline exceeded")
        return left

    def _connect_ip(
        self, ip, port, timeout, local_address, socket_options
    ):  # seam for tests
        return super().connect_tcp(
            ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        addrs = self._resolve(host, self._left())  # resolved here, once per connection
        if not addrs:
            raise httpcore.ConnectError("DNS_ERROR: no addresses")
        for a in addrs:  # any restricted address rejects the whole name
            if not self._is_allowed(a):
                raise BlockedAddress("blocked destination")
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
            except httpcore.ConnectError as e:
                last = e
        raise last


REDIRECTS = (301, 302, 303, 307, 308)


def fetch_status(config):
    deadline = time.monotonic() + config["timeout_seconds"]
    url = config["url"]
    context = ssl.create_default_context()
    for hop in range(config["max_redirects"] + 1):
        host, literal = ssrf._parse_host(url)
        parts = urlsplit(url)
        if not url.isascii() or parts.hostname != host:
            raise BlockedAddress

        def resolve(name, remaining):
            if name != host:
                raise BlockedAddress
            if literal:
                return [name]
            try:
                return ssrf.resolve_addresses(name, remaining)
            except dns.exception.DNSException, OSError:
                raise httpcore.ConnectError("DNS_ERROR") from None

        backend = SafeBackend(resolve, deadline)
        with httpcore.ConnectionPool(
            network_backend=backend,
            ssl_context=context,
            max_connections=1,
            max_keepalive_connections=0,
        ) as pool:
            with pool.stream(
                "GET",
                parts._replace(fragment="").geturl(),
                headers=[(b"User-Agent", b"APIWatch/1.2")],
            ) as response:
                status = response.status
                location = next(
                    (v for k, v in response.headers if k.lower() == b"location"), None
                )
        if status not in REDIRECTS or not location or not config["max_redirects"]:
            return status, None
        if hop == config["max_redirects"]:
            return None, "TOO_MANY_REDIRECTS"
        # Stage 3a accepts ordinary ASCII locations only.
        if any(c <= 32 or c >= 127 for c in location):
            raise BlockedAddress
        url = urljoin(url, location.decode("ascii"))


def observe(config):
    try:
        return fetch_status(config)
    except BlockedAddress, ValueError:
        return None, "BLOCKED_URL"
    except httpcore.TimeoutException, TimeoutError:
        return None, "TIMEOUT"
    except httpcore.ConnectError as exc:
        if str(exc).startswith("DNS_ERROR"):
            return None, "DNS_ERROR"
        if isinstance(exc.__cause__, ssl.SSLError) or "SSL" in str(exc):
            return None, "TLS_ERROR"
        return None, "CONNECTION_REFUSED"
    except ssl.SSLError:
        return None, "TLS_ERROR"
    except httpcore.NetworkError, httpcore.ProtocolError, OSError:
        return None, "CONNECTION_REFUSED"
