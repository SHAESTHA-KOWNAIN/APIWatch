"""Verbatim Architecture Appendix A extraction, test use only."""
# ruff: noqa: I001
import ipaddress, time, urllib.parse
import httpcore

class BlockedAddress(Exception):
    """Hostname resolved to (or URL points at) an address APIWatch must not contact."""

class TooManyRedirects(Exception): pass
class BadURL(Exception): pass

_EXTRA_BLOCKED = [ipaddress.ip_network(n) for n in (
    "::ffff:0:0/96",                    # IPv4-mapped IPv6 (blocked outright; never needed for public sites)
    "64:ff9b::/96", "64:ff9b:1::/48",   # NAT64
    "2002::/16",                        # 6to4
    "2001::/32",                        # Teredo
)]

def is_allowed_ip(ip) -> bool:
    ip = ipaddress.ip_address(ip)
    if not ip.is_global or ip.is_multicast:          # loopback, private, link-local, CGNAT, reserved, unspecified
        return False
    return not any(ip.version == n.version and ip in n for n in _EXTRA_BLOCKED)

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
        return self._inner.read(max_bytes, timeout=self._left(timeout, httpcore.ReadTimeout))
    def write(self, buffer, timeout=None):
        return self._inner.write(buffer, timeout=self._left(timeout, httpcore.WriteTimeout))
    def close(self):
        self._inner.close()
    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        t = self._left(timeout, httpcore.ConnectTimeout)
        return _DeadlineStream(self._inner.start_tls(ssl_context, server_hostname, timeout=t), self._deadline)
    def get_extra_info(self, info):
        return self._inner.get_extra_info(info)

class SafeBackend(httpcore.SyncBackend):
    """Resolve, validate every address, connect to a validated IP. The URL's hostname is untouched,
    so httpcore still uses it for SNI and certificate verification."""
    def __init__(self, resolve, deadline, is_allowed=is_allowed_ip):
        super().__init__()
        self._resolve, self._deadline, self._is_allowed = resolve, deadline, is_allowed

    def _left(self):
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ConnectTimeout("attempt deadline exceeded")
        return left

    def _connect_ip(self, ip, port, timeout, local_address, socket_options):   # seam for tests
        return super().connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                   socket_options=socket_options)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addrs = self._resolve(host, self._left())            # resolved here, once per connection
        if not addrs:
            raise httpcore.ConnectError("DNS_ERROR: no addresses")
        for a in addrs:                                      # any restricted address rejects the whole name
            if not self._is_allowed(a):
                raise BlockedAddress(f"{host} resolves to a blocked address")
        last = None
        for a in addrs:
            left = self._left()
            try:
                stream = self._connect_ip(a, port, left if timeout is None else min(timeout, left),
                                          local_address, socket_options)
                return _DeadlineStream(stream, self._deadline)
            except httpcore.ConnectError as e:
                last = e
        raise last

REDIRECTS = (301, 302, 303, 307, 308)

def fetch_status(url, *, resolve, deadline_seconds, max_redirects, ssl_context, is_allowed=is_allowed_ip,
                 backend_factory=SafeBackend):
    """Returns (final_status, hops). One hard wall-clock budget covers DNS, connect, TLS and all hops.
    Only the response headers are read; the body is never downloaded."""
    deadline = time.monotonic() + deadline_seconds
    backend = backend_factory(resolve, deadline, is_allowed)
    with httpcore.ConnectionPool(ssl_context=ssl_context, network_backend=backend,
                                 max_connections=1, keepalive_expiry=0.0) as pool:
        for hop in range(max_redirects + 1):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
                raise BadURL(f"rejected URL (scheme/credentials): {parts.scheme}://{parts.hostname}")
            left = deadline - time.monotonic()
            if left <= 0:
                raise httpcore.ConnectTimeout("attempt deadline exceeded")
            t = {"connect": left, "read": left, "write": left, "pool": left}
            with pool.stream("GET", url, headers=[(b"User-Agent", b"APIWatch/1.2")], extensions={"timeout": t}) as r:
                status = r.status
                loc = next((v.decode() for k, v in r.headers if k.lower() == b"location"), None)
            if status in REDIRECTS and loc and hop < max_redirects:
                url = urllib.parse.urljoin(url, loc)
                continue
            if status in REDIRECTS and loc:
                raise TooManyRedirects(f"more than {max_redirects} redirects")
            return status, hop
