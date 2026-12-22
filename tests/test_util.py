import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from stratum_open.util import close_code, count, in_code, retry_after


def date_header(offset: timedelta, zone: str) -> str:
    """A `Retry-After` sent as an HTTP date, `offset` from now, in `zone`.
    `GMT` keeps a time zone; `-0000` means "unknown time zone" and comes back
    naive from `parsedate_to_datetime`."""
    when = datetime.now(timezone.utc) + offset
    if zone == "GMT":
        return format_datetime(when, usegmt=True)
    return format_datetime(when).replace("+0000", "-0000")


@pytest.fixture
def not_utc(monkeypatch):
    """A zone that isn't UTC, so reading a `-0000` date as local time fails."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is Unix only")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_count_is_singular_only_for_one():
    assert count(1, "file") == "1 file"
    assert [count(n, "serious finding") for n in (0, 2)] == ["0 serious findings", "2 serious findings"]


@pytest.mark.parametrize("name, span", [
    ("src/a b.py", "`src/a b.py`"),
    ("x` @acme/admins `", "`x @acme/admins`"),
    ("a\n\n@acme **b**\r\tc", "`a @acme **b** c`"),
    ("d/" * 99 + "ab", "`" + "d/" * 99 + "ab`"),
    ("d/" * 99 + "abc", "`" + "d/" * 99 + "a…`"),
])
def test_a_name_the_pr_chose_stays_in_one_code_span(name, span):
    assert in_code(name) == span


def test_a_cut_closes_the_code_span_it_opened():
    assert close_code("changes `src/ap") == "changes `src/ap`"
    assert close_code("changes `src/app.py` and") == "changes `src/app.py` and"
    assert close_code("like ```python @app.route('/`x`') …") == "like ```python @app.route('/`x`') …```"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_header_with_nothing_in_it_is_the_default(value):
    assert retry_after(value, 2.0) == 2.0


def test_seconds_are_seconds():
    assert retry_after("7", 2.0) == 7.0
    assert retry_after(" 7 ", 2.0) == 7.0


def test_a_wait_that_has_passed_is_no_wait():
    assert retry_after("0", 2.0) == 0.0
    assert retry_after("-3", 2.0) == 0.0


def test_a_header_that_is_not_a_number_or_a_date_is_the_default():
    assert retry_after("soon", 2.0) == 2.0


@pytest.mark.parametrize("zone", ["GMT", "-0000"])
def test_a_date_in_the_past_is_no_wait(zone):
    assert retry_after(date_header(timedelta(hours=-1), zone), 2.0) == 0.0


@pytest.mark.parametrize("zone", ["GMT", "-0000"])
def test_a_date_ahead_is_the_wait_until_then(zone):
    # A `-0000` date parses to a datetime with no time zone, and comparing it
    # with an aware one raises TypeError rather than answering, so the zone has
    # to be assumed before the subtraction.
    wait = retry_after(date_header(timedelta(seconds=30), zone), 2.0)
    # `format_datetime` drops the fraction of a second, so the answer is
    # anywhere in (29, 30]. The lower bound leaves the runner room to stall
    # between the two clock reads without failing a test nothing is wrong with.
    assert 25 <= wait <= 30


def test_a_date_with_no_zone_is_utc_not_local_time(not_utc):
    # On a machine whose zone is UTC - which includes most CI runners - a
    # `-0000` date can't tell "assume UTC" from "assume local time", because
    # the two agree there. Under another zone they don't: read as Los Angeles
    # time, the naive date is eight hours later, and the wait comes out at
    # about eight hours instead of 30 seconds.
    assert 25 <= retry_after(date_header(timedelta(seconds=30), "-0000"), 2.0) <= 30
