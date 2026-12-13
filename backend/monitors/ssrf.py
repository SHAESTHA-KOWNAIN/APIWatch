"""Destination policy shared by creation checks and future per-connection checks."""

import asyncio
import ipaddress
import math
import re
import time
from urllib.parse import urlsplit

import dns.asyncresolver
import dns.exception
import dns.resolver
import idna
from django.core.exceptions import ValidationError


CREATION_DNS_LIFETIME = 5.0
_BLOCKED_IPV6 = tuple(
    ipaddress.ip_network(network)
    for network in (
        "::ffff:0:0/96",  # IPv4-mapped
        "64:ff9b::/96", "64:ff9b:1::/48",  # NAT64
        "2002::/16",  # 6to4
        "2001::/32",  # Teredo
    )
)
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Browser IPv4 parsing also treats a bare hexadecimal prefix as zero.
_NUMERIC_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]*)")


def is_allowed_ip(ip):
    """Fail closed for malformed input, special networks and transition mechanisms."""
    if not isinstance(ip, str) or "%" in ip:
        return False
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    if address.version == 6:
        return not address.is_site_local and not any(
            address in network for network in _BLOCKED_IPV6
        )
    return True


def resolve_addresses(host, lifetime_seconds):
    """Resolve both record types within one budget, without DNS search suffixes."""
    if not math.isfinite(lifetime_seconds) or lifetime_seconds <= 0:
        raise TimeoutError
    deadline = time.monotonic() + lifetime_seconds
    return asyncio.run(_resolve_addresses(host, deadline))


async def _resolve_addresses(host, deadline):
    addresses = []
    for record_type in ("A", "AAAA"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            # Cancel retry sleeps too, even when dnspython isn't doing I/O.
            async with asyncio.timeout(remaining):
                answer = await dns.asyncresolver.resolve(
                    host, record_type, lifetime=remaining, search=False,
                )
        except dns.resolver.NoAnswer:
            # NODATA is the only acceptable absence of one address family.
            continue
        addresses.extend(record.address for record in answer)
    # A late completion (including NODATA) can race the cancellation callback.
    if time.monotonic() >= deadline:
        raise TimeoutError
    return addresses


def _parse_host(url):
    # Reject controls before urlsplit can strip them and change the authority.
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise ValueError
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError
    if "@" in parts.netloc or "%" in parts.netloc or parts.netloc.endswith(":"):
        raise ValueError
    if parts.port == 0:  # Access also rejects non-numeric and out-of-range ports.
        raise ValueError

    host = parts.hostname
    if parts.netloc.startswith("["):
        if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parts.netloc):
            raise ValueError
        return str(ipaddress.IPv6Address(host)), True

    try:
        return str(ipaddress.IPv4Address(host)), True
    except ipaddress.AddressValueError:
        pass

    # Use nontransitional UTS #46 so e.g. sharp s isn't silently changed to ss.
    host = idna.encode(host, uts46=True, std3_rules=True).decode("ascii").removesuffix(".")
    labels = host.split(".")
    if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels):
        raise ValueError
    # An invalid numeric address must never be reinterpreted as a DNS name.
    if all(_NUMERIC_LABEL.fullmatch(label) for label in labels):
        raise ValueError
    return host, False


def validate_monitor_url(url, *, resolver=None):
    """Check creation-time DNS only. The engine must revalidate every connection."""
    try:
        host, literal = _parse_host(url)
    except ValueError:
        raise ValidationError(
            "Enter an HTTP or HTTPS URL with a valid host and port and no credentials.",
            code="invalid_url",
        ) from None

    if literal:
        addresses = [host]
    else:
        resolve = resolve_addresses if resolver is None else resolver
        try:
            addresses = resolve(host, CREATION_DNS_LIFETIME)
        except (dns.exception.Timeout, TimeoutError):
            raise ValidationError("DNS lookup timed out.", code="dns_timeout") from None
        except (dns.exception.DNSException, OSError):
            raise ValidationError("DNS lookup failed.", code="dns_error") from None
        if not addresses:
            raise ValidationError("DNS returned no addresses.", code="dns_empty")

    if not all(is_allowed_ip(address) for address in addresses):
        raise ValidationError("The destination address is prohibited.", code="blocked_address")
