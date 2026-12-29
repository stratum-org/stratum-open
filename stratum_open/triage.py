"""Sorting PRs: one label per PR, the reasons for it, and a score that
ranks the queue so maintainers start with the PRs that are cheapest to review
and best supported by evidence.

It judges what's in the PR: tests, CI, a linked issue, whether the change
matches its description, its size and, only if the policy says so, the
author's track record. It doesn't guess from the code who wrote it. With
`triage.agent_prs`, a PR that carries a coding agent's own signatures
(agent_prs.py) can be sorted as the maintainers ask.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from itertools import combinations
from typing import TYPE_CHECKING

from stratum_open.areas import TEST_PATH
from stratum_open.checks.common import BINARY_EXTENSIONS, extension
from stratum_open.findings import Finding
from stratum_open.platform import CI
from stratum_open.policy import Policy
from stratum_open.review import close_code, cut, plain
from stratum_open.track_record import AuthorRecord
from stratum_open.util import AI_MARK, count, in_code

if TYPE_CHECKING:
    from stratum_open.agent_prs import AgentResult
    from stratum_open.diff import FileDiff

KEYS = ("needs_human", "needs_work", "low_effort", "ready")
COLORS = {"ready": "0e8a16", "needs_work": "d93f0b", "low_effort": "fbca04", "needs_human": "5319e7"}
DESCRIPTIONS = {
    "ready": "Stratum: nothing found that needs fixing first; ready for a maintainer's review",
    "needs_work": "Stratum: the author has something to fix first",
    "low_effort": "Stratum: little evidence the change was checked",
    "needs_human": "Stratum: touches something a maintainer must look at",
}
OLD_READY = "Stratum: evidence looks good; ready for a maintainer's review"  # 0.3.0's; `ensure_label` rewrites it, and no other text
# LICENSE-MIT is a document; license.go and authors_controller.rb are code, so a longer name counts only in capitals.
_DOC_PATH = re.compile(r"(\.(md|rst|txt|adoc)$)|(^|/)docs?/|(^|/)((?-i:LICENSE|CHANGELOG|AUTHORS)[^/]*|license|changelog|authors)$", re.IGNORECASE)
# What to take out of a description, by `sub(r"\1", ...)`: group 1 is what stays. It's a comment that never
# closes, or blank lines with no checkbox after them, matched so that they're read once and not from every
# `<!--` or line in them; or code, where GitHub shows `<!--` as it's written.
_HTML_COMMENT = re.compile(r"<!--.*?-->|(<!--.*|```.*?```|`[^`\n]*`)", re.DOTALL)
_CHECKBOX = re.compile(r"^\s*+[-*]\s*\[[ xX]\].*$|^(\s+)", re.MULTILINE)
# A heading written as text, and what follows it on its line: "**Testing:** pytest", "Testing: pytest".
_LABEL = re.compile(r"(?:[-*+]\s++)?+(?:(\*\*|__)(.+?)\1|([^:]*):)(.*)")
# An answer on such a line that `_words` leaves out: "Testing: (by hand)", "Testing: ✅", "Testing: <https://...>".
_ASIDE = re.compile(r":[*_\s]*+(?:\([^()]*\w|<\w+:|:\w|[\u2190-\U0010ffff])")
_BOLD_LINE = re.compile(r"(\*\*|__)(?:(?!\1).)+\1[\s:]*")
# An unticked box, with the lines its text wraps onto: those indented more than the box.
_UNTICKED = re.compile(r"^([^\S\n]*+)(?:[-*+]|\d+[.)])[^\S\n]*+\[[^\S\n]*+\].*+(?:\n\1[^\S\n]++(?!(?:[-*+]|\d+[.)]|#+)\s|$).*+)*+", re.MULTILINE)
# A line that answers nothing: a blank one, an empty list item, a rule.
_UNANSWERED = re.compile(r"[-*+]|\d+[.)]|[-*_\s]*+")
# A line that checks something, in most languages' tests. A PR that only takes other lines out of a test file (a skip
# marker, a sleep, an unused import) hasn't deleted a test.
_ASSERTS = re.compile(r"assert(?!ion)|\bexpect\w*\s*[({.]|\braises\(|\.should\b|\bt\.(?:Error|Fatal)|\brequire\.\w+\(t\b", re.IGNORECASE)
# One that only brings an assertion's name in: an import, `const assert = require("assert")`, or a line of a longer
# import, which is a quoted path in Go and a name with a comma elsewhere. `require("assert").equal(a, b)` and C#'s
# `using (var e = Assert.Throws(f))` check something; `require("chai").should()` doesn't.
_IMPORT = re.compile(r"""\s*(?:(?:import|from|use)\s|using\s[^(]*$|#\s*include\b|(?:"[^"]*"|\w+,)$"""
                     r"""|(?:(?:const|let|var)\b[^=]*=\s*)?require\(['"][^'"]*['"]\)(?!(?:\.\w+)*\((?!\))))""")
MIN_DESCRIPTION_CHARS = 40
MAX_LINES = 1000  # changed lines kept for the queue: about 11,000 characters of the summary comment
APPROVED = "approved by a maintainer"  # whose turn it is, when nothing is known to be left for the author
FAILING = "CI is failing."
# GitHub holds an outside contributor's `pull_request` workflows until a maintainer approves them
# (first-time contributors by default; every outside collaborator, if the repo says so).
HELD = "CI hasn't run: a maintainer needs to approve the workflows. Comment `/stratum review` once they've run to sort it again."
AGENT_HUMAN = "Likely written by a coding agent, and this project has a maintainer look at those (`triage.agent_prs.needs_maintainer`)."
AGENT_TESTS = ("Likely written by a coding agent, and it changes code and adds or updates no test; this project asks for tests on those "
               "(`triage.agent_prs.require_tests`).")


@dataclass
class PRFacts:
    number: int
    title: str
    body: str
    author: str
    draft: bool
    additions: int
    deletions: int
    paths: list[str]
    ci: CI | None = None  # None = not known: the lookup failed, or in a replay GitHub may have dropped it
    # None = the lookup failed, so it isn't known whether the PR links one: never read as "no linked issue".
    # One in another repository is text (`owner/repo#5`): its number alone names something else here.
    linked_issues: list[int | str] | None = field(default_factory=list)
    deleted: set[str] = field(default_factory=set)  # of `paths`, the files the PR deletes, or only takes lines out of, an assertion among them
    turn: str = ""  # for the queue: whose turn it is, "" when that isn't clear
    done: bool = False  # for the queue: every issue it closes was closed as completed since it was opened
    lines: set[str] = field(default_factory=set)  # for the queue: `changed_lines`, one by one
    approved_at: str | None = None  # for the queue: when a PR that's ready to merge was first approved, None for any other

    @property
    def unlinked(self) -> bool:
        """The lookup worked, and the PR links no issue."""
        return self.linked_issues == []

    @classmethod
    def from_pull(cls, pull: dict, files: list[FileDiff]) -> PRFacts:
        return cls(
            number=pull["number"], title=pull.get("title") or "", body=pull.get("body") or "",
            author=(pull.get("user") or {}).get("login", ""), draft=bool(pull.get("draft")),
            additions=pull.get("additions", 0), deletions=pull.get("deletions", 0), paths=[f.path for f in files],
            deleted={f.path for f in files if f.status == "deleted"
                     or (not f.additions and any(_ASSERTS.search(line) and not _IMPORT.match(line) for line in f.removed()))},
        )


@dataclass
class Triage:
    key: str  # one of KEYS
    reasons: list[str]
    evidence: list[str]  # what speaks for the PR
    score: float  # higher = review sooner

    def as_dict(self) -> dict:
        return {"key": self.key, "reasons": self.reasons, "evidence": self.evidence, "score": round(self.score, 2)}


def label_for(policy: Policy, key: str) -> str:
    return getattr(policy.triage.labels, key)


def is_test(path: str) -> bool:
    return bool(TEST_PATH.search(path))


def is_doc(path: str) -> bool:
    return bool(_DOC_PATH.search(path))


def description_length(body: str) -> int:
    """Characters of real description, without a PR template's comments and
    checklists."""
    return len(_CHECKBOX.sub(r"\1", _HTML_COMMENT.sub(r"\1", body or "")).strip())


def _words(heading: str) -> str:
    """A heading as it's compared: its words, without case, emoji, Markdown,
    tags, punctuation or anything in parentheses ("(required)", a link)."""
    return " ".join(re.findall(r"[^\W_]+", re.sub(r"\([^()]*\)|<[^<>]*>|:[\w+-]+:|.\ufe0f", " ", heading).casefold()))


def unfilled_sections(body: str, wanted: tuple[str, ...]) -> list[tuple[str, bool]]:
    """The `wanted` sections a description lacks or leaves empty, each with
    whether its heading is there. A section goes on through the smaller
    headings under it, up to one that's wanted too. A label in a list ends at
    the list's next label; outside a list, labels can be the answer. A
    template's text outside a comment can't be told from an answer, so it
    counts as one."""
    names = {key: name for name in wanted if (key := _words(name))}
    answered: dict[str, bool] = {}
    section, depth = "", 0  # the wanted section a line is in, and its heading's level: 7 for a bold line, which the next one ends
    item = None  # the indented bullet its heading starts with, if it's in a list
    for raw in _UNTICKED.sub("", _HTML_COMMENT.sub(r"\1", body)).splitlines():
        line = raw.strip()
        if _UNANSWERED.fullmatch(line):
            continue
        marks = re.match(r"#{1,6}(?=\s|$)", line)
        level = marks.end() if marks else 7 if "**" in line or "__" in line else 6
        text = line[level:] if marks else line
        label = None if _words(text) in names and (marks or not _ASIDE.search(text)) else _LABEL.match(text.strip())
        title, rest = (label[2] or label[3], label[4]) if label else (text, "")
        bullet = re.match(r"\s*[-*+]\s", raw)
        if (key := _words(title)) in names:
            section, depth, line, item = key, level, rest.strip(" *_:"), bullet and bullet[0]
            answered.setdefault(key, False)
        elif bullet and bullet[0] == item and re.match(r"[^:[]*:[*_]*(?:\s|$)", line):  # not a box, `a::b` or a link
            section = ""
        elif marks or depth == 7 and _BOLD_LINE.fullmatch(line):
            section, line = section if level > depth else "", ""
        if section and line:
            answered[section] = True
    return [(name, key in answered) for key, name in names.items() if not answered.get(key)]


def triage(
    facts: PRFacts,
    findings: list[Finding],
    policy: Policy,
    *,
    matches_description: str = "",
    mismatch: str = "",
    record: AuthorRecord | None = None,
    agent: AgentResult | None = None,
    description_unknown: bool = False,
) -> Triage:
    """`agent`: whether a coding agent wrote the PR; only `likely` counts, and
    only under `triage.agent_prs`. `description_unknown`: a model reviews this
    PR, but it has given no verdict on this commit (its call failed, say)."""
    needs_human = _needs_human_reasons(findings)
    agent_rules = policy.triage.agent_prs if agent is not None and agent.likely else None
    if agent_rules and agent_rules.needs_maintainer:
        needs_human.append(AGENT_HUMAN)
    code_paths = [p for p in facts.paths if not is_doc(p) and not is_test(p) and extension(p) not in BINARY_EXTENSIONS]
    tests = [p for p in facts.paths if is_test(p)]
    tests_changed = any(p not in facts.deleted for p in tests)  # a deleted test checks nothing

    needs_work = []
    if facts.ci == CI.FAILED:
        needs_work.append(FAILING)
    blocking = [f for f in findings if f.severity == "critical" or (f.source == "check" and f.blocking and not f.needs_human)]
    if blocking:
        needs_work.append(f"{count(len(blocking), 'serious finding')} to fix: " + close_code("; ".join(sorted({f.title for f in blocking}))[:200]) + ".")
    if policy.triage.require_linked_issue and facts.unlinked:
        needs_work.append("No linked issue, and this project asks for one.")
    if policy.triage.require_sections and (unfilled := unfilled_sections(facts.body, policy.triage.require_sections)):
        needs_work.append("The description doesn't have every section this project asks for: "
                          + ", ".join(f"{'fill in' if there else 'add'} {in_code(name)}" for name, there in unfilled) + ".")
    if matches_description == "no":
        needs_work.append(f"The code doesn't do what the description says ({AI_MARK})" + (f": {' '.join(mismatch.split())}" if mismatch else "."))
    if agent_rules and agent_rules.require_tests and code_paths and not tests_changed:
        needs_work.append(AGENT_TESTS)
    # Untested code from outside is never ready. It's the author's first if there's something to
    # fix, or the PR shows little effort; otherwise a maintainer has to let CI run.
    held = facts.ci == CI.HELD
    if held and needs_work:
        needs_work.append(HELD)

    described = description_length(facts.body) >= MIN_DESCRIPTION_CHARS
    struck = _struck_share(record) if policy.track_record.affects_triage else None

    low_effort = []
    if not described:
        low_effort.append("The description is empty or only a few words.")
    if facts.unlinked:
        low_effort.append("No linked issue.")
    if code_paths and not tests_changed:
        low_effort.append("Code changed, and tests were only deleted." if tests else "Code changed with no test changes.")
    if struck is not None and struck[1] >= 3 and struck[0] / struck[1] >= 0.5:
        low_effort.append(f"{struck[0]} of the author's last {struck[1]} merged PRs were later reverted or fixed.")

    evidence = []
    if facts.ci == CI.PASSED:
        evidence.append("CI passes.")
    if facts.linked_issues:
        evidence.append("Linked to " + ", ".join(f"#{n}" if isinstance(n, int) else f"`{n}`" for n in facts.linked_issues[:3]) + ".")
    if tests_changed:
        evidence.append("Changes tests.")
    if matches_description == "yes":
        evidence.append(f"The change matches its description ({AI_MARK}).")
    if struck is not None and struck[1] >= 3 and struck[0] == 0:
        evidence.append(f"None of the author's last {struck[1]} merged PRs needed a revert or fix.")

    if needs_human:
        key, reasons = "needs_human", ([HELD] if held else [FAILING] if facts.ci == CI.FAILED else []) + needs_human
    elif needs_work:
        key, reasons = "needs_work", needs_work
    elif policy.triage.label_low_effort and len(low_effort) >= 3:
        key, reasons = "low_effort", low_effort + ([HELD] if held else [])
    elif held:
        key, reasons = "needs_human", [HELD]
    elif policy.triage.label_low_effort and len(evidence) + _unknown(facts, description_unknown) < policy.triage.ready_min_evidence:
        key, reasons = "low_effort", low_effort + [_too_little(evidence, policy.triage.ready_min_evidence)]
    else:
        key, reasons = "ready", []
    return Triage(key, reasons, evidence, _score(facts, evidence, needs_work, low_effort))


def _unknown(facts: PRFacts, description_unknown: bool) -> int:
    """How many things could still speak for the PR but aren't known yet.
    `triage.ready_min_evidence` counts them as if they did, so a PR is never
    `low effort` for what the review couldn't know. No CI at all is known."""
    return (facts.ci in (CI.PENDING, None)) + (facts.linked_issues is None) + description_unknown


def _too_little(evidence: list[str], needed: int) -> str:
    have = f"Only {count(len(evidence), 'thing')}" if evidence else "Nothing"
    return f"{have} in its favour, and this project's `ready` needs {needed} (`triage.ready_min_evidence`)."


def _needs_human_reasons(findings: list[Finding]) -> list[str]:
    reasons, seen = [], set()
    for finding in findings:
        if finding.needs_human and (finding.rule, finding.path) not in seen:
            seen.add((finding.rule, finding.path))
            where = f" ({in_code(finding.path)})" if finding.path else ""
            reasons.append(f"{finding.title}{where}.")
    return reasons[:8]


def _struck_share(record: AuthorRecord | None) -> tuple[int, int] | None:
    if record is None:
        return None
    recent = record.merged[-10:]
    numbers = {pr.number for pr in recent}
    return len({s.pr.number for s in record.strikes if s.pr.number in numbers}), len(recent)


def _score(facts: PRFacts, evidence: list[str], needs_work: list[str], low_effort: list[str]) -> float:
    """Evidence for, minus the cost of reviewing: small, tested, linked PRs
    with passing CI come first."""
    size = facts.additions + facts.deletions
    cost = math.log2(1 + size) / 2 + len(facts.paths) / 20
    return len(evidence) - 1.5 * len(needs_work) - 0.5 * len(low_effort) - cost


def approvals(pull: dict) -> list[dict]:
    """The approvals of the PR's newest commit, by people."""
    return [r for r in pull.get("reviews") or [] if r["state"] == "APPROVED" and r["on_head"] and not r["user"]["login"].endswith("[bot]")]


def whose_turn(pull: dict, result: Triage | None) -> str:
    """Whose turn it is on an open PR, as far as its page says, or "". `pull` is
    as `open_pulls_with_comments` gives it, so every review in it is by someone
    with write access. One of an older commit says nothing of the newest."""
    asked = [r for r in pull.get("reviews") or [] if r["state"] == "CHANGES_REQUESTED"]
    last = max((r["submitted_at"] for r in asked if r["on_head"]), default=None)
    author = (pull.get("user") or {}).get("login")
    # An answer without a push may be a question, or a reason not to: then it isn't clear.
    if last is not None and not any(c["user"]["login"] == author and c["created_at"] > last for c in pull["comments"]):
        return "waiting for the author: changes requested"
    if pull.get("mergeable") == "CONFLICTING":
        # Not "waiting for the author": most PRs with a conflict are waiting for a first review.
        return "merge conflict for the author to resolve"
    if (approvals(pull) and not asked and pull.get("mergeable") == "MERGEABLE" and pull.get("open_threads") is False
            and not (result and (result.key == "needs_work" or {HELD, FAILING} & {*result.reasons}))):
        # Not "waiting for a maintainer": its checks may be failing, or the project may ask for a second approval.
        return APPROVED
    return ""


def render_queue(rows: list[tuple[PRFacts, Triage | None]], policy: Policy) -> str:
    """The triage queue as one Markdown issue body."""
    lines = [
        "Open PRs sorted by Stratum. Within each group, the PRs that are cheapest to review and best supported come first.",
        "Stratum rebuilds this list from each PR's last review; edits to it are overwritten.",
        "",
    ]
    order = {"ready": 0, "needs_human": 1, "needs_work": 2, "low_effort": 3}
    mergeable = sorted((pair for pair in rows if pair[0].approved_at is not None), key=lambda pair: (pair[0].approved_at, pair[0].number))
    reviewed = [(f, t) for f, t in rows if t is not None and f.approved_at is None]
    # Two PRs that close the same issue usually mean one of them won't be merged: worth deciding which before reviewing both.
    same = _same_issue(rows)
    where = {facts.number: "ready to merge" if facts.approved_at is not None else f"`{label_for(policy, result.key)}`" if result else "not reviewed yet"
             for facts, result in rows}
    if same:
        lines += [f"### Open PRs for the same issue ({len(same)})", ""]
        lines += [f"- #{issue}: " + ", ".join(f"#{n} ({where[n]})" for n in numbers) for issue, numbers in same.items()]
        lines.append("")
    done = [facts for facts, _ in rows if facts.done and facts.linked_issues]
    if done:
        lines += [f"### May be done already? ({len(done)})", "", "The issues these PRs close were closed as completed after the PR was opened.", ""]
        lines += [f"- #{f.number} ({where[f.number]}): " + ", ".join(f"#{issue}" for issue in f.linked_issues) for f in done] + [""]
    also: dict[int, str] = {}
    overlapping = _same_lines(rows) if policy.triage.overlapping_prs else []
    for phrase, groups in (("same issue as", same.values()), ("changes some of the same lines as", overlapping)):
        for n in {n for numbers in groups for n in numbers}:
            others = sorted({m for numbers in groups if n in numbers for m in numbers} - {n})
            # Every line naming every other PR could take the issue past GitHub's 65,536 characters.
            also[n] = (also.get(n, "") + f" · {phrase} " + ", ".join(f"#{m}" for m in others[:5])
                       + (f" and {len(others) - 5} more" if len(others) > 5 else ""))
    for facts, _ in rows:
        if facts.turn:
            also[facts.number] = also.get(facts.number, "") + f" · {facts.turn}"

    def line(facts: PRFacts, result: Triage) -> str:
        why = close_code("; ".join(result.reasons or result.evidence)[:180])
        # Titles and finding titles (model text) alike: nobody named in them is pinged.
        return plain(f"- #{facts.number} {cut(facts.title, 80)} · +{facts.additions}/−{facts.deletions}{also.get(facts.number, '')}"
                     + (f" · {why}" if why else ""))

    if mergeable:  # above every other section
        lines[3:3] = [f"### Ready to merge ({len(mergeable)})", "", "Approved, CI passes, and nothing is left open. The one approved first comes first.", "",
                      *(line(*pair) for pair in mergeable), ""]
    for key in sorted(order, key=order.get):
        group = sorted((pair for pair in reviewed if pair[1].key == key), key=lambda pair: -pair[1].score)
        if not group:
            continue
        lines += [f"### {label_for(policy, key)} ({len(group)})", "", *(line(*pair) for pair in group), ""]
    waiting = [f for f, t in rows if t is None]
    if waiting:
        lines += [f"### Not reviewed yet ({len(waiting)})", ""] + [plain(f"- #{f.number} {cut(f.title, 80)}{also.get(f.number, '')}") for f in waiting] + [""]
    return "\n".join(lines)


def _same_issue(rows: list[tuple[PRFacts, Triage | None]]) -> dict[int, list[int]]:
    """Each issue that more than one of the PRs closes, with those PRs, oldest first."""
    by_issue: dict[int, list[int]] = {}
    for facts, _ in rows:
        for issue in dict.fromkeys(facts.linked_issues or []):
            by_issue.setdefault(issue, []).append(facts.number)
    return {issue: sorted(numbers) for issue, numbers in sorted(by_issue.items()) if len(numbers) > 1}


def changed_lines(files: list[FileDiff], base: str, policy: Policy) -> str:
    """The lines of the base branch that a PR changes or removes, for the queue to tell which PRs change the same ones:
    eight hex characters each, a hash of the line, its file and the three lines before it. Its number would be another
    one in a PR that started from another commit. "" when there are more than MAX_LINES."""
    found = set()
    for f in files:
        for hunk in [] if policy.ignored(f.path) else f.hunks:
            old = [line for line in hunk.lines if line.kind != "+"]
            for i, line in enumerate(old):
                if line.kind == "-":
                    known_by = base, f.old_path or f.path, [before.text for before in old[max(0, i - 3):i]], line.text
                    found.add(hashlib.sha256(repr(known_by).encode()).hexdigest()[:8])
    return "".join(sorted(found)) if len(found) <= MAX_LINES else ""


def _same_lines(rows: list[tuple[PRFacts, Triage | None]]) -> list[tuple[int, int]]:
    """The pairs of PRs that share at least a quarter of the changed lines of the one with fewer. One author's are
    usually a series, which they know of."""
    return [(a.number, b.number) for a, b in combinations([facts for facts, _ in rows], 2)
            if a.author != b.author and 4 * len(a.lines & b.lines) >= min(len(a.lines), len(b.lines)) > 0]
