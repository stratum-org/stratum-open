"""Code that runs when the project is installed or built, on the lines a PR
adds: an npm lifecycle script (`preinstall`, `install`, `postinstall`), a
`setup.py` or `build.rs` that runs a command or opens a connection, and a
download piped straight into a shell in a script, a Dockerfile or a workflow.
Nobody has to call this code for it to run, which is why malware in a
package usually starts in one of these places.

Off unless `checks.install_time` is on. Each rule reads one added line at a
time and matches only shapes it's sure of. A finding says the code runs, not
that it's harmful: most of it is a build doing its job. Test files are
skipped.
"""

from __future__ import annotations

import json
import re

from stratum_open.checks.common import basename, checked_lines, extension, is_comment, is_test_path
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
    return (ext in SHELL_SCRIPTS or ext == ".ps1" or name in ("Dockerfile", "Containerfile", ".gitlab-ci.yml")
            or name.startswith("Dockerfile.") or ext == ".dockerfile"
            or (path.startswith(".github/workflows/") and ext in (".yml", ".yaml")))


def check(files: list[FileDiff], contents: dict[str, str] | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for file in files:
        rules = scope(file.path)
        if not rules:
            continue
        added = [(n, text) for n, text in checked_lines(file, contents, scope)
                 if text.strip() and len(text) <= MAX_LINE and not is_comment(text)]
        if "npm-lifecycle" in rules:
            findings.extend(_lifecycle(file.path, added, (contents or {}).get(file.path)))
        elif "build-hook" in rules:
            findings.extend(found for number, text in added if (found := _build_hook(file.path, number, text)))
        else:
            findings.extend(found for number, text in added if (found := _pipe_to_shell(file.path, number, text)))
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
_LIFECYCLE = re.compile(r'^\s*"(?P<key>preinstall|install|postinstall)"\s*:\s*"(?P<command>(?:[^"\\]|\\.)*)"')


def _lifecycle(path: str, added: list[tuple[int, str]], text: str | None) -> list[Finding]:
    scripts = _scripts(text)
    findings = []
    for number, line in added:
        match = _LIFECYCLE.match(line)
        if not match:
            continue
        key, command = match["key"], match["command"]
        # With the file at hand, a key outside "scripts" (a config block of the same name) isn't one.
        if scripts is not None and key not in scripts:
            continue
        findings.append(_finding(
            path, number, "install/npm-lifecycle", f"Adds a `{key}` script, which runs on install",
            f"npm, Yarn and pnpm run the `{key}` script, `{_short(command)}`, whenever this package is installed: on "
            "contributors' machines and in CI here and, if the package is published, on every machine that installs it, "
            "as a dependency too, with that user's permissions. Nothing has to call it. This is where a compromised "
            "package most often does its harm, as in ua-parser-js and coa in 2021.",
            "Check what the command runs and why it can't wait for an explicit build step. If it's only for this "
            "project's own development, `prepare` keeps it off other people's installs.",
            needs_human=True,
        ))
    return findings


def _scripts(text: str | None) -> dict | None:
    """The new package.json's scripts, or None when its text isn't at hand or isn't JSON."""
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}


# ── build hooks ──────────────────────────────────────────────────────────

_SETUP_COMMAND = re.compile(
    r"\bsubprocess\.(?:run|call|check_call|check_output|Popen|getoutput|getstatusoutput)\s*\("
    r"|\bos\.(?:system|popen|exec[lv]p?e?|spawn[lv]p?e?)\s*\("
)
_SETUP_NETWORK = re.compile(
    r"\burlopen\s*\(|\burlretrieve\s*\(|\brequests\.(?:get|post|put|request)\s*\(|\bhttpx\.(?:get|post|stream)\s*\("
    r"|\bhttp\.client\.HTTPS?Connection\s*\(|\bsocket\.(?:socket|create_connection)\s*\("
)
# Asking the compiler for its own version (`Command::new(env::var("RUSTC"))`) is how
# build scripts pick features, and runs nothing the build doesn't already.
_RUST_COMMAND = re.compile(r"\bCommand::new\s*\((?![^)]*\b(?:RUSTC|rustc)\b)")
_RUST_NETWORK = re.compile(r"\b(?:TcpStream::connect|UdpSocket::bind)\s*\(|\b(?:reqwest|ureq|minreq|attohttpc)::|\bcurl::easy\b")


def _build_hook(path: str, number: int, text: str) -> Finding | None:
    rust = basename(path) == "build.rs"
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

_PIPES = (
    # curl ... | sh, wget -qO- ... | sudo bash -s --, curl ... | METHOD=script bash
    re.compile(r"\b(?:curl|wget)\b[^|;&\n]*\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:\w+=\S*\s+)*(?:(?:ba|z|da|k)?sh)\b(?!\s+-c\b)"),
    # ... | python, | python3 -  (the interpreter reads the program from stdin; `-m json.tool` and the like don't)
    re.compile(r"\b(?:curl|wget)\b[^|;&\n]*\|\s*(?:sudo\s+)?(?:python[0-9.]*|perl|ruby|node)\s*(?:-\s*)?(?:$|[;&|)'\"])"),
    # bash <(curl ...), source <(curl ...), sh -c "$(curl ...)", eval "$(curl ...)"
    re.compile(r"(?:\b(?:(?:ba|z)?sh|source)|(?<![\w.])\.)\s+<\(\s*(?:curl|wget)\b"),
    re.compile(r"\b(?:(?:ba|z)?sh\s+-c|eval)\s+[\"']?\$\(\s*(?:curl|wget)\b"),
    # PowerShell: irm ... | iex, iex (New-Object Net.WebClient).DownloadString(...)
    re.compile(r"\b(?:iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^|;\n]*\|\s*(?:iex|Invoke-Expression)\b", re.IGNORECASE),
    re.compile(r"\b(?:iex|Invoke-Expression)\s*\(\s*(?:\(?\s*New-Object\s+(?:System\.)?Net\.WebClient\s*\)?\s*\.DownloadString|irm|iwr|Invoke-RestMethod|Invoke-WebRequest)\b",
               re.IGNORECASE),
)
_URL = re.compile(r"https?://[^\s'\"|;)]+")
# A file at a full commit hash can't change under the line that fetches it.
_AT_A_COMMIT = re.compile(r"^https://(?:raw\.githubusercontent\.com/[^/]+/[^/]+|github\.com/[^/]+/[^/]+/raw)/[0-9a-f]{40}/")


def _pipe_to_shell(path: str, number: int, text: str) -> Finding | None:
    if not any(pattern.search(text) for pattern in _PIPES):
        return None
    url = _URL.search(text)
    if url and _AT_A_COMMIT.match(url.group(0)):
        return None
    source = f"`{_short(url.group(0))}`" if url else "the URL"
    return _finding(
        path, number, "install/pipe-to-shell", "Runs a downloaded script without checking it",
        f"This line runs whatever {source} serves at that moment, unchecked: no pinned version, no checksum, no "
        "signature. If that server, its domain or the script's repository is compromised, this runs the attacker's "
        "code, with the secrets this step can read. Codecov's Bash uploader, fetched this way by thousands of CI "
        "pipelines, was changed in 2021 to send their environment variables away.",
        "Download the script to a file, check it against a checksum you've pinned (`sha256sum -c`), then run it. "
        "Or install a pinned release from a package manager or an action.",
    )


def _short(text: str, limit: int = 80) -> str:
    text = " ".join(text.split()).replace("`", "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"
