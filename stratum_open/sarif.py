"""Findings as SARIF 2.1.0, the format GitHub's code scanning reads, as do
editors and other CI tools: `stratum-open review --sarif FILE` and the
Action's `sarif` input.

Each finding on a line is a result:
- its rule is the check's rule id. The model's findings go under
  `model/<category>`: a model finding's own rule is its title as a slug,
  whose wording changes from run to run, and code scanning tracks an alert
  by its rule;
- its level comes from the severity: critical and high are `error`, medium
  `warning`, low `note`. `properties.severity` keeps ours;
- `properties.source` is `check` or `model`, and the rule is tagged the
  same way, so a team can leave the model's findings out;
- the fingerprint is its `primaryLocationLineHash`, the one partial
  fingerprint code scanning reads. It keys on the code, not the line
  number, so an alert follows its code when lines move. Without it,
  github/codeql-action/upload-sarif hashes the lines of the files it finds
  on disk, which in a `pull_request_target` workflow are the default
  branch's, not the PR's.

Code scanning shows a result only on a line, so a finding without one
(about a whole file, or the PR as a whole) isn't in `results`. It's in the
run's `properties.findingsWithoutLine`, in the shape a result would have,
so the file keeps everything the review found and code scanning still
takes it.

`read` goes the other way, for `review --read-sarif FILE`: what another
tool reported on the lines a change adds, as findings.
"""

from __future__ import annotations

import json
import os
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from stratum_open import __version__
from stratum_open.checks.tools import relative
from stratum_open.diff import FileDiff
from stratum_open.findings import CATEGORIES, Finding, line_number, rank, slug
from stratum_open.util import count, in_code

SCHEMA = "https://docs.oasis-open.org/sarif/sarif/v2.1.0/errata01/os/schemas/sarif-schema-2.1.0.json"
HOME = "https://github.com/stratum-org/stratum-open"
HELP = f"{HOME}#what-it-does-on-each-pr"
LEVEL = {"critical": "error", "high": "error", "medium": "warning", "low": "note"}
# Code scanning names its check run for the file after the tool. It fails on Stratum's own findings, so it isn't read as CI.
TOOL = "Stratum Open"

# What GitHub's code scanning takes in one upload, from
# https://docs.github.com/en/code-security/reference/code-scanning/sarif-files/sarif-support
# ("File compatibility", and the property tables after it):
# - 25,000 results a run, of which it keeps only the 5,000 most severe. The cut is made here
#   instead, the same way, so the file can say how many were left out.
MAX_RESULTS = 5_000
# - 10 MB for the gzipped file. The file itself stays under that, so the compression is a margin.
MAX_BYTES = 10_000_000
# - 1,024 characters for a rule's short and full descriptions.
MAX_DESCRIPTION = 1_024
# The rest need no cap here: one run a file (20 allowed), one location a result (1,000, and a
# result's own table says 10, of which code scanning reads the first), two tags a rule (20, of
# which 10 are shown), and a rule for each rule id found: the checks' ids and the model's eight
# categories, far under the 25,000 rules a run may have. Rules have no `name` (255 characters),
# so code scanning shows their id.

# The largest file `read` takes. Of Ruff's results that's a second to parse, in about 250 MB; with every rule on, it writes 26 MB for this repository.
MAX_READ_BYTES = 50_000_000
# A linter's level -> ours, at most medium: anyone can write a file that says `error`, and Ruff says it of a long line.
SEVERITY = {"error": "medium", "warning": "medium", "note": "low"}


def to_sarif(findings: list[Finding]) -> dict[str, Any]:
    """The SARIF log of these findings, cut to GitHub's limits with the most severe kept."""
    ranked = rank(findings)
    results = [f for f in ranked if f.anchored][:MAX_RESULTS]
    without = [f for f in ranked if not f.anchored]
    log = _log(results, without, len(findings))
    size = len(_text(log).encode("utf-8"))
    while size > MAX_BYTES and (results or without):
        cut = results or without  # the results go first, the least severe of them first
        del cut[min(len(cut) - 1, int(len(cut) * MAX_BYTES / size)):]  # by the share that's over: a pass or two
        log = _log(results, without, len(findings))
        size = len(_text(log).encode("utf-8"))
    return log


def write(path: str | Path, findings: list[Finding]) -> str:
    """Write the findings to `path` as SARIF, and return a line saying what's in it."""
    log = to_sarif(findings)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_text(log), encoding="utf-8", newline="\n")
    run = log["runs"][0]
    results, without, left_out = len(run["results"]), len(run["properties"]["findingsWithoutLine"]), run["properties"]["leftOut"]
    line = f"SARIF: {results} {'result' if results == 1 else 'results'} in {path}."
    if without:
        line += (f" {without} {'finding' if without == 1 else 'findings'} without a line {'is' if without == 1 else 'are'} in "
                 "runs[0].properties.findingsWithoutLine instead: code scanning shows a result only on a line.")
    if left_out:
        line += (f" {left_out} left out, the least severe, to stay within code scanning's limits "
                 f"({MAX_RESULTS:,} results, {MAX_BYTES // 1_000_000} MB).")
    return line


def rule_id(finding: Finding) -> str:
    """A check's rule id, or `model/<category>` for the model's (see the module's docstring)."""
    return f"model/{finding.category}" if finding.source == "model" else finding.rule


def _log(results: list[Finding], without: list[Finding], total: int) -> dict[str, Any]:
    rules: dict[str, dict[str, Any]] = {}
    for finding in results + without:
        rules.setdefault(rule_id(finding), _rule(finding))
    return {
        "$schema": SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": TOOL, "version": __version__, "informationUri": HOME, "rules": list(rules.values())}},
            "results": [_result(f) for f in results],
            "properties": {
                "findingsWithoutLine": [_result(f) for f in without],
                "leftOut": total - len(results) - len(without),
            },
        }],
    }


def _rule(finding: Finding) -> dict[str, Any]:
    """There's no table of rule descriptions to draw on, so a rule says who found it, and each
    result's message says what."""
    if finding.source == "model":
        short = f"Model review: {finding.category}"
        full = ("Found by the model's review of the PR, which can be wrong. These results have `source: model` in their "
                "properties and the `model` tag, so they can be left out. Each result's message says what was found.")
    elif finding.rule.startswith("sarif/"):
        short = f"Another tool's rule: {finding.rule.removeprefix('sarif/')}"
        full = "Reported by another tool and read with `--read-sarif`, not found by Stratum Open. Each result's message says what was found."
    else:
        short = f"Check: {finding.rule}"
        full = "Found by one of Stratum Open's checks, which need no model. Each result's message says what was found."
    return {
        "id": rule_id(finding),
        "shortDescription": {"text": short[:MAX_DESCRIPTION]},
        "fullDescription": {"text": full[:MAX_DESCRIPTION]},
        "help": {"text": f"{full} What Stratum Open looks for: {HELP}", "markdown": f"{full} [What Stratum Open looks for]({HELP})."},
        "helpUri": HELP,
        "properties": {"tags": [finding.source, finding.category]},
    }


def _result(finding: Finding) -> dict[str, Any]:
    result: dict[str, Any] = {"ruleId": rule_id(finding), "level": LEVEL[finding.severity], "message": {"text": _message(finding)}}
    if finding.path:
        location: dict[str, Any] = {"artifactLocation": {"uri": quote(finding.path), "uriBaseId": "%SRCROOT%"}}
        if finding.line_start is not None:
            # Whole lines, since a finding has no columns: a region without them covers its lines in full.
            # GitHub's table lists the columns as required, but its own examples leave them out.
            location["region"] = {"startLine": finding.line_start, "endLine": finding.line_end or finding.line_start}
        result["locations"] = [{"physicalLocation": location}]
    if finding.fingerprint:
        result["partialFingerprints"] = {"primaryLocationLineHash": finding.fingerprint}
    result["properties"] = {"source": finding.source, "severity": finding.severity}
    return result


def _message(finding: Finding) -> str:
    """The title first: where there's little room, code scanning shows only a message's first sentence."""
    title = " ".join(finding.title.split())
    parts = [title if title.endswith((".", "?", "!")) else f"{title}.", finding.detail, f"Fix: {finding.suggestion}" if finding.suggestion else ""]
    return " ".join(" ".join(part.split()) for part in parts if part.strip())


def _text(log: dict[str, Any]) -> str:
    # ASCII, with the rest escaped: a model's text can hold a lone surrogate, which UTF-8 can't encode.
    return json.dumps(log, indent=2) + "\n"


# ── another tool's file ──────────────────────────────────────────────────


def read(path: str | Path, files: list[FileDiff], top: str) -> tuple[list[Finding], str]:
    """What another tool's SARIF file reports on the lines `files` add, and a
    line saying what was in it and what was left out. `top` is the
    repository's top folder. Raises OSError or ValueError, saying why, for a
    file that doesn't tell what the tool found: no findings would look like
    good news.

    The file can come from anywhere, so its text is quoted, its severity is
    at most medium, and its confidence is below any of Stratum's own: of two
    findings as serious, `dedupe` keeps Stratum's."""
    with open(path, "rb") as handle:
        data = handle.read(MAX_READ_BYTES + 1)
    if len(data) > MAX_READ_BYTES:
        raise ValueError(f"it's over {MAX_READ_BYTES // 1_000_000} MB. Run the tool on fewer files.")
    if not data.strip():
        raise ValueError("it's empty, so the tool probably failed.")
    try:
        log = json.loads(data)  # as bytes, since PowerShell's `>` writes UTF-16, and `json` finds that out
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"it isn't JSON ({exc}).") from None
    if not isinstance(log, dict) or log.get("version") != "2.1.0":
        raise ValueError("it isn't SARIF 2.1.0.")
    runs = log.get("runs")
    if not runs or not isinstance(runs, list):
        raise ValueError("it has no runs, so it doesn't say what any tool found.")

    added = {file.path: [number for number, _ in file.added()] for file in files if file.status != "deleted" and not file.binary}
    found: list[Finding] = []
    left: Counter[str] = Counter()
    tools: dict[str, bool] = {}  # by name, whether it finished
    total = 0
    for run in runs:
        try:
            driver = run["tool"]["driver"]
            tool = " ".join(re.sub(r"[^\w .+-]", " ", driver["name"][:60]).split()) or "A tool"
            rules = {rule["id"]: rule for part in (driver, *(run["tool"].get("extensions") or [])) for rule in part.get("rules") or []}
            finished = all(call.get("executionSuccessful", True) for call in run.get("invocations") or [])
            bases = dict(run.get("originalUriBaseIds") or {})
            # By custom this is the repository's top, wherever that was on the machine the tool ran on.
            if _path((bases.get("%SRCROOT%") or {}).get("uri") or "", None, {}, top) is None:
                del bases["%SRCROOT%"]
            results = run.get("results")
            if not isinstance(results, list | None):  # `{}` would look like no findings
                raise TypeError
            total += len(results or [])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ValueError("a run in it doesn't have SARIF 2.1.0's shape.") from None
        if results is None:  # the tool couldn't start: one that found nothing writes []
            raise ValueError(f"it has no results from {tool}, not even an empty list, so {tool} probably failed.")
        tools[tool] = finished and tools.get(tool, True)

        @cache  # a file has many results, and finding where it is asks the disk
        def locate(uri: str, base: str | None, bases: dict[str, Any] = bases) -> str | None:
            where = _path(uri, base, bases, top)
            return where if where in added or where is not None and os.path.lexists(os.path.join(top, where)) else None

        for result in results:
            try:
                finding = _read_result(result, run, rules, tool, locate, added)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                finding = "that couldn't be read"
            if isinstance(finding, Finding):
                found.append(finding)
            elif finding:
                left[finding] += 1
    line = f"{path}: {count(total, 'result')} from {', '.join(tools)}, {len(found)} on lines this change adds."
    if left:
        line += f" Left out: {', '.join(f'{number} {why}' for why, number in left.items())}."
    if not all(tools.values()):
        line += f" It says {', '.join(tool for tool, finished in tools.items() if not finished)} didn't finish, so results may be missing."
    return found, line


def _read_result(result: dict[str, Any], run: dict[str, Any], rules: dict[str, dict[str, Any]], tool: str,
                 locate: Callable[[str, str | None], str | None], added: dict[str, list[int]]) -> Finding | str:
    """The result as a finding, or why it's left out: "" for one that isn't
    about a line the change adds, or reports no problem. Raises when it
    doesn't have SARIF's shape."""
    index = result.get("ruleIndex", -1)
    code = (result.get("ruleId") or (result.get("rule") or {}).get("id")
            or (run["tool"]["driver"]["rules"][index]["id"] if index >= 0 else ""))
    rule = rules.get(code) or {}
    level = result.get("level") or ("none" if (result.get("kind") or "fail") != "fail"
                                    else (rule.get("defaultConfiguration") or {}).get("level", "warning"))
    if level == "none" or result.get("baselineState") == "absent":  # a rule that passed, or a problem that's gone
        return ""

    place = (result.get("locations") or [{}])[0].get("physicalLocation")
    if not place:
        return "without a line"
    file = place["artifactLocation"]
    if "uri" not in file and file.get("index", -1) >= 0:
        file = run["artifacts"][file["index"]]["location"]
    path = locate(file["uri"], file.get("uriBaseId"))
    if path is None:
        return "in files that aren't in this repository"
    if path not in added:
        return ""
    region = place.get("region") or {}
    start = line_number(region.get("startLine"))
    if start is None:
        return "without a line"
    end = region.get("endLine") or start  # however far: some tools write a huge number for the end of the file
    if region.get("endColumn") == 1:  # it ends before that line's first character
        end -= 1
    at = bisect_left(added[path], start)
    if at == len(added[path]) or added[path][at] > max(start, end):
        return ""
    # A line of a longer region, as for the checks that run a linter: a finding on a whole function would cover what else is found in it.
    line = added[path][at]
    suppressions = result.get("suppressions")
    if suppressions and not any(s.get("status") in ("underReview", "rejected") for s in suppressions):
        return "suppressed"

    message = result["message"]
    text = message.get("text") or message.get("markdown") or rule["messageStrings"][message["id"]]["text"]
    if message.get("arguments"):
        text = re.sub(r"\{(\d+)\}", lambda number: message["arguments"][int(number[1])][:200], text[:2000])
    text = "".join(char if char.isprintable() else " " for char in text[:2000])  # nothing a terminal would act on
    code = re.sub(r"[^\w./@:+-]+", "-", code[:100])
    return Finding(
        title=f"{tool}: {in_code(text, 80)}",
        detail=f"{tool} reports {in_code(code or 'a problem')}: {in_code(text, 1000)}. Read from its SARIF file; Stratum didn't check it.",
        severity=SEVERITY.get(level, "medium"),
        category=next((tag for tag in ((rule.get("properties") or {}).get("tags") or [])[:100] if tag in CATEGORIES), "maintainability"),
        path=path, line_start=line, line_end=line, source="check", confidence=0.3,
        rule=f"sarif/{slug(tool)}/{code.removeprefix(f'{tool}/')}".rstrip("/"),
    )


def _path(uri: str, base: str | None, bases: dict[str, Any], top: str) -> str | None:
    """The path from `top` of the file at a URI, or None when it's outside. A
    relative one starts from its base's folder, or from `top`."""
    for _ in range(10):  # a base can have a base of its own, and a file can make them a loop
        if base not in bases or re.match(r"/|[a-z][\w+.-]*:", uri, re.IGNORECASE):
            break
        folder = (bases[base].get("uri") or "")[:5000]  # past any path's length: megabytes would be copied for each result
        uri = f"{folder.rstrip('/')}/{uri}" if folder else uri
        base = bases[base].get("uriBaseId")
    # Not `urlsplit`: a tool that writes the path as it is, `#` and all, means that file.
    scheme, host, path = re.fullmatch(r"(?:([a-z][a-z0-9+.-]+):)?(?://([^/]*)(?=/))?(.*)", unquote(uri).replace("\\", "/"),
                                      re.IGNORECASE | re.DOTALL).groups(default="")
    # A Windows share is never looked up: that alone would send its host the user's sign-in.
    if scheme.lower() not in ("", "file") or host.lower() not in ("", "localhost") or path.startswith("//") or len(path) > 4096:
        return None
    return relative(top, path[1:] if re.match(r"/[A-Za-z]:/", path) else path)
