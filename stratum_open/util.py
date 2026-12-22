"""Small helpers with no state of their own, shared by the GitHub client, the
model client and the storage layer, so that none of them has to import the
others just to redact a string or read a `Retry-After` header."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# Credentials that must never be written down, even quoted inside an error
# message, a log line or a finding about a diff. Matches are replaced, not
# rejected, so a job still gets logged. `redact` takes the token shapes of the
# checks' own list as well. Two are here only for what that list leaves alone:
# a piece of a GitHub token, from text that was cut, and an `sk-` key right
# after a hyphen, which in code is most often part of a longer name.
_SECRET = re.compile(
    r"""
    -----BEGIN[A-Z0-9 ]*PRIVATE\ KEY(?:\ BLOCK)?-----.*?(?:-----END[A-Z0-9 ]*PRIVATE\ KEY(?:\ BLOCK)?-----|\Z)
    | \b(?:gh[pousr]_|github_pat_)\w{20,}
    | \bsk-[\w-]{20,}
    | \beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}
    | (?i:\bbearer\s+)\S{16,}
    | (?i:\bbasic\s+)(?=[A-Za-z]*[0-9+/=])[A-Za-z0-9+/=]{16,}  # a base64 token, not "basic responsibilities"
    | (?i:\b(?:access_token|api[_-]?key|client_secret|password)=)[^\s&"']+
    """,
    re.VERBOSE | re.DOTALL,
)
REDACTED = "[redacted]"


def count(n: int, noun: str) -> str:
    """`n` and `noun`, plural unless `n` is 1: "1 file", "3 files"."""
    return f"{n} {noun}{'' if n == 1 else 's'}"


def in_code(text: str, limit: int = 200) -> str:
    """Text a contributor chose (a path, a branch, a package's name) as a code
    span: one line, no backticks, at most `limit` characters, so nothing in it
    is read as Markdown or mentions anyone."""
    text = " ".join(text.replace("`", "").split())
    return f"`{text if len(text) <= limit else text[:limit - 1] + '…'}`"


def close_code(text: str) -> str:
    """`text`, just cut short, with the code span or block the cut left open closed."""
    unclosed = ""
    for run in re.findall("`+", text):
        unclosed = run if not unclosed else "" if run == unclosed else unclosed
    return text + unclosed


def redact(text: str) -> str:
    """`text` with anything shaped like a credential replaced, for anything
    that's written down: the database, a log line, an error message."""
    # Imported here, since the checks import this module.
    from stratum_open.checks.patterns import _TOKENS

    text = _SECRET.sub(REDACTED, text or "")
    for _, token in _TOKENS:
        text = token.sub(REDACTED, text)
    return text


def retry_after(header: str | None, default: float) -> float:
    """Seconds to wait from a `Retry-After` header, which is either a number
    of seconds or an HTTP date. Anything unreadable means `default`."""
    if not header:
        return default
    header = header.strip()
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError, IndexError):
        return default
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
