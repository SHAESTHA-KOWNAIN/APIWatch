"""Phase 2 policy tests. All DNS answers are local test fixtures."""

import asyncio
import logging
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import dns.asyncresolver
import dns.exception
import dns.resolver
import pytest
from django.core.exceptions import ValidationError

from .ssrf import CREATION_DNS_LIFETIME, is_allowed_ip, resolve_addresses, validate_monitor_url


@pytest.fixture(autouse=True)
def prevent_real_dns(monkeypatch):
    unexpected = AssertionError("Unexpected DNS query")
    monkeypatch.setattr(dns.resolver, "resolve", Mock(side_effect=unexpected))
    resolver = AsyncMock(side_effect=unexpected)
    monkeypatch.setattr(dns.asyncresolver, "resolve", resolver)
    return resolver


@pytest.mark.parametrize("address", [
    "1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "2001:4860:4860::8888",
])
def test_public_ip_and_literal_url(address):
    assert is_allowed_ip(address)
    authority = f"[{address}]" if ":" in address else address
    validate_monitor_url(f"https://{authority}:8443/path")


@pytest.mark.parametrize("address", [
    "0.0.0.0", "0.0.0.1", "127.0.0.1", "127.255.255.255",
    "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1",
    "169.254.169.254", "100.64.0.0", "100.127.255.255",
    "192.0.2.1", "198.18.0.1", "198.51.100.1", "203.0.113.1",
    "224.0.0.1", "239.255.255.255", "240.0.0.1", "255.255.255.255",
    "::", "::1", "fc00::1", "fd12::123", "fe80::1", "fec0::1", "ff02::1",
    "2001:db8::1", "4000::1", "::ffff:8.8.8.8", "::ffff:127.0.0.1",
    "64:ff9b::808:808", "64:ff9b:1::1", "2002:0808:0808::1", "2001:0:1234::1",
])
def test_prohibited_addresses_and_literal_urls(address):
    assert not is_allowed_ip(address)
    authority = f"[{address}]" if ":" in address else address
    with pytest.raises(ValidationError) as error:
        validate_monitor_url(f"http://{authority}")
    assert error.value.code == "blocked_address"


@pytest.mark.parametrize("address", [
    "", None, 134744072, "xyz", "8.8.8.256", "010.0.0.1", "0x08080808",
    "127.1", "127.0.1", "2001:4860::1%eth0", "2001:::1",
])
def test_invalid_addresses_fail_closed(address):
    assert not is_allowed_ip(address)


@pytest.mark.parametrize("url", [
    None, "", "ftp://example.org", "file:///path", "//example.org", "https:example.org",
    "https://", "https:///path", "http://:80", "https://?query", "https://user@example.org",
    "http://user:password@example.org", "http://@example.org", "http://:@example.org",
    "http://user@foo@bar", "https://example.org%40other", "https://example.org\\@other",
    "https://example.org:", "http://example.org:0", "http://example.org:65536",
    "http://example.org:-1", "http://example.org:123:456", "http://example.org:abc",
    "http://[::1", "https://[8.8.8.8]", "https://[2606:4700::1]suffix",
    "https://[v1.example]", "https://[2606:4700::1%25eth0]", "https://2606:4700::1",
    "https://bad..host", "https://-bad.host", "http://bad-.host", "https://bad_host",
    " https://example.org", "http://exa\tmple.org", "https://example.org/\r\npath",
    "https://example.org/\x00", "https://127.1", "http://127.0.0.1.", "https://127.0.1",
    "https://2130706433", "http://0177.0.0.1", "http://0x7f000001", "http://0x7f.0.0.1",
    "http://0x", "http://0X.0.0.1", "https://127.0.0.0x", "http://0x.0x.0x.1",
    "https://%31%32%37.0.0.1", "https://[2606:4700::1%eth0]", "https://xn--a.example",
    "http://08.08.08.08", "http://999.0.0.1", "http://１２７.０.０.１",
])
def test_invalid_urls_rejected_before_resolution(url):
    with pytest.raises(ValidationError) as error:
        validate_monitor_url(url)
    assert error.value.code == "invalid_url"


def test_hostname_passes_only_host_and_bounded_lifetime():
    resolver = Mock(return_value=["8.8.8.8", "2606:4700:4700::1111"])
    validate_monitor_url("HTTPS://API.Example.:443/status?key=private#fragment", resolver=resolver)
    resolver.assert_called_once_with("api.example", CREATION_DNS_LIFETIME)
    assert 0 < CREATION_DNS_LIFETIME <= 5


def test_international_hostname_uses_nontransitional_idna():
    resolver = Mock(return_value=["8.8.8.8"])
    validate_monitor_url("https://fa\u00df.example", resolver=resolver)
    resolver.assert_called_once_with("xn--fa-hia.example", CREATION_DNS_LIFETIME)


@pytest.mark.parametrize("answers,code", [
    ([], "dns_empty"),
    (["10.0.0.1"], "blocked_address"),
    (["8.8.8.8", "::1"], "blocked_address"),
    (["169.254.169.254", "8.8.8.8"], "blocked_address"),
    (["2606:4700:4700::1111", "invalid"], "blocked_address"),
])
def test_rejects_entire_hostname(answers, code):
    with pytest.raises(ValidationError) as error:
        validate_monitor_url("https://api.example", resolver=Mock(return_value=answers))
    assert error.value.code == code


@pytest.mark.parametrize("failure,code", [
    (dns.exception.Timeout(), "dns_timeout"),
    (TimeoutError(), "dns_timeout"),
    (dns.resolver.NXDOMAIN(), "dns_error"),
    (dns.resolver.NoNameservers(), "dns_error"),
    (OSError("unavailable"), "dns_error"),
])
def test_dns_errors(failure, code):
    with pytest.raises(ValidationError) as error:
        validate_monitor_url("https://api.example", resolver=Mock(side_effect=failure))
    assert error.value.code == code


def test_dns_adapter_shares_deadline(monkeypatch, prevent_real_dns):
    clock = Mock(side_effect=[1, 1, 3, 4])
    monkeypatch.setattr("monitors.ssrf.time", SimpleNamespace(monotonic=clock))
    prevent_real_dns.side_effect = [
        [SimpleNamespace(address="8.8.8.8")],
        [SimpleNamespace(address="2606:4700:4700::1111")],
    ]
    assert resolve_addresses("api.example", 5) == ["8.8.8.8", "2606:4700:4700::1111"]
    assert prevent_real_dns.call_args_list == [
        call("api.example", "A", lifetime=5, search=False),
        call("api.example", "AAAA", lifetime=3, search=False),
    ]


@pytest.mark.parametrize("answers", [
    [dns.resolver.NoAnswer(), [SimpleNamespace(address="2606:4700:4700::1111")]],
    [[SimpleNamespace(address="8.8.8.8")], dns.resolver.NoAnswer()],
])
def test_dns_adapter_supports_single_family(prevent_real_dns, answers):
    prevent_real_dns.side_effect = answers
    validate_monitor_url("https://api.example")
    assert prevent_real_dns.await_count == 2


def test_no_records_in_either_family(prevent_real_dns):
    prevent_real_dns.side_effect = dns.resolver.NoAnswer()
    with pytest.raises(ValidationError) as error:
        validate_monitor_url("https://api.example")
    assert error.value.code == "dns_empty"
    assert prevent_real_dns.await_count == 2


@pytest.mark.parametrize("failed_family", ["A", "AAAA"])
@pytest.mark.parametrize("failure,code", [
    (dns.exception.Timeout(), "dns_timeout"),
    (dns.resolver.NXDOMAIN(), "dns_error"),
    (dns.resolver.NoNameservers(), "dns_error"),
    (OSError(), "dns_error"),
])
def test_dns_adapter_fails_closed_on_either_family(prevent_real_dns, failed_family, failure, code):
    earlier = [] if failed_family == "A" else [[SimpleNamespace(address="8.8.8.8")]]
    prevent_real_dns.side_effect = [*earlier, failure]
    with pytest.raises(ValidationError) as error:
        validate_monitor_url("https://api.example")
    assert error.value.code == code
    assert prevent_real_dns.await_args.args[1] == failed_family


@pytest.mark.parametrize("late_answer", [
    [SimpleNamespace(address="2606:4700:4700::1111")], dns.resolver.NoAnswer(),
])
def test_late_final_response_is_rejected(monkeypatch, prevent_real_dns, late_answer):
    clock = Mock(side_effect=[1, 1, 3, 6.01])
    monkeypatch.setattr("monitors.ssrf.time", SimpleNamespace(monotonic=clock))
    prevent_real_dns.side_effect = [[SimpleNamespace(address="8.8.8.8")], late_answer]
    with pytest.raises(ValidationError) as error:
        validate_monitor_url("https://api.example")
    assert error.value.code == "dns_timeout"


def test_deadline_cancels_pending_dns_work(prevent_real_dns):
    cancelled = []

    async def delayed_lookup(host, family, **kwargs):
        if family == "A":
            return [SimpleNamespace(address="8.8.8.8")]
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(family)
            raise
        raise AssertionError("DNS work outlived the deadline")

    prevent_real_dns.side_effect = delayed_lookup
    with pytest.raises(TimeoutError):
        resolve_addresses("api.example", 0.1)
    assert cancelled == ["AAAA"]


def test_dns_adapter_stops_when_deadline_expires(monkeypatch, prevent_real_dns):
    monkeypatch.setattr("monitors.ssrf.time", SimpleNamespace(monotonic=Mock(side_effect=[1, 1, 6])))
    prevent_real_dns.side_effect = [[SimpleNamespace(address="8.8.8.8")]]
    with pytest.raises(TimeoutError):
        resolve_addresses("api.example", 5)
    assert prevent_real_dns.call_count == 1


@pytest.mark.parametrize("authority", ["user:private-info@api.example", "api.example"])
def test_errors_and_logs_exclude_url_secrets(authority, caplog):
    caplog.set_level(logging.DEBUG)
    url = f"https://{authority}/status?token=private-query#private-fragment"
    with pytest.raises(ValidationError) as error:
        validate_monitor_url(url, resolver=Mock(side_effect=OSError(url)))
    for private in ("private-info", "private-query", "private-fragment"):
        assert private not in str(error.value)
        assert private not in "".join(traceback.format_exception(error.value))
        assert private not in caplog.text
