"""A finding: one problem on one spot of a PR, from the model or from a check.

Every finding gets a fingerprint from what it's about (its rule, file and the
code on its lines), not from where it sits, so the same problem keeps the same
fingerprint when lines move. Inline comments, resolved threads, `/stratum
ignore` and 👍/👎 feedback all key on it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, fields
from functools import lru_cache
from typing import Any, Iterable

from stratum_open.diff import FileDiff
from stratum_open.util import AI_MARK, redact

SEVERITIES = ("low", "medium", "high", "critical")
CATEGORIES = ("bug", "security", "performance", "maintainability", "tests", "breaking-change", "supply-chain", "workflow")
_RANK = {name: index for index, name in enumerate(SEVERITIES)}
_WS = re.compile(r"\s+")


@dataclass
class Finding:
    title: str
    detail: str
    severity: str = "medium"
    category: str = "bug"
    path: str = ""  # "" for the PR as a whole
    line_start: int | None = None  # new-file lines; None = the whole file
    line_end: int | None = None
    suggestion: str = ""  # what to do, in a sentence or two
    replacement: str | None = None  # exact new code for line_start..line_end
    source: str = "model"  # "model" | "check"
    rule: str = ""  # a stable id: a check's name, or the model's title as a slug
    confidence: float = 0.7
    needs_human: bool = False  # forces the "needs a maintainer" label
    fingerprint: str = ""

    def __post_init__(self) -> None:
        self.severity = self.severity if self.severity in SEVERITIES else "medium"
        self.category = self.category if self.category in CATEGORIES else "bug"
        if self.line_start is not None and (self.line_end is None or self.line_end < self.line_start):
            self.line_end = self.line_start
        if not self.rule:
            # The App stores the rule, and in a slug a token no longer has the shape storage redacts.
            self.rule = f"{self.source}:{slug(redact(self.title))}"

    @property
    def anchored(self) -> bool:
        return bool(self.path) and self.line_start is not None

    @property
    def blocking(self) -> bool:
        return _RANK[self.severity] >= _RANK["high"]

    @property
    def mark(self) -> str:
        """What follows its severity or its title wherever it's listed: that a model wrote it, or nothing."""
        return f" ({AI_MARK})" if self.source == "model" else ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Finding:
        """A finding from stored data, with each field coerced to its type:
        the data may come from an older release's state, and a line number
        written as text must not raise later on."""
        known = {f.name: f for f in fields(cls)}
        values: dict[str, Any] = {}
        for key, value in data.items():
            if key not in known:
                continue
            if key in ("line_start", "line_end"):
                value = line_number(value)
            elif key == "confidence":
                value = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.7
            elif key == "needs_human":
                value = bool(value)
            elif key == "replacement":
                value = value if isinstance(value, str) else None
            elif value is None or not isinstance(value, str):
                value = "" if value is None else str(value)
            values[key] = value
        if not values.get("title") or not isinstance(values.get("detail"), str):
            raise ValueError("a finding needs a title and a detail")
        return cls(**values)


def line_number(value: Any) -> int | None:
    """A line number from a model's reply or from stored data; None for
    anything that can't be one, such as a number past any file's end."""
    if isinstance(value, str) and value.strip().isdecimal():  # not isdigit: "²" is a digit float() can't read
        value = float(value.strip())  # not int(), which raises past 4300 digits
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10**7 else None


def slug(text: str, limit: int = 48) -> str:
    return re.sub(r"[\W_]+", "-", text.lower()).strip("-")[:limit] or "finding"


def severity_rank(severity: str) -> int:
    return _RANK.get(severity, 1)


def fingerprint(finding: Finding, files: dict[str, FileDiff], contents: dict[str, str] | None = None) -> str:
    """Model findings key on their category rather than their wording, which
    changes from run to run; checks key on their rule. Both key on the code
    they're about: the diff's lines, or the file's own for a line the diff
    doesn't show (a check reading a file moved into its scope)."""
    # A check's title is fixed and names what it found (two new packages on one
    # line are two findings); the model's wording isn't, so it keys on category.
    what = f"{finding.rule}:{slug(finding.title)}" if finding.source == "check" else finding.category
    file = files.get(finding.path)
    anchor = ""
    if file is not None and finding.line_start is not None:
        anchor = _squeezed(file.snippet(finding.line_start, finding.line_end))
        text = (contents or {}).get(finding.path)
        if not anchor and text is not None:
            lines = _lines(text)[finding.line_start - 1:finding.line_end or finding.line_start]
            anchor = _squeezed("\n".join(lines))
    if not anchor:
        anchor = slug(finding.title)
    key = f"{finding.source}|{what}|{finding.path}|{anchor}".encode("utf-8")
    return hashlib.sha1(key, usedforsecurity=False).hexdigest()[:12]  # an id, not a secret


# A check's findings come file by file, and there can be thousands on one line.
@lru_cache(maxsize=1)
def _lines(text: str) -> list[str]:
    return text.split("\n")


@lru_cache(maxsize=1)
def _squeezed(code: str) -> str:
    return _WS.sub(" ", code).strip()


def assign_fingerprints(findings: Iterable[Finding], files: list[FileDiff], contents: dict[str, str] | None = None) -> None:
    by_path = {file.path: file for file in files}
    titles: dict[str, str] = {}
    for finding in findings:
        finding.fingerprint = fingerprint(finding, by_path, contents)
        # `slug` makes one of `a.b` and `a-b`, and of two long titles that start the same: still two things found.
        if finding.source == "check" and titles.setdefault(finding.fingerprint, finding.title) != finding.title:
            finding.fingerprint = hashlib.sha1(f"{finding.fingerprint}|{finding.title}".encode(), usedforsecurity=False).hexdigest()[:12]


def anchor_to_diff(findings: list[Finding], files: list[FileDiff]) -> list[Finding]:
    """Keep a model finding's lines only if GitHub can comment there;
    otherwise it becomes a file-level finding listed in the summary. A
    check's finding keeps its lines: a check names the line it read, which
    the diff may not show (a file moved into its scope), and the summary and
    the check run can still point there. Only its inline comment needs the
    diff (`placeable`). Findings on files the PR doesn't touch are dropped:
    the model can't see those files."""
    by_path = {file.path: file for file in files}
    kept = []
    for finding in findings:
        if finding.path and finding.path not in by_path:
            continue
        file = by_path.get(finding.path)
        if file is not None and finding.line_start is not None and not file.can_comment(finding.line_start, finding.line_end):
            if file.can_comment(finding.line_start):
                finding.line_end = finding.line_start
            elif finding.source == "check":
                finding.replacement = None  # a suggested change goes only in an inline comment
            else:
                finding.line_start = finding.line_end = None
        if finding.line_start is None:
            finding.replacement = None
        kept.append(finding)
    return kept


def placeable(findings: list[Finding], files: list[FileDiff]) -> list[Finding]:
    """The findings GitHub takes an inline comment on: anchored, on lines the
    diff shows. Post only these inline, and list the rest in the summary: a
    check's finding can carry a line the diff doesn't show (a file moved into
    the check's scope), and GitHub refuses a comment there."""
    by_path = {file.path: file for file in files}
    return [f for f in findings if f.anchored and f.path in by_path and by_path[f.path].can_comment(f.line_start, f.line_end)]


def dedupe(findings: list[Finding]) -> list[Finding]:
    """One finding per fingerprint, and one per overlapping lines and
    category: the model often reports a problem twice in different words.
    The most severe, anchored, confident copy wins. Two packages on one line
    are two problems, whatever the dependency checks say of each."""
    kept: list[Finding] = []
    fingerprints: set[str] = set()
    # The rules kept on each line, by path and category; "" for the model's; and whether they need a maintainer. Those
    # about each package apart, "" for the ones about none, and all of them again under None.
    # A lookup, not a comparison with every finding kept so far, which takes minutes on a file of thousands.
    on: dict[tuple[str, str, int, str | None], set[tuple[str, bool]]] = {}
    for finding in sorted(findings, key=lambda f: (-severity_rank(f.severity), not f.anchored, -f.confidence)):
        rule = finding.rule if finding.source == "check" else ""
        if rule.startswith("sarif/"):  # read from linters' files: two of their results on a line are two things found
            rule = "sarif"
        named = re.search(r"`.*?`", finding.title) if rule.startswith("deps/") else None  # the package comes first in the title
        package = named[0] if named else ""
        spots = [(finding.path, finding.category, n) for n in range(finding.line_start, finding.line_end + 1)] if finding.anchored else []
        if finding.fingerprint and finding.fingerprint in fingerprints:
            continue
        # A check's own rule doesn't count: that's two things found on the same line. Nor does one that needs
        # no maintainer, when this one does: without it, nobody would be asked to look.
        if any(other != (rule or None) and (human or not finding.needs_human)
               for spot in spots for about in (("", package) if package else (None,)) for other, human in on.get((*spot, about), ())):
            continue
        kept.append(finding)
        fingerprints.add(finding.fingerprint)
        for spot in spots:
            for about in (package, None):
                on.setdefault((*spot, about), set()).add((rule, finding.needs_human))
    return kept


def rank(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (-severity_rank(f.severity), -f.confidence, f.path, f.line_start or 0))


def risk_score(findings: list[Finding]) -> int:
    """0–100 from what was found, the same way every run: the worst severity
    sets the floor and each further finding adds a little."""
    if not findings:
        return 5
    worst = max(severity_rank(f.severity) for f in findings)
    floor = (20, 45, 70, 88)[worst]
    return min(100, floor + 2 * (len(findings) - 1))


def counts(findings: Iterable[Finding]) -> dict[str, int]:
    tally = {name: 0 for name in reversed(SEVERITIES)}
    for finding in findings:
        tally[finding.severity] += 1
    return tally
