"""Deterministic checks: problems found by rules over a PR's diff, with no
model call. They run on every PR, whatever the model does, and give the same
answer every time, so their findings are the ones a maintainer can rely on.

Every finding has `source="check"`, a stable `rule` id and, where it's about
a line, the new-file number of the added line it's about.
"""

from __future__ import annotations

from typing import Any, Callable, Sequence

from stratum_open.areas import CODE_EXTENSIONS, areas
from stratum_open.checks import (
    actionlint, agents, awaits, bandit, clippy, common, dependencies, go_vet, heuristics, install_time, paths, patterns, promises, ruff,
    shellcheck, tests_weakened, workflows,
)
from stratum_open.checks.common import looks_binary
from stratum_open.checks.dependencies import OSV_RULES, PackageInfo, PackageLookup
from stratum_open.checks.tools import Worktree
from stratum_open.diff import FileDiff
from stratum_open.findings import Finding
from stratum_open.policy import Policy
from stratum_open.repo.hotspots import SOURCE_EXTENSIONS
from stratum_open.util import in_code

__all__ = ["PackageInfo", "PackageLookup", "Worktree", "gained", "looks_binary", "moved_in", "run_checks", "unreadable"]

# The checks here whose rules depend on a file's path. Of the others, hidden
# Unicode looks at every path, and protected paths and coding-agent files at
# both sides of a rename. Module boundaries (repo/boundaries.py) also depend on
# the path and don't read moved files yet: #65. Checks that are off by default
# are here too, since `moved_in` doesn't know the policy.
_SCOPES = (patterns.scope, workflows.scope, dependencies.scope, bandit.scope, ruff.scope, install_time.scope)
_MAX_LISTED = 10


def moved_in(file: FileDiff) -> bool:
    """Whether a rename brought the file to where some check does more than
    where it was, so that check reads all of it, and needs its text."""
    return any(common.moved_in(file, scope) for scope in _SCOPES)


def gained(file: FileDiff) -> int:
    """How many more rules the checks have for the file where it moved than
    where it was: 0 unless it moved in. Code moved out of `tests/` gains
    several; a data file of a type no check knows, only the secret rules. The
    files that gain most are the ones to read first."""
    if not moved_in(file):
        return 0
    return sum(len(scope(file.path) - scope(file.old_path or "")) for scope in _SCOPES)


def unreadable(file: FileDiff, policy: Policy) -> bool:
    """Whether the review has to say that it couldn't read the file: its diff
    wasn't sent, or git calls it binary (one NUL byte is enough) though its
    name says it's text: code, prose, configuration, or what a check here
    knows by its path. A binary file the policy keeps from the model isn't
    named, unless it's a workflow, which the default policy leaves to the
    checks."""
    path, ext = file.path, common.extension(file.path)
    if file.withheld or not file.no_diff:
        return file.withheld
    if ext in common.BINARY_EXTENSIONS or policy.ignored(path) and not workflows.scope(path):
        return False
    name = common.basename(path)
    return ((ext or name) in SOURCE_EXTENSIONS.union(CODE_EXTENSIONS, patterns.DOCS, patterns._FILLED_IN) or "config" in areas(name)
            or agents.instruction_file(path) or any(scope(path) - scope("") for scope in _SCOPES))


def run_checks(
    files: list[FileDiff],
    policy: Policy,
    *,
    lookup: PackageLookup | None = None,
    contents: dict[str, str] | None = None,
    pr_text: str = "",
    worktree: Worktree | None = None,
    notes: list[str] | None = None,
    previous: Sequence[dict[str, Any]] = (),
    unanswered: list[str] | None = None,
    unchecked: dict[str, set[str] | None] | None = None,
    hidden: list[Finding] | None = None,
) -> list[Finding]:
    """Every check over the PR's files. `lookup` asks package registries
    about new dependencies, and OSV about pinned versions and a new
    package's newest when `dependencies.known_vulnerabilities` is on (both
    only when `dependencies.registry_lookup` is on);
    `contents` maps a path to its full new text, when the caller has it, and
    lets the checks see past the diff's context. `pr_text` is the PR's title
    and description, for the heuristics. `worktree` is a checkout of the PR's
    head, for the checks that build the code (go vet, Clippy); `notes` gets a
    coverage line for each of those that couldn't run, or finish, and for the
    files Bandit, go vet or Clippy didn't read.
    `unanswered` gets the names of the dependencies no registry, or OSV,
    answered about: what `previous`, the last review's findings, says of
    those is repeated. `unchecked` gets, for each check by how its rules
    start, the files it was to read and didn't, or None when the policy has
    it off. `hidden` gets what Bandit finds and `checks.bandit_low` leaves out.

    One check failing never stops the others: it becomes a low finding
    saying which check didn't run."""
    contents = contents or {}
    notes = notes if notes is not None else []
    unchecked = unchecked if unchecked is not None else {}
    registry = lookup if policy.dependencies.registry_lookup else None
    on, deps = policy.checks, policy.dependencies
    # The rules of a check that have a key of their own. Those that are off go in first: the first entry that fits a rule counts.
    parts = {"deps/missing": deps.registry_lookup, "deps/young": deps.registry_lookup and deps.min_package_age_days > 0,
             **dict.fromkeys(OSV_RULES, deps.registry_lookup and deps.known_vulnerabilities)}
    unchecked.update({rule: None for rule, wanted in parts.items() if not wanted})
    # Each check's name, how its rules start, whether the policy has it on, and the check.
    checks: list[tuple[str, tuple[str, ...], bool, Callable[[], list[Finding]]]] = [
        ("protected paths", ("paths/",), True, lambda: paths.check(files, policy)),
        ("risky code patterns", ("code/secret", "code/eval", "code/shell", "code/sql", "code/cors-any",
                                 *(["heuristic/go-shell"] if on.heuristics else [])), True,
         lambda: patterns.check(files, contents, go_shell=on.heuristics, failed=unchecked["code/shell"])),
        ("missing await", (awaits.RULE,), True, lambda: awaits.check(files, contents, unchecked[awaits.RULE])),
        ("await on a plain file", (awaits.SYNC_FILE_RULE,), True, lambda: awaits.check_sync_files(files, contents, unchecked[awaits.SYNC_FILE_RULE])),
        ("workflow", ("workflow/",), True, lambda: workflows.check(files, contents)),
        ("coding-agent files", ("agents/",), True, lambda: agents.check_instruction_files(files)),
        ("hidden Unicode", ("unicode/",), True,
         lambda: agents.check_hidden_unicode(files) + [f for file in files for f in dependencies._other_encoding(file, contents)]),
        ("dependency", ("deps/",), True,
         lambda: dependencies.check(files, policy, lookup=registry, contents=contents, previous=previous, unanswered=unanswered)),
        ("Bandit", ("bandit/",), on.bandit,
         lambda: bandit.check(files, contents, keep_low=on.bandit_low, notes=notes, failed=unchecked["bandit/"], hidden=hidden)),
        ("Ruff", ("ruff/",), on.ruff, lambda: ruff.check(files, contents, unchecked["ruff/"])),
        ("ShellCheck", ("shellcheck/",), on.shellcheck, lambda: shellcheck.check(files, contents, unchecked["shellcheck/"])),
        ("actionlint", ("actionlint/",), on.actionlint, lambda: actionlint.check(files, contents, unchecked["actionlint/"])),
        ("go vet", ("go-vet/", "staticcheck/"), on.go_vet, lambda: go_vet.check(files, worktree, notes, unchecked)),
        ("Clippy", ("clippy/",), on.clippy, lambda: clippy.check(files, worktree, notes, unchecked)),
        ("floating promise", (promises.RULE,), on.floating_promises, lambda: promises.check(files, contents, unchecked[promises.RULE])),
        ("heuristics", ("heuristic/",), on.heuristics, lambda: heuristics.check(files, pr_text)),
        ("weakened tests", ("tests/",), on.weakened_tests, lambda: tests_weakened.check(files)),
        ("install-time code", ("install/",), on.install_time, lambda: install_time.check(files, contents)),
    ]
    planned = {"Bandit": bandit, "Ruff": ruff, "ShellCheck": shellcheck, "actionlint": actionlint}
    findings: list[Finding] = []
    for name, rules, wanted, run in checks:
        unchecked.update({rule: set() if wanted else None for rule in rules})
        if not wanted:
            continue
        try:
            findings.extend(run())
            if tool := planned.get(name):
                read, left_out = tool.plan(files, contents)
                unchecked[rules[0]].update(left_out if tool.available() else read + left_out)
            elif name in ("risky code patterns", "workflow", "dependency", "install-time code"):
                # What they go by can be outside the diff's hunks: a trigger, a section, an import, any line of a file that moved in.
                whole = {file.path for file in files if file.path not in contents and (moved_in(file) or file.status not in ("added", "deleted")
                         and (name in ("workflow", "dependency") or common.basename(file.path) == "setup.py"))}
                unchecked.update({rule: unchecked[rule] | whole for rule in rules})
        except Exception as exc:  # one broken check mustn't cost the review the others
            unchecked.update({rule: {file.path for file in files} for rule in rules})
            message = f"{type(exc).__name__}: {exc}"[:200]
            findings.append(Finding(
                title=f"The {name} check didn't run",
                detail=f"The {name} check failed with an error ({message}), so this review is missing its findings. The other checks ran.",
                severity="low",
                category="workflow",
                suggestion="Re-run the review. If it fails again, please report it with this message.",
                source="check",
                rule="checks/error",
                confidence=1.0,
            ))
    findings.extend(_moved_unread(files, contents))
    return findings


def _moved_unread(files: list[FileDiff], contents: dict[str, str]) -> list[Finding]:
    """One low finding naming the files that moved into a check's scope
    without their text at hand: the checks saw only their added lines, if
    any, and a quiet review would otherwise look like a clean one."""
    unread = [file.path for file in files if moved_in(file) and file.path not in contents]
    if not unread:
        return []
    named = ", ".join(in_code(path) for path in unread[:_MAX_LISTED]) + (f" and {len(unread) - _MAX_LISTED} more" if len(unread) > _MAX_LISTED else "")
    return [Finding(
        title="Moved files weren't checked in full",
        detail=(
            f"This PR moves {'a file' if len(unread) == 1 else f'{len(unread)} files'} to where the checks do more than where "
            f"{'it was' if len(unread) == 1 else 'they were'}: {named}. Every line is new where it now is, but Stratum didn't have "
            "the text, so the checks read only the lines the diff marks as added."
        ),
        severity="low",
        category="security",
        suggestion="Review these files as if they were added in this PR.",
        source="check",
        rule="checks/moved-unread",
        confidence=1.0,
    )]
