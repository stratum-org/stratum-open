"""Code that runs when the project is installed or built, on the lines a PR
adds: an npm lifecycle script (`preinstall`, `install`, `postinstall`), a
`setup.py` or `build.rs` that runs a command or opens a connection, and a
download piped straight into a shell in a script, a Dockerfile, a workflow or
an action. Nobody has to call this code for it to run, which is why malware in
a package usually starts in one of these places.

Off unless `checks.install_time` is on. Each rule reads one added line at a
time (a command broken with `\\` counts as one) and matches only shapes it's
sure of. A finding says the code runs, not that it's harmful: most of it is a
build doing its job. Test files are skipped.
"""

from __future__ import annotations

import json
import re
from bisect import bisect

from stratum_open.checks.common import basename, checked_lines, extension, is_test_path, moved_in, view
from stratum_open.diff import FileDiff
from stratum_open.findings import Finding

SHELL_SCRIPTS = {".sh", ".bash", ".zsh", ".ksh"}
# A line longer than this was generated, not written (a minified bundle, a data URI).
MAX_LINE = 5000


def scope(path: str) -> frozenset[str]:
    """The rules that run on a file at `path`, as `check` below decides them."""
    if is_test_path(path):
        return frozenset()
    name = basename(path)
    if name == "package.json":
        return frozenset({"npm-lifecycle"})
    if name in ("setup.py", "build.rs"):
        return frozenset({"build-hook"})
    if _pipes_run_here(path):
        return frozenset({"pipe-to-shell"})
    return frozenset()


def _pipes_run_here(path: str) -> bool:
    """Scripts, Dockerfiles and CI files, where a line is a command that runs."""
    name, ext = basename(path), extension(path)
    return (ext in SHELL_SCRIPTS or ext == ".ps1"
            or name in ("Dockerfile", "Containerfile", ".gitlab-ci.yml", "action.yml", "action.yaml")
            or name.startswith("Dockerfile.") or ext == ".dockerfile"
            or (path.startswith(".github/workflows/") and ext in (".yml", ".yaml")))


def check(files: list[FileDiff], contents: dict[str, str] | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for file in files:
        rules = scope(file.path)
        if not rules:
            continue
        added = checked_lines(file, contents, scope)
        if "npm-lifecycle" in rules:
            findings.extend(_lifecycle(file, added, (contents or {}).get(file.path)))
            continue
        added = [(n, text) for n, text in added if text.strip() and len(text) <= MAX_LINE]
        if "build-hook" in rules:
            names = _imported("\n".join(text for _, text in view(file, contents)))
            comment = "//" if file.path.endswith(".rs") else "#"
            findings.extend(found for number, text in added
                            if not text.lstrip().startswith(comment) and (found := _build_hook(file.path, number, text, names)))
        else:
            # Only `#` opens a comment here: a line `--proto '=https' \` is part of a command, and `*)` a case's branch.
            for text, starts in _commands([line for line in added if not line[1].lstrip().startswith("#")]):
                findings.extend(_pipe_to_shell(file.path, text, starts))
    return findings


def _finding(path: str, number: int, rule: str, title: str, detail: str, suggestion: str,
             severity: str = "medium", needs_human: bool = False) -> Finding:
    return Finding(
        title=title, detail=detail, severity=severity, category="security", path=path,
        line_start=number, line_end=number, suggestion=suggestion, source="check", rule=rule,
        confidence=0.9, needs_human=needs_human,
    )


# ── npm lifecycle scripts ────────────────────────────────────────────────

# npm, Yarn and pnpm run these three for anyone who installs the package. `prepare`
# runs only for a git dependency or the project's own `npm install`, and is left out:
# it's where most projects build and set up their hooks.
_LIFECYCLE = re.compile(r'(?:^|[{,])\s*"(?P<key>preinstall|install|postinstall)"(?:\s*:\s*(?:"(?P<command>(?:[^"\\]|\\.)*)"|$)|\s*$)')


def _lifecycle(file: FileDiff, added: list[tuple[int, str]], text: str | None) -> list[Finding]:
    scripts = _scripts(text)
    # A script the PR keeps isn't new, though its line can be: it gets a comma when another is added
    # below it. In a file moved here from where it didn't count, every script is new.
    removed = [] if moved_in(file, scope) else file.removed()
    kept = {(match["key"], match["command"]) for line in removed for match in _declared(line)}
    findings, seen = [], set()
    for number, match in [(number, match) for number, line in added for match in _declared(line)]:
        key, command = match["key"], match["command"]
        # With the file at hand, a key outside "scripts" (a config block of the same name) isn't one.
        if (command is not None and (key, command) in kept) or (scripts is not None and key not in scripts) or (number, key) in seen:
            continue
        seen.add((number, key))
        findings.append(_finding(
            file.path, number, "install/npm-lifecycle", f"Adds a `{key}` script, which runs on install",
            f"npm, Yarn and pnpm run the `{key}` script{f', `{_short(command)}`,' if command else ''} whenever this package is installed: on "
            "contributors' machines and in CI here and, if the package is published, on every machine that installs it, "
            "as a dependency too, with that user's permissions. Nothing has to call it. This is where a compromised "
            "package most often does its harm, as in ua-parser-js and coa in 2021.",
            "Check what the command runs and why it can't wait for an explicit build step. If it's only for this "
            "project's own development, `prepare` keeps it off other people's installs.",
            needs_human=True,
        ))
    return findings


def _declared(line: str) -> list[re.Match]:
    """The lifecycle scripts on a line. JSON lets a key be written `"post\\u0069nstall"`,
    and its command be on the next line. Letters only: a decoded `\\u0022` would end the command early."""
    return list(_LIFECYCLE.finditer(re.sub(r"\\u00(6[1-9a-fA-F]|7[0-9aA])", lambda code: chr(int(code[1], 16)), line)))


def _scripts(text: str | None) -> dict | None:
    """The new package.json's scripts, or None when its text isn't at hand or isn't JSON."""
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: nesting deep enough to overflow the parser
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}


# ── build hooks ──────────────────────────────────────────────────────────

_SETUP_COMMAND = re.compile(
    r"\bsubprocess\.(?:run|call|check_call|check_output|Popen|getoutput|getstatusoutput)\s*\("
    r"|\bos\.(?:system|popen|exec[lv]p?e?|spawn[lv]p?e?)\s*\("
)
# `from subprocess import check_call` and `import subprocess as sp` give the same commands another name.
_FROM_IMPORT = re.compile(r"^[ \t]*from[ \t]+(subprocess|os)[ \t]+import[ \t]*(\([^)]*|.*)", re.MULTILINE)
_IMPORT_AS = re.compile(r"^[ \t]*import[ \t].*?\b(subprocess|os)[ \t]+as[ \t]+(\w+)", re.MULTILINE)
_NAME = re.compile(r"(?<![\w.])(?<!def )[A-Za-z_]\w*")  # not a method, nor `def run(self)`, which most setup.py commands have
_SETUP_NETWORK = re.compile(
    r"\burlopen\s*\(|\burlretrieve\s*\(|\brequests\.(?:get|post|put|request)\s*\(|\bhttpx\.(?:get|post|stream)\s*\("
    r"|\bhttp\.client\.HTTPS?Connection\s*\(|\bsocket\.(?:socket|create_connection)\s*\("
)
# Asking the compiler for its own version (`Command::new(env::var("RUSTC"))`) is how
# build scripts pick features, and runs nothing the build doesn't already.
_RUST_COMMAND = re.compile(r"\bCommand::new\s*\((?![^)]*\b(?:RUSTC|rustc)\b)")
_RUST_NETWORK = re.compile(r"\b(?:TcpStream::connect|UdpSocket::bind)\s*\(|\b(?:reqwest|ureq|minreq|attohttpc)::|\bcurl::easy\b")


def _imported(text: str) -> dict[str, str]:
    """The names setup.py gives subprocess, os and what it imports from them,
    with their full ones: {"sp": "subprocess", "call": "subprocess.call"}."""
    names = {alias: module for module, alias in _IMPORT_AS.findall(text)}
    for module, imported in _FROM_IMPORT.findall(text):
        for name, alias in re.findall(r"(\w+)(?:\s+as\s+(\w+))?", imported):
            if _SETUP_COMMAND.match(f"{module}.{name}("):  # not any name: a long one, put in for a short alias over and over, fills the memory
                names[alias or name] = f"{module}.{name}"
    return names


def _build_hook(path: str, number: int, text: str, names: dict[str, str]) -> Finding | None:
    rust = basename(path) == "build.rs"
    text = _NAME.sub(lambda name: names.get(name[0], name[0]), text)
    network = (_RUST_NETWORK if rust else _SETUP_NETWORK).search(text)
    command = None if network else (_RUST_COMMAND if rust else _SETUP_COMMAND).search(text)
    if not (network or command):
        return None
    when = ("Cargo runs `build.rs` before it compiles the crate, on every machine that builds it, including as a "
            "dependency of another crate" if rust else
            "pip runs `setup.py` when it builds the package from source, on the machine that installs it")
    if network:
        return _finding(
            path, number, "install/build-hook", f"`{basename(path)}` opens a network connection when it's built",
            f"This line connects to the network (`{_short(network.group(0).rstrip('('))}`). {when}, so the build "
            "depends on what that server sends, and can send anything the build can read.",
            "Vendor what the build needs, or download it in a separate step that checks a pinned checksum.",
        )
    return _finding(
        path, number, "install/build-hook", f"`{basename(path)}` runs a command when it's built",
        f"This line runs another program (`{_short(command.group(0).rstrip('('))}`). {when}.",
        "Make sure the command and its arguments are fixed, not read from the environment or a download.",
        severity="low",
    )


# ── a download piped into a shell ────────────────────────────────────────

# The download's own arguments, up to the pipe. A lone `&` is one of them (`?a=1&b=2`, `2>&1`); `&&`,
# `;` and a backgrounding `& ` end the command. The repeats are possessive (`*+`), so a line that almost
# matches isn't tried in every other way: a run of `sudo -u -u ...` has exponentially many.
# For the same reason, a download that isn't piped into a shell still matches, without the group `run`:
# the next search starts after it, not at each `curl` in a line of a thousand.
_ARGS = r"[^|;&\n]*+(?:&(?![&\s])[^|;&\n]*+)*+"
_DIRECTORY = r"(?:/(?:[\w.-]+/)*+)?+"
# What can stand between the pipe and the shell: sudo or env with their options (`-u deploy` takes
# a value), assignments, and the shell's directory.
_RUNNER = (rf"(?:{_DIRECTORY}(?:sudo|env)\s+(?:-\w*[ugCDhpRrTU]\s+[^\s|]+\s+|-[^\s|]+\s+)*+"
           rf"|\w+=(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s|])*+\s+)*+{_DIRECTORY}")
_PIPES = (
    # curl ... | sh, wget -qO- ... | sudo bash -s --, curl ... | METHOD=script bash, curl ... | /usr/bin/env bash
    # ... | python, | python3 - --yes  (the interpreter reads the program from stdin; `-m json.tool` and the like don't)
    re.compile(rf"\b(?:curl|wget)\b{_ARGS}(?P<run>\|\s*{_RUNNER}"
               r"(?:(?:ba|z|da|k)?sh\b(?!\s+-c\b)|(?:python[0-9.]*|perl|ruby|node)\s*(?:-(?![\w-])|$|[;&|)'\"])))?"),
    # bash <(curl ...), bash < <(curl ...), source <(curl ...), sh -c "$(curl ...)", python3 -c "$(curl ...)", eval "$(curl ...)"
    re.compile(rf"(?:\b(?:(?:ba|z)?sh|source)|(?<![\w.])\.)\s+(?:<\s*)?<\(\s*(?:curl|wget)\b{_ARGS}"),
    re.compile(rf"\b(?:(?:ba|z)?sh\s+-c|eval|(?:python[0-9.]*|perl|ruby|node)\s+-[ce])\s+[\"']?\$\(\s*(?:curl|wget)\b{_ARGS}"),
    # PowerShell: irm ... | iex, iex (New-Object Net.WebClient).DownloadString(...), iex "& { $(irm ...) } -UseMSI"
    re.compile(r"\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^|;\n]*+(?P<run>\|\s*(?:iex|Invoke-Expression)\b)?", re.IGNORECASE),
    re.compile(r"\b(?:iex|Invoke-Expression)\s*\(\s*+(?:\(?\s*+New-Object\s+(?:System\.)?Net\.WebClient\s*+\)?\s*+\.DownloadString|irm|iwr|Invoke-RestMethod|Invoke-WebRequest)\b"
               + _ARGS, re.IGNORECASE),
    re.compile(r"\b(?:iex|Invoke-Expression)\s+[\"'][^\"'\n]*\$\(\s*(?:irm|iwr|Invoke-RestMethod|Invoke-WebRequest)\b" + _ARGS, re.IGNORECASE),
)
# A line that only prints one text, with nothing in it that the shell runs: `echo "Install it: curl ... | sh" >&2`.
_PRINTED = re.compile(r"""\s*(?:echo|printf)\s+(?:-\w+\s+)*+(?:"(?:[^"$`]|\$(?!\())*+"|'[^']*+')\s*(?:>&2)?""")
_URL = re.compile(r"https?://[^\s'\"|;)]+")
# A file at a full commit hash can't change under the line that fetches it.
_AT_A_COMMIT = re.compile(r"^https://(?:raw\.githubusercontent\.com/[^/]+/[^/]+|github\.com/[^/]+/[^/]+/raw)/[0-9a-f]{40}/")


def _commands(added: list[tuple[int, str]]) -> list[tuple[str, list[tuple[int, int]]]]:
    """The added lines, with one broken with `\\` over several, as Dockerfiles do,
    joined into one command (up to MAX_LINE, so the patterns stay fast). Beside each,
    where every line of it starts in the text, and its number."""
    commands: list[tuple[str, list[tuple[int, int]]]] = []
    last = 0
    for number, line in added:
        line = line.rstrip()
        text, starts = commands[-1] if commands else ("", [])
        if text.endswith("\\") and number == last + 1 and len(text) + len(line) <= MAX_LINE:
            starts.append((len(text) - 1, number))
            commands[-1] = (text[:-1] + line, starts)
        else:
            commands.append((line, [(0, number)]))
        last = number
    return commands


def _pipe_to_shell(path: str, text: str, starts: list[tuple[int, int]]) -> list[Finding]:
    sources: dict[int, str] = {}
    if _PRINTED.fullmatch(text):
        return []
    for pattern in _PIPES:
        for match in pattern.finditer(text):
            if match.groupdict().get("run", "") is None:
                continue
            # This download's own URLs: a Dockerfile's RUN chains others, and one pinned doesn't pin the next.
            urls = _URL.findall(match[0].partition("|")[0])
            unpinned = [url for url in urls if not _AT_A_COMMIT.match(url)]
            if unpinned or not urls:
                number = starts[bisect(starts, (match.start() + 1,)) - 1][1]
                sources.setdefault(number, f"`{_short(unpinned[0])}`" if unpinned else "the URL")
    return [_finding(
        path, number, "install/pipe-to-shell", "Runs a downloaded script without checking it",
        f"This line runs whatever {source} serves at that moment, unchecked: not pinned to a commit, no checksum, no "
        "signature. If that server, its domain or the script's repository is compromised, this runs the attacker's "
        "code, with the secrets this step can read. Codecov's Bash uploader, fetched this way by thousands of CI "
        "pipelines, was changed in 2021 to send their environment variables away.",
        "Download the script to a file, check it against a checksum you've pinned (`sha256sum -c`), then run it. "
        "Or install a pinned release from a package manager or an action.",
    ) for number, source in sorted(sources.items())]


def _short(text: str, limit: int = 80) -> str:
    text = " ".join(text.split()).replace("`", "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"
