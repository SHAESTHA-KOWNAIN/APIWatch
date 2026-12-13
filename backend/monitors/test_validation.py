import pytest
from django.core.exceptions import ValidationError

from .validation import parse_expected_status_codes, validate_execution_config


DEFAULTS = {
    "interval_minutes": 5,
    "timeout_seconds": 10,
    "max_redirects": 5,
    "retry_count": 2,
    "retry_delay_seconds": 5,
    "expected_status_codes": "200-299",
}


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"interval_minutes": 1, "retry_count": 1},
        {"interval_minutes": 1, "timeout_seconds": 5},
        {"timeout_seconds": 1, "retry_count": 0, "retry_delay_seconds": 1, "max_redirects": 0},
        {"interval_minutes": 10, "timeout_seconds": 30, "retry_count": 5,
         "retry_delay_seconds": 60, "max_redirects": 10},
    ],
)
def test_valid_configuration(changes):
    validate_execution_config(**(DEFAULTS | changes))


@pytest.mark.parametrize(
    "field,value",
    [
        ("http_method", "HEAD"),
        ("interval_minutes", 2),
        ("interval_minutes", True),
        ("timeout_seconds", 0),
        ("timeout_seconds", 31),
        ("timeout_seconds", 5.5),
        ("retry_count", -1),
        ("retry_count", 6),
        ("retry_count", "2"),
        ("retry_delay_seconds", 0),
        ("retry_delay_seconds", 61),
        ("max_redirects", -1),
        ("max_redirects", 11),
        ("max_redirects", None),
        ("expected_status_codes", "2xx"),
    ],
)
def test_configuration_errors_identify_field(field, value):
    with pytest.raises(ValidationError) as error:
        validate_execution_config(**(DEFAULTS | {field: value}))
    assert list(error.value.message_dict) == [field]


@pytest.mark.parametrize(
    "timeout,retries,delay,required,max_timeout,max_retries,max_delay",
    [
        (10, 2, 5, 70, 6, 1, "none"),
        (10, 1, 11, 61, 9, 0, 10),
        (1, 5, 60, 336, "none", 0, 4),
        (30, 5, 60, 510, "none", 0, "none"),
    ],
)
def test_budget_error_explains_independent_maxima(
    timeout, retries, delay, required, max_timeout, max_retries, max_delay,
):
    with pytest.raises(ValidationError) as error:
        validate_execution_config(**(DEFAULTS | {
            "interval_minutes": 1, "timeout_seconds": timeout,
            "retry_count": retries, "retry_delay_seconds": delay,
        }))
    assert error.value.code == "budget_exceeded"
    message = error.value.message
    assert f"require {required}s" in message
    assert "allows 60s" in message
    assert f"timeout (seconds) {max_timeout}" in message
    assert f"retry count {max_retries}," in message
    assert f"retry delay (seconds) {max_delay}" in message


@pytest.mark.parametrize(
    "expression,expected",
    [
        ("100", range(100, 101)),
        ("204", range(204, 205)),
        ("200-299", range(200, 300)),
        ("300-300", range(300, 301)),
        ("500-599", range(500, 600)),
    ],
)
def test_status_parsing(expression, expected):
    assert parse_expected_status_codes(expression) == expected


@pytest.mark.parametrize(
    "expression",
    [
        None, 200, "", "099", "600", "20", "2000", "200-600", "400-399",
        "-200", "200-", "200-299-399", "200,204", "200 - 299", "200\n", "２０４",
    ],
)
def test_invalid_status_expression(expression):
    with pytest.raises(ValidationError) as error:
        parse_expected_status_codes(expression)
    assert error.value.code == "invalid_status_codes"
