"""GitHub Actions changes that open a way in: `pull_request_target` with the
PR's own code checked out, script injection from issue and PR text, broad
token permissions, actions pinned to a tag their owner can move, and
self-hosted runners on pull requests.

The YAML is read line by line rather than parsed, since a diff shows only
parts of the file. With the file's full content (`contents`) the rules see all
of it. Without it they see what the diff shows, so a `run: |` block whose
first line is outside the diff's context isn't known to be a script, and a
trigger that isn't shown isn't known either.

A file moved here from a path that isn't a workflow or an action is checked
in full, since every line of it is new to where it now runs.
"""

from __future__ import annotations

import re
from math import inf

from stratum_open.checks.common import checked_lines, view
from stratum_open.diff import FileDiff
from stratum_open.findings import Finding
from stratum_open.util import in_code

_WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")  # GitHub runs only these
_ACTION = re.compile(r"(?:^|/)action\.ya?ml$")


def scope(path: str) -> frozenset[str]:
    """What this check reads in a file at `path`: an action's steps, or a
    workflow's steps and triggers."""
    if _WORKFLOW.match(path):
        return frozenset({"steps", "triggers"})
    return frozenset({"steps"}) if _ACTION.search(path) else frozenset()


def check(files: list[FileDiff], contents: dict[str, str] | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for file in files:
        if not scope(file.path):
            continue
        added = checked_lines(file, contents, scope)
        if added:
            findings.extend(_check_file(file, contents, bool(_WORKFLOW.match(file.path)), added))
    return findings


def _check_file(file: FileDiff, contents: dict[str, str] | None, workflow: bool, added_lines: list[tuple[int, str]]) -> list[Finding]:
    lines = view(file, contents)
    added = {number for number, _ in added_lines}
    findings: list[Finding] = []
    scripts = _script_lines(lines)
    if workflow:
        findings.extend(_pull_request_target(file.path, lines, added, scripts))
    pr_triggered = workflow and any(_triggers(text) for _, text in lines)
    for number, text in added_lines:
        if _yaml_comment(text) and number not in scripts:
            continue
        # A note after a value is a comment, not config: `contents: read  # was
        # contents: write` grants `read`. Inside a `run:` script a `#` can sit
        # inside quotes, so script lines are read as they are.
        yaml = text if number in scripts else _strip_comment(text)
        findings.extend(_permissions(file.path, number, yaml))
        uses = _USES.match(text)
        if uses:
            findings.extend(_unpinned(file.path, number, uses.group("target")))
        if number in scripts:
            findings.extend(_injection(file.path, number, scripts[number]))
        if pr_triggered and _SELF_HOSTED.search(yaml):
            findings.append(_self_hosted(file.path, number))
    return findings


def _finding(path: str, number: int | None, rule: str, title: str, detail: str, suggestion: str,
             severity: str, needs_human: bool = False, category: str = "security") -> Finding:
    return Finding(
        title=title, detail=detail, severity=severity, category=category, path=path,
        line_start=number, line_end=number, suggestion=suggestion, source="check", rule=rule,
        confidence=0.9, needs_human=needs_human,
    )


def _yaml_comment(text: str) -> bool:
    return text.lstrip().startswith("#")


# A quoted scalar starts at the beginning of a node, so a `'` in `Bob's job` is
# an apostrophe, not an opening quote. Without this, a comment after such an
# apostrophe would be read as data and the text inside it would count.
_QUOTE_STARTERS = frozenset(":-[{,(")


def _strip_comment(text: str) -> str:
    """Drop a trailing YAML comment, but not a `#` that sits inside a quoted scalar.

    In YAML a `#` opens a comment only when whitespace precedes it and it is
    outside quotes; anywhere else it is part of the value. Cutting at the first
    ` #` regardless hid a `pwn-request`: in
    `${{ format('{0} #{1}', ... head.sha) }}` the quote closed early, the rest of
    the value went with it, and the head reference disappeared. The same thing
    dropped `self-hosted` from `["gpu #1", self-hosted]` and `write` from
    `{ issues: "read #x", contents: write }`.
    """
    quote = ""
    i = 0
    while i < len(text):
        char = text[i]
        if quote == "'":
            if char == "'":
                if text[i + 1 : i + 2] == "'":  # a doubled quote is an escape
                    i += 2
                    continue
                quote = ""
        elif quote == '"':
            if char == "\\":  # a backslash escapes the next character
                i += 2
                continue
            if char == '"':
                quote = ""
        elif char in "'\"" and (not i or text[:i].rstrip()[-1:] in _QUOTE_STARTERS):
            quote = char
        elif char == "#" and i and text[i - 1].isspace():
            return text[:i].rstrip()
        i += 1
    return text


# ── pull_request_target ──────────────────────────────────────────────────

_ON = re.compile(r"""^\s*["']?on["']?\s*:(?P<rest>.*)$""")
_TRIGGER_KEY = re.compile(
    r"""^\s*(?:-\s+)?["']?(?P<name>pull_request(?:_target)?)["']?\s*(?::\s*(?:\{.*|(?:null|~)\s*)?)?$"""
)
_HEAD = (
    r"github\.event\.pull_request\.head\.(?:sha|ref|repo\.full_name)|github\.head_ref"
    r"|github\.event\.pull_request\.(?:number|merge_commit_sha)|github\.event\.number|refs/pull/"
)
# Checking out the PR's code: a `ref:`/`repository:` input naming its head,
# or a git command fetching it. A bare `github.head_ref` elsewhere (often in
# `concurrency:`) isn't a checkout. Only the line's first git command is tried:
# what follows it includes what follows any other.
_HEAD_CHECKOUT = re.compile(
    rf"^\s*(?:-\s+)?(?:ref|repository)\s*:.*(?:{_HEAD})"
    rf"|^(?>.*?\bgit\s+(?:checkout|fetch|switch|pull)\b).*(?:{_HEAD})|\bgh\s+pr\s+checkout\b"
)


def _triggers(text: str) -> set[str]:
    """The pull request triggers a line of `on:` names, if it is one."""
    if _yaml_comment(text):
        return set()
    text = _strip_comment(text)
    on = _ON.match(text)
    if on:
        return set(re.findall(r"\bpull_request(?:_target)?\b", on.group("rest")))
    key = _TRIGGER_KEY.match(text)
    return {key.group("name")} if key else set()


def _pull_request_target(path: str, lines: list[tuple[int, str]], added: set[int],
                         scripts: dict[int, str]) -> list[Finding]:
    targets = [number for number, text in lines if "pull_request_target" in _triggers(text)]
    if not targets:
        return []
    # A note after a value is a comment, not config: `ref: main  # never
    # github.event.pull_request.head.sha` checks out `main`. A `#` inside a
    # `run:` script can be inside quotes, so those lines are read as they are.
    checkouts = [
        number for number, text in lines
        if not _yaml_comment(text)
        and _HEAD_CHECKOUT.search(text if number in scripts else _strip_comment(text))
    ]
    new_targets = [n for n in targets if n in added]
    new_checkouts = [n for n in checkouts if n in added]
    if checkouts and (new_targets or new_checkouts):
        anchor = (new_checkouts or new_targets)[0]
        return [_finding(
            path, anchor, "workflow/pwn-request",
            title="pull_request_target runs the PR's own code",
            detail=(
                "This workflow runs on `pull_request_target`, so it gets a write token and the repo's secrets "
                f"even for pull requests from forks, and line {checkouts[0]} checks out the pull request's own "
                "code. Anything in that code (a build script, a test, an install hook) then runs with those "
                "secrets, so anyone who opens a PR can take them. This is known as a \"pwn request\"."
            ),
            suggestion=(
                "Build and test PR code in a separate `pull_request` workflow with no secrets. If this one needs "
                "the results, pass them as an artifact and treat them as untrusted."
            ),
            severity="critical", needs_human=True,
        )]
    if not new_targets:
        return []
    return [_finding(
        path, new_targets[0], "workflow/pull-request-target",
        title="Workflow now runs on pull_request_target",
        detail=(
            "`pull_request_target` gives runs for pull requests from forks a write token and the repo's "
            "secrets. That's safe only while the workflow never checks out, builds or runs code from the PR."
        ),
        suggestion=(
            "Use `pull_request` unless the job needs secrets or write access. If it does, keep the PR's code "
            "out of it: no checkout of the head, no installs or builds from it."
        ),
        severity="high", needs_human=True,
    )]


# ── permissions ──────────────────────────────────────────────────────────

_WRITE_ALL = re.compile(r"\bpermissions\s*:\s*[\"']?write-all\b")
_SCOPES = (
    "actions", "attestations", "checks", "contents", "deployments", "discussions", "id-token", "issues",
    "models", "packages", "pages", "pull-requests", "repository-projects", "security-events", "statuses",
)
_WRITE_SCOPE = re.compile(rf"(?<![\w-])({'|'.join(map(re.escape, _SCOPES))})\s*:\s*[\"']?write\b")


def _permissions(path: str, number: int, text: str) -> list[Finding]:
    if _WRITE_ALL.search(text):
        return [_finding(
            path, number, "workflow/write-all",
            title="Workflow token can write to everything",
            detail=(
                "`permissions: write-all` gives this workflow's token write access to everything it can reach in "
                "the repo: code, releases, packages, issues. Any step, including third-party actions, can use it."
            ),
            suggestion="Grant only the scopes the jobs need, for example `permissions: { contents: read }`.",
            severity="high", needs_human=True,
        )]
    scopes = _WRITE_SCOPE.findall(text)
    if not scopes:
        return []
    named = ", ".join(f"`{scope}: write`" for scope in scopes)
    return [_finding(
        path, number, "workflow/write-permission",
        title="Workflow token gets write access",
        detail=f"This gives the workflow's token {named}. Any step in the job, including third-party actions, can use that access.",
        suggestion="Keep it if a job needs it, but grant it on that job only, and use `read` everywhere else.",
        severity="medium", needs_human=True,
    )]


# ── actions pinned to something movable ──────────────────────────────────

_USES = re.compile(r"""^\s*(?:-\s+)?uses\s*:\s*["']?(?P<target>[^\s"'#]+)""")
_SHA = re.compile(r"[0-9a-fA-F]{40}")


def _unpinned(path: str, number: int, target: str) -> list[Finding]:
    if target.startswith(("./", "../")) or "${{" in target:
        return []
    if target.startswith("docker://"):
        if "@sha256:" in target:
            return []
        what, first_party = f"the Docker image {in_code(target[len('docker://'):])} by tag", False
    else:
        if "@" not in target:
            return []
        action, ref = target.rsplit("@", 1)
        if _SHA.fullmatch(ref):
            return []
        first_party = action.split("/", 1)[0].lower() in ("actions", "github")
        what = f"{in_code(action)} at {in_code(ref)}, a tag or branch"
    detail = (
        f"This runs {what}, which its owner can point at different code at any time. "
        "The workflow would then run that code with its token and secrets."
    )
    if first_party:
        detail += " GitHub maintains this one, so the risk is lower, but a pinned SHA still protects against a moved tag."
    return [_finding(
        path, number, "workflow/unpinned-action",
        title="Action not pinned to a commit",
        detail=detail,
        suggestion=(
            "Pin the full 40-character commit SHA and keep the version in a comment, like "
            "`uses: owner/repo@<sha> # v4`. Dependabot and Renovate keep pinned SHAs up to date."
            if not target.startswith("docker://") else "Pin the image by digest: `docker://image@sha256:<digest>`."
        ),
        severity="low" if first_party else "medium", category="supply-chain",
    )]


# ── script injection ─────────────────────────────────────────────────────

# The next piece of a line of YAML, outside braces and inside them. After any tags, anchors and aliases it's a mark, the `|` or `>`
# above a block of text, a comment, or a text, which is a key if a `:` follows. A string left open goes on on the next line.
_YAML = [re.compile(
    rf"""\s*+(?!$)(?P<node>)(?:[&!*][^\s{end}]*+\s*+)*+(?:(?P<mark>[-?:](?=[\s{end}]|$)|[\[\]{{}},])|(?P<block>[|>][-+0-9]*\s*(?:#.*)?$)|#.*"""
    rf"""|(?P<text>"(?:\\.|[^"\\])*+"|'(?:''|[^'])*+'|(?P<open>["']).*"""
    rf"""|(?:[^\s:{end}]|:(?![\s{end}]|$)|\s++(?![#{end}]|:[\s{end}]|:?$))++)(?P<key>\s*:)?)?"""
) for end in ("", r"\[\]{},")]
_SCRIPT_KEY = re.compile(r'''(["']?)(?:run|script)\1|".*\\.*"''')  # with an escape in it, a key can spell anything
_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}")
# Text anyone can set by opening an issue or a PR, or pushing a branch.
_UNTRUSTED = re.compile(
    r"(?<![\w.-])github\.event\.(?:issue|pull_request|comment|review|review_comment|head_commit|commits|pages|discussion"
    r"|discussion_comment|workflow_run)(?:\.[\w-]+|\[[^\]]*\]|\.\*)*?"
    r"\.(?:title|body|message|name|label|ref|email|head_ref|page_name|head_branch|display_title|default_branch)(?![\w.-])"
    r"|\bgithub\.head_ref\b"
)
_BASE_REPO = re.compile(r"\.(?:base|repository)\.")
# A call that gives only true or false, whatever text it looks at. Strings are matched to step over one that spells such a call.
_YES_OR_NO = re.compile(r"'[^']*'|\b(?:contains|startsWith|endsWith)\((?:[^()']|'[^']*')*\)", re.IGNORECASE)


def _script_lines(lines: list[tuple[int, str]]) -> dict[int, str]:
    """The script text on each line that has some: what a `run:` or `script:`
    key (github-script, ssh actions) is set to. One with keys or a list under
    it is no script: a job called `run`, or the `run:` in `defaults:`."""
    scripts: dict[int, str] = {}
    script = False  # whether the value being read is one
    column: float = 0  # where that value's key, or the `-` before it, starts
    depth = previous = 0  # how many braces and brackets are open, and the line before
    goes_on = ""  # what the next line can go on with: a string (its quote), a block (`|`), or plain text, in braces (`x`) or not (` `)
    last = ""  # the last text read, which a `:` on a line of its own makes a key
    whole = True  # past a gap, a line can be from inside a string, so only a block it starts can keep a script below from being seen
    for number, text in lines:
        if number != previous + 1:  # a gap in what the diff shows
            script, column, depth, goes_on, whole = False, inf, 0, "", False
        previous = number
        indent = len(text) - len(text.lstrip())
        if goes_on in ("|", " "):
            if indent > column or not text.strip():
                if script:
                    scripts[number] = text
                continue
            goes_on = ""
        if not text.strip() or (not goes_on and _yaml_comment(text)):
            continue
        if not goes_on and not depth and indent <= column:
            script = False
        if goes_on == "x" and text.lstrip().startswith(":"):
            goes_on = ""  # `{? run`, and its `:` on the next line
        text, at, keyed = goes_on + text, 0, False
        while piece := _YAML[depth > 0].match(text, at):
            at, goes_on = piece.end(), ""
            if piece["key"] and (depth or not keyed):
                last, column, keyed = piece["text"], piece.start("node"), True
                script = bool(_SCRIPT_KEY.fullmatch(last))
            elif piece["mark"]:
                script = piece["mark"] == ":" and bool(_SCRIPT_KEY.fullmatch(last))
                column = piece.start("mark")
                depth = max(depth + (piece["mark"] in "[{") - (piece["mark"] in "]}"), 0)
            elif piece["block"]:
                goes_on = "|"
            elif piece["text"]:
                last = piece["text"]
                goes_on = piece["open"] or ("" if last[0] in "\"'" else "x" if depth else " ")
                if script:
                    scripts[number] = scripts.get(number, "") + (piece[0] if depth else text[piece.start():])
                if not depth:
                    break
        if not whole and not script and goes_on != "|":
            depth, goes_on = 0, ""
    return scripts


def _injection(path: str, number: int, text: str) -> list[Finding]:
    untrusted = []
    # A `${{` after the last `}}` never closes, and looking from each one to the end of the line is quadratic.
    for expression in _EXPRESSION.finditer(text, 0, text.rfind("}}") + 2):
        # `.base.` and `.repository.` (not `.head_repository.`) name the base repo, which its maintainers control.
        pasted = _YES_OR_NO.sub(lambda match: match.group(0) if match.group(0).startswith("'") else " ", expression.group(1))
        untrusted += [match.group(0) for match in _UNTRUSTED.finditer(pasted) if not _BASE_REPO.search(match.group(0))]
    if not untrusted:
        return []
    shown = f"${{{{ {untrusted[0]} }}}}"
    return [_finding(
        path, number, "workflow/script-injection",
        title="Untrusted text pasted into a script",
        detail=(
            f"This puts {in_code(shown)} straight into a script. Whoever opens the issue or PR, or names the "
            "branch, controls that text, and GitHub pastes it in before the script runs, so something like "
            "`$(...)` in it runs as a command with this workflow's token and secrets."
        ),
        suggestion=(
            f"Pass it through an environment variable and quote it: {in_code(f'env: VALUE: {shown}')} on the "
            'step, then `"$VALUE"` in the script.'
        ),
        severity="high",
    )]


# ── self-hosted runners ──────────────────────────────────────────────────

_SELF_HOSTED = re.compile(
    r"^\s*(?:-\s+)?runs-on\s*:.*\bself-hosted\b|^\s*labels\s*:.*\bself-hosted\b|^\s*-\s+[\"']?self-hosted[\"']?\s*$"
)


def _self_hosted(path: str, number: int) -> Finding:
    return _finding(
        path, number, "workflow/self-hosted-pr",
        title="Self-hosted runner on pull requests",
        detail=(
            "This job runs on a self-hosted runner, and the workflow runs on pull requests. On a public repo a "
            "PR from a fork can run anything on that machine and leave something behind for later jobs."
        ),
        suggestion=(
            "Use GitHub-hosted runners for pull request jobs, or require approval for fork PRs and use "
            "ephemeral self-hosted runners."
        ),
        severity="medium",
    )
