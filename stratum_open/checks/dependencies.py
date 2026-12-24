"""Dependencies a PR adds, and whether each one is the package it seems to be.

A dependency is new when its name is on an added line of a manifest, and on
no removed line of any manifest of the same ecosystem nor on another line of
the same file. So bumping a version, or moving a package between sections or
files, doesn't count. One that came from a registry or a path and now comes
from git or a URL does, on the line that says so, and so does a Go module that
a `replace` now takes from another owner's.

Some lines only change a package that something else asks for: npm's and pnpm's
`overrides`, Yarn's `resolutions`, a pnpm catalog, Cargo's `[patch]` and
`[replace]`, uv's `constraint-dependencies` and `override-dependencies`. One that
gives a version adds no dependency, though an exact one is looked up as below.
One that puts another package in its place (`npm:other@1`) adds that one, and one
that takes it from git, a URL or, in uv and Cargo, another index does as above.

Packages from a local path or a workspace aren't third-party and aren't
reported; that includes a `file:` URL, a package `[tool.uv.sources]` takes
from the workspace or a path in every install (not one with a `marker`, or
with an `extra` or a `group` when the package is listed elsewhere too), and a
pyproject.toml requirement that names the project itself (to pull in its own
extras), except in `[build-system] requires`. Ones from git, a URL or JSR are
reported, but get no registry or look-alike checks.
Go's `// indirect` requirements are left out: they come with another module.

A line of a requirements file that is only a URL, with `-e` or without, is named
by its `#egg=` or by the file it downloads (`flask-1.0.tar.gz`), and with neither
by its repository. None of these has to be the package's own name, so a package
of that name from the registry is still new next to such a line, or in its place.

Manifests are read line by line, so a line's section is known only when the
diff (or the file's full content, from `contents`) shows the section's
header. Without the header a line counts only if it looks unmistakably like
a dependency:

- `package.json`: a `"name": "^1.2.3"`-style line (a version range, a tag
  like `latest`, or `npm:`/`git+`/`github:` and the like) whose key isn't a
  known top-level field. A `devDependencies` entry and a `resolutions` entry
  look the same, so the second can be taken for a dependency.
- `pnpm-workspace.yaml`: the same, taken for an entry of `overrides`.
- `pyproject.toml`, `hatch.toml`, `uv.toml`: a quoted requirement with a version, extras or marker,
  such as `"httpx>=0.27"`, even one in uv's `constraint-dependencies`. A bare
  `"httpx"` isn't told apart from a keyword.
  Poetry tables are read only when their header is shown.
- `Cargo.toml`: `name = "1.2"` or `name = { version = ... }`.
- `go.mod`, `go.work`: a module path and version.

With `dependencies.known_vulnerabilities` on, every dependency an added line
sets to one exact version, new or bumped, is also looked up in the OSV
database (osv.dev), and gets a finding when that version has published
advisories. Exact means `name==1.2.3` or `name (==1.2.3)` in a requirements
file or pyproject.toml, a bare `1.2.3` in a Poetry table or package.json,
`=1.2.3` in Cargo.toml (a bare version there is a range) and a go.mod
requirement. A range has no single answer, so it gets no such finding. The
finding's severity is the highest OSV labels any of the advisories with; when
it labels none, the finding is medium. A version OSV lists as malicious gets
`deps/malicious` instead, critical and for a maintainer.

A new dependency with no exact version is looked up as its registry's newest
version, only to see whether that is malicious. OSV isn't asked by name alone,
since dozens of the most-used packages have a record for a bad release that is
long gone. The finding is critical when the records cover every version the
registry still has, so no range avoids them, and high when they don't: ranges
aren't resolved, so the PR's may not reach the bad version. A bad release that
isn't the newest is missed. A review shows `deps/malicious` in place of the
package's other findings on that line (`findings.dedupe`), and shows those again
when it's ignored or muted: that doesn't approve the dependency.

The only thing sent to a registry is a dependency's name. OSV is sent the
name, the ecosystem and the version.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from itertools import pairwise
from typing import Any
from urllib.parse import quote, unquote

import requests
import yaml

from stratum_open import __version__
from stratum_open.checks.common import basename, checked_lines, moved_in, view
from stratum_open.checks.popular import BY_ECOSYSTEM, ESTABLISHED, KNOWN
from stratum_open.diff import FileDiff
from stratum_open.findings import SEVERITIES, Finding
from stratum_open.policy import Policy
from stratum_open.util import in_code

REGISTRY_NAMES = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io", "go": "the Go module proxy"}
LOOKUP_ECOSYSTEMS = ("pypi", "npm", "crates")  # Go modules have no first-published date to ask for
MAX_LOOKUPS = 30  # registry calls per run; a PR adding more gets the rest unchecked
USER_AGENT = f"stratum-open/{__version__} (dependency check)"
OSV = "https://api.osv.dev/v1"
OSV_ECOSYSTEMS = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io", "go": "Go"}
MAX_PINS = 100  # pinned versions OSV is asked about per run, in one request with the new packages' newest; the rest go unchecked
MAX_VULNERABLE = 20  # of those, how many have their advisories read, a request each
MAX_ADVISORIES_NAMED = 3
UNRATED = "medium"  # a finding's severity when OSV gives none of the advisories one
# The rules that take a registry's answer, and OSV's. With no answer, what the last review found stays.
REGISTRY_RULES = ("deps/missing", "deps/young")
OSV_RULES = ("deps/vulnerable", "deps/malicious")


@dataclass
class Dependency:
    name: str  # as written in the manifest
    ecosystem: str  # pypi | npm | crates | go
    path: str
    line: int
    from_registry: bool = True  # False for git or URL sources
    moved: bool = False  # not new, or not only: the PR takes it from git or a URL, and it didn't come from one

    @property
    def key(self) -> str:
        return normalise(self.name, self.ecosystem)


def normalise(name: str, ecosystem: str) -> str:
    """The form each registry compares names in: PEP 503 for PyPI, and
    crates.io treats `-` and `_` as the same."""
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    if ecosystem == "crates":
        return name.lower().replace("_", "-")
    if ecosystem == "npm":
        return name.lower()
    return name


def check(
    files: list[FileDiff],
    policy: Policy,
    *,
    lookup: Any = None,
    contents: dict[str, str] | None = None,
    now: datetime | None = None,
    previous: Sequence[dict[str, Any]] = (),
    unanswered: list[str] | None = None,
) -> list[Finding]:
    """`lookup` is a `PackageLookup` (or anything with its `info` method, and
    its `advisories` method for the known-vulnerability findings); None
    means no registry calls. `unanswered` gets the names there was no answer
    about, whose findings among `previous`, the last review's, are repeated."""
    unanswered = unanswered if unanswered is not None else []
    now = now or datetime.now(timezone.utc)
    findings: list[Finding] = []
    published: list[tuple[Dependency, PackageInfo | None]] = []  # None when the registry didn't answer
    new, pinned = find_new(files, contents), find_pinned(files, contents)
    _told(files, contents, previous, new, pinned)
    # Those with a finding to repeat come first: past the limit, it would stay for good.
    asked = list(dict.fromkeys((dep.ecosystem, dep.key) for dep in sorted(new, key=lambda dep: not _earlier(previous, dep, (*REGISTRY_RULES, "deps/malicious")))
                               if dep.from_registry and dep.ecosystem in LOOKUP_ECOSYSTEMS))[:MAX_LOOKUPS]
    for dep in new:
        findings.append(_new(dep, policy))
        if not dep.from_registry:
            continue
        similar = lookalike(dep.name, dep.ecosystem)
        if similar:
            findings.append(_lookalike(dep, similar))
        if lookup is None or dep.ecosystem not in LOOKUP_ECOSYSTEMS:
            continue
        try:
            info = lookup.info(dep.ecosystem, dep.name) if (dep.ecosystem, dep.key) in asked else None
        except Exception:  # a lookup problem means "unknown", never a failed review
            info = None
        if info is None:
            unanswered.append(dep.name)
            findings.extend(_earlier(previous, dep, REGISTRY_RULES))
            published.append((dep, None))
            continue
        if info.newest:
            published.append((dep, info))
        if not info.exists:
            findings.append(_missing(dep))
        elif info.first_published is not None:
            days = (now - info.first_published).days
            if days < policy.dependencies.min_package_age_days:
                findings.append(_young(dep, days))
    # registry_lookup is the consent for any lookup, so OSV needs both keys.
    if lookup is not None and policy.dependencies.registry_lookup and policy.dependencies.known_vulnerabilities:
        findings.extend(_known_vulnerable(files, pinned, lookup, published, previous, unanswered))
    return findings


def rechecked(files: list[FileDiff], contents: dict[str, str] | None, previous: Sequence[dict[str, Any]], findings: Sequence[Finding]) -> set[str]:
    """The fingerprints of the findings of `previous` that `findings`, this review's, replace in manifests that couldn't be
    read (see `_told`). Empty when the check crashed."""
    if any(f.rule == "checks/error" and "dependency" in f.title for f in findings):
        return set()
    worse = {(f.path, f.line_start) for f in findings if f.rule == "deps/malicious"}  # what takes an advisory's place says so
    told = _told(files, contents, previous, [], [])
    return {fp for fp, (rule, *place) in told.items() if rule != "deps/vulnerable" or tuple(place) not in worse}


def _told(files: list[FileDiff], contents: dict[str, str] | None, previous: Sequence[dict[str, Any]],
          new: list[Dependency], pinned: list[tuple[Dependency, str]]) -> dict[str, tuple[str, str, int]]:
    """When a manifest's text can't be read, the diff may not show what section a line is in. The last review knew: a
    package from a registry that it has a finding about, on a line that's still as it was, goes in `new` or `pinned` if
    it isn't there yet. Returns the rule, the path and the line of each such finding, by its fingerprint."""
    # Imported here, since the engine imports the checks.
    from stratum_open.engine import _where_now

    unread = {file.path: file for file in files if file.path not in (contents or {}) and file.status not in ("added", "deleted")}
    is_new, is_pinned = ({(dep.path, dep.line, normalise(in_code(dep.name), dep.ecosystem)) for dep in found} for found in (new, [dep for dep, _ in pinned]))
    told: dict[str, tuple[str, str, int]] = {}
    for data in previous:
        file, snippet = unread.get(data.get("path", "")), data.get("snippet") or ""
        kind = manifest_kind(file.path) if file else None
        if not kind or not str(data.get("rule")).startswith("deps/") or not snippet.strip():
            continue
        try:
            finding = Finding.from_dict(data)
        except (TypeError, ValueError):  # as in `engine.carry`
            continue
        ecosystem, title = _ECOSYSTEM[kind], re.search(r"(`.*?`)(?: (\S+) (?:has|is listed) )?", finding.title)
        if not title or finding.rule == "deps/new" and f"(from {REGISTRY_NAMES[ecosystem]})" not in finding.detail:
            continue
        added = dict(checked_lines(file, contents, scope))
        located = _where_now(finding, snippet, file)
        if located is None or located[0] not in added:
            continue
        dep, about = Dependency(title[1][1:-1], ecosystem, file.path, located[0]), normalise(title[1], ecosystem)
        told[finding.fingerprint] = finding.rule, dep.path, dep.line
        place = dep.path, dep.line, about
        version = title[2] or _exact_version(kind, _unescaped(added[dep.line], kind))
        if version and place not in is_pinned:
            pinned.append((dep, version))
            is_pinned.add(place)
        # What is said of one version doesn't tell a new package from a bump. A review shows a record of malware in place of
        # `deps/new`, so without a removed line that names the package, it's taken for new.
        if place not in is_new and (not title[2] or finding.rule == "deps/malicious" and not any(
                normalise(in_code(name), ecosystem) == about for text in file.removed() for name in _loose_names(kind, _unescaped(text, kind)))):
            new.append(dep)
            is_new.add(place)
    return told


def _earlier(previous: Sequence[dict[str, Any]], dep: Dependency, rules: tuple[str, ...], version: str | None = None,
             line: str = "") -> list[Finding]:
    """What the last review found under `rules` about `dep`, on the line it's on now. That was about the package, so it
    holds however the name is written and in another manifest too. With `version`, only what it said of that version or of
    all of them; "" stands for the newest when the registry doesn't say which one that is. What it said of this same
    `line` still holds then."""
    name, key = normalise(in_code(dep.name), dep.ecosystem), version_key(version or "", dep.ecosystem)

    def said(data: dict[str, Any]) -> bool:
        title = re.match(r"(?:The newest version of )?(`.*?`) (\S+)", data["title"])
        if not title or normalise(title[1], dep.ecosystem) != name or _ECOSYSTEM.get(manifest_kind(data["path"]) or "") != dep.ecosystem:
            return False
        newest = re.search(r" lists (\S+), the newest on ", data["detail"])
        about = newest[1] if newest else title[2]  # "is", in "is listed as malicious", for every version
        return (version is None or about in ("is", version) or (key is not None and version_key(about, dep.ecosystem) == key)
                or (newest is not None and not version) or (line != "" and data.get("snippet") == line))

    found = [data for data in previous if data.get("rule") in rules and said(data)]
    here = [data for data in found if data["path"] == dep.path]
    # Named as it's written now, as this review's other findings on the package are: `dedupe` goes by the name.
    return [replace(Finding.from_dict(data), title=re.sub("`.*?`", lambda _: in_code(dep.name), data["title"], count=1),
                    path=dep.path, line_start=dep.line, line_end=dep.line) for data in here or found]


def _known_vulnerable(files: list[FileDiff], pinned: list[tuple[Dependency, str]], lookup: Any, published: list[tuple[Dependency, PackageInfo | None]],
                      previous: Sequence[dict[str, Any]], unanswered: list[str]) -> list[Finding]:
    ask = getattr(lookup, "advisories", None)  # a lookup written before this check has no such method
    if ask is None:
        return []
    exact = {(dep.path, dep.key) for dep, _ in pinned}
    unpinned = [(dep, info) for dep, info in published if (dep.path, dep.key) not in exact]
    first = sorted(pinned, key=lambda pin: not _earlier(previous, pin[0], OSV_RULES, pin[1]))  # as in `check`
    wanted = list(dict.fromkeys((dep.ecosystem, dep.name, version) for dep, version in first))[:MAX_PINS]
    newest = [((dep.ecosystem, dep.name, info.newest), _earlier(previous, dep, ("deps/malicious",), info.newest)) for dep, info in unpinned if info]
    wanted = [pin for pin, found in newest if found] + wanted + [pin for pin, found in newest if not found]
    try:
        answers = ask(wanted) if wanted else {}
    except Exception:  # as for the registries: a lookup problem means "unknown"
        answers = None
    if isinstance(answers, dict):
        unknown = getattr(lookup, "unanswered", ())
    else:
        answers, unknown = {}, wanted
    findings = []
    for dep, version in pinned:
        pin = (dep.ecosystem, dep.name, version)
        listed = answers.get(pin)
        if isinstance(listed, Advisories) and listed.ids:
            findings.append((_malicious if listed.malicious else _vulnerable)(dep, version, listed))
        elif pin in unknown or pin not in wanted:
            unanswered.append(dep.name)
            findings.extend(_earlier(previous, dep, OSV_RULES, version))
    for dep, info in unpinned:
        pin = (dep.ecosystem, dep.name, info.newest if info else "")
        listed = answers.get(pin)
        if isinstance(listed, Advisories) and listed.malicious:
            findings.append(_malicious(dep, info.newest, listed, info))
        elif info is None or pin in unknown:
            unanswered.append(dep.name)
            line = "" if info else {file.path: file for file in files}[dep.path].snippet(dep.line)
            findings.extend(_earlier(previous, dep, ("deps/malicious",), pin[2], line))
    return findings


def _finding(dep: Dependency, rule: str, title: str, detail: str, suggestion: str, severity: str,
             needs_human: bool, confidence: float) -> Finding:
    # The name is the PR's own text: it can hold a backtick or an @name.
    title, detail, suggestion = (text.replace(f"`{dep.name}`", in_code(dep.name)) for text in (title, detail, suggestion))
    return Finding(
        title=title, detail=detail, severity=severity, category="supply-chain", path=dep.path,
        line_start=dep.line, line_end=dep.line, suggestion=suggestion, source="check", rule=rule,
        confidence=confidence, needs_human=needs_human,
    )


def _new(dep: Dependency, policy: Policy) -> Finding:
    where = REGISTRY_NAMES[dep.ecosystem] if dep.from_registry else "another owner's module" if dep.ecosystem == "go" else "a git repository or URL, or another registry"
    title = f"New dependency: `{dep.name}`"
    detail = (
        f"This PR adds `{dep.name}` (from {where}) as a dependency. Every new package is someone else's "
        "code running in this project, and its own dependencies come with it."
    )
    if dep.moved:
        title = f"New source for `{dep.name}`"
        detail = f"This PR takes `{dep.name}` from {where}, and it didn't come from one before. What's installed under that name can now be someone else's code."
    if not dep.from_registry and dep.ecosystem != "go":  # Go gets the other module as it gets any, with a checksum
        detail += " Code from git or a URL isn't checked by any registry and can change without a new version."
    return _finding(
        dep, "deps/new", title, detail,
        "Check it's needed, maintained, and published by someone you trust.",
        "low", policy.always_human.new_dependencies, 1.0,
    )


def _lookalike(dep: Dependency, similar: str) -> Finding:
    registry = REGISTRY_NAMES[dep.ecosystem]
    return _finding(
        dep, "deps/lookalike", f"`{dep.name}` looks like `{similar}`",
        (
            f"`{dep.name}` is a near-copy of the name `{similar}`, one of the most-used packages on {registry}, "
            "but it's a different package. Names one typo away from a popular one are a common way to get "
            "malware installed (typosquatting)."
        ),
        f"If you meant `{similar}`, fix the name. If `{dep.name}` is intended, a maintainer should confirm it's the right package.",
        "high", True, 0.6,
    )


def _missing(dep: Dependency) -> Finding:
    registry = REGISTRY_NAMES[dep.ecosystem]
    return _finding(
        dep, "deps/missing", f"`{dep.name}` isn't on {registry}",
        (
            f"No package called `{dep.name}` exists on {registry}. It may be a typo, or a private package that "
            "needs its own index. It may also be a name an AI assistant made up, which anyone could register "
            'with malicious code for the next person who installs it ("slopsquatting").'
        ),
        "Check the name. If it's private, make sure installs can only ever come from your own index.",
        "high", True, 0.9,
    )


def _young(dep: Dependency, days: int) -> Finding:
    registry = REGISTRY_NAMES[dep.ecosystem]
    age = "today" if days <= 0 else "1 day ago" if days == 1 else f"{days} days ago"
    return _finding(
        dep, "deps/young", f"`{dep.name}` is a brand-new package",
        (
            f"`{dep.name}` was first published to {registry} {age}. Most malicious packages are caught and "
            "removed within their first weeks, so a new one hasn't had that scrutiny yet."
        ),
        "Check who publishes it and that it's the package you meant, or wait until it has some history.",
        "high", True, 0.9,
    )


def _vulnerable(dep: Dependency, version: str, listed: Advisories) -> Finding:
    count = len(listed.ids)
    one = count == 1
    named = ", ".join(listed.ids[:MAX_ADVISORIES_NAMED]) + (f" and {count - MAX_ADVISORIES_NAMED} more" if count > MAX_ADVISORIES_NAMED else "")
    severity = listed.severity if listed.severity in SEVERITIES else None
    detail = (
        f"This PR sets `{dep.name}` to {version}, and the OSV database (osv.dev) lists "
        f"{'a security advisory' if one else f'{count} security advisories'} for that version: {named}. "
    )
    if severity:
        detail += f"{'It is' if one else 'The most severe is'} rated {severity}. "
    else:
        detail += f"OSV gives {'it' if one else 'them'} no severity. "
    if listed.fixed:
        detail += f"{listed.fixed} is the first version with {'it' if one else 'all of them'} fixed."
        suggestion = f"Use {listed.fixed}, or a later release that has {'the fix' if one else 'the fixes'}."
    else:
        detail += f"OSV names no version with {'it' if one else 'all of them'} fixed."
        suggestion = (
            f"Check whether {'it applies' if one else 'they apply'} to how this project uses `{dep.name}`, "
            "and pick another version or package if so."
        )
    return _finding(
        dep, "deps/vulnerable", f"`{dep.name}` {version} has {'a known vulnerability' if one else 'known vulnerabilities'}",
        detail, suggestion, severity or UNRATED, False, 0.9,
    )


def _malicious(dep: Dependency, version: str, listed: Advisories, info: PackageInfo | None = None) -> Finding:
    """About this one version: a good package with one bad release has such a
    record too. With `info`, the PR gives no exact version and `version` is
    the registry's newest."""
    registry = REGISTRY_NAMES[dep.ecosystem]
    others = len(listed.ids) - len(listed.malicious)
    every = info is not None and bool(info.versions) and all(
        (at := version_key(served, dep.ecosystem)) and any(_covers(span, at) for span in listed.malicious_spans) for served in info.versions
    )
    title, severity = f"`{dep.name}` {version} is listed as malicious", "critical"
    detail = f"This PR sets `{dep.name}` to {version}, and the OSV database (osv.dev) lists that version as malicious"
    uncovered = f"a version {'that record doesn' if len(listed.malicious) == 1 else 'those records don'}'t cover"
    suggestion = f"Don't install it. Use {uncovered}, or another package if there is none."
    if every:
        title = f"`{dep.name}` is listed as malicious"
        detail = f"This PR adds `{dep.name}`, and the OSV database (osv.dev) lists every version of it on {registry} as malicious"
        suggestion = "Don't install it. If you meant a private package, make sure installs can only ever come from your own index."
    elif info is not None:
        title, severity = f"The newest version of `{dep.name}` is listed as malicious", "high"
        detail = (
            f"This PR adds `{dep.name}` without an exact version, so an install takes the newest one its range allows. "
            f"The OSV database (osv.dev) lists {version}, the newest on {registry}, as malicious"
        )
        suggestion = f"Don't install {version}. Pin `{dep.name}` to {uncovered}."
    detail += (
        f": {', '.join(listed.malicious)}. Its code runs with the rights of whoever installs or uses it, so it can "
        "steal secrets from a developer's machine or a CI runner."
    )
    if not every:
        suggestion += f" Unless you know and trust `{dep.name}`, don't use it at all: a record can list only some versions of a package that is malicious as a whole."
        if others:
            detail += f" OSV also lists {'another security advisory' if others == 1 else f'{others} other security advisories'} for that version."
    similar = lookalike(dep.name, dep.ecosystem)
    if similar:
        suggestion += f" If you meant `{similar}`, fix the name."
    return _finding(
        dep, "deps/malicious", title, detail,
        f"{suggestion} Where it has already been installed, change the secrets that machine could read.", severity, True,
        1.0,  # above deps/young's: a review shows one finding on a line, the surest of the most severe
    )


# A coding line, or the two bytes that start a UTF-16 file: neither is UTF-8.
_CODING = re.compile(r"#.*?coding[:=]\s*([-\w.]+)|\ufffd\ufffd", re.ASCII)


def _other_encoding(file: FileDiff, contents: dict[str, str] | None) -> list[Finding]:
    """pip reads a requirements file in the encoding that its first line names, or else its second. What UTF-8 shows as text in
    a comment can end the line in another encoding, even in Latin-1, and what follows it is then a package. Python reads its
    files the same way. Old ones are often in Latin-1, where the same code runs, so only an encoding that changes ASCII counts."""
    python = file.path.endswith(".py")
    if not python and manifest_kind(file.path) != "requirements":
        return []
    reader, hidden = ("Python", "code can be code that runs") if python else ("pip", "a package can be one that pip installs")
    named = [(number, coding[1] or "UTF-16") for number, text in view(file, contents)[:2]
             if number <= 2 and (coding := _CODING.match(text.lstrip(" \t\f") if python else text)) and (coding[1] or not python)]
    return [Finding(
        title=f"{reader} doesn't read this file as UTF-8",
        detail=(
            f"Line {number} makes {reader} read this file as {in_code(encoding)}, but a review shows it as UTF-8, and Stratum's checks "
            f"read it as that too. What doesn't look like {hidden}, with no finding about it."
        ),
        severity="high", category="security", path=file.path, line_start=number, line_end=number,
        suggestion="Save the file as UTF-8, with no line that names another encoding.", source="check", rule="unicode/hidden",
        confidence=0.95, needs_human=True,
    ) for number, encoding in named[:1] if (_changes_ascii(encoding) if python else not re.match(r"utf[-_]?8|(?:us-)?ascii", encoding, re.IGNORECASE))]


def _changes_ascii(encoding: str) -> bool:
    """Whether text in plain ASCII can be other text in this encoding, as in UTF-7, ISO-2022-JP and those that read escapes."""
    text = "+AAo-\\u000a~~\x1b"
    try:
        return len(encoding) > 40 or text.encode().decode(encoding, "replace") != text  # not looked up when longer, as in `patterns._utf8`
    except (LookupError, ValueError):  # Python can't read the file either
        return False


# ── finding the new ones ─────────────────────────────────────────────────

_REQUIREMENTS = re.compile(r"(?=(?:.*[-_.])?requirements[-_.])[\w.-]*\.(?:txt|in)")
_IN_REQUIREMENTS_DIR = re.compile(r"(?:^|/)requirements/[^/]+\.(?:txt|in)$")
_ECOSYSTEM = {"requirements": "pypi", "pyproject": "pypi", "hatch": "pypi", "uv": "pypi", "npm": "npm", "pnpm": "npm", "cargo": "crates", "go": "go"}


def manifest_kind(path: str) -> str | None:
    name = basename(path).lower()
    if name == "package.json":
        return "npm"
    if name == "pnpm-workspace.yaml":
        return "pnpm"
    if name in ("pyproject.toml", "hatch.toml", "uv.toml"):
        return name.removesuffix(".toml")
    if name == "cargo.toml":
        return "cargo"
    if name in ("go.mod", "go.work"):
        return "go"
    if _REQUIREMENTS.fullmatch(name) or _IN_REQUIREMENTS_DIR.search(path.lower()):
        return "requirements"
    return None


def scope(path: str) -> frozenset[str]:
    """The kind of manifest at `path`, if it's one."""
    kind = manifest_kind(path)
    return frozenset({kind}) if kind else frozenset()


# A Go module's path ends in its major version, `/v2` or gopkg.in's `.v2`, so a bump to the next one renames it.
_GO_MAJOR = re.compile(r"[/.]v\d+$")


# The sections that a line of a dependency can be in when the diff doesn't show which, but for those of Cargo.toml and go.mod,
# where the line is clear without one.
_HIDDEN_SECTIONS = {"npm": ['"dependencies": {', '"overrides": {'], "pnpm": ["overrides:"], "hatch": ["dependencies = ["], "uv": ["dependencies = ["],
                    "pyproject": ["[tool.poetry.dependencies]", "[tool.uv.sources]", "dependencies = ["]}


def _old_view(file: FileDiff, contents: dict[str, str] | None) -> list[tuple[int, str]]:
    """The file's old side as `view` gives the new one: all of it when its content now is known, by undoing the diff."""
    if (contents or {}).get(file.path) is None:
        return [(line.old, line.text) for hunk in file.hunks for line in hunk.lines if line.old]
    shown = file.new_side()
    old = [(number, text) for number, text in view(file, contents) if number not in shown]
    for hunk in file.hunks:
        above = hunk.new_start - any(line.new for line in hunk.lines)  # a removed line goes after the last one that stays
        for line in hunk.lines:
            above = line.new or above
            if line.old:
                old.append((above, line.text))
    return [(number, text) for number, (_, text) in enumerate(sorted(old, key=lambda line: line[0]), start=1)]


def find_new(files: list[FileDiff], contents: dict[str, str] | None = None) -> list[Dependency]:
    """The packages that are new, and those that now come from git or a URL
    and didn't. A file renamed to a manifest from a path that wasn't one of
    its kind (`examples/deps.txt` to `requirements.txt`) counts every line as
    added."""
    manifests = [(file, kind) for file in files if (kind := manifest_kind(file.path)) and not file.binary]
    removed: dict[str, set[str]] = {}
    remote: set[tuple[str, str]] = set()  # what came from git or a URL before: (path, name), and (ecosystem, name) when the PR removes that line
    urls: set[tuple[str, str]] = set()  # (ecosystem, name) of each line that is only a URL and that the PR removes
    for file, kind in manifests:
        ecosystem = _ECOSYSTEM[kind]
        gone = {line.old: line.text for hunk in file.hunks for line in hunk.lines if line.kind == "-"}
        # The section of a removed line can be hidden, so each is also read in those it could have been in.
        before = [] if moved_in(file, scope) else [
            _old_view(file, contents), *([(number - 1, header), (number, text)] for number, text in gone.items() for header in _HIDDEN_SECTIONS.get(kind, ()))
        ]
        for lines in before:
            for number, name, source, *_ in _SCANNERS[kind]([(number, _unescaped(text, kind)) for number, text in lines]):
                if source in ("remote", "origin"):
                    module = _GO_MAJOR.sub("", name) if kind == "go" else normalise(name, ecosystem)
                    remote.update((where, module) for where in ([file.path, ecosystem] if number in gone else [file.path]))
                elif source == "url" and number in gone:
                    urls.add((ecosystem, normalise(name, ecosystem)))
        removed.setdefault(ecosystem, set()).update(
            normalise(name, ecosystem) for text in file.removed() for name in _loose_names(kind, _unescaped(text, kind))
        )
    removed_modules = {_GO_MAJOR.sub("", name) for name in removed.get("go", ())}
    found: list[Dependency] = []
    for file, kind in manifests:
        ecosystem = _ECOSYSTEM[kind]
        added = {number for number, _ in checked_lines(file, contents, scope)}
        entries = _entries(file, kind, contents, added)
        elsewhere = {normalise(name, ecosystem) for number, name, source, *_ in entries if number not in added and source not in ("origin", "url", "version")}
        seen: set[tuple[str, bool]] = set()
        for number, name, source, *_ in entries:
            key = normalise(name, ecosystem)
            if number not in added or source in ("local", "version") or (source != "url" and (key, source == "registry") in seen):
                continue
            module = _GO_MAJOR.sub("", key) if kind == "go" else key
            moved = (source == "origin" or key in removed[ecosystem] or key in elsewhere or (key, True) in seen
                     or (kind == "go" and module in removed_modules))
            if moved and (source == "registry" or (file.path, module) in remote or (ecosystem, module) in remote):
                continue
            if source != "registry" and (ecosystem, key) in urls:
                continue
            if source != "url":
                seen.add((key, source == "registry"))
            found.append(Dependency(name, ecosystem, file.path, number, from_registry=source == "registry", moved=moved))
    return found


# Each scanner returns (line, name, source, version's line, version's text) for
# every dependency it can see, added or not. source: "registry", "remote" (git
# or URL) or "local". The text is the key and value, the requirement, or in
# package.json the value alone, that gives the version. A line that can stand
# apart from the package's own and takes it from git or a URL, in some installs
# or in all, comes after it with "origin" as the source. "url" is a line that is
# only a URL: the name read from it may not be the package's, so two of one name
# can be two packages. "version" is one that says which version of a package to
# install where something else asks for it, as an override does.
Entry = tuple[int, str, str, int, str]
# One alternative per quote, with the backslash kept out of the plain-character class, so a
# backslash is consumed one way only: the ambiguous form backtracks exponentially on long lines.
# A quote after a backslash opens nothing: when a string is left open, every `\"` in it would be
# tried as a start, each read to the end of the line. Between single quotes TOML has no escapes.
_STRING = re.compile(r"""(?<!\\)(?:\"((?:\\.|[^"\\])*)\"|'([^']*)')""")
_NAME = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)$", re.S)


def _quoted(match: re.Match) -> str:
    """The body of a `_STRING` match, whichever quote it used."""
    body = match.group(1)
    return body if body is not None else match.group(2)


# A character that a TOML or JSON string gives by its number, or any other escape: the `u0065` after a `\\` isn't one.
_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|.)")


def _unescaped(text: str, kind: str) -> str:
    """The line with each such character written out, if a name or a version can have it: `"\\u0065vil"` is `"evil"`,
    and JSON's `"evil\\/pkg"` is `"evil/pkg"`. A requirements file has no such escapes. A byte order mark at the start of
    the file goes: package managers skip it. In go.mod the quotes go too: they can stand around a path or a version."""
    def written(match: re.Match) -> str:
        number = int(match[1] or match[2] or match[3] or "0", 16)
        return chr(number) if 32 <= number < 127 and chr(number) not in "\"'\\" else "/" if match[0] == "\\/" else match[0]

    text = text.lstrip("\ufeff")
    if kind == "go":
        text = text.replace('"', " ")  # Go needs no space next to a quote
    return text if kind == "requirements" else _ESCAPE.sub(written, text)


def _requirement(text: str, strict: bool = False) -> tuple[str, str] | None:
    """(name, source) from a PEP 508 requirement. `strict` asks for a version,
    extras or marker as well, to tell a requirement from any other string."""
    text = re.sub(r"(?:^|\s)#.*$", "", text).strip()
    if not text or text.startswith(("-", ".", "/", "~")) or re.match(r"^[\w+.-]+://", text):
        return None
    match = _NAME.match(text)
    if not match:
        return None
    rest = match.group(3).strip()
    if rest and not re.match(r"^(?:[<>=!~;@,(]|\\$)", rest):
        return None
    if strict and not (rest or match.group(2)):
        return None
    if rest.startswith("@"):
        # A file: URL is a path on this machine (PDM writes one for a local package), not a download. So is Hatch's `{root:uri}`.
        return match.group(1), "local" if re.match(r"@\s*(?:file:|\{root:)", rest, re.IGNORECASE) else "remote"
    return match.group(1), "registry"


# pip takes any start of `--editable` that is no other option's.
_EDITABLE = re.compile(r"(?<!\S)(?:-e|--ed[a-z]*)[\s=]*")
_URL = re.compile(r"""\s*(?!(?:\w+\+)?file:)(?P<scheme>[a-z][\w+.-]*)://(?:[^\s/?#@]*@)?(?P<address>[^\s?#"';]*)(?P<rest>\S*)""", re.IGNORECASE)
_ARCHIVE = re.compile(r"\.(?:whl|conda|zip|tar|t[bgx]z|tlz|tar\.(?:gz|bz2|xz|lz|lzma))$", re.IGNORECASE)
# A forge's archive of a repository: the file is named after a branch, a tag or a commit.
_REPOSITORY_ARCHIVE = re.compile(r"/[^/]+/([^/]+)/(?:-/)?(?:archive|tarball|zipball|zip|tar\.gz|get)/")


def _url_name(text: str) -> str | None:
    """A name for a requirement that is only a URL: its `#egg=`, or a wheel's or an sdist's file name up to the version.
    With neither it's the repository's, or the last part of the address."""
    url = _URL.match(text)
    if not url:
        return None
    if egg := re.search(r"[#&]egg=([A-Za-z0-9][A-Za-z0-9._-]*)", url["rest"]):
        return egg[1]
    address = url["address"]
    if "+" in url["scheme"]:
        address = address.rpartition("@")[0] or address  # without the branch, tag or commit
    file = address.rstrip("/").rpartition("/")[2].partition("[")[0]  # without extras, which uv reads after a URL
    stem = _ARCHIVE.sub("", file)
    repository = _REPOSITORY_ARCHIVE.search(address)
    if not repository and stem != file and (named := re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*?)-v?\d", stem)):
        return named[1]
    return (repository[1] if repository else stem.removesuffix(".git")) or address  # `/.git` has no other name


def _scan_requirements(lines: list[tuple[int, str]]) -> list[Entry]:
    entries: list[Entry] = []
    parts: list[tuple[int, str]] = []  # the lines of one requirement: a backslash ends all but the last
    # To pip a form feed ends a line too, so what looks like the rest of a comment can be a requirement.
    # At the end of a line it leaves an empty one.
    lines = [(number, line) for number, text in lines for line in f"{text}\n".splitlines()]
    for (number, text), (following, _) in pairwise([*lines, (0, "")]):
        goes_on = text.endswith("\\")
        if goes_on:
            text = text.strip("\\")  # pip takes them off the start as well
        parts.append((number, f" {text}" if text.startswith("#") else text))  # pip too keeps a comment apart from the name before it
        # A comment ends with its line, whatever is in it.
        if goes_on and following - number in (0, 1) and not re.search(r"(?:^|\s)#", text):
            continue
        whole, first = re.sub(r"(?:^|\s)#.*$", "", "".join(part for _, part in parts)), parts[0][0]
        # The line that gives the version or the URL.
        given = next((at for at, part in parts if re.search(r"""==|:["'\\]*/["'\\]*/""", part)), first)
        parts = []
        # pip reads options as a shell does, so their quotes and backslashes go. An `-e` inside a quoted value then looks like
        # the option, so each one is read. shlex tells them apart, but takes 12 seconds on a line of 1 MB.
        options = re.sub(r"""["']|\\(.)""", r"\1", whole) if whole.lstrip().startswith("-") else ""
        editable = _EDITABLE.split(options)[1:]
        for text in editable or [re.split(r"\s-", whole, maxsplit=1)[0]]:  # without `--hash` and the like
            if requirement := _requirement(text):
                name, source = requirement
                if editable and (source == "registry" or "://" not in text):
                    continue  # a folder
                entries.append((first, name, source, given, text))
                if source == "remote":
                    entries.append((given, name, "origin", given, ""))
            elif name := _url_name(text):
                entries.append((given, name, "url", given, text))
    return entries


# TOML, read a line at a time. A table's name ends in a character that isn't a space, so a long run
# of spaces is read once, by the `\s*` after it. Any part of a dotted name can be quoted.
_QUOTED_PART = r"""(?:"(?:\\.|[^"\\])*"|'[^']*')"""
_TABLE = re.compile(rf"^\s*\[\[?\s*((?:[A-Za-z0-9_-]|{_QUOTED_PART}(?=\s*[.\]]))(?:.*?\S)??)\s*\]\]?\s*(?:#.*)?$")
_TOML_KEY = re.compile(
    rf"^\s*(?P<key>(?:[A-Za-z0-9_-]+|{_QUOTED_PART})(?:\s*\.\s*(?:[A-Za-z0-9_-]+|{_QUOTED_PART}))*)\s*=\s*(?P<value>.*)$"
)
_HIDDEN = "?"  # a section or array whose start is in a gap the diff doesn't show
_DOT = "\0"  # stands for a dot inside the quotes of a name, which isn't between two parts of it


# A comment, or a string. One between three quotes can hold more quotes, and run past the end of the line.
_COMMENT_OR_STRING = re.compile(
    r"""#.*|"{3}(?:\\[\s\S]|[^\\])*?"{3,5}|'{3}[\s\S]*?'{3,5}|(?P<open>"{3}|'{3}).*|""" + _STRING.pattern
)
# A string that three quotes open and close on one line, with nothing in it that reads differently between single ones.
_THREE_QUOTES = re.compile(r"""^(["'])\1\1([^"'\\]*)\1{3}(?!\1)""")
_INLINE_MARK = re.compile(r"[\[\]{},]|" + _COMMENT_OR_STRING.pattern)
# The inline tables to read as tables: in Cargo.toml any no deeper than `target.'cfg(unix)'.dependencies.NAME`, and in
# pyproject.toml the ones around the dependencies.
_CARGO_INLINE = re.compile(r"[^.]++(?:\.[^.]++){0,3}")
_PYPROJECT_INLINE = re.compile(
    r"project|build-system|tool(?:\.(?:pdm|rye|uv(?:\.sources)?|hatch(?:\.[^.]++){0,5}"
    r"|poetry(?:\.(?:(?:dev-)?dependencies|requires-plugins|group(?:\.[^.]++(?:\.dependencies)?)?))?))?"
)


def _dotted(name: str) -> str:
    """The name of a table or a key, without its quotes and the spaces around its dots. One inside quotes becomes `_DOT`."""
    name = _STRING.sub(lambda match: _quoted(match).replace(".", _DOT), name)
    return ".".join(part.strip() for part in name.split("."))


def _bare(text: str) -> str:
    """TOML with its strings emptied and its comments cut, so that only keys and brackets are left. A key between quotes
    loses them: `"git" = ` is `git = `."""
    def bare(match: re.Match) -> str:
        if match[0].startswith("#"):
            return ""
        return match[0][1:-1] if match[0][1:-1].isalpha() and _EQUALS.match(text, match.end()) else '""'

    return _COMMENT_OR_STRING.sub(bare, text)


def _toml_depth(text: str) -> tuple[int, str]:
    """How many brackets a line leaves open, and the quotes of a string that goes on after it."""
    bare = _bare(text)
    quote = next((match["open"] for match in _COMMENT_OR_STRING.finditer(text) if match["open"]), "")
    return bare.count("[") + bare.count("{") - bare.count("]") - bare.count("}"), quote


def _key_end(text: str, start: int, depth: int) -> int:
    """Where the key of an inline table that starts there and its value end: at a comma, or at the table's own bracket.
    `depth` is how many brackets of the value are open already."""
    for mark in _INLINE_MARK.finditer(text, start):
        if depth <= 0 and mark[0] in (",", "}"):
            return mark.start()
        depth += (mark[0] in ("[", "{")) - (mark[0] in ("]", "}"))
    return len(text)


def _toml_lines(lines: list[tuple[int, str]], inline: re.Pattern, root: str = ""):
    """Walk TOML lines as (number, text, table, array_key, key, value):
    `table` is None when a gap hides the header, `array_key` names the
    multi-line array, inline table or string the line sits in (`_HIDDEN` when
    that's hidden too), and key/value are set on `key = value` lines. After an
    inline table that `inline` matches, each key in it comes as if it had a
    line of its own under a header. The file's tables are all in `root`, if given."""
    table: str | None = root
    array: str | None = None
    depth, quote = 0, ""
    around: list[str | None] = []  # the table outside each inline one being read
    previous: int | None = None
    for number, line in lines:
        if number != (previous or 0) + 1:
            table, array, depth, around = None, _HIDDEN, 0, []
        previous = number
        if array == _HIDDEN and (_TABLE.match(line) or _TOML_KEY.match(line)):
            array = None  # keys and headers can't be inside an array
        start = 0
        while True:
            stop = _key_end(quote + line, start, depth) - len(quote) if around else len(line)
            text, end = line[start:stop], line[stop:stop + 1]
            if array is not None:
                yield number, text, table, array, None, None
                change, quote = _toml_depth(quote + text)
                depth += change
                if (array == _HIDDEN and "]" in _bare(text)) or (array != _HIDDEN and depth <= 0 and not quote):
                    array, depth = None, 0
            elif header := _TABLE.match(text):
                table = f"{root}.{_dotted(header.group(1))}" if root else _dotted(header.group(1))
                yield number, text, table, None, None, None
            elif key_line := _TOML_KEY.match(text):
                key = _dotted(key_line.group("key"))
                value = _THREE_QUOTES.sub(r"\1\2\1", key_line.group("value"))
                yield number, text[:key_line.start("value")] + value, table, None, key, value
                if value.startswith("{") and inline.fullmatch(name := f"{table}.{key}" if table else key):
                    around.append(table)
                    table, start = name, start + key_line.start("value") + 1
                    continue
                depth, quote = _toml_depth(value)
                if quote or (depth > 0 and value.startswith(("[", "{"))):
                    array = key
                else:
                    depth = 0
            else:
                yield number, text, table, None, None, None
            if end == "}":
                table = around.pop()
            if not end or not around:
                break
            start = stop + 1


# TOML can split a key between the table's header and the line at any dot, so they're read as one.
_DEPS_KEY = re.compile(
    r"(?:project\.(?:optional-)?dependencies|dependency-groups|build-system\.requires"
    r"|tool\.(?:(?:pdm|rye|uv)\.dev-dependencies|pdm\.plugins|uv\.extra-build-dependencies"
    r"|hatch\.(?:env\.requires|(?:envs\.[^.]++\.(?:extra-)?|build\.(?:targets\.[^.]++\.)?(?:hooks\.[^.]++\.)?)dependencies)))(?:\.|$)"
)
_HIDDEN_DEPS_KEY = re.compile(r"(?:dev-|extra-)?dependencies|requires|optional-dependencies\.[^.]+")
# These install nothing: uv takes the version they give, or the URL, for a package that something else asks for.
_UV_VERSIONS = re.compile(r"(?:tool\.uv\.)?(?:(?:build-)?constraint|override)-dependencies")
# The package's name can have dots: `"ruamel.yaml"`.
_POETRY_PACKAGE = re.compile(r"tool\.poetry\.(?:dependencies|dev-dependencies|requires-plugins|group\.[^.]+\.dependencies)\.(.+)")
_REMOTE_KEY = re.compile(r"(?:^|[,{])\s*(?:git|url|index)\s*=")
_PYPI_INDEX = re.compile(r"""\bindex["']?\s*=\s*["']pypi["']""", re.IGNORECASE)  # what uv's documentation calls the default one


def _scan_pyproject(lines: list[tuple[int, str]], root: str = "") -> list[Entry]:
    entries = []
    under: dict[int, str] = {}  # index in entries of each item of a list, and the list's key ("" when it's hidden)
    uv: dict[str, list[tuple[int, str]]] = {}  # each package in [tool.uv.sources], which may come after the dependency, and its lines there
    project: str | None = None
    poetry: dict[int, list[tuple[int, str]]] = {}  # index in entries of each Poetry package, and its lines: where it comes from may be on a later one
    own: list[tuple[int, str]] | None = None  # those of the package being read
    subtable = False  # whether the table being read is one Poetry package's, worked out once, as its name can be very long
    path, lists = "", False  # the last key after its table's name, and whether its value lists dependencies
    for number, text, table, array, key, value in _toml_lines(lines, _PYPROJECT_INLINE, root):
        if array is not None:
            if own is not None and table is not None:
                own.append((number, text))
            # Inside a multi-line array: its items, if it's one of dependencies.
            # When even the array's key is hidden, only clear requirements count.
            hidden = array == _HIDDEN
            if hidden or lists:
                found = _strings_as_requirements(number, text, strict=hidden)
                under.update(dict.fromkeys(range(len(entries), len(entries) + len(found)), "" if hidden else path))
                entries.extend(found)
            continue
        if key is None:
            if table and _TABLE.match(text):
                own, named = None, _POETRY_PACKAGE.fullmatch(table)
                subtable = named is not None
                if named and named.group(1).lower() != "python":
                    own = poetry[len(entries)] = [(number, "{")]  # its lines are the keys of an inline table
                    entries.append((number, named.group(1).replace(_DOT, "."), "registry", number, text))
            continue
        path = f"{table}.{key}" if table else key
        if not subtable:
            own = None
        if table is None:  # `{` can be setuptools' `dependencies = {file = ["requirements.txt"]}`
            lists = value.lstrip().startswith("[") and (_HIDDEN_DEPS_KEY.fullmatch(key) or _UV_VERSIONS.fullmatch(key)) is not None
        else:
            lists = value.lstrip().startswith(("[", "{")) and (_DEPS_KEY.match(path) or _UV_VERSIONS.fullmatch(path)) is not None
        if lists:
            found = _strings_as_requirements(number, value, strict=False)
            under.update(dict.fromkeys(range(len(entries), len(entries) + len(found)), path))
            entries.extend(found)
        elif table and subtable:
            if own is not None:
                own.append((number, text))
                if key == "version":
                    entries[-1] = (*entries[-1][:3], number, text)
        elif named := _POETRY_PACKAGE.fullmatch(path):
            if named.group(1).lower() != "python":
                own = poetry[len(entries)] = [(number, value)]
                entries.append((number, named.group(1).replace(_DOT, "."), "registry", number, text))
        elif table == "project" and key == "name" and (quoted := _STRING.match(value.strip())):
            project = normalise(_quoted(quoted), "pypi")
        elif path.startswith("tool.uv.sources."):
            name, _, field = path.removeprefix("tool.uv.sources.").partition(".")
            if "." not in field:
                # `name.path = ...`, or `path = ...` in [tool.uv.sources.name], is a key of the package's inline table.
                own = uv.setdefault(normalise(name.replace(_DOT, "."), "pypi"), [(number, "{")] if field else [])
                own.append((number, f"{field} = " + (value if value.startswith(("'", '"')) else "") if field else value))
    origins = [
        (number, name, "origin", number, "")
        for name, own in [*((entries[index][1], own) for index, own in poetry.items()), *uv.items()]
        for number, text in own if _REMOTE_KEY.search(_bare(_PYPI_INDEX.sub("", text)))
    ]
    for index, own in poetry.items():
        number, name, _, *version = entries[index]
        entries[index] = (number, name, _inline_source(own), *version)
    # uv lists a package from the workspace, a path, git or a URL by its bare
    # name and says where it comes from in [tool.uv.sources]. And a
    # requirement that names the project itself, like `all = ["me[test,docs]"]`,
    # pulls in its own extras; pip and uv don't download it. Build requirements are the
    # exception to that: they're installed from the index, even the project's
    # own name, into an isolated build environment.
    # A source for an `extra` or a `group` has to be of one that lists the package. Only another list can leave it to the registry.
    versions = {index for index, path in under.items() if _UV_VERSIONS.fullmatch(path)}
    listed = Counter(normalise(name, "pypi") for index, (_, name, *_) in enumerate(entries) if index not in versions)
    sources = {name: _inline_source(own, "marker|extra|group" if listed[name] > 1 else "marker") for name, own in uv.items()}
    for index, (number, name, source, *version) in enumerate(entries):
        key = normalise(name, "pypi")
        if source == "registry" and key in sources:
            source = sources[key]
        elif source == "registry" and key == project and under.get(index) not in ("build-system.requires", "requires"):
            source = "local"
        if index in versions:
            source = {"registry": "version", "remote": "origin"}.get(source, source)
        entries[index] = (number, name, source, *version)
    return entries + origins


_EQUALS = re.compile(r"\s*=")


def _strings_as_requirements(number: int, text: str, strict: bool) -> list[Entry]:
    found = []
    for match in _STRING.finditer(text):
        before = text[: match.start()].rstrip()
        # A value in an inline table, like {include-group = "test"}, or a key. In uv's {requirement = "torch"} it's a package.
        if (before.endswith("=") and not before[:-1].rstrip("\"' \t").endswith("requirement")) or _EQUALS.match(text, match.end()):
            continue
        requirement = _requirement(_quoted(match), strict=strict)
        if requirement:
            found.append((number, *requirement, number, _quoted(match)))
    return found


def _inline_source(own: list[tuple[int, str]], limits: str = "marker") -> str:
    """Where a Poetry or uv entry comes from, by the keys of its inline
    table, whose lines are `own`. Both take a list of them, one per marker:
    that's from the registry if any of them is. So is one with a key among
    `limits`, which uv takes in some installs only, since the others go to
    the registry. Only whole keys of the table itself count, not one like
    `x-path`, `x.path` or `x = { path = "y" }`."""
    # A table is read up to the first one inside it: no key that a package can have holds one.
    sources = {
        "registry" if re.search(rf"(?:^|[,\n])[ \t]*(?:{limits})\s*=", item)
        else "local" if re.search(r"(?:^|[,\n])[ \t]*(?:path|workspace)\s*=", item)
        else "remote" if re.search(r"(?:^|[,\n])[ \t]*(?:git|url)\s*=", item) else "registry"
        for item in re.findall(r"(?:^|[\[,])\s*\{([^{}]*)", _bare("\n".join(text for _, text in own)))
    }
    return next((source for source in ("registry", "remote", "local") if source in sources), "registry")


_INLINE_PART = re.compile(r"""(?<=[{,])\s*["']?version["']?\s*=\s*["']+(?P<version>[^"']*)["']|[{}]|""" + _COMMENT_OR_STRING.pattern)


def _inline_version(value: str) -> str | None:
    """The version an inline table gives itself: not in a table inside it, a string or a comment."""
    depth = 0
    for part in _INLINE_PART.finditer(value):
        if part["version"] is not None and depth == 1:
            return part["version"].strip()
        depth += (part[0] == "{") - (part[0] == "}")
    return None


# Cargo still reads `dev_dependencies`, except in the 2024 edition. `[patch]` and `[replace]` change where a crate that
# something else asks for comes from. A key of `[replace]` can also have a version and a URL: `"https://host/index#serde:1.0.0"`.
_CARGO_PACKAGE = re.compile(r"(?:(?:target\.[^.]++\.|workspace\.)?(?:(?:dev|build)[-_])?dependencies|patch\.[^.]++|replace)\.[^.]++")
_CARGO_REPLACED = re.compile(r"(?:.*[/#])?([A-Za-z_][^/#:@]*)(?:[#:@].*)?")
_CARGO_FIELDS = {
    "name", "version", "edition", "rust-version", "authors", "description", "license", "license-file",
    "repository", "homepage", "documentation", "readme", "keywords", "categories", "publish", "build",
    "links", "exclude", "include", "resolver", "members", "default-members", "workspace", "autobins",
    "opt-level", "debug", "lto", "codegen-units", "panic", "strip", "incremental", "overflow-checks",
    "dependencies", "dev-dependencies", "build-dependencies", "target",
}
_CARGO_VERSION = re.compile(r"""^\s*(?P<q>["'])(?:[\^~=]|[<>]=?)?\s*(?:\d+(?:\.\d+){0,2}(?:-[\w.]+)?|\*)(?:\s*,.*)?(?P=q)""")


def _scan_cargo(lines: list[tuple[int, str]]) -> list[Entry]:
    def crate(package: str) -> str:
        name = package.rpartition(".")[2].replace(_DOT, ".")
        return replaced[1] if (replaced := _CARGO_REPLACED.fullmatch(name)) else name

    entries: list[Entry] = []
    packages: dict[str, int] = {}  # index in entries of each package, by its key with the tables it's in
    gits: dict[int, int] = {}  # the same index of each one with a `git`, and the line that gives it
    swaps: set[int] = set()  # and of those in `[patch]` and `[replace]`
    for number, text, table, array, key, value in _toml_lines(lines, _CARGO_INLINE):
        if array is not None or (key is None and not _TABLE.match(text)):
            continue
        path = ".".join(filter(None, (table, key)))
        package, _, field = path.rpartition(".")
        if package not in packages:
            if _CARGO_PACKAGE.fullmatch(path):
                package, field = path, ""
            elif table is None and key not in _CARGO_FIELDS and (_CARGO_VERSION.match(value) or re.search(r"\b(?:version|git)\s*=", value)):
                package, _, field = path.partition(".")  # a dotted key: serde.version = "1"
            elif not _CARGO_PACKAGE.fullmatch(package):
                continue
        if not field or package not in packages:
            packages[package] = len(entries)
            if package.startswith(("patch.", "replace.")):
                swaps.add(len(entries))
            entries.append((number, crate(package), "registry", number, "" if field else text))
        line, name, source, *version = entries[packages[package]]
        if field in ("version", "git") and not version[1] and name == crate(package):
            line = number  # a line like `serde.features = []` can be new above the version of a crate that isn't
        if field == "package" and (quoted := _STRING.match(value)):
            line, name = number, _quoted(quoted) or value  # one that starts on the next line is still another package
        elif field in ("path", "workspace"):
            source = "local"
        elif (field == "git" or field in ("registry", "registry-index") and packages[package] in swaps) and source != "local":
            source, gits[packages[package]] = "remote", number
        elif field == "version":
            version = [number, text]
        entries[packages[package]] = (line, name, source, *version)
    return [entry for index, entry in enumerate(entries) if entry[2] != "remote" or index not in swaps] + [
        (number, entries[index][1], "origin", number, "") for index, number in gits.items() if entries[index][2] == "remote"]


# package.json
_JSON_TOKEN = re.compile(r'(?<!\\)"((?:\\.|[^"\\])*)"|[{}\[\]:,]')  # (?<!\\) as in _STRING
_NPM_SECTIONS = (["dependencies"], ["devDependencies"], ["peerDependencies"], ["optionalDependencies"], ["pnpm", "configDependencies"])
# These install nothing: they give the version, or another package, for one that something else asks for.
_NPM_OVERRIDES = (["resolutions"], ["pnpm", "overrides"], ["pnpm", "catalog"])
# What one of them is about: the last package of npm's `name@range`, pnpm's `parent@range>name@range` or Yarn's `**/parent/name`.
_NPM_SELECTED = re.compile(r"(?:^|(?<=[^ |@])>|/)((?:@[^/@>]++/)?[^/@>]++)(?:@(?:[^/>]|(?<=[ |@])>)*+)?$")
_NPM_NAME = re.compile(r"(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*")
_NPM_SPEC = re.compile(
    r"^(?:(?:[\^~]|[<>]=?|=)?\s*v?\d+(?:\.(?:\d+|[xX*]))*(?:[-+][\w.-]+)?(?:\s.*)?|[*xX]|latest|next|beta|alpha|canary|rc"
    r"|(?:workspace|npm|file|link|portal|patch|catalog|git|git\+[a-z]+|github|gitlab|bitbucket):.*)$"
)
_NPM_FIELDS = {
    "name", "version", "description", "main", "module", "browser", "types", "typings", "type", "license",
    "author", "homepage", "private", "node", "npm", "yarn", "pnpm", "bun", "deno", "vscode", "tag", "access",
    "registry",
}


def _scan_package_json(lines: list[tuple[int, str]]) -> list[Entry]:
    entries = []
    stack: list[str] = []  # the key of each open object; "" for the root
    # The last string, which may be a key, and the key whose value comes next, each with its line.
    string: tuple[str, int] | None = None
    key: tuple[str, int] | None = None
    previous: int | None = None
    for number, text in lines:
        if number != (previous or 0) + 1:
            stack, string, key = [_HIDDEN], None, None  # a gap: where this line sits is hidden
        previous = number
        for token in _JSON_TOKEN.finditer(text):
            mark = token[0]
            if mark == ":":
                key = string
                continue
            if mark in "{[":
                stack.append(key[0] if key else "")
            elif mark in "}]":
                del stack[-1:]
                stack = stack or [_HIDDEN]  # closed past what's shown
            elif mark != "," and key is None:
                string = token[1], number
            elif mark != "," and stack:
                entries.extend(_npm_entries(stack, key, (token[1], number)))
            key = None
    return entries


def _npm_entries(stack: list[str], key: tuple[str, int], value: tuple[str, int]) -> list[Entry]:
    """What `"key": "value"` says of a package, when the objects around it have the keys in `stack`."""
    within = stack[1:4]
    hidden = stack[-1] == _HIDDEN and key[0] not in _NPM_FIELDS and _NPM_SPEC.match(value[0])
    # A list of objects under `overrides` is ESLint's or another tool's.
    overrides = within[:1] == ["overrides"] and within[1:2] != [""] or len(stack) < 5 and (within in _NPM_OVERRIDES or within[:2] == ["pnpm", "catalogs"])
    if overrides or hidden and not _NPM_NAME.fullmatch(key[0]):
        # In npm's, "." stands for the package whose object it's in.
        selected = _NPM_SELECTED.search(stack[-1] if key[0] == "." else key[0])
        if not selected:
            return []
        name, source = _npm_entry(selected[1], value[0], yarn=within == ["resolutions"])
        if source == "remote":
            return [(value[1], name, "origin", value[1], "")]
        return [(value[1], name, "version" if source == "registry" and name == selected[1] else source, *value[::-1])]
    if not hidden and (within not in _NPM_SECTIONS or len(stack) > 3):
        return []
    name, source = _npm_entry(key[0], value[0])
    # An alias names the package in its value, which can be on a line of its own.
    entries = [(key[1] if name == key[0] else value[1], name, source, *value[::-1])]
    return entries + [(value[1], name, "origin", value[1], "")] if source == "remote" else entries


_PNPM_SECTIONS = {"overrides", "catalog", "catalogs", "configDependencies"}
_PNPM_PAIR = re.compile(r"""(?<![^\s"'{,])([^\s"'{,]+)["']?\s*:\s*(?:[&!][^\s"'{},]*\s+)*["']?([^"'{},]+)""")


class _Flat(yaml.SafeLoader):
    """PyYAML takes minutes for a megabyte of brackets inside each other. A workspace has two levels of them at most."""

    def fetch_flow_collection_start(self, token: type) -> None:
        if self.flow_level > 20:
            raise yaml.YAMLError("nested too deeply")
        super().fetch_flow_collection_start(token)


def _scan_pnpm_workspace(lines: list[tuple[int, str]], added: Collection[int] = ()) -> list[Entry]:
    """pnpm-workspace.yaml has at its top what package.json has in `pnpm`. A value can take several lines, or be an alias
    (`*x`) of what stands elsewhere: its entry is on the first of those lines that is in `added`."""
    entries: list[Entry] = []
    ordered = sorted(added)

    def read(part: list[tuple[int, str]]) -> bool:
        try:
            root = yaml.compose("\n".join(text for _, text in part), _Flat)
        except (yaml.YAMLError, RecursionError):
            return False
        todo, done = [(root, ["", "pnpm"], 0)], set()
        for node, stack, alias in todo:
            if not isinstance(node, yaml.CollectionNode) or (id(node), *stack[2:3]) in done:
                continue
            done.add((id(node), *stack[2:3]))
            # `<<` takes what a mapping has, or each of a list of them.
            for key, value in node.value if isinstance(node, yaml.MappingNode) else [(node, item) for item in node.value]:
                if key is not node and not isinstance(key, yaml.ScalarNode):
                    continue
                line, merged = part[key.start_mark.line][0], key is node or key.value == "<<"
                start, end = value.start_mark, value.end_mark
                via = alias or (line if line in added and start.index < key.start_mark.index else 0)
                if merged or stack[2:] == ["catalogs"] or len(stack) == 2 and key.value in _PNPM_SECTIONS:
                    todo.append((value, stack if merged else [*stack, key.value], via))
                elif len(stack) > 2:
                    # Thousands of entries can share one long text through its alias, and a real one is short.
                    name, spec = key.value[-1000:], value.value[:1000] if isinstance(value, yaml.ScalarNode) else ""
                    first, last = part[start.line][0], part[end.line - (end.line > start.line and not end.column)][0]
                    changed = [number for number in ordered[bisect_left(ordered, first):][:1] if number <= last]
                    number = next((number for number in [*changed, line, via] if number in added), first)
                    entries.extend(_npm_entries(stack, (name, number), (spec, number)))
        return True

    parts: list[tuple[list[tuple[int, str]], bool]] = []  # and whether each is the rest of a section that starts above the diff
    for number, text in lines:
        gap = not parts or number > parts[-1][0][-1][0] + 1
        if gap or parts[-1][1] and text[:1].strip(" \t#"):
            parts.append(([], gap and number > 1 and not text[:1].strip(" \t#")))
        # Of what isn't in this set, PyYAML ends a line at some, which pnpm doesn't, and refuses the rest, even in a comment.
        parts[-1][0].extend((number, row) for row in re.sub("[^\r -~\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", " ", text).split("\r"))
    for part, hidden in parts:
        if hidden or not read(part):
            for number, text in part:
                for name, spec in _PNPM_PAIR.findall(re.sub(r"(?:^|\s)#.*", "", text)):
                    if _NPM_SPEC.match(spec):
                        entries.extend(_npm_entries(["", "pnpm", "overrides"], (name, number), (spec.strip(), number)))
    return entries


# As npm reads them: a scheme in any case, `owner/repo`, or `git@github.com:owner/repo`.
_NPM_REMOTE = re.compile(
    r"\s*(?:(?:git|git\+[a-z]+|github|gitlab|bitbucket|gist|sourcehut|ssh|https?|jsr):|[^\s/#@:]+/[^\s/#@:]+(?:#.*)?$|[^\s@]+@[\w.-]+[:/])", re.IGNORECASE
)


# After Yarn's `npm:`, a range of the same package, or a version of it. To npm `npm:1.0.0` is the package called `1.0.0`.
_NPM_RANGE = re.compile(r"[\^~<>=*]")
_YARN_VERSION = re.compile(r"v?\d+(?:\.(?:\d+|[xX*])){0,2}(?:\s.*)?$|v?\d+\.\d+\.\d+[-+]")
# Yarn's `patch:name@npm%3A1.0.0#a.patch` is what comes after the `@`, with changes to it.
_NPM_PATCH = re.compile(r"patch:(@?[^@]+)@([^#]*)")


def _npm_entry(key: str, spec: str, yarn: bool = False) -> tuple[str, str]:
    if patched := _NPM_PATCH.match(spec):
        key, spec, yarn = patched[1], unquote(patched[2]), True
    if spec[:4].lower() == "npm:" and not (_NPM_RANGE.match(spec, 4) or yarn and _YARN_VERSION.match(spec, 4)):  # an alias: "lodash4": "npm:lodash@^4"
        target = spec[4:]
        return (target.rsplit("@", 1)[0] if "@" in target.lstrip("@") else target), "registry"
    # npm reads a spec that starts with a dot, `~/` or `/` as a path.
    if spec.startswith(("workspace:", "file:", "link:", "portal:", ".", "~/", "/")):
        return key, "local"
    if _NPM_REMOTE.match(spec):
        return key, "remote"
    return key, "registry"


# go.mod
_GO_BLOCK = re.compile(r"^\s*(?P<keyword>require|replace|exclude|retract|tool|godebug)\s*\(\s*(?://.*)?$")
_GO_REQUIRE = re.compile(r"^\s*require\s+(?P<path>\S+)\s+(?P<version>v\S+)(?P<rest>.*)$")
# The host is split at its first dot only: any other would do as well, and a line of dots has thousands.
_GO_ENTRY = re.compile(r"^\s*(?P<path>[^\s/()][^\s/().]*\.[^\s/()]+(?:/\S*)?)\s+(?P<version>v\d\S*)(?P<rest>.*)$")
# Only a module has a version after it: a folder can't, though its name can have a space.
_GO_REPLACE = re.compile(r"^\s*(?:replace\s+)?(?P<path>\S+)(?:\s+\S+)?\s+=>\s+(?P<by>[^\s./]\S*)\s+\S")


def _scan_go_mod(lines: list[tuple[int, str]]) -> list[Entry]:
    entries = []
    block: str | None = None
    previous: int | None = None
    for number, text in lines:
        if number != (previous or 0) + 1:
            block = _HIDDEN
        previous = number
        if text.partition("//")[0].strip() == ")":
            block = None
            continue
        opened = _GO_BLOCK.match(text)
        if opened:
            block = opened.group("keyword")
            continue
        replaced = _GO_REPLACE.match(text.partition("//")[0])
        # A module of the same account isn't someone else's: `github.com/org/x => github.com/org/all/x`. GitHub ignores case.
        if replaced and len({tuple(_GO_MAJOR.sub("", path).lower().split("/")[:2]) for path in replaced.groups()}) > 1:
            entries.append((number, replaced["path"], "origin", number, ""))
        match = _GO_REQUIRE.match(text) if block in (None, _HIDDEN) else None
        if match is None and block in ("require", _HIDDEN):
            match = _GO_ENTRY.match(text)
        if match and "=>" not in match.group("rest") and "// indirect" not in match.group("rest"):
            entries.append((number, match.group("path"), "registry", number, text))
    return entries


_SCANNERS = {
    "requirements": _scan_requirements,
    "pyproject": _scan_pyproject,
    "hatch": partial(_scan_pyproject, root="tool.hatch"),
    "uv": partial(_scan_pyproject, root="tool.uv"),
    "npm": _scan_package_json,
    "pnpm": _scan_pnpm_workspace,
    "cargo": _scan_cargo,
    "go": _scan_go_mod,
}


def _entries(file: FileDiff, kind: str, contents: dict[str, str] | None, added: Collection[int]) -> list[Entry]:
    lines = [(number, _unescaped(text, kind)) for number, text in view(file, contents)]
    return _scan_pnpm_workspace(lines, added) if kind == "pnpm" else _SCANNERS[kind](lines)


def _loose_names(kind: str, text: str) -> list[str]:
    """Every name a removed line could have been a dependency entry for. The
    old side's sections aren't known, so this errs towards finding a name:
    a name it finds wrongly only keeps an added line from counting as new."""
    if kind == "requirements":
        return [name for _, name, source, *_ in _scan_requirements([(1, text)]) if source != "url"]
    if kind == "npm":
        return re.findall(r'(?<!\\)"((?:\\.|[^"\\])*)"\s*:', text) + re.findall(r'"(?i:npm):(@?[^@"]+)', text)
    if kind == "pnpm":
        return re.findall(r"""(?<![^\s"'{,])([^\s"'{,]+)["']?\s*:(?!\S)""", text) + re.findall(r"""(?i:npm):(@?[^\s@"']+)""", text)
    if kind == "go":
        match = _GO_REQUIRE.match(text) or _GO_ENTRY.match(text)
        return [match.group("path")] if match else []
    names = [requirement[0] for match in _STRING.finditer(text) if (requirement := _requirement(_quoted(match)))]
    key = _TOML_KEY.match(text)
    if key:
        parts = re.findall(rf"[A-Za-z0-9_-]+|{_QUOTED_PART}", key.group("key"))
        # The whole key, `NAME.version = …` or `dependencies.NAME = …`.
        names += [_dotted(key.group("key")), parts[0].strip("\"'"), parts[-1].strip("\"'")]
        names += re.findall(r"""\bpackage["']?\s*=\s*["']([^"']+)["']""", text)
        names += {
            name.replace(_DOT, ".") for _, _, table, _, inner, _ in _toml_lines([(1, text)], _CARGO_INLINE)
            if inner for name in re.findall(r"dependencies\.([^.]+)", f"{table}.{inner}")
        }
    header = _TABLE.match(text)
    if header:
        names.append(header.group(1).rsplit(".", 1)[-1])
    return names


# ── exact versions ───────────────────────────────────────────────────────


def find_pinned(files: list[FileDiff], contents: dict[str, str] | None = None) -> list[tuple[Dependency, str]]:
    """Each registry dependency a checked line sets to one exact version,
    with that version: new ones and bumps alike."""
    found: list[tuple[Dependency, str]] = []
    for file in files:
        kind = manifest_kind(file.path)
        if not kind or file.binary:
            continue
        ecosystem = _ECOSYSTEM[kind]
        added = {number for number, _ in checked_lines(file, contents, scope)}
        seen: set[tuple[str, str]] = set()
        for _, name, source, number, text in _entries(file, kind, contents, added):
            if number not in added or source not in ("registry", "version"):
                continue
            version = _exact_version(kind, text)
            if version and (normalise(name, ecosystem), version) not in seen:
                seen.add((normalise(name, ecosystem), version))
                found.append((Dependency(name, ecosystem, file.path, number), version))
    return found


# OSV matches a version it can't read loosely (`banana` gets advisories), so
# only well-formed versions are sent: PEP 440 for PyPI, full semver elsewhere.
_PEP440 = re.compile(
    r"^v?(?:(\d+)!)?(\d+(?:\.\d+)*)"
    r"(?:[-_.]?(a|b|c|rc|alpha|beta|pre|preview)[-_.]?(\d*))?"
    r"(?:-(\d+)|[-_.]?(?:post|rev|r)[-_.]?(\d*))?"
    r"(?:[-_.]?dev[-_.]?(\d*))?"
    r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?$",
    re.I,
)
_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}
_PIN = re.compile(r"^(\()?\s*==\s*([\w.!+-]+)(?(1)\s*\))(?:\s*;.*|\s*\\)?$", re.S)  # Poetry writes `name (==1.0)`


def version_key(version: str, ecosystem: str) -> tuple | None:
    """A key that sorts versions of one ecosystem as the ecosystem does (PEP
    440, or semver); None for text that isn't a whole version."""
    try:
        if ecosystem == "pypi":
            match = _PEP440.match(version)
            if not match:
                return None
            epoch, release, pre, pre_number, post_bare, post, dev = match.groups()
            numbers = [int(part) for part in release.split(".")]
            while len(numbers) > 1 and numbers[-1] == 0:
                numbers.pop()  # 2.0 and 2.0.0 are the same version
            post = post_bare if post_bare is not None else post
            if pre is not None:
                before = (1, _PRE[pre.lower()], int(pre_number or 0))
            else:  # 1.0.dev1 comes before 1.0a1, and both before 1.0
                before = (0,) if dev is not None and post is None else (2,)
            return (
                int(epoch or 0), tuple(numbers), before,
                (0,) if post is None else (1, int(post or 0)),
                (1,) if dev is None else (0, int(dev or 0)),
            )
        match = _SEMVER.match(version)
        if not match:
            return None
        major, minor, patch, pre = match.groups()
        if pre is None:
            return int(major), int(minor), int(patch), (1,)
        # A pre-release comes before its release; numeric parts sort as numbers, below the rest.
        return int(major), int(minor), int(patch), (0, tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in pre.split(".")))
    except ValueError:  # int() reads no number of more than 4,300 digits, and nor does pip
        return None


def _exact_version(kind: str, text: str) -> str | None:
    """The one version an entry's text sets its dependency to, or None
    when it gives a range, a tag or nothing."""
    ecosystem = _ECOSYSTEM[kind]
    version: str | None = None
    if ecosystem == "pypi":
        version = _pinned(text)
        if version is None and kind != "requirements" and (spec := _toml_version(text)):
            version = re.sub(r"^==?\s*", "", spec)  # a Poetry entry, where a bare version means exactly that version
    elif ecosystem == "npm":
        if text[:4].lower() == "npm:":  # an alias: the version is after the target's name
            text = text[4:].rpartition("@")[2]
        version = re.sub(r"^=?\s*v?|\+\S*$", "", text)  # pnpm's `configDependencies` have a hash after a `+`
    elif kind == "cargo":
        spec = _toml_version(text)
        version = spec[1:].strip() if spec and spec.startswith("=") else None  # a bare "1.2.3" is ^1.2.3
    elif kind == "go":
        match = _GO_REQUIRE.match(text) or _GO_ENTRY.match(text)
        version = match.group("version").removeprefix("v") if match else None
    return version if version and version_key(version, ecosystem) is not None else None


def _pinned(text: str) -> str | None:
    """The version of a PEP 508 requirement that is `name==version` and nothing else."""
    match = _NAME.match(re.sub(r"(?:^|\s)#.*$", "", text).strip())
    pin = _PIN.match(match.group(3).strip()) if match else None
    return pin.group(2) if pin else None


def _toml_version(text: str) -> str | None:
    """The version text of a `name = "..."` or `name = { version = "..." }` line."""
    key_line = _TOML_KEY.match(text)
    if not key_line:
        return None
    value = key_line.group("value").lstrip()
    if value.startswith("{"):
        return _inline_version(value)
    found = re.match(r"""["']([^"']*)["']""", value)
    return found.group(1).strip() if found else None


# ── look-alike names ─────────────────────────────────────────────────────

_POPULAR = {
    ecosystem: {normalise(name, ecosystem): name for name in names} for ecosystem, names in BY_ECOSYSTEM.items()
}
_KNOWN = {ecosystem: frozenset(normalise(name, ecosystem) for name in names) for ecosystem, names in KNOWN.items()}
_ESTABLISHED = {ecosystem: frozenset(normalise(name, ecosystem) for name in names) for ecosystem, names in ESTABLISHED.items()}
_SEPARATORS = re.compile(r"[-_.]")
_PARTS = re.compile(r"[-_./]")


def lookalike(name: str, ecosystem: str, established: bool = True) -> str | None:
    """The popular package `name` is probably a typo of, if any.

    Names are compared a part at a time (split on `-_./`), so plugin families
    like `pytest-env` and `pytest-cov` aren't taken for each other: only
    names that differ in one part count, and that part has to be within one
    edit of the popular one's (two if it's 8+ characters long), or have two
    neighbouring characters swapped. Parts under five characters count only
    for a swap. Names that differ only in `-_.` always count. Names in
    `popular.KNOWN` and `popular.ESTABLISHED` (each registry's most-downloaded
    packages) are real packages: they're never flagged, but nothing is
    compared against them. `established=False` leaves ESTABLISHED out, to see
    which of its names would be flagged."""
    popular = _POPULAR.get(ecosystem)
    if not popular:
        return None
    key = normalise(name, ecosystem)
    if key in popular or key in _KNOWN.get(ecosystem, ()) or (established and key in _ESTABLISHED.get(ecosystem, ())):
        return None
    squashed = _SEPARATORS.sub("", key)
    for candidate, shown in popular.items():
        if _SEPARATORS.sub("", candidate) == squashed:
            return shown
    parts = _PARTS.split(key)
    for candidate, shown in popular.items():
        theirs = _PARTS.split(candidate)
        if len(theirs) != len(parts):
            continue
        differing = [(mine, other) for mine, other in zip(parts, theirs, strict=True) if mine != other]
        if len(differing) == 1 and _close(*differing[0]):
            return shown
    return None


def _close(mine: str, theirs: str) -> bool:
    if min(len(mine), len(theirs)) < 3:
        return False
    if _swapped(mine, theirs):
        return True
    limit = 2 if len(theirs) >= 8 else 1 if len(theirs) >= 5 else 0
    return limit > 0 and abs(len(mine) - len(theirs)) <= limit and _distance(mine, theirs) <= limit


def _swapped(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    differing = [i for i in range(len(a)) if a[i] != b[i]]
    return len(differing) == 2 and differing[1] == differing[0] + 1 and a[differing[0]] == b[differing[1]] and a[differing[1]] == b[differing[0]]


def _distance(a: str, b: str) -> int:
    """Edit distance, counting a swap of neighbours as one edit."""
    rows = [list(range(len(b) + 1))]
    for i in range(1, len(a) + 1):
        row = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            row[j] = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                row[j] = min(row[j], rows[-2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


# ── registries ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PackageInfo:
    exists: bool
    first_published: datetime | None = None  # None when the registry doesn't say
    newest: str | None = None  # the version the registry gives an install that names none
    versions: tuple[str, ...] = ()  # those it still serves, without the yanked ones


@dataclass(frozen=True)
class Advisories:
    """What OSV lists for one version of a package."""
    ids: tuple[str, ...]  # one per advisory, the most severe first
    severity: str | None = None  # the highest OSV labels any with: low | medium | high | critical
    fixed: str | None = None  # the first version with all of them fixed, when OSV's ranges say
    malicious: tuple[str, ...] = ()  # those of `ids` that say the version is malware, not that it has a flaw
    malicious_spans: tuple[_Span, ...] = ()  # every version those cover, not only the one asked about


class PackageLookup:
    """Asks PyPI, npm and crates.io whether a package exists and when it was
    first published. Only the name is sent. Answers are kept for the run, and
    anything that goes wrong (no network, a timeout, a rate limit, a reply it
    can't read) is "unknown": `info` returns None, never raises.

    `advisories` asks OSV about versions, a PR's pins and new packages'
    newest, and is as forgiving."""

    def __init__(self, session: Any = None, timeout: float = 10.0):
        self.session = session or requests.Session()
        self.timeout = timeout
        self._cache: dict[tuple[str, str], PackageInfo | None] = {}
        self.unanswered: set[tuple[str, str, str]] = set()  # the pins the last `advisories` got no full answer about

    def info(self, ecosystem: str, name: str) -> PackageInfo | None:
        key = (ecosystem, normalise(name, ecosystem))
        if key not in self._cache:
            self._cache[key] = self._fetch(ecosystem, name)
        return self._cache[key]

    def _fetch(self, ecosystem: str, name: str) -> PackageInfo | None:
        if ecosystem == "pypi":
            url = f"https://pypi.org/pypi/{quote(normalise(name, 'pypi'), safe='')}/json"
        elif ecosystem == "npm":
            url = f"https://registry.npmjs.org/{quote(name, safe='@')}"  # @scope/name -> @scope%2Fname
        elif ecosystem == "crates":
            url = f"https://crates.io/api/v1/crates/{quote(name, safe='')}"
        else:
            return None
        try:
            response = self.session.get(
                url, timeout=self.timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
            )
            if response.status_code == 404:
                return PackageInfo(exists=False)
            if response.status_code != 200:
                return None
            data = response.json()
        except (requests.RequestException, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return PackageInfo(True, _first_published(ecosystem, data), *_versions(ecosystem, data))

    def advisories(self, pins: Iterable[tuple[str, str, str]]) -> dict[tuple[str, str, str], Advisories]:
        """What OSV lists for each (ecosystem, name, version) that has
        advisories; one that's missing from the answer is clean, or unknown.
        Those three things are all that is sent, and a version that isn't
        well-formed, or is npm's placeholder, isn't sent at all. One request
        asks which of the versions have any, and each of the first
        `MAX_VULNERABLE` that do costs one more for the records. Never raises:
        a subclass built for `info` alone, or a session that can't post, gets
        an empty answer."""
        try:
            known = [pin for pin in pins if pin[0] in OSV_ECOSYSTEMS and version_key(pin[2], pin[0]) is not None
                     and not (pin[0] == "npm" and _PLACEHOLDER.fullmatch(pin[2]))]
            return self._advisories(list(dict.fromkeys(known)))
        except Exception:
            return {}

    def _advisories(self, pins: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], Advisories]:
        retries, down = 1, False  # one retry for the whole call, so OSV being down costs two timeouts, not two per package

        def ask(path: str, body: dict) -> dict | None:
            nonlocal retries, down
            while True:
                try:
                    response = self.session.post(
                        f"{OSV}/{path}", json=body, timeout=self.timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
                    )
                    if response.status_code == 200:
                        data = response.json()
                        return data if isinstance(data, dict) else None
                    if response.status_code != 429 and response.status_code < 500:
                        return None  # OSV didn't like the question; asking again won't help
                except ValueError:
                    return None
                except requests.RequestException:
                    pass
                if not retries:
                    down = True
                    return None
                retries -= 1

        self.unanswered = set(pins)
        if not pins:
            return {}
        queries = [
            {
                "package": {"name": normalise(name, ecosystem) if ecosystem == "pypi" else name, "ecosystem": OSV_ECOSYSTEMS[ecosystem]},
                "version": version,
            }
            for ecosystem, name, version in pins
        ]
        results = (ask("querybatch", {"queries": queries}) or {}).get("results")
        if not isinstance(results, list) or len(results) != len(pins):
            return {}
        listed = [
            (pin, query, result["vulns"] if isinstance(result.get("vulns"), list) else [])
            for pin, query, result in zip(pins, queries, results, strict=True)
            if isinstance(result, dict) and (result.get("vulns") or result.get("next_page_token"))
        ]
        self.unanswered = {pin for pin, *_ in listed}
        # Those with a MAL id first, so a PR's ordinary pins can't push one past the cap. This answer
        # has ids and no CWEs, so malware that only GitHub's advisory names isn't moved up.
        listed.sort(key=lambda item: not any(isinstance(entry, dict) and str(entry.get("id")).startswith("MAL-") for entry in item[2]))
        found: dict[tuple[str, str, str], Advisories] = {}
        for pin, query, _ in listed[:MAX_VULNERABLE]:
            data = None if down else ask("query", query)
            # A second page would make the count from this one wrong: unknown rather than understated.
            if data and not data.get("next_page_token") and isinstance(data.get("vulns"), list):
                self.unanswered.discard(pin)
                summary = _summary(*pin, data["vulns"])
                if summary:
                    found[pin] = summary
        return found


def _first_published(ecosystem: str, data: dict) -> datetime | None:
    if ecosystem == "pypi":
        releases = data.get("releases")
        times = [
            _time(upload.get("upload_time_iso_8601") or upload.get("upload_time"))
            for uploads in (releases.values() if isinstance(releases, dict) else ())
            for upload in (uploads if isinstance(uploads, list) else ())
            if isinstance(upload, dict)
        ]
        times = [t for t in times if t is not None]
        return min(times) if times else None
    if ecosystem == "npm":
        published = data.get("time")
        return _time(published.get("created")) if isinstance(published, dict) else None
    crate = data.get("crate")
    return _time(crate.get("created_at")) if isinstance(crate, dict) else None


def _versions(ecosystem: str, data: dict) -> tuple[str | None, tuple[str, ...]]:
    """`PackageInfo.newest` and `.versions`, from a registry's answer."""
    try:
        if ecosystem == "pypi":
            newest = data["info"]["version"]
            served = [version for version, uploads in data["releases"].items() if any(not upload["yanked"] for upload in uploads)]
        elif ecosystem == "npm":
            newest, served = data["dist-tags"]["latest"], list(data["versions"])
        else:
            newest, served = data["crate"]["default_version"], [version["num"] for version in data["versions"] if not version["yanked"]]
    except (AttributeError, KeyError, TypeError):
        return None, ()
    return (newest, tuple(served)) if isinstance(newest, str) else (None, ())


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ── advisories ───────────────────────────────────────────────────────────

# The empty version npm puts in place of a package it takes down, or on a name it keeps: 0.0.1-security
# for `fs`, 0.0.2-security for `crossenv`. A record for "every version" covers it too, but there is nothing
# in it to run. npm doesn't reserve the form, so anyone else's version that looks like this isn't looked up either.
_PLACEHOLDER = re.compile(r"0\.0\.\d+-security(?:\.\d+)?")
_OSV_SEVERITY = {"LOW": "low", "MODERATE": "medium", "MEDIUM": "medium", "HIGH": "high", "CRITICAL": "critical"}
# (from, to, fixed): versions from `from` up to `to` are affected. `to` is the
# fixed version itself when `fixed`, the last affected one otherwise; None is
# no upper end. () sorts below every version key, for "from the first release".
_Span = tuple[tuple, tuple | None, str | None]


def _summary(ecosystem: str, name: str, version: str, records: list) -> Advisories | None:
    """OSV's records for one version as one answer. Records that name each
    other as aliases (a GHSA and a PYSEC entry for one CVE) are one advisory.
    The severity is the label the advisory database gave (GitHub's does); a
    CVSS vector on its own isn't turned into one."""
    records = [r for r in records if isinstance(r, dict) and isinstance(r.get("id"), str) and not r.get("withdrawn")]
    parent: dict[str, str] = {}

    def root(key: str) -> str:
        while parent.setdefault(key, key) != key:
            key = parent[key]
        return key

    for record in records:
        for alias in _aliases(record):
            parent[root(alias)] = root(record["id"])
    groups: dict[str, list[dict]] = {}
    for record in records:
        groups.setdefault(root(record["id"]), []).append(record)
    if not groups:
        return None

    at = version_key(version, ecosystem)
    advisories: list[tuple[int, str, bool]] = []
    spans: list[_Span] | None = []
    for members in groups.values():
        own = sorted(r["id"] for r in members)
        known = sorted(alias for r in members for alias in _aliases(r) if alias.startswith("CVE-"))
        shown = next((i for kind in ("MAL-", "GHSA-") for i in own if i.startswith(kind)), None) or (known[0] if known else own[0])
        advisories.append((max(_severity_rank(r) for r in members), shown, any(_is_malware(r) for r in members)))
        mine = [span for r in members for span in _spans(r, ecosystem, name) or ()]
        # An advisory with no range around this version that ends in a fix: no version is known to fix them all.
        if spans is not None and at is not None and any(_covers(span, at) and span[2] for span in mine):
            spans.extend(mine)
        else:
            spans = None
    advisories.sort(key=lambda item: (-item[0], item[1]))
    top = advisories[0][0]
    return Advisories(
        ids=tuple(shown for _, shown, _ in advisories),
        severity=SEVERITIES[top] if top >= 0 else None,
        fixed=_first_fixed(at, spans) if spans and at is not None else None,
        malicious=tuple(shown for _, shown, malware in advisories if malware),
        malicious_spans=tuple(span for r in records if _is_malware(r) for span in _spans(r, ecosystem, name, named=True) or ()),
    )


def _aliases(record: dict) -> list[str]:
    aliases = record.get("aliases")
    return [alias for alias in aliases if isinstance(alias, str)] if isinstance(aliases, list) else []


def _is_malware(record: dict) -> bool:
    """A record from OpenSSF's malicious-packages database, or an advisory filed
    under CWE-506 (embedded malicious code): some malware has only GitHub's."""
    specific = record.get("database_specific")
    cwes = specific.get("cwe_ids") if isinstance(specific, dict) else None
    return record["id"].startswith("MAL-") or (isinstance(cwes, list) and "CWE-506" in cwes)


def _severity_rank(record: dict) -> int:
    """Where the record's severity label sits in SEVERITIES; -1 without one."""
    specific = record.get("database_specific")
    label = _OSV_SEVERITY.get(str(specific.get("severity")).upper()) if isinstance(specific, dict) else None
    return SEVERITIES.index(label) if label else -1


def _spans(record: dict, ecosystem: str, name: str, named: bool = False) -> list[_Span] | None:
    """The affected version ranges a record gives for this package; None when
    one of them has a version that can't be compared. `named` adds the
    versions it lists one by one, which is all many MAL records have."""
    spans: list[_Span] = []
    affected = record.get("affected")
    for entry in affected if isinstance(affected, list) else []:
        package = entry.get("package") if isinstance(entry, dict) else None
        if not isinstance(package, dict) or package.get("ecosystem") != OSV_ECOSYSTEMS[ecosystem]:
            continue
        if normalise(str(package.get("name", "")), ecosystem) != normalise(name, ecosystem):
            continue
        versions = entry.get("versions") if named else None
        for version in versions if isinstance(versions, list) else []:
            key = version_key(str(version), ecosystem)
            if key is not None:
                spans.append((key, key, None))
        ranges = entry.get("ranges")
        for ranged in ranges if isinstance(ranges, list) else []:
            if not isinstance(ranged, dict) or ranged.get("type") not in ("ECOSYSTEM", "SEMVER") or not isinstance(ranged.get("events"), list):
                continue
            events = []
            for event in ranged["events"]:
                kind = next((k for k in ("introduced", "fixed", "last_affected") if isinstance(event, dict) and k in event), None)
                if kind is None:
                    continue
                text = str(event[kind])
                key = () if (kind, text) == ("introduced", "0") else version_key(text, ecosystem)
                if key is None:
                    return None
                events.append((key, kind != "introduced", kind, text))
            start: tuple | None = None
            for key, _, kind, text in sorted(events):  # in version order, as OSV's own matching reads them
                if kind == "introduced":
                    start = key if start is None else start
                elif start is not None:
                    spans.append((start, key, text if kind == "fixed" else None))
                    start = None
            if start is not None:
                spans.append((start, None, None))
    return spans


def _covers(span: _Span, at: tuple) -> bool:
    start, end, fixed = span
    return start <= at and (end is None or at < end or (not fixed and at == end))


def _first_fixed(at: tuple, spans: list[_Span]) -> str | None:
    """The lowest version at or above `at` that no span covers: each fix is
    checked against the other advisories' ranges, since a release that fixes
    one can still be inside another's."""
    fixed: str | None = None
    for _ in range(len(spans) + 1):
        covering = [span for span in spans if _covers(span, at)]
        if not covering:
            return fixed
        if not all(span[2] for span in covering):
            return None
        _, at, fixed = max(covering, key=lambda span: span[1])
    return None
