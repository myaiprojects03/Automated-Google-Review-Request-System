from datetime import datetime, timezone

import pytest

from app.emailcheck import check_email
from app.timeutil import add_months


def at(year, month, day, hour=9):
    return datetime(year, month, day, hour, 30, tzinfo=timezone.utc)


# --- calendar months ------------------------------------------------------------


@pytest.mark.parametrize(
    "start, months, expected",
    [
        (at(2026, 12, 21), 6, at(2027, 6, 21)),
        (at(2026, 8, 31), 6, at(2027, 2, 28)),  # shorter month: last day
        (at(2027, 8, 31), 6, at(2028, 2, 29)),  # leap year
        (at(2026, 1, 31), 1, at(2026, 2, 28)),
        (at(2026, 7, 15), 12, at(2027, 7, 15)),
        (at(2026, 11, 30), 3, at(2027, 2, 28)),  # crosses a year
        (at(2026, 3, 10), 0, at(2026, 3, 10)),
        (at(2026, 3, 31), -1, at(2026, 2, 28)),
    ],
)
def test_add_months(start, months, expected):
    assert add_months(start, months) == expected


def test_add_months_keeps_time_and_timezone():
    result = add_months(at(2026, 12, 21, hour=17), 6)
    assert (result.hour, result.minute, result.tzinfo) == (17, 30, timezone.utc)


# --- email addresses ------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "ali@example.com",
        "Surf@Intuit.com",
        "  padded@example.com  ",
        "first.last@sub.example.co.uk",
        "plus+tag@example.com",
        "o'brien@example.com",
        "a@b.io",
        "name_with-dash@my-domain.org",
        "123@example.com",
    ],
)
def test_ordinary_addresses_are_valid(address):
    result = check_email(address)
    assert result.valid is True
    assert result.code == "ok" and result.reason is None


def test_valid_address_is_lowercased_and_trimmed():
    assert check_email("  Surf@Intuit.COM ").normalized == "surf@intuit.com"


@pytest.mark.parametrize("address", [None, "", "   ", "\t\n"])
def test_missing_address(address):
    result = check_email(address)
    assert (result.valid, result.code) == (False, "no_email")
    assert "No email" in result.reason


@pytest.mark.parametrize(
    "address",
    [
        "not-an-email",
        "missing-at.example.com",
        "two@@example.com",
        "a@b@example.com",
        "@example.com",
        "ali@",
        "ali@example",  # no dot in the domain
        "ali@.com",
        "ali@example..com",
        "ali@-example.com",
        "ali@example-.com",
        "ali@example.c",  # one-letter ending
        "ali@192.168.1.1",  # numeric ending
        "al i@example.com",
        "ali@exa mple.com",
        ".ali@example.com",
        "ali.@example.com",
        "al..i@example.com",
        "ali@example.com, other@example.com",  # two addresses in one field
        "ali@example.com;",
        "<ali@example.com>",
        "ali@exämple.com",
        "a" * 65 + "@example.com",
        "ali@" + "a" * 64 + ".com",
        "x" * 250 + "@example.com",
    ],
)
def test_bad_addresses_are_rejected(address):
    result = check_email(address)
    assert (result.valid, result.code) == (False, "invalid_email")
    assert result.normalized is None


def test_rejection_reason_is_short_and_safe_to_log():
    result = check_email("bad\nvalue" + "x" * 500)
    assert "\n" not in result.reason  # control characters are escaped
    assert len(result.reason) < 150
