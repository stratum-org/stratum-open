"""`stratum-open` (or `python -m stratum_open`): review a PR or local
changes, see a track record, check a policy file, sort the PR queue, manage
the App's data, run the App.

The CLI keeps nothing: results go to the terminal or a JSON file.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Collection
from pathlib import Path

import requests

from stratum_open import __version__
from stratum_open.diff import parse_diff, sendable
from stratum_open.findings import (
    SEVERITIES,
    Finding,
    assign_fingerprints,
    dedupe,
    rank,
    severity_rank,
)
from stratum_open.github.api import API, GitHubError
from stratum_open.model import model_from_policy, named, with_env_off
from stratum_open.policy import POLICY_PATH, Policy, parse_policy
from stratum_open.profiles import model_settings_line
from stratum_open.track_record import (
    author_identity,
    build_records,
    commit_sha,
    describe_subprocess_error,
)

_PR = re.compile(r"(?:https://github\.com/)?([\w.-]+/[\w.-]+)(?:/pull/|#)(\d+)/?$")
MAX_LOCAL_CONTENTS = 40  # files whose full text a local review reads, once it has read what a review on GitHub would
STAGED_LOOKUP_SECONDS = 3.0  # all of a staged review's registry lookups: a commit made offline waits no longer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stratum-open", description="PR review and triage on a model you run yourself.")
    parser.add_argument("--version", action="version", version=f"stratum-open {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    review = sub.add_parser("review", help="review a GitHub PR, or your local changes")
    review.add_argument("target", nargs="?", help="a PR: https://github.com/owner/repo/pull/12 or owner/repo#12")
    review.add_argument("--local", metavar="BASE", nargs="?", const="origin/HEAD", help="review this checkout's changes since BASE (default origin/HEAD)")
    review.add_argument("--staged", action="store_true", help="review what's staged for the next commit, not the branch; one line per finding")
    review.add_argument("--fail-on", choices=SEVERITIES, default="critical", metavar="SEVERITY",
                        help="with --local or --staged: exit 1 on a finding this severe or worse: low, medium, high or critical (the default)")
    review.add_argument("--post", action="store_true", help="publish the review on the PR (default: print it only)")
    review.add_argument("--full", action="store_true", help="review the whole PR, not only what changed since the last review")
    review.add_argument("--checkout", help="a checkout of the PR's default branch, for history-based notes")
    review.add_argument("--no-model", action="store_true", help="run the checks only")
    review.add_argument("--json", metavar="FILE", help="also write the findings to FILE as JSON")
    review.add_argument("--sarif", metavar="FILE", help="also write the findings to FILE as SARIF 2.1.0, for code scanning and other tools")
    review.add_argument("--read-sarif", metavar="FILE", action="append", default=[],
                        help="with --local or --staged: also report what another linter found on the lines you add, from its SARIF 2.1.0 file; "
                             "repeat it for more files")

    record = sub.add_parser("record", help="a contributor's track record, from git history")
    record.add_argument("login", help="a GitHub login or a commit email")
    record.add_argument("--repo", default=".", help="the repo's checkout (default: here)")
    record.add_argument("--ref", default="HEAD", help="the default branch (default: HEAD)")

    policy = sub.add_parser("policy", help="check a policy file")
    policy.add_argument("action", choices=["check"])
    policy.add_argument("file", nargs="?", help=f"default: the repo's {POLICY_PATH}")

    replay = sub.add_parser("replay", help="what the checks and triage would have said on a repo's closed PRs; posts nothing")
    replay.add_argument("repo", help="owner/name")
    replay.add_argument("--last", type=int, default=50, metavar="N", help="how many closed PRs, newest first (default 50)")
    replay.add_argument("--state", choices=["merged", "closed", "all"], default="all", help="only merged PRs, only those closed without merging, or all (default)")
    replay.add_argument("--json", action="store_true", help="print the data as JSON instead of the report")
    replay.add_argument("--format", choices=["markdown", "html"],
                        help="a report to share: Markdown for an issue, a discussion or a job summary, or one HTML page (default: the table, for the terminal)")
    replay.add_argument("--out", metavar="FILE", help="also write the report to FILE (an HTML page goes only there)")

    queue = sub.add_parser("triage", help="the sorted queue of a repo's open PRs")
    queue.add_argument("repo", help="owner/name")
    queue.add_argument("--post", action="store_true", help="update the queue issue on GitHub")

    data = sub.add_parser("data", help="see or delete what the GitHub App stored")
    data.add_argument("action", choices=["delete", "purge", "export"])
    data.add_argument("--db", default=os.environ.get("STRATUM_DB", "stratum.db"))
    data.add_argument("--repo", help="owner/name")
    data.add_argument("--pr", type=int, help="with delete: one PR's findings and job log")
    data.add_argument("--feedback", action="store_true", help="with delete: thumbs-up/down votes and muted rules")
    data.add_argument("--all", action="store_true", help="with delete --repo: everything stored for the repo")
    data.add_argument("--days", type=_days, default=180, help="with purge: findings older than this go (jobs: 14 days)")

    serve = sub.add_parser("serve", help="run the GitHub App's webhook server")
    serve.add_argument("--host", default="0.0.0.0")
    # A string, which argparse converts only when the command is `serve`: a bad PORT doesn't stop the others.
    serve.add_argument("--port", type=int, default=os.environ.get("PORT") or "8080")

    action = sub.add_parser("action", help="the GitHub Action's entry point")
    step = action.add_mutually_exclusive_group()
    step.add_argument("--early", action="store_true", help="post the checks' findings before the model starts, with review.early_checks on")
    step.add_argument("--stopped", action="store_true", help="after --early, when the review step didn't finish: say so on the PR")
    step.add_argument("--queue", action="store_true", help="rebuild the triage queue issue, after a PR's review or when it closes")
    sub.add_parser("needs-model", help="the GitHub Action: print whether this event can call the model")
    gitlab = sub.add_parser("gitlab", help="GitLab CI's entry point: review the pipeline's merge request")
    gitlab.add_argument("--dry-run", action="store_true", help="print the review instead of posting it")
    mcp = sub.add_parser("mcp", help="an MCP server on stdio, so a coding agent can check its changes before it opens a PR")
    mcp.add_argument("--repo", default=".", help="the checkout its tools read (default: here)")

    args = parser.parse_args(argv)
    _printable_output()
    command = {
        "review": _review, "record": _record, "policy": _policy, "triage": _triage,
        "data": _data, "serve": _serve, "action": _action, "needs-model": _needs_model,
        "replay": _replay, "gitlab": _gitlab, "mcp": _mcp,
    }[args.command]
    # Exit codes: 0 done; 1 a usage problem, or `review --local` found something at --fail-on or worse (critical by default);
    # 2 GitHub or the network refused (the message says what); 130 stopped with Ctrl-C; 141 what reads the output has gone.
    try:
        code = command(args)
        print(end="", flush=True)  # here, or a reader that's gone is noticed only as Python exits
        return code
    except BrokenPipeError:  # piped to `head`, say, which has read enough
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # for what Python still writes as it exits
        return 141
    except GitHubError as exc:
        print(f"{exc}. {_github_hint(exc.status)}".strip(), file=sys.stderr)
        return 2
    except requests.RequestException as exc:
        print(f"Couldn't reach {_host(exc)}: {type(exc).__name__}. Check the network, the URL and any proxy, then try again.", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:  # `data`, on a database that's busy, on a full disk or not this user's to write
        print(f"Couldn't use the database: {exc}.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


def _printable_output() -> None:
    """A model's text can hold any character; a pipe on Windows may only take
    cp1252. Print what can be printed and escape the rest, rather than die
    on the first arrow or emoji. On stdout, control characters are escaped
    too. stderr has Python's own colors, so there it's done where a file is named."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="backslashreplace")
                if stream is sys.stdout:
                    stream.write = lambda text, out=stream: type(out).write(out, _escaped(text))
            except (ValueError, OSError):  # a closed or exotic stream
                pass


def _escaped(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda char: f"\\x{ord(char[0]):02x}", text)


def _github_hint(status: int) -> str:
    if status == 401:
        return "The token was refused: check GITHUB_TOKEN, or sign in again with `gh auth login`."
    if status == 403:
        return "The token can't do that here, or GitHub's rate limit is reached; try again later."
    if status == 404:
        return "Check the repo and PR number, and that the token can see the repo."
    return ""


def _host(exc: BaseException) -> str:
    request = getattr(exc, "request", None)
    url = getattr(request, "url", "") or ""
    return re.sub(r"^(https?://[^/]+).*$", r"\1", url) or "the server"


# ── review ───────────────────────────────────────────────────────────────


def _review(args) -> int:
    if args.staged and (args.local is not None or args.target):
        sys.exit("--staged reviews what's staged against HEAD, so it takes neither --local nor a PR.")
    if args.local is not None or args.staged or not args.target:
        return _review_local(args, "HEAD" if args.staged else args.local or "origin/HEAD")
    if args.read_sarif:
        sys.exit("--read-sarif adds a linter's findings to a review of this checkout, so it goes with --local or --staged, not a PR.")
    match = _PR.match(args.target)
    if not match:
        sys.exit(f"Not a PR: {args.target}. Use https://github.com/owner/repo/pull/12 or owner/repo#12.")
    if args.checkout == "":  # an unset variable in a script; `git -C ""` would read the current folder
        sys.exit("--checkout is empty: give the folder of a clone of the PR's repo, or leave it out.")
    if args.checkout is not None and not _has_history(args.checkout):
        sys.exit(f"Couldn't read {args.checkout}: is it a git checkout with a commit?")
    if args.checkout is not None:  # a folder inside the clone means the clone: the files are named from its top. A bare one has none.
        args.checkout = (_git_or_none(args.checkout, "rev-parse", "--show-toplevel") or args.checkout).strip()
    from stratum_open.checks.dependencies import PackageLookup
    from stratum_open.github.api import GitHub
    from stratum_open.runner import Context, checkout_ref, load_context_policy, review_pull

    gh = GitHub(_token(), match.group(1), api=_api())
    default_branch = gh.repository().get("default_branch") or "main"
    policy = with_env_off(load_context_policy(gh, default_branch))
    _policy_notes(policy)
    bot = os.environ.get("STRATUM_BOT_LOGIN") or ((gh.get("/user") or {}).get("login") if args.post else "")
    ctx = Context(
        gh=gh, policy=policy, model=None if args.no_model else model_from_policy(policy), bot=bot or "-", default_branch=default_branch,
        checkout=args.checkout, history_ref=checkout_ref(args.checkout, default_branch) if args.checkout else "HEAD",
        lookup=PackageLookup(), log=lambda line: print(_escaped(line), file=sys.stderr),
    )
    outcome = review_pull(ctx, int(match.group(2)), full=args.full, post=args.post)
    if outcome.status == "dry-run":
        print(re.sub(r"<!--.*?-->", "", outcome.summary, flags=re.DOTALL).strip())
        print()
        _print_findings(outcome.findings)
    else:
        print(f"PR #{outcome.number}: {outcome.status}" + (f" ({outcome.note})" if outcome.note else ""))
    _write_sarif(args.sarif, outcome.findings)
    _write_json(args.json, outcome.findings)
    return 0


def _has_history(checkout: str) -> bool:
    """Whether a checkout has a commit to read history from: on HEAD, or on
    any branch, since `checkout_ref` reads the default branch rather than
    HEAD, and a repo that was only fetched has nothing on HEAD."""
    if commit_sha(checkout, "HEAD") is not None:
        return True
    return bool(_git_or_none(checkout, "for-each-ref", "--count=1", "--format=%(objectname)", "refs/heads", "refs/remotes"))


def _review_local(args, base: str) -> int:
    """Review `git diff BASE...HEAD` here, with the policy as it is on BASE,
    through the same engine call as a review on GitHub; with `--staged`, what's
    staged (see `local_review`), one line per finding."""
    local = local_review(base, make_model=None if args.no_model else model_from_policy, staged=args.staged, linters=args.read_sarif)
    if local is None:
        print("Nothing is staged." if args.staged else f"No changes between {base} and HEAD.")
        _write_sarif(args.sarif, [])  # so that an earlier run's findings don't stay in the files
        _write_json(args.json, [])
        return 0
    result, files, _, model = local
    if model is not None:
        if getattr(model, "hosted_by", ""):
            print(f"Model: {named(model.name, model.hosted_by)}.", file=sys.stderr)
        print(f"Profile: {result.profile} ({result.profile_why}).", file=sys.stderr)
        if result.model_settings:
            print(model_settings_line(model.name, result.model_settings), file=sys.stderr)
        if result.review is not None and result.review.calls and not result.review.ran:
            print(f"The model didn't answer{' the chunked review' if result.answered else ''}: "
                  + "; ".join(sorted({c['error'] for c in result.review.calls if c.get('error')})), file=sys.stderr)
        elif result.review is not None and result.review.summary and result.policy.review.ai_summary:
            print(f"What this changes: {result.review.summary}\n")
    (_print_short if args.staged else _print_findings)(result.findings)
    for note in result.check_notes + (_missing_tools(result.policy, files) if args.staged else []):
        print(_escaped(note), file=sys.stderr)
    _write_sarif(args.sarif, result.findings)
    _write_json(args.json, result.findings)
    return 1 if any(severity_rank(f.severity) >= severity_rank(args.fail_on) for f in result.findings) else 0


def local_review(base: str, *, make_model=model_from_policy, no_build: str = "", staged: bool = False, linters: Collection[str] = ()):
    """`review --local`'s review of this checkout, which `stratum-open mcp`
    runs too: (the engine's result, the files, the text read of them, the
    model), or None when nothing changed. `make_model(policy)` makes the
    model from the policy on BASE; None runs the checks only. `no_build`,
    when given, is why the checks that build the code (`checks.go_vet`,
    `checks.clippy`) don't run. Nothing is printed to stdout.

    The name checks run only when the working tree's Python files are what
    the review reads (HEAD, or what's staged); the result's `check_notes`
    say when they didn't.

    `staged` (`review --staged`, with BASE HEAD): the change is what's staged,
    `git diff --cached`, with the files as the index holds them and no commit
    message yet, so a pre-commit hook sees what the commit will hold. Its
    registry lookups share STAGED_LOOKUP_SECONDS and nothing is built; the
    result's `check_notes` say what that left out.

    `linters` (`--read-sarif`): SARIF files of other tools, whose findings on
    the added lines join the result's. One that can't be used ends the run."""
    from stratum_open.checks.common import looks_binary
    from stratum_open.checks.dependencies import PackageLookup
    from stratum_open.checks.tools import Worktree
    from stratum_open.engine import analyze
    from stratum_open.repo.boundaries import boundary_findings
    from stratum_open.repo.removed_names import removed_name_findings
    from stratum_open.repo.unknown_names import unknown_name_findings
    from stratum_open.runner import (
        MAX_MOVED_BYTES,
        not_read,
        read_contents,
        read_instructions,
        to_read,
    )
    from stratum_open.sarif import read as read_sarif

    try:
        # Check for a repository before `git diff` can print its long no-index usage text.
        _git(".", "rev-parse", "--git-dir")
        # The flags keep out what the user's git config can change: an external
        # diff tool, textconv filters, other prefixes than a/ and b/, paths
        # relative to a subfolder, the number of context lines, and submodules
        # shown as a log or left out (which .gitmodules can ask for too).
        text = _git(".", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
                    "--no-relative", "-U3", "--submodule=short", "--ignore-submodules=none", "--find-renames",
                    "--cached" if staged else f"{base}...HEAD")
    except subprocess.CalledProcessError as exc:
        what = "read what's staged" if staged else f"compare {base} with HEAD"
        sys.exit(f"git couldn't {what}: {(exc.stderr or b'').decode('utf-8', 'replace').strip() or 'is this a git repo, and does that branch exist?'}")
    files = parse_diff(text)
    if not files:
        return None
    policy = parse_policy(_git_or_none(".", "show", f"{base}:{POLICY_PATH}"))
    _policy_notes(policy)
    model = None if make_model is None else make_model(policy)
    # The checks read whole files where the diff isn't enough (workflows,
    # manifests, Bandit, moved files), in the order and to the limits they do
    # on GitHub. Then, up to MAX_LOCAL_CONTENTS in all, the moved files those
    # limits left out (they cap API calls, and `git show` makes none), then
    # the other changed files.
    def read(file, max_bytes=None):
        text = _git_or_none(".", "show", f"{'' if staged else 'HEAD'}:{file.path}")  # `:path` is the index's copy
        return None if text is None or (max_bytes is not None and len(text.encode("utf-8")) > max_bytes) else text

    fetch, moved = to_read(policy, files)
    contents = read_contents(fetch, moved, read)
    tried = {f.path for f in fetch}
    left = [f for f in files if f.status != "deleted" and not f.binary and f.path not in contents and f.path not in tried]
    is_moved = {f.path for f in moved}
    for file in [f for f in left if f.path in is_moved] + [f for f in left if f.path not in is_moved]:
        if len(contents) >= MAX_LOCAL_CONTENTS:
            break
        text = read(file, MAX_MOVED_BYTES if file.path in is_moved else None)
        if text is not None and not file.hunks and looks_binary(text):
            file.binary = file.path in is_moved  # a move with no edits: the diff couldn't say it was binary
        elif text is not None:
            contents[file.path] = text
    top = (_git_or_none(".", "rev-parse", "--show-toplevel") or ".").strip()
    lookup = PackageLookup() if policy.dependencies.registry_lookup else None
    if staged and lookup is not None:
        lookup = _LookupBudget(lookup)
    names_dir, notes = _name_checks_dir(policy, top, staged=staged, read=set(contents))
    guidance = ""
    if model is not None and policy.review.instruction_files and any(sendable(f, policy.ignored) for f in files):
        # On BASE, like the policy that names them: nothing under review is there.
        guidance, line = read_instructions(policy, lambda path: _git_or_none(".", "cat-file", "blob", f"{base}:{path}"), base)
        notes.append(line)
    from_linters: list[Finding] = []
    for name in linters:  # before the model, which can take minutes
        try:
            found, line = read_sarif(name, files, top)
        except (OSError, ValueError) as exc:
            sys.exit(f"Couldn't use {name}: {exc}")
        from_linters += found
        notes.append(line)
    result = analyze(
        worktree=Worktree(top, no_build) if no_build else _local_worktree(policy, files, top, staged=staged),
        title="" if staged else _git(".", "log", "-1", "--no-show-signature", "--format=%s").strip(),
        description="" if staged else _git(".", "log", "-1", "--no-show-signature", "--format=%b").strip(),
        files=files, policy=policy, model=model, contents=contents or None, lookup=lookup, guidance=guidance,
        # The working tree is HEAD, the change itself: the module baseline comes from where it branched off.
        extra_findings=boundary_findings(files, policy, ".", ref=(_git_or_none(".", "merge-base", base, "HEAD") or base).strip())
        # ... while a name is looked for in the modules as they'll be, which the working tree is when _name_checks_dir says so.
        + unknown_name_findings(files, policy, names_dir, contents=contents, applied=True)
        + removed_name_findings(files, policy, names_dir, contents=contents, applied=True),
    )
    result.check_notes += not_read("Git shows", files, contents, policy) + notes + (lookup.notes() if isinstance(lookup, _LookupBudget) else [])
    result.check_notes += _model_notes(result)
    if from_linters:  # not `extra_findings`, which can be put to the model: this text comes from anywhere
        assign_fingerprints(from_linters, files, contents)
        result.findings = rank(dedupe(result.findings + from_linters))
    return result, files, contents, model


def _model_notes(result) -> list[str]:
    """What the model didn't read of a local review, so "No findings" isn't
    taken for all of it. That no call, or no chunked one, was answered is the
    caller's to say."""
    from stratum_open.runner import lost_replies, not_sent, read_in_part

    review, large = result.review, result.large
    if review is None or review.calls and not result.answered:
        return []
    parts = [review, large] if large else [review]
    # A file read in a call of its own was read, or at least the part that fits in one.
    alone = set(large.reviewed) if large else set()
    lines = lost_replies(sum(part.failed_calls for part in parts) if review.ran or result.unread - alone else 0,
                         sum(call.get("pass") != "synthesis" for part in parts for call in part.calls),
                         sum(part.salvaged_calls for part in parts), review.unplaced,
                         covered=not review.failed_calls and not (large and large.unread & result.unread))
    omitted = review.packed.omitted if review.packed else []  # None after a bug of ours
    lines += not_sent(read_in_part(review, large), [p for p in omitted if p not in alone])
    return lines


def _print_short(findings: list[Finding]) -> None:
    """One line per finding, `path:line: severity rule title`, as linters
    print them: a commit hook's output is read in a terminal, often in full."""
    for f in findings:
        where = f"{f.path}:{f.line_start}: " if f.path and f.line_start else (f"{f.path}: " if f.path else "")
        print(f"{where}{f.severity} {f.rule} {f.title}")


def _missing_tools(policy: Policy, files: list) -> list[str]:
    """One line when Bandit, or Ruff with `checks.ruff` on, would have read a
    staged Python file but isn't installed. A pre-commit hook runs in its own
    environment, which has neither unless the hook's additional_dependencies
    name them; the other checks don't need them, so this doesn't fail."""
    from stratum_open.checks import bandit, ruff

    if not any(f.status != "deleted" and not f.binary and f.added() and bandit.scope(f.path) for f in files):
        return []
    missing = [name for name, tool, on in (("Bandit", bandit, policy.checks.bandit), ("Ruff", ruff, policy.checks.ruff)) if on and not tool.available()]
    if not missing:
        return []
    packages = " and ".join(f"`{name.lower()}`" for name in missing)
    return [f"{' and '.join(missing)} didn't run on the staged Python files: not installed here. "
            f"In the pre-commit hook, add {packages} to its additional_dependencies."]


class _LookupBudget:
    """A staged review's registry lookups, STAGED_LOOKUP_SECONDS in all from
    the first. A `PackageLookup` waits up to 10 s a request, and that timeout
    doesn't cover DNS, so offline, or behind a proxy that never answers, a
    commit adding a few dependencies would wait a minute. Each lookup runs in
    a thread given what's left of the budget; once it's spent, the rest aren't
    asked. What comes back unknown, for that or any other reason, is counted
    for one note."""

    def __init__(self, lookup):
        self.lookup = lookup
        self.seconds = STAGED_LOOKUP_SECONDS
        self.deadline: float | None = None
        self.unknown = 0

    def _within(self, ask, otherwise):
        self.deadline = self.deadline or time.monotonic() + self.seconds
        left = self.deadline - time.monotonic()
        answer = []
        if left > 0:
            self.lookup.timeout = left  # so a request that does time out ends with the budget, not after it
            worker = threading.Thread(target=lambda: answer.append(ask()), daemon=True)
            worker.start()
            worker.join(left)
        return answer[0] if answer else otherwise

    def info(self, ecosystem: str, name: str):
        info = self._within(lambda: self.lookup.info(ecosystem, name), None)
        self.unknown += info is None
        return info

    def advisories(self, pins):
        return self._within(lambda: self.lookup.advisories(pins), {})

    def notes(self) -> list[str]:
        if not self.unknown:
            return []
        return [f"{self.unknown} new {'dependency' if self.unknown == 1 else 'dependencies'} couldn't be looked up at the registry "
                f"(no network, or past the {self.seconds:g} s a staged review gives the lookups). The other checks ran."]


def _name_checks_dir(policy: Policy, top: str, staged: bool = False,
                     read: Collection[str] = ()) -> tuple[str | None, list[str]]:
    """Where a local review's name checks (`checks.unknown_names`,
    `checks.removed_names`) read the modules a change doesn't touch: the
    working tree, which is what the review reads only if no Python file there
    differs from it. That's HEAD for `review --local` and the MCP tools, so a
    change to the index counts as much as one to the working tree; for a
    staged review it's the index. pre-commit stashes unstaged edits before a
    hook runs, but not files git doesn't track. A module that differs could
    hide a broken import, or report one that isn't, so then the checks don't
    run (None), and the note says why. The changed files in `read` don't
    count: the checks take those from the review's own copies, not the
    working tree, so an edit to the change itself, the most common one, hides
    nothing. A changed file past MAX_LOCAL_CONTENTS isn't in `read`, and is
    read from the working tree, so it still counts."""
    if not (policy.checks.unknown_names or policy.checks.removed_names):
        return top, []
    status = _git_or_none(top, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--", "*.py")
    # Each entry is `XY path`: X is the index against HEAD, Y the working tree against the index, and `??` a new file.
    columns = slice(1, 2) if staged else slice(0, 2)
    differ = [entry[3:] for entry in (status or "").split("\0")
              if len(entry) > 3 and entry[columns].strip() and entry[3:] not in read]
    if status is not None and not differ:
        return top, []
    from stratum_open.checks.tools import listed

    checks = " and ".join(f"checks.{name}" for name in ("unknown_names", "removed_names") if getattr(policy.checks, name))
    reads = "what's staged" if staged else "HEAD"
    if status is None:
        return None, [f"{checks} didn't run: Stratum couldn't read `git status`, so it can't tell whether the working tree, "
                      f"where they read the other modules, is {reads}."]
    one = len(differ) == 1
    return None, [f"{checks} didn't run: they read the other modules from the working tree, where {listed(differ)} "
                  f"{'differs' if one else 'differ'} from {reads}. {'Stage' if staged else 'Commit'} or stash {'it' if one else 'them'} "
                  "(new files too), and run it again."]


def _local_worktree(policy: Policy, files: list, top: str, staged: bool = False):
    """This checkout, for the checks that build the code (`checks.go_vet`,
    `checks.clippy`). It builds here as `go build` or `cargo build` would,
    running the code, so a line on stderr says so first: a branch checked out
    from someone's PR is their code. It's refused when the checkout has
    changes that aren't committed, files git doesn't know of included: the
    review reads HEAD, and a build reads more than the changed files (their
    package, the manifests, the dependencies)."""
    from stratum_open.checks import clippy, go_vet
    from stratum_open.checks.tools import Worktree, listed

    if not (policy.checks.go_vet or policy.checks.clippy):
        return None
    if not any(f.status != "deleted" and (go_vet.wanted(f) or clippy.wanted(f)) for f in files):
        return Worktree(top)  # nothing to build: the checks say nothing either way
    if staged:
        return Worktree(top, "a review of what's staged doesn't build the code, since a build reads the working tree, not the index, "
                             "and takes longer than a commit should wait. `stratum-open review --local` runs it once it's committed.")
    status = _git_or_none(top, "status", "--porcelain", "--no-renames", "--untracked-files=all")
    dirty = [line[3:] for line in (status or "").splitlines() if len(line) > 3]
    if status is None:
        return Worktree(top, "Stratum couldn't read `git status`, so it can't tell whether the checkout is the HEAD it reviews.")
    if dirty:
        return Worktree(top, f"{listed(dirty)} {'has' if len(dirty) == 1 else 'have'} changes that aren't committed, and the review "
                             "reads HEAD. Commit or stash them, and run it again.")
    # Said before anything is built: a branch checked out from someone else's PR is their code, and it runs here.
    print(f"Building this checkout for {' and '.join(n for n, on in (('go vet', policy.checks.go_vet), ('Clippy', policy.checks.clippy)) if on)}, "
          "which runs its code (build scripts, macros, cgo): don't do this on a checkout of a PR you don't trust.", file=sys.stderr)
    return Worktree(top)


def _print_findings(findings: list[Finding]) -> None:
    if not findings:
        print("No findings.")
        return
    for f in findings:
        where = f"{f.path}:{f.line_start}" if f.line_start else (f.path or "(the PR)")
        print(f"{where}  {f.severity.upper()} {f.category}  {f.title}  [{f.rule}]")
        print(f"    {' '.join(f.detail.split())}")
        if f.suggestion:
            print(f"    Fix: {f.suggestion}")
    print(f"\n{len(findings)} finding(s).")


def _write_json(path: str | None, findings: list[Finding]) -> None:
    if path:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps([f.to_dict() for f in findings], indent=2), encoding="utf-8")
        except OSError as exc:
            sys.exit(f"Couldn't write {path}: {exc}")


def _write_sarif(path: str | None, findings: list[Finding]) -> None:
    if path:
        from stratum_open.sarif import write

        try:
            print(write(path, findings), file=sys.stderr)  # stdout is the review
        except OSError as exc:
            sys.exit(f"Couldn't write {path}: {exc}")


# ── the rest ─────────────────────────────────────────────────────────────


def _record(args) -> int:
    if commit_sha(args.repo, args.ref) is None:
        sys.exit(
            f"Couldn't find {args.ref} in {args.repo}: "
            "is it a git checkout, and does that branch exist?"
        )
    # The project's settings, as `/stratum record` reads them: the policy on the default branch.
    policy = parse_policy(_git_or_none(args.repo, "show", f"{args.ref}:{POLICY_PATH}"))
    _policy_notes(policy)
    settings = policy.track_record
    if not settings.enabled:
        print("Track records are turned off in this project's policy.")
        return 0
    if author_identity(args.login) in {author_identity(e) for e in settings.exclude}:
        print(f"No record is built for {args.login}: the project's policy excludes that login.")
        return 0
    try:
        records = build_records(args.repo, args.ref, window_days=settings.window_days,
                                followup_days=settings.followup_days, exclude=settings.exclude)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        sys.exit(f"Couldn't read the history of {args.repo} at {args.ref}: {describe_subprocess_error(exc, 300)}")
    record = records.get(author_identity(args.login))
    if record is None:
        print(f"No merged PRs by {args.login} in the last {settings.window_days} days of {args.ref}. Records match a login only through "
              "GitHub's noreply emails; try the commit email too.")
        return 0
    print(f"{record.author}: {record.summary()}")
    for strike in record.strikes:
        how = "reverted" if strike.kind == "revert" else "fixed by a follow-up"
        print(f"  #{strike.pr.number} {strike.pr.title[:70]}: {how} in {strike.commit[:7]} ({strike.subject[:60]})")
    return 0


def _policy(args) -> int:
    # From a subfolder too, as local reviews find it. --show-cdup is the way up from here: empty at the top.
    up = _git_or_none(".", "rev-parse", "--show-cdup") if shutil.which("git") else None
    path = Path(args.file) if args.file else Path((up or "").strip(), POLICY_PATH)
    policy = parse_policy(path.read_text(encoding="utf-8") if path.exists() else None)
    if not path.exists():
        print(f"No {path}: the defaults apply.")
        if up is None and not args.file:
            print("git couldn't say where the repo's top folder is, so only this folder was looked in.")
    for error in policy.errors:
        print(f"error: {error}")
    for warning in policy.warnings:
        print(f"warning: {warning}")
    if not policy.errors:
        print(f"{path} is usable." if path.exists() else "")
    return 1 if policy.errors else 0


def _replay(args) -> int:
    from stratum_open.replay import run

    return run(args.repo, token=_token(), api=_api(), last=args.last, state=args.state, as_json=args.json, out=args.out,
               report_format=args.format)


def _triage(args) -> int:
    from stratum_open.github.api import GitHub
    from stratum_open.runner import Context, load_context_policy
    from stratum_open.triage_queue import update_queue

    gh = GitHub(_token(), args.repo, api=_api())
    policy = load_context_policy(gh, gh.repository().get("default_branch") or "main")
    if args.post and not policy.triage.queue:
        print(f"triage.queue is off in {args.repo}'s .stratum/policy.yml, so the queue issue isn't posted. "
              "Without --post, this prints the queue.", file=sys.stderr)
        return 1
    bot = os.environ.get("STRATUM_BOT_LOGIN") or "github-actions[bot]"
    poster = None
    if args.post and not os.environ.get("STRATUM_BOT_LOGIN"):
        try:  # the queue issue's author is the token's user, as for `review --post`
            poster = (gh.get("/user") or {}).get("login")
        except GitHubError:  # an Action's or App's token can't read /user; it posts as the bot
            pass
    print(update_queue(Context(gh=gh, policy=policy, model=None, bot=bot), post=args.post, poster=poster))
    return 0


def _days(value: str) -> int:
    """A day count for `data purge --days`, within the range the policy allows."""
    try:
        days = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if not 1 <= days <= 36500:
        raise argparse.ArgumentTypeError("must be between 1 and 36500")
    return days


def _data(args) -> int:
    from stratum_open.storage import SQLiteStorage

    if args.repo is not None and not args.repo.strip():  # an unset variable in a script; without a repo, `delete --feedback` is for all of them
        sys.exit("--repo is empty: name the repo as owner/name, or leave it out.")
    if not Path(args.db).exists():
        sys.exit(f"No database at {args.db}. Only the GitHub App stores data; the Action and the CLI keep nothing.")
    try:
        storage = SQLiteStorage(args.db)
    except (sqlite3.Error, RuntimeError) as exc:
        sys.exit(f"Couldn't open the database at {args.db}: {exc}")
    if args.action == "purge":
        print(json.dumps(storage.purge(findings_days=args.days, repo=args.repo)))
    elif args.action == "export":
        if not args.repo:
            sys.exit("export needs --repo owner/name")
        print(json.dumps(storage.export(args.repo), indent=2, default=str))
    elif args.pr is not None:
        if not args.repo:
            sys.exit("delete --pr needs --repo owner/name")
        print(f"Deleted {storage.delete_pr(args.repo, args.pr)} row(s) for {args.repo}#{args.pr}.")
    elif args.feedback:
        print(f"Deleted {storage.delete_feedback(args.repo)} vote and mute row(s).")
    elif args.all and args.repo:
        # The repo stays installed, so the votes still on GitHub mustn't come back with the next push.
        print(f"Deleted {storage.delete_repo(args.repo, reset_votes=True)} row(s) for {args.repo}.")
    else:
        sys.exit("Say what to delete: --repo R --pr N, --feedback [--repo R], or --repo R --all.")
    return 0


def _serve(args) -> int:
    import socket
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server

    from stratum_open.app import MAX_CONNECTIONS, REQUEST_LIMIT, from_env

    def hang_up(request):
        # Not the handler's `timeout`: every byte starts that again, and it ends in a traceback.
        # This ends the request as if the client had hung up.
        try:
            request.shutdown(socket.SHUT_RD)
        except OSError:  # the client already has
            pass

    connections: list[socket.socket] = []  # the open ones, oldest first

    class Threaded(ThreadingMixIn, WSGIServer):
        daemon_threads = True
        request_queue_size = MAX_CONNECTIONS  # those not taken up yet: with the standard 5, a burst of deliveries is refused
        lock = threading.Lock()

        def process_request(self, request, client_address):
            with self.lock:
                connections.append(request)
                # The new one stays: a delivery arrives at once, so the oldest is one that keeps its place without sending.
                if len(connections) > MAX_CONNECTIONS:
                    hang_up(connections.pop(0))
            super().process_request(request, client_address)

        def shutdown_request(self, request):
            with self.lock:
                if request in connections:
                    connections.remove(request)
            super().shutdown_request(request)

        def finish_request(self, request, client_address):
            timer = threading.Timer(REQUEST_LIMIT, hang_up, (request,))
            timer.start()
            try:
                super().finish_request(request, client_address)
            except ConnectionError:  # the client is gone; no traceback for that either
                pass
            finally:
                timer.cancel()

    server = make_server(args.host, args.port, from_env(), server_class=Threaded)
    print(f"Stratum App listening on http://{args.host}:{args.port}/webhook", flush=True)
    server.serve_forever()
    return 0


def _action(args) -> int:
    from stratum_open import action

    if getattr(args, "early", False):
        return action.early()
    if getattr(args, "stopped", False):
        return action.stopped()
    if getattr(args, "queue", False):
        return action.queue()
    return action.main()


def _gitlab(args) -> int:
    from stratum_open.gitlab.ci import main as gitlab_main

    return gitlab_main(post=not args.dry_run)


def _mcp(args) -> int:
    from stratum_open.mcp_server import serve

    return serve(args.repo)


def _needs_model(args) -> int:
    from stratum_open.action import needs_model

    print("true" if needs_model() else "false")
    return 0


def _policy_notes(policy: Policy) -> None:
    for error in policy.errors:
        print(f"policy: {error} Using the defaults.", file=sys.stderr)
    for warning in policy.warnings:
        print(f"policy: {warning}", file=sys.stderr)


def _api() -> str:
    """GitHub's API, or a GitHub Enterprise / test server named in STRATUM_GITHUB_API."""
    return os.environ.get("STRATUM_GITHUB_API") or API


def _token() -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        try:
            token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            token = ""
    if not token:
        sys.exit("Set GITHUB_TOKEN (or sign in with the GitHub CLI) to read PRs.")
    return token


def _git(repo: str, *args: str) -> str:
    # Not `text=True`: Python would read a lone \r in a file as the end of a line, and the rest of the line as the diff's next one.
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, check=True).stdout.decode("utf-8", "replace")


def _git_or_none(repo: str, *args: str) -> str | None:
    try:
        return _git(repo, *args)
    except subprocess.CalledProcessError:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
