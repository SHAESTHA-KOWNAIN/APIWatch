"""Execution settings shared by monitor validation and the database budget check."""

import re

from django.core.exceptions import ValidationError


INTERVALS = (1, 5, 10)
LIMITS = {
    "timeout_seconds": (1, 30),
    "max_redirects": (0, 10),
    "retry_count": (0, 5),
    "retry_delay_seconds": (1, 60),
}
# Architecture §3.5: the lease lasts 30 seconds beyond the worst-case attempts
# and retry delays. Changing this also requires migrating chk_budget_fits_interval.
LEASE_OVERHEAD_SECONDS = 30


def required_budget(timeout_seconds, retry_count, retry_delay_seconds):
    """Accept integers or Django expressions so both layers use the same rule."""
    return (
        (retry_count + 1) * timeout_seconds
        + retry_count * retry_delay_seconds
        + LEASE_OVERHEAD_SECONDS
    )


def parse_expected_status_codes(expression):
    """Accept one HTTP status or one inclusive range, e.g. 204 or 200-299."""
    if isinstance(expression, str):
        match = re.fullmatch(r"([1-5][0-9]{2})(?:-([1-5][0-9]{2}))?", expression)
        if match:
            first = int(match[1])
            last = int(match[2] or match[1])
            if first <= last:
                return range(first, last + 1)
    raise ValidationError(
        "Use a code from 100 to 599 or an inclusive range such as 200-299.",
        code="invalid_status_codes",
    )


def _maximum(field, value):
    minimum, maximum = LIMITS[field]
    if value < minimum:
        return "none (change another setting)"
    return str(min(value, maximum))


def validate_execution_config(
    *, interval_minutes, timeout_seconds, retry_count, retry_delay_seconds,
    max_redirects, expected_status_codes, http_method="GET",
):
    """Validate the complete configuration without modifying any settings."""
    errors = {}
    if http_method != "GET":
        errors["http_method"] = "Only GET is supported."
    if type(interval_minutes) is not int or interval_minutes not in INTERVALS:
        errors["interval_minutes"] = "Choose 1, 5 or 10 minutes."
    values = {
        "timeout_seconds": timeout_seconds,
        "max_redirects": max_redirects,
        "retry_count": retry_count,
        "retry_delay_seconds": retry_delay_seconds,
    }
    for field, value in values.items():
        minimum, maximum = LIMITS[field]
        if type(value) is not int or not minimum <= value <= maximum:
            errors[field] = f"Enter an integer from {minimum} to {maximum}."
    try:
        parse_expected_status_codes(expected_status_codes)
    except ValidationError as exc:
        errors["expected_status_codes"] = exc
    if errors:
        raise ValidationError(errors)

    available = interval_minutes * 60
    required = required_budget(timeout_seconds, retry_count, retry_delay_seconds)
    if required <= available:
        return

    # Solve the inequality for each setting independently, keeping the others fixed.
    remaining = available - LEASE_OVERHEAD_SECONDS
    attempts = retry_count + 1
    timeout = (remaining - retry_count * retry_delay_seconds) // attempts
    retries = (remaining - timeout_seconds) // (timeout_seconds + retry_delay_seconds)
    # With zero retries, even the largest allowed timeout fits the shortest interval.
    delay = (remaining - attempts * timeout_seconds) // retry_count
    raise ValidationError(
        f"Checks require {required}s including {LEASE_OVERHEAD_SECONDS}s overhead, "
        f"but the interval allows {available}s. Maximums with other settings fixed: "
        f"timeout (seconds) {_maximum('timeout_seconds', timeout)}, "
        f"retry count {_maximum('retry_count', retries)}, "
        f"retry delay (seconds) {_maximum('retry_delay_seconds', delay)}.",
        code="budget_exceeded",
    )
