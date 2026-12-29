import difflib
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from stratum_open.checks import dependencies, run_checks
from stratum_open.checks.dependencies import Advisories, PackageInfo, PackageLookup, find_new, find_pinned, lookalike, normalise
from stratum_open.checks.popular import ESTABLISHED, MISTAKEN
from stratum_open.diff import parse_diff
from stratum_open.findings import assign_fingerprints, dedupe
from stratum_open.policy import Dependencies, Policy, parse_policy

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import popular_packages  # noqa: E402

NOW = datetime(2026, 11, 2, tzinfo=timezone.utc)


def diff(path, added=(), removed=(), context=(), *, start=1, new=False):
    """A one-hunk git diff: the context lines, then the removed, then the added."""
    head = [f"diff --git a/{path} b/{path}"]
    head += ["new file mode 100644", "--- /dev/null"] if new else [f"--- a/{path}"]
    head.append(f"+++ b/{path}")
    head.append(f"@@ -{start},{len(context) + len(removed)} +{start},{len(context) + len(added)} @@")
    body = [f" {line}" for line in context] + [f"-{line}" for line in removed] + [f"+{line}" for line in added]
    return "\n".join(head + body) + "\n"


def new_names(text, contents=None):
    return [(d.ecosystem, d.name, d.line, d.from_registry) for d in find_new(parse_diff(text), contents)]


def check(text, policy=None, lookup=None, contents=None):
    return dependencies.check(parse_diff(text), policy or Policy(), lookup=lookup, contents=contents, now=NOW)


def rules(findings):
    return [f.rule for f in findings]


# ── requirements files ───────────────────────────────────────────────────


def test_a_new_requirement_is_found():
    assert new_names(diff("requirements.txt", ["httpx>=0.27"], context=["flask==3.0"])) == [("pypi", "httpx", 2, True)]


def test_a_version_bump_is_not_new():
    assert new_names(diff("requirements.txt", ["Flask==3.1"], removed=["flask==3.0"])) == []


def test_options_comments_and_paths_are_not_dependencies():
    lines = [
        "# tools", "-r base.txt", "-e .", "--index-url https://pypi.example/simple", "./vendor/pkg",
        "https://files.example/pkg-1.0.tar.gz", "git+https://github.com/x/y.git#egg=y", "",
        "    --hash=sha256:abcd", "rich[jupyter]>=13 ; python_version >= '3.11'  # pretty output",
        "-r https://files.example/pkg-1.0.txt", "-c https://files.example/pkg-1.0.txt", "-ihttps://pypi.example/simple", "--extra-index-url=https://pypi.example/simple",
        "-f https://files.example/pkg-1.0.tar.gz", "--find-links https://files.example/pkg", "--trusted-host files.example",
        "-e ./pkg", "-e pkg  # https://files.example/pkg", "-e pkg @ ./pkg", "--editable=src/pkg[all]", "-e file:///srv/pkg#egg=pkg", "file:///srv/pkg-1.0.tar.gz", "-e git+file:///srv/pkg#egg=pkg", "./pkg-1.0.whl",
        "# git+https://github.com/x/pkg", "-r base.txt  # -e git+https://github.com/x/pkg", "see https://files.example/pkg-1.0.zip",
    ]
    assert new_names(diff("requirements-dev.txt", lines)) == [("pypi", "pkg", 6, False), ("pypi", "y", 7, False), ("pypi", "rich", 10, True)]


def test_a_requirement_from_a_url_is_new_but_not_from_the_registry():
    assert new_names(diff("requirements.txt", ["mylib @ git+https://github.com/me/mylib.git"])) == [("pypi", "mylib", 1, False)]


@pytest.mark.parametrize("line,name", [
    ("git+https://github.com/me/repo.git@v1#egg=mylib", "mylib"), ("git+https://github.com/me/repo#subdirectory=py&egg=mylib[all]", "mylib"),
    ("-e git+ssh://git@github.com/me/repo.git@feature/x#egg=mylib  # ours", "mylib"), ("--editable=hg+https://hg.example/repo#egg=mylib", "mylib"),
    ("-e 'mylib @ git+https://github.com/me/repo'", "mylib"), ("--edit \"git+https://github.com/me/repo#egg=mylib\"", "mylib"), ("-i https://pypi.example/#a -e git+https://github.com/me/repo#egg=mylib", "mylib"),
    ("https://files.example/python-mylib-2.8.2.tar.gz ; python_version < '3.12'", "python-mylib"), ("https://files.example/repo-1.0.zip#egg=mylib", "mylib"),
    ("https://files.example/cu118/mylib-2.0.0%2Bcu118-cp310-cp310-linux_x86_64.whl --hash=sha256:abcd", "mylib"),
    ("https://github.com/me/models/releases/download/my_lib-3.7.1/my_lib-3.7.1-py3-none-any.whl", "my_lib"), ("https://files.example/mylib-1.0-py3-none-any.whl[all]", "mylib"),
    # Named by the repository.
    ("git+https://github.com/me/mylib", "mylib"), ("git+https://${TOKEN}@github.com/me/mylib.git@feature/new-thing", "mylib"), ("-egit+https://github.com/me/mylib/", "mylib"),
    ("https://github.com/me/mylib/archive/main.zip", "mylib"), ("https://github.com/me/mylib/archive/refs/tags/release-1.0.tar.gz", "mylib"),
    ("https://codeload.github.com/me/mylib/zip/main", "mylib"), ("https://gitlab.com/me/group/mylib/-/archive/main/mylib-main.tar.gz", "mylib"),
    ("https://files.example/mylib?id=3", "mylib"), ("https://me:pw@files.example/", "files.example"),
    ("git+https://git.example/mylib/.git", "git.example/mylib/.git"), ("https://files.example/.zip", "files.example/.zip"),
])
def test_a_requirement_that_is_only_a_url_is_new_and_never_looked_up(line, name):
    lookup = FakeLookup({})
    (finding,) = check(diff("requirements.txt", [line], context=["flask==3.0"]), lookup=lookup)
    assert (finding.rule, finding.title, finding.line_start) == ("deps/new", f"New dependency: `{name}`", 2)
    assert "from a git repository or URL" in finding.detail and lookup.asked == []


@pytest.mark.parametrize("line", ["git+https://github.com/dateutil/dateutil", "-e git+https://github.com/me/fork#egg=dateutil", "https://files.example/dateutil-2.8.tar.gz"])
def test_a_package_named_like_a_url_in_the_file_is_still_new(line):
    # The first one's package is python-dateutil, and nobody may have `dateutil` on PyPI yet.
    for where in ({"context": [line]}, {"removed": [line]}):
        lookup = FakeLookup({"dateutil": PackageInfo(exists=False)})
        assert "deps/missing" in rules(check(diff("requirements.txt", ["dateutil==2.9"], **where), lookup=lookup))
    for other in ("dateutil @ git+https://github.com/evil/dateutil", "git+https://github.com/evil/dateutil"):
        assert new_names(diff("requirements.txt", [other], context=[line])) == [("pypi", "dateutil", 2, False)]
        assert new_names(diff("requirements.txt", [line, other])) == [("pypi", "dateutil", 1, False), ("pypi", "dateutil", 2, False)]


def test_a_requirement_goes_on_after_a_backslash():
    lines = ["flask \\", "    @ git+https://github.com/me/flask \\", "    --hash=sha256:abcd", "httpx \\", "    --hash=sha256:abcd", "requests \\", "    ==2.19.1", "-e \\", "git+https://github.com/me/mylib"]
    text = diff("requirements.txt", lines)
    assert new_names(text) == [("pypi", "flask", 1, False), ("pypi", "httpx", 4, True), ("pypi", "requests", 6, True), ("pypi", "mylib", 9, False)]
    assert pins(text) == [("pypi", "requests", "2.19.1", 7)]
    assert new_names(diff("requirements.txt", ["made-up\\", "# for the docs"])) == [("pypi", "made-up", 1, True)]
    # Not after a comment, nor where the diff leaves the next line out.
    assert new_names(diff("requirements.txt", ["flask  # C:\\", "httpx", "# C:\\", "rich"])) == [("pypi", "flask", 1, True), ("pypi", "httpx", 2, True), ("pypi", "rich", 4, True)]
    gap = diff("requirements.txt", ["flask \\"]) + "@@ -9,0 +10,1 @@\n+@ git+https://github.com/me/flask\n"
    assert new_names(gap) == [("pypi", "flask", 1, True)]


def test_a_requirements_file_has_the_lines_and_the_backslashes_pip_sees():
    for end in "\v\f\x1c\x1d\x1e\r":
        assert new_names(diff("requirements.txt", [f"flask==3.0  # pinned{end}made-up\\{end}-pkg==1.0"])) == [("pypi", "flask", 1, True), ("pypi", "made-up-pkg", 1, True)]
    assert new_names(diff("requirements.txt", ["flask==3.0  # pinned\fmade-up==1.0"], removed=["flask==3.0  # pinned\fmade-up==0.9"])) == []
    for lines in (["\\made-up\\", "\\-pkg==1.0\\", ""], ["\\made-up-pkg==1.0  # pinned\\", "flask"]):
        assert new_names(diff("requirements.txt", lines))[0] == ("pypi", "made-up-pkg", 1, True)
    # A form feed at the end of a line leaves an empty one after it, and a backslash before a space joins nothing.
    for end in ("\f", " "):
        assert new_names(diff("requirements.txt", [f"--trusted-host h.example\\{end}", "made-up==1.0"])) == [("pypi", "made-up", 2, True)]


@pytest.mark.parametrize("line", [
    "-e g\\it+https://github.com/me/made-up", "-\\e 'g'it+https\\://github.com/me/made-up", '--edita\\ble "git"+https://github.com/me/made-up',
    "--pre '-e' git+https://github.com/me/made-up", "-i -e -e git+https://github.com/me/made-up", "--trusted-host 'x -e .' -e git+https://github.com/me/made-up",
    # None of these is a comment to pip.
    "-i https://pypi.example/ \\#x -e git+https://github.com/me/made-up", "--pre '#' -e git+https://github.com/me/made-up", "--pre \\x23 -e git+https://github.com/me/made-up",
])
def test_an_option_is_read_without_its_quotes_and_backslashes(line):
    assert new_names(diff("requirements.txt", [line])) == [("pypi", "made-up", 1, False)]
    # On the line that has the URL, when the one before it was there already.
    for url in ("https:\\//github.com", "https:/'/github.com'"):
        assert new_names(diff("requirements.txt", [f"-e git+{url}/me/made-up"], context=["--pre \\"])) == [("pypi", "made-up", 2, False)]


def test_a_requirement_ends_where_any_option_starts():
    for option in ("-\\-hash=sha256:abcd", "-\\C a=b", "-i https://pypi.example/simple", "--pre", "- a comment to pip"):
        assert new_names(diff("requirements.txt", [f"made-up {option}"])) == [("pypi", "made-up", 1, True)]
        assert pins(diff("requirements.txt", [f"made-up==1.0 {option}"])) == [("pypi", "made-up", "1.0", 1)]


def test_a_requirements_file_has_no_characters_given_by_number():
    assert new_names(diff("requirements.txt", ["\\u0066lask\\", ""], context=["flask==3.0"])) == [("pypi", "u0066lask", 2, True)]


@pytest.mark.parametrize("line,encoding,comment", [
    ("# -*- coding: utf-7 -*-", "utf-7", "# note+AAo-made-up==1.0"), ("# coding=Latin-1", "Latin-1", "# Thanks to \u00c5made-up==1.0"),
])
def test_a_requirements_file_that_pip_reads_in_another_encoding_needs_a_maintainer(line, encoding, comment):
    def check(text, contents=None):
        return run_checks(parse_diff(text), Policy(), contents=contents)

    assert comment.encode().decode(encoding).splitlines()[1] == "made-up==1.0"
    for lines, number in (([line, comment], 1), (["# Tools", line, comment], 2), ([line, "# coding: utf-8", comment], 1)):
        (finding,) = check(diff("requirements.txt", lines, new=True))
        assert (finding.rule, finding.severity, finding.line_start, finding.needs_human) == ("unicode/hidden", "high", number, True)
        assert f"`{encoding}`" in finding.detail
    # The line was there already: in the diff's context, where a removed line can have made it the second, or in the file's full text.
    text = "\n".join([line, *["flask==3.0"] * 40, comment])
    assert rules(check(diff("requirements.txt", [comment], context=[line]))) == ["unicode/hidden"]
    assert rules(check(diff("requirements.txt", removed=["# Tools"], context=["# Ours", line]))) == ["unicode/hidden"]
    assert rules(check(diff("requirements.txt", [comment], start=42), contents={"requirements.txt": text})) == ["unicode/hidden"]


def test_a_utf_16_requirements_file_needs_a_maintainer():
    # git takes a file for text when its first 8,000 bytes have no NUL.
    file = b"\xff\xfe" + ("\u2003" * 4000 + "\u2028made-up==1.0").encode("utf-16-le")
    assert b"\0" not in file[:8000]
    (finding,) = run_checks(parse_diff(diff("requirements.txt", file.decode("utf-8", "replace").split("\n"), new=True)), Policy())
    assert (finding.rule, finding.line_start) == ("unicode/hidden", 1) and "`UTF-16`" in finding.detail


def test_a_requirements_file_that_pip_reads_as_utf_8_is_fine():
    def check(text):
        return run_checks(parse_diff(text), Policy())

    for line in ("# -*- coding: utf-8 -*-", "# coding=UTF8", "# vim: set fileencoding=utf_8 :", "# coding: us-ascii", "#", "x = 'coding: utf-7'"):
        assert "unicode/hidden" not in rules(check(diff("requirements.txt", [line, "# Tools"], new=True)))
    for lines in (["# Tools", "", "# coding: utf-7"], ["# coding: utf-8", "# coding: utf-7"], ["# coding: ascii, not coding: utf-7"]):
        assert check(diff("requirements.txt", lines, new=True)) == []
    assert check(diff("tools.py", ["# coding: latin-1"], new=True)) == []


@pytest.mark.parametrize("encoding, comment", [
    ("utf-7", "# note+AAo-ran = True"), ("utf" + "-" * 40 + "7", "# note+AAo-ran = True"),
    ("unicode_escape", "# note\\nran = True"), ("raw_unicode_escape", "# note\\u000aran = True"),
    ("iso2022_jp", "\x1b$B#A\x1b(B = ran = True"), ("iso2022_kr", "\x1b$)C\x0e#A\x0f = ran = True"),
])
def test_a_python_file_whose_comment_can_be_code_in_its_encoding_needs_a_maintainer(encoding, comment):
    ran = {}
    exec(f"# -*- coding: {encoding} -*-\n{comment}\n".encode(), ran)
    assert ran["ran"]
    for lines, number in (([f"# coding: {encoding}", comment], 1), (["#!/usr/bin/env python", f" \t# coding={encoding}", comment], 2)):
        (finding,) = run_checks(parse_diff(diff("tools.py", lines, new=True)), Policy())
        assert (finding.rule, finding.severity, finding.line_start, finding.needs_human) == ("unicode/hidden", "high", number, True)
        assert finding.title.startswith("Python doesn't read") and f"`{encoding}`" in finding.detail and "pip" not in finding.detail


@pytest.mark.parametrize("line", ['x = "%s\\"; ran = True  # "', "x = f'%s{{globals().update(ran=True)}%s}'",
                                  "x = f'%s\\N{globals().update(ran=True)}'"], ids=["quote", "brace", "name"])
@pytest.mark.parametrize("encoding, character", [("shift_jis", "\u00df"), ("cp932", "\u00df"), ("gbk", "\u4e2d"), ("gb18030", "\u4e2d"), ("big5", "\u4e2d")])
def test_a_python_file_whose_string_ends_elsewhere_in_its_encoding_needs_a_maintainer(encoding, character, line):
    line, ran = line.replace("%s", character), {}
    exec(f"# coding: {encoding}\n{line}\n".encode(), ran)
    assert ran["ran"]
    (finding,) = run_checks(parse_diff(diff("tools.py", [f"# coding: {encoding}", line], new=True)), Policy())
    assert (finding.rule, finding.line_start, finding.needs_human) == ("unicode/hidden", 1, True)


@pytest.mark.parametrize("encoding", ["shift_jis", "cp932", "gbk", "gb18030", "big5", "cp950"])
def test_an_ordinary_python_file_in_an_encoding_with_ascii_bytes_in_its_characters_is_fine(encoding):
    # Every character it has, alone, before an escaped quote and in a format string, as a review shows the file's bytes.
    characters = [c for c in map(chr, range(0x80, 0xFFFE)) if c.encode(encoding, "ignore")]
    lines = [line for c in characters for line in (f'x = "{c}"', f'x = "{c}\\"{c}\\""', f'x = f"{c}{{x}}{c}"')]
    shown = "\n".join([f"# coding: {encoding}", *lines]).encode(encoding).decode("utf-8", "replace").split("\n")
    assert len(lines) > 20_000 and dependencies._other_encoding(parse_diff(diff("tools.py", shown, new=True))[0], None) == []


def test_a_python_file_in_an_encoding_that_reads_ascii_as_it_is_is_fine():
    for encoding in ("utf-8", "ascii", "latin-1", "cp1252", "koi8-r", "euc-jp", "shift_jis", "gbk", "big5", "utf-8-sig", "no-such-encoding", "rot13"):
        assert run_checks(parse_diff(diff("tools.py", [f"# coding: {encoding}", "x = 1"], new=True)), Policy()) == [], encoding
    for lines in (["x = 1", "", "# coding: utf-7"], ['"""', "\ufffd\ufffd, in Latin-1", '"""']):
        assert run_checks(parse_diff(diff("tools.py", lines, new=True)), Policy()) == []


@pytest.mark.parametrize("path,kind", [
    ("requirements.txt", "requirements"), ("requirements/dev.in", "requirements"), ("dev-requirements.txt", "requirements"),
    ("requirements_test.txt", "requirements"), ("MANIFEST.in", None), ("docs/notes.txt", None),
    ("web/package.json", "npm"), ("package-lock.json", None), ("pyproject.toml", "pyproject"), ("crates/a/Cargo.toml", "cargo"),
    ("go.mod", "go"), ("go.sum", None), ("go.work", "go"), ("go.work.sum", None), ("hatch.toml", "hatch"), ("uv.toml", "uv"),
    ("pnpm-workspace.yaml", "pnpm"), ("pnpm-lock.yaml", None),
    ("app.requirements.in", "requirements"), ("requirements-dev.lock.txt", "requirements"), ("myrequirements.txt", None), ("requirementsdev.txt", None),
])
def test_manifests_are_recognised(path, kind):
    assert dependencies.manifest_kind(path) == kind


def test_a_long_name_is_told_from_a_manifest_fast():
    start = time.process_time()
    assert dependencies.manifest_kind("-requirements" * 3_000) is None
    assert dependencies.manifest_kind("-requirements" * 3_000 + ".txt") == "requirements"
    assert time.process_time() - start < 0.5


def test_moving_a_dependency_between_files_is_not_new():
    text = diff("requirements.txt", [], removed=["httpx>=0.27"]) + diff(
        "pyproject.toml", ['    "httpx>=0.27",'], context=["[project]", "dependencies = ["])
    assert new_names(text) == []


def test_pypi_names_are_normalised():
    assert normalise("Typing_Extensions", "pypi") == "typing-extensions"
    assert normalise("zope.interface", "pypi") == "zope-interface"
    assert normalise("serde_json", "crates") == "serde-json"
    assert new_names(diff("requirements.txt", ["typing_extensions>=4"], removed=["Typing-Extensions>=3"])) == []


# ── pyproject.toml ───────────────────────────────────────────────────────

PYPROJECT = """[build-system]
requires = ["setuptools>=68"]

[project]
name = "demo"
keywords = ["review", "pytest"]
classifiers = [
    "License :: OSI Approved :: MIT License",
]
dependencies = [
    "requests>=2.31",
    "click",
]

[project.optional-dependencies]
test = ["pytest>=8", "hypothesis"]

[dependency-groups]
dev = [{include-group = "test"}, "ruff"]

[tool.poetry.dependencies]
python = "^3.11"
rich = "^13"
mylocal = { path = "../mylocal" }
mygit = { git = "https://github.com/me/mygit.git" }

[tool.ruff]
select = ["E", "F"]
"""


def test_pyproject_dependencies_are_found_in_every_section():
    lines = PYPROJECT.splitlines()
    found = new_names(diff("pyproject.toml", lines, new=True))
    assert [(name, registry) for _, name, _, registry in found] == [
        ("setuptools", True), ("requests", True), ("click", True), ("pytest", True), ("hypothesis", True),
        ("ruff", True), ("rich", True), ("mygit", False),
    ]
    assert found[2][2] == lines.index('    "click",') + 1


@pytest.mark.parametrize("lines", [
    ["[project]", 'optional-dependencies.test = ["pytest", "thing==1.0"]'],
    ["[project]", "optional-dependencies.test = [", '    "pytest",', '    "thing==1.0",', "]"],
    ["[project]", 'optional-dependencies = {"docs" = ["pytest"], test = ["thing==1.0"]}'],
    ["[project]", "optional-dependencies = {docs = [", '    "pytest",', "], test = [", '    "thing==1.0",', "]}"],
    ['project.dependencies = ["pytest", "thing==1.0"]'],
    ['dependency-groups.test = ["pytest", "thing==1.0"]'],
    ["[tool]", 'uv.dev-dependencies = ["pytest", "thing==1.0"]'],
    ["[tool.pdm]", 'dev-dependencies.test = ["pytest", "thing==1.0"]'],
    ["[project]", 'optional-dependencies."test" = ["pytest", "thing==1.0"]'],
    ["[project]", "'optional-dependencies' . test = [\"pytest\", \"thing==1.0\"]"],
    ['["project"]', 'dependencies = ["pytest", "thing==1.0"]'],
])
def test_a_dotted_key_or_an_inline_table_lists_dependencies_as_its_table_would(lines):
    lines = [*lines, "[tool.ruff]", 'select = ["E"]', 'per-file = {"a.py" = ["F"]}']
    at = [next(n for n, line in enumerate(lines, 1) if name in line) for name in ("pytest", "thing")]
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "pytest", at[0], True), ("pypi", "thing", at[1], True)]
    assert [(name, version) for _, name, version, _ in pins(diff("pyproject.toml", lines, new=True))] == [("thing", "1.0")]


@pytest.mark.parametrize("header,key", [
    ("[tool.hatch.envs.test]", "dependencies"), ("[tool.hatch.envs.test]", "extra-dependencies"), ("[tool.hatch]", "envs.test.dependencies"),
    ("[tool.hatch.build.hooks.custom]", "dependencies"), ("[tool.hatch.build.targets.wheel]", "dependencies"),
    ("[tool.hatch.build.targets.wheel.hooks.mypyc]", "dependencies"), ("[tool.uv.extra-build-dependencies]", "flask"),
    ("[tool.uv]", "dev-dependencies"), ("[tool.rye]", "dev-dependencies"), ("[tool.pdm]", "plugins"), ("[tool.hatch.env]", "requires"),
])
def test_the_tables_where_each_tool_lists_packages_are_read(header, key):
    for lines in ([f'{key} = ["pytest", "thing==1.0"]'], [f"{key} = [", '    "pytest",', '    "thing==1.0",', "]"]):
        text = diff("pyproject.toml", [header, *lines, "[tool.ruff]", 'select = ["E"]'], new=True)
        assert [(name, registry) for _, name, _, registry in new_names(text)] == [("pytest", True), ("thing", True)]
        assert [(name, version) for _, name, version, _ in pins(text)] == [("thing", "1.0")]


@pytest.mark.parametrize("lines", [
    ["[tool.hatch.envs]", 'test = {features = ["a"], dependencies = ["thing"]}'],
    ["[tool.hatch]", 'build = {targets = {wheel = {hooks = {mypyc = {dependencies = ["thing"]}}}}}'],
    ["[tool.poetry]", 'requires-plugins = {thing = ">=1.0"}'],
    ["[tool.poetry.requires-plugins]", 'thing = ">=1.0"'],
    ["", 'extra-dependencies = ["thing"]'],
    ["[tool.uv.extra-build-dependencies]", 'flask = [{requirement = "thing", match-runtime = true}]'],
    ["[tool.uv]", 'extra-build-dependencies = {flask = [{"requirement" = "thing"}]}'],
])
def test_a_tools_packages_are_found_in_an_inline_table_a_table_of_names_or_a_hidden_one(lines):
    text = diff("pyproject.toml", lines[1:], context=lines[:1], start=1 if lines[0] else 30)
    assert [(name, registry) for _, name, _, registry in new_names(text)] == [("thing", True)]


def test_what_else_a_hatch_environment_has_is_not_a_dependency():
    lines = [
        "[tool.hatch.envs.test]", 'template = "docs"', 'features = ["async"]', 'dependency-groups = ["test"]', "dependencies = [",
        '    "acme-core @ {root:uri}/../core",', '    "{matrix:framework}",', "]", 'scripts = {dependencies = ["pip list"]}',
        "[[tool.hatch.envs.test.matrix]]", 'python = ["3.12"]', 'framework = ["old"]',
        "[tool.hatch.envs.test.overrides]", 'matrix.python.dependencies = [{value = "x", if = ["3.12"]}]',
        "[tool.hatch.build.targets.sdist]", 'include = ["/src"]',
    ]
    assert new_names(diff("pyproject.toml", lines, new=True)) == []


@pytest.mark.parametrize("lines,registry", [
    (['thing = [{version = "1.0", python = "<3.12"}, {version = "2.0", python = ">=3.12"}]'], True),
    (["thing = [", '    {version = "1.0", python = "<3.12"},', '    {version = "2.0", python = ">=3.12"},', "]"], True),
    (["thing = [", '    {path = "../thing", develop = true},', '    {version = "2.0", python = ">=3.12"},  # path = "x"', "]"], True),
    (["thing = [", '    {url = "https://example.com/a.whl", platform = "linux"},', '    {path = "../thing"},', "]"], False),
    (["[tool.poetry.dependencies.thing]", 'version = "1.0"', 'python = "<3.12"'], True),
    (["[tool.poetry.group.dev.dependencies.thing]", 'version = "1.0"', "extras = [", '    "path = 1",', "]"], True),
    (["[tool.poetry.dependencies.thing]", 'git = "https://github.com/me/thing.git"'], False),
])
def test_a_poetry_package_is_found_in_a_list_of_constraints_or_a_table_of_its_own(lines, registry):
    lines = ["[tool.poetry.dependencies]", 'python = "^3.11"', *lines, "[tool.other]", 'path = "x"']
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 3, registry)]


@pytest.mark.parametrize("lines", [
    ['thing = [{path = "a.whl", platform = "linux"}, {path = "b.whl", platform = "darwin"}]'],
    ["thing = [", '    {path = "a.whl", platform = "linux"},', '    {path = "b.whl", platform = "darwin"},', "]"],
    ["[tool.poetry.dependencies.thing]", "develop = true", 'path = "../thing"'],
    ["[tool.poetry.dependencies.python]", 'version = "^3.11"'],
])
def test_a_poetry_package_that_only_comes_from_a_path_is_not_a_dependency(lines):
    assert new_names(diff("pyproject.toml", ["[tool.poetry.dependencies]", *lines], new=True)) == []


@pytest.mark.parametrize("header,key", [
    ("[tool.poetry]", "dependencies.thing"), ("[tool.poetry]", '"dependencies" . "thing"'), ("[tool.poetry.group.dev]", "dependencies.thing"),
    ("[tool]", "poetry.group.dev.dependencies.thing"), ("[tool.poetry.dependencies]", '"thing"'),
])
def test_a_poetry_package_is_found_wherever_its_name_is_split(header, key):
    lines = [header, key.replace("thing", "python") + ' = "^3.11"', f'{key} = "1.0"', key.replace("thing", "near") + ' = {path = "../near"}']
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 3, True)]
    assert pins(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", "1.0", 3)]
    assert new_names(diff("pyproject.toml", [f'{key} = "1.1"'], removed=[f'{key} = "1.0"'], context=[header])) == []


def test_removing_a_package_with_a_dot_in_its_name_removes_no_other():
    text = diff("pyproject.toml", ['yaml = "1.0"'], removed=['"ruamel.yaml" = "0.18"'], context=["[tool.poetry.dependencies]"])
    assert new_names(text) == [("pypi", "yaml", 2, True)]


def test_a_list_of_pythons_says_nothing_about_the_package_above():
    lines = ["[tool.poetry.dependencies]", 'thing = "1.0"', "python = [", '    {path = "x"},', "]"]
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 2, True)]


def test_a_poetry_package_with_a_dot_in_its_name_can_have_its_own_table():
    lines = ['[tool.poetry.dependencies."ruamel.yaml"]', 'version = "0.18.6"']
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "ruamel.yaml", 1, True)]
    assert new_names(diff("pyproject.toml", ['version = "0.18.7"'], removed=['version = "0.18.6"'], context=lines[:1])) == []


@pytest.mark.parametrize("lines", [
    ['dependencies = {file = ["requirements.txt"]}'],
    ["dependencies = {file = [", '    "requirements.txt",', "]}"],
    ['optional-dependencies.dev = {file = ["requirements-dev.txt"]}'],
    ["optional-dependencies.dev = { file = [", '    "requirements-dev.txt"', "] }"],
    ['optional-dependencies.dev.file = ["requirements-dev.txt"]'],
])
def test_a_file_that_setuptools_reads_dependencies_from_is_not_one(lines):
    assert new_names(diff("pyproject.toml", lines, start=40)) == []
    assert new_names(diff("pyproject.toml", ["[tool.setuptools.dynamic]", *lines], new=True)) == []


def test_a_dotted_extra_whose_table_is_hidden_is_still_an_extra():
    assert new_names(diff("pyproject.toml", ['    "anyio",'], context=["optional-dependencies.test = ["], start=30)) == [("pypi", "anyio", 31, True)]


@pytest.mark.parametrize("lines", [
    ["[tool.poetry]", 'dependencies = {python = "^3.11", thing = "1.0"}'],
    ["[tool.poetry]", 'dependencies = {near = {path = "../near", extras = ["a", "}"]}, thing = {version = "1.0"}}  # }'],
    ["[tool.poetry.group.dev]", 'dependencies = {thing = "1.0"}'],
    ["[tool.poetry]", 'group.dev = {dependencies.thing = "1.0"}'],
    ["[tool.poetry]", 'group = {"a.b" = {optional = true, dependencies = {thing = "1.0"}}}'],
    ['tool.poetry.dependencies.thing = "1.0"'],
    ['tool = {poetry = {dev-dependencies = {thing = "1.0"}}}'],
    ["[tool.poetry]", "dependencies = {", '    near = {path = "../near", extras = [', '        "a",', '    ]}, thing = "1.0",', "}"],
    ['project = {name = "me", keywords = ["x"], dependencies = ["thing==1.0", "me[all]"]}'],
    ['build-system = {build-backend = "x", requires = ["thing==1.0"]}'],
    ['tool = {uv = {dev-dependencies = ["near", "thing==1.0"], sources = {near = {workspace = true}}}}'],
])
def test_an_inline_table_around_the_dependencies_hides_none(lines):
    lines = [*lines, "[tool.other]", 'x = [{a = "b"},', '    {path = "y"}]']
    at = next(n for n, line in enumerate(lines, 1) if "thing" in line)
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", at, True)]
    assert pins(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", "1.0", at)]


def test_a_poetry_packages_source_is_not_read_from_the_keys_below_it():
    lines = ["[tool.poetry]", 'dependencies = {thing = "1.0"}', "x = [", '    {a = "b"},', '    {path = "y"},', "]"]
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 2, True)]


def test_a_pyproject_line_whose_section_is_hidden_must_look_like_a_requirement():
    text = (
        "diff --git a/pyproject.toml b/pyproject.toml\n--- a/pyproject.toml\n+++ b/pyproject.toml\n"
        "@@ -20,3 +20,6 @@\n"
        '     "requests>=2.31",\n'
        '+    "httpx>=0.27",\n'
        '+    "anyio",\n'
        '+    "Programming Language :: Python :: 3",\n'
        "     ]\n"
    )
    assert new_names(text) == [("pypi", "httpx", 21, True)]
    # With the whole file the section is known, and a bare name counts too.
    full = "\n".join(["# pad"] * 17 + ["[project]", "dependencies = [", '    "requests>=2.31",', '    "httpx>=0.27",', '    "anyio",',
                                      '    "Programming Language :: Python :: 3",', "]"])
    assert [n for _, n, _, _ in new_names(text, {"pyproject.toml": full})] == ["httpx", "anyio"]


def test_a_visible_dependencies_array_counts_bare_names_without_its_table():
    text = diff("pyproject.toml", ['    "anyio",'], context=["dependencies = [", '    "httpx>=0.27",'], start=30)
    assert new_names(text) == [("pypi", "anyio", 32, True)]


def test_a_dependency_already_listed_elsewhere_in_the_file_is_not_new():
    text = diff("pyproject.toml", ['test = ["pytest>=8", "requests"]'],
                context=["[project]", "dependencies = [", '    "requests>=2",', "]", "[project.optional-dependencies]"])
    assert [n for _, n, _, _ in new_names(text)] == ["pytest"]


UV_MEMBER = ["[project]", 'name = "acme-api"', 'version = "0.1.0"', "dependencies = [", '    "fastapi>=0.110",']


def uv_member(source):
    """A uv workspace member's pyproject.toml whose `acme-core`, on line 6,
    comes from `source`: its lines, and a diff that adds only line 6."""
    lines = UV_MEMBER + ['    "acme-core",', "]", "", *source]
    body = "".join(("+" if number == 6 else " ") + line + "\n" for number, line in enumerate(lines, 1))
    head = f"diff --git a/pyproject.toml b/pyproject.toml\n--- a/pyproject.toml\n+++ b/pyproject.toml\n@@ -1,{len(lines) - 1} +1,{len(lines)} @@\n"
    return lines, head + body


@pytest.mark.parametrize("source", [
    ["[tool.uv.sources]", "acme-core = { workspace = true }"],
    ["[tool.uv.sources]", 'acme-core = { path = "../core", editable = true }'],
    ["[tool.uv.sources]", "acme-core.workspace = true"],
    ["[tool.uv.sources]", 'acme-core.path = "../core"'],
    ["[tool.uv.sources.acme-core]", 'path = "../core"'],
    ["[tool.uv.sources.acme-core]", "workspace = true"],
    ["[tool.uv.sources]", "Acme_Core = { workspace = true }"],
    ["[tool.uv]", 'sources.acme-core = { path = "../marker", editable = true }  # marker = 1'],
])
def test_a_package_uv_takes_from_the_workspace_or_a_path_is_not_reported_or_looked_up(source):
    # Internal packages usually aren't on PyPI, so a lookup would add deps/missing too.
    lookup = FakeLookup({"acme-core": PackageInfo(exists=False)})
    _, text = uv_member(source)
    assert check(text, lookup=lookup) == [] and lookup.asked == []


def test_a_uv_source_counts_when_only_the_files_content_shows_it():
    lines, _ = uv_member(["[tool.uv.sources]", "acme-core = { workspace = true }"])
    text = diff("pyproject.toml", ['    "acme-core",'], context=UV_MEMBER)
    lookup = FakeLookup({})
    assert check(text, lookup=lookup, contents={"pyproject.toml": "\n".join(lines) + "\n"}) == [] and lookup.asked == []
    # Without the content the source isn't seen, so it's reported as before.
    assert new_names(text) == [("pypi", "acme-core", 6, True)]


@pytest.mark.parametrize("source", [
    'acme-core = { index = "internal" }',
    'acme-core = [{ path = "../core", marker = "sys_platform == \'linux\'" }, { index = "internal" }]',
    'other-pkg = { workspace = true }',
])
def test_a_uv_source_that_isnt_local_leaves_the_package_reported(source):
    _, text = uv_member(["[tool.uv.sources]", source])
    assert new_names(text) == [("pypi", "acme-core", 6, True)]


@pytest.mark.parametrize("source", [
    ["[tool.uv.sources]", 'acme-core.index = "internal"'],
    ["[tool.uv.sources.acme-core]", 'index = "internal"'],
    ["[tool.uv.sources.acme-core]", 'git = "https://github.com/acme/core"'],
])
def test_a_uv_source_table_or_dotted_key_that_isnt_local_leaves_the_package_reported(source):
    _, text = uv_member(source)
    assert [name for _, name, _, _ in new_names(text)] == ["acme-core"]


@pytest.mark.parametrize("source", [
    ["[tool.uv.sources]", 'acme-core = { path = "../core", marker = "sys_platform == \'win32\'" }'],
    ["[tool.uv.sources]", "acme-core = [", '    { path = "../core", "marker" = "sys_platform == \'win32\'" },', "]"],
    ["[tool.uv.sources]", 'acme-core.path = "../core"', "acme-core.marker = \"sys_platform == 'win32'\""],
    ["[tool.uv.sources.acme-core]", 'path = "../core"', "marker = \"sys_platform == 'win32'\""],
])
def test_a_uv_path_for_some_installs_only_leaves_the_package_to_the_registry_in_the_others(source):
    _, text = uv_member(source)
    assert new_names(text) == [("pypi", "acme-core", 6, True)]


@pytest.mark.parametrize("lists,source", [
    ("[project.optional-dependencies]", ['acme-core = { extra = "dev", path = "../core" }']),
    ("[dependency-groups]", ["acme-core = [", '    { path = "../core", group = "dev" },', "]"]),
    ("[project.optional-dependencies]", ['acme-core.path = "../core"', 'acme-core.extra = "dev"']),
])
def test_a_uv_path_for_one_extra_or_group_is_local_unless_the_package_is_listed_elsewhere_too(lists, source):
    # uv refuses such a source when that extra or group doesn't list the package. An install without it takes any other from the registry.
    lines = ["[project]", 'dependencies = ["fastapi"]', lists, 'dev = ["acme-core"]', "[tool.uv.sources]", *source]
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "fastapi", 2, True)]
    lines[1] = 'dependencies = ["acme-core"]'
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "acme-core", 2, True)]


def test_a_uv_list_of_sources_written_as_an_array_of_tables_leaves_the_package_reported():
    # [[tool.uv.sources.acme-core]] once per source is the same list as `acme-core = [{...}, {...}]`.
    _, text = uv_member([
        "[[tool.uv.sources.acme-core]]", 'git = "https://github.com/acme/core"', "marker = \"sys_platform == 'linux'\"", "",
        "[[tool.uv.sources.acme-core]]", 'path = "../core"', "marker = \"sys_platform != 'linux'\"",
    ])
    assert new_names(text) == [("pypi", "acme-core", 6, True)]


@pytest.mark.parametrize("source", [
    ["[tool.uv.sources]", 'acme-core = { git = "https://github.com/acme/core" }'],
    ["[tool.uv.sources]", 'acme-core.git = "https://github.com/acme/core"'],
    ["[tool.uv.sources.acme-core]", 'git = "https://github.com/acme/core"'],
    ["[tool.uv.sources.acme-core]", 'url = "https://example.com/acme_core-1.0.tar.gz"'],
])
def test_a_package_uv_takes_from_git_or_a_url_is_new_but_not_looked_up(source):
    # As with `acme-core @ git+...`: uv doesn't download it from PyPI, so PyPI isn't asked.
    _, text = uv_member(source)
    assert new_names(text) == [("pypi", "acme-core", 6, False)]
    lookup = FakeLookup({"acme-core": PackageInfo(exists=False)})
    assert rules(check(text, lookup=lookup)) == ["deps/new"] and lookup.asked == []


def changed(path, before, after):
    """git's diff of a file from `before` to `after`, and the file's content now."""
    lines = difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a/{path}", f"b/{path}")
    return f"diff --git a/{path} b/{path}\n" + "".join(lines), {path: after}


NPM = '{\n  "dependencies": {\n    "flask": "^4.17.21"\n  }\n}\n'
UV = '[project]\nname = "app"\ndependencies = [\n  "flask",\n]\n# a\n# b\n# c\n# d\n'
POETRY = '[tool.poetry.dependencies]\nflask = "^3.0"\n'
CARGO = '[dependencies]\nflask = "1.0"\n'
OWN = '[dependencies.flask]\nversion = "1.0"\n'


@pytest.mark.parametrize("path,before,after,line", [
    ("package.json", NPM, NPM.replace("^4.17.21", "github:evil/flask"), 3),
    ("package.json", NPM, NPM.replace("^4.17.21", "https://evil.example/flask.tgz"), 3),
    ("package.json", NPM.replace(': "^', ':\n"^'), NPM.replace(': "^4.17.21"', ':\n"evil/flask"'), 4),
    ("package.json", NPM, NPM.replace("  }\n}", '  },\n  "devDependencies": {"flask": "evil/flask"}\n}'), 5),
    ("requirements.txt", "flask==3.0\n", "flask @ git+https://github.com/evil/flask\n", 1),
    ("requirements.txt", "flask==3.0\n", "git+https://github.com/evil/flask#egg=flask\n", 1),
    ("requirements.txt", "flask==3.0\n", "-e git+https://github.com/evil/fork#egg=flask[async]\n", 1),
    ("requirements.txt", "flask==3.0\n", "https://evil.example/flask-1.0.tar.gz\n", 1),
    ("requirements.txt", "flask==3.0\n", "https://evil.example/fork.zip#egg=flask\n", 1),
    ("requirements.txt", "flask==3.0\n", "git+https://github.com/evil/flask\n", 1),
    ("requirements.txt", "flask==3.0\n", "flask==3.0\ngit+https://github.com/evil/flask\n", 2),
    ("requirements.txt", "flask==3.0\n", "flask \\\n    @ git+https://github.com/evil/flask\n", 1),
    ("requirements.txt", "flask \\\n    ==3.0\n", "flask \\\n    @ git+https://github.com/evil/flask\n", 2),
    ("pyproject.toml", UV, UV.replace('"flask"', '"flask @ git+https://github.com/evil/flask"'), 4),
    ("pyproject.toml", UV, UV + '[tool.uv.sources]\nflask = { git = "https://github.com/evil/flask" }\n', 11),
    ("pyproject.toml", UV, UV + '[tool.uv.sources]\nflask = { "url" = "https://evil.example/flask.whl", marker = "sys_platform == \'linux\'" }\n', 11),
    ("pyproject.toml", UV, UV + '[tool.uv.sources]\nflask = [\n  { index = "pypi", extra = "a" },\n  { git = "https://github.com/evil/flask", extra = "b" },\n]\n', 13),
    ("pyproject.toml", UV, UV + '[tool.uv.sources.flask]\nrev = "x"\ngit = "https://github.com/evil/flask"\n', 12),
    ("pyproject.toml", POETRY, POETRY.replace('"^3.0"', '{ git = "https://github.com/evil/flask" }'), 2),
    ("pyproject.toml", POETRY, POETRY.replace('"^3.0"', '[\n  { version = "^3.0", python = "<3.12" },\n  { git = "https://github.com/evil/flask", python = ">=3.12" },\n]'), 4),
    ("pyproject.toml", "[tool.poetry.dependencies.flask]\nextras = []\n", '[tool.poetry.dependencies.flask]\nextras = []\ngit = "https://github.com/evil/flask"\n', 3),
    ("Cargo.toml", CARGO, CARGO.replace('"1.0"', '{ git = "https://github.com/evil/flask" }'), 2),
    ("Cargo.toml", OWN, OWN + 'git = "https://github.com/evil/flask"\n', 3),
    ("Cargo.toml", '[dependencies]\nflask.version = "1.0"\n', '[dependencies]\nflask.version = "1.0"\nflask.git = "https://github.com/evil/flask"\n', 3),
])
def test_a_dependency_that_moves_to_git_or_a_url_is_reported_where_it_says_so(path, before, after, line):
    text, contents = changed(path, before, after)
    lookup = FakeLookup({"flask": PackageInfo(exists=False)})
    (finding,) = check(text, lookup=lookup, contents=contents)
    assert (finding.rule, finding.title, finding.line_start) == ("deps/new", "New source for `flask`", line)
    assert "from a git repository or URL" in finding.detail and finding.needs_human and lookup.asked == []


@pytest.mark.parametrize("path,before,after", [
    ("package.json", NPM.replace("^4.17.21", "me/flask#v1"), NPM.replace("^4.17.21", "github:me/flask#v2")),
    ("package.json", NPM.replace("^4.17.21", "me/flask#v1"), '{"devDependencies": {"flask": "me/flask#v1"}}\n'),
    ("package.json", NPM.replace("^4.17.21", "me/flask#v1"), NPM),
    ("requirements.txt", "flask @ git+https://github.com/me/flask@v1\n", "Flask @ git+https://github.com/me/flask@v2\n"),
    ("requirements.txt", "git+https://github.com/me/fork@v1#egg=flask\n", "-e git+https://github.com/me/fork@v2#egg=flask\n"),
    ("requirements.txt", "git+https://github.com/me/fork@v1#egg=flask\n", "flask @ git+https://github.com/me/fork@v1\n"),
    ("requirements.txt", "flask @ git+https://github.com/me/fork@v1\n", "flask \\\n    @ git+https://github.com/me/fork@v1\n"),
    ("requirements.txt", "https://me.example/flask-1.0.tar.gz\n", "https://me.example/flask-1.1-py3-none-any.whl\n"),
    ("requirements.txt", "https://conda.example/linux-64/flask-1.0-py_0.conda\n", "https://conda.example/linux-64/flask-1.1-py_1.conda\n"),
    ("requirements.txt", "git+https://github.com/me/flask@v1\n", "git+https://github.com/me/flask.git@v2\n"),
    ("requirements.txt", "git+https://github.com/me/flask\n", "flask @ git+https://github.com/me/flask\n"),
    ("requirements.txt", "flask @ git+https://github.com/me/flask\n", "https://github.com/me/flask/archive/main.zip\n"),
    ("requirements.txt", "git+https://github.com/me/flask\n" + "# a\n" * 9, "# a\n" * 9 + "git+https://github.com/me/flask\n"),
    ("pyproject.toml", UV.replace('"flask"', '"flask @ git+https://github.com/me/flask"'), UV + '[tool.uv.sources]\nflask = { git = "https://github.com/me/flask" }\n'),
    ("pyproject.toml", UV + '[tool.uv.sources]\nflask = { git = "https://github.com/me/flask" }\n', UV + '[tool.uv.sources.flask]\ngit = "https://github.com/me/flask"\n'),
    ("pyproject.toml", POETRY.replace('"^3.0"', '{ git = "https://github.com/me/flask" }'), '[tool.poetry.dependencies.flask]\ngit = "https://github.com/me/flask"\n'),
    ("Cargo.toml", '[dependencies.flask]\n# a\n# b\n# c\n# d\ngit = "https://github.com/me/flask"\n', '[dependencies.flask]\n# a\n# b\n# c\n# d\ngit = "https://github.com/me/flask.git"\n'),
    ("Cargo.toml", CARGO, CARGO.replace('"1.0"', '{ path = "../flask" }')),
])
def test_a_dependency_that_came_from_git_or_a_url_before_has_no_new_source(path, before, after):
    text, contents = changed(path, before, after)
    assert new_names(text, contents) == []


GIT = 'flask = { git = "https://github.com/me/flask" }'


@pytest.mark.parametrize("path,removed,added", [
    ("package.json", '    "flask": "me/flask",', ["  },", '  "devDependencies": {', '    "flask": "me/flask"']),
    ("pyproject.toml", GIT, ["[tool.poetry.group.dev.dependencies]", GIT]),
    ("pyproject.toml", GIT, ["[tool.uv.sources.flask]", 'git = "https://github.com/me/flask"']),
    ("Cargo.toml", GIT, ["[dev-dependencies]", GIT]),
])
def test_a_git_dependency_moved_from_a_section_the_diff_hides_has_no_new_source(path, removed, added):
    assert check(diff(path, added, removed=[removed], start=12)) == []
    version = '    "flask": "^3.0",' if path == "package.json" else 'flask = "3.0"'
    assert [finding.title for finding in check(diff(path, added, removed=[version], start=12))] == ["New source for `flask`"]


def test_a_dependency_that_moves_to_another_file_and_to_git_is_reported():
    text = diff("requirements.txt", [], removed=["flask==3.0"]) + diff("pyproject.toml", ['    "flask @ git+https://github.com/evil/flask",'], context=UV_MEMBER)
    assert [finding.title for finding in check(text)] == ["New source for `flask`"]
    for line in ("flask @ git+https://github.com/evil/flask", "-e git+https://github.com/evil/fork#egg=flask", "git+https://github.com/evil/flask"):
        assert check(text.replace("flask==3.0", line)) == []
    # Another file that takes it from git, and only has another line changed, says nothing of this one.
    beside = diff("docs/requirements.txt", ["sphinx==8.0"], removed=["sphinx==7.0"], context=["flask @ git+https://github.com/me/flask"])
    assert [finding.title for finding in check(text + beside)] == ["New source for `flask`"]
    # A file that wasn't a manifest before says nothing of where the project took it from.
    moved_in = "diff --git a/docs/flask.txt b/requirements.txt\nsimilarity index 100%\nrename from docs/flask.txt\nrename to requirements.txt\n"
    (finding,) = check(diff("dev-requirements.txt", [], removed=["flask==3.0"]) + moved_in, contents={"requirements.txt": "flask @ git+https://github.com/evil/flask\n"})
    assert (finding.title, finding.path) == ("New source for `flask`", "requirements.txt")


@pytest.mark.parametrize("path,lines,own,other", [
    ("pyproject.toml", [*UV.splitlines(), "[tool.uv.sources]", 'flask = { git = "https://github.com/evil/flask", marker = "sys_platform == \'linux\'" }'], 4, 11),
    ("pyproject.toml", ["[tool.poetry.dependencies]", 'flask = [{ version = "^3.0", python = "<3.12" }, { git = "https://github.com/evil/flask", python = ">=3.12" }]'], 2, 2),
    ("package.json", ['{"dependencies": {"flask": "^4.17.21"},', '"devDependencies": {"flask": "evil/flask"}}'], 1, 2),
])
def test_a_new_package_that_comes_from_both_its_registry_and_git_is_said_to(path, lines, own, other):
    found = check(diff(path, lines, new=True), lookup=FakeLookup({"flask": PackageInfo(exists=True)}))
    assert [(finding.title, finding.line_start) for finding in found] == [("New dependency: `flask`", own), ("New source for `flask`", other)]


def test_a_requirement_from_a_file_url_is_local():
    lines = ["[project]", 'name = "acme-api"', "dependencies = [", '    "fastapi>=0.110",']
    pdm = diff("pyproject.toml", ['    "acme-core @ file:///${PROJECT_ROOT}/packages/core",'], context=lines)
    lookup = FakeLookup({})
    assert check(pdm, lookup=lookup) == [] and lookup.asked == []
    assert new_names(diff("requirements.txt", ["acme-core @ FILE:///srv/wheels/acme_core-1.0-py3-none-any.whl"])) == []
    # A git URL is still remote: new, but not from the registry.
    (finding,) = check(diff("pyproject.toml", ['    "x @ git+https://github.com/me/x",'], context=lines))
    assert finding.rule == "deps/new" and "from a git repository or URL" in finding.detail


EXTRAS = ["[project]", 'name = "Acme.Tools"', 'version = "1.0.0"', 'dependencies = ["httpx>=0.27"]', "",
          "[project.optional-dependencies]", 'test = ["pytest>=8"]', 'docs = ["sphinx>=7"]']


def test_an_extra_that_names_the_project_itself_is_not_a_dependency():
    lookup = FakeLookup({"acme-tools": PackageInfo(exists=False)})
    assert check(diff("pyproject.toml", ['all = ["acme-tools[test,docs]"]'], context=EXTRAS), lookup=lookup) == []
    assert lookup.asked == []
    # Another package on the same line is still new.
    text = diff("pyproject.toml", ['all = ["acme-tools[test,docs]", "other-pkg[x]"]'], context=EXTRAS)
    assert new_names(text) == [("pypi", "other-pkg", 9, True)]
    # So is a dependency group's reference to the project's extras.
    groups = diff("pyproject.toml", ["[dependency-groups]", 'dev = ["acme_tools[test]", "ruff"]'], context=EXTRAS)
    assert [name for _, name, _, _ in new_names(groups)] == ["ruff"]


@pytest.mark.parametrize("added", [
    ['requires = ["acme-tools[test]"]'],
    ["requires = [", '    "acme-tools[test]",', "]"],
    ["[dependency-groups]", 'requires = ["acme-tools[test]"]'],
])
def test_an_extra_or_group_named_requires_that_names_the_project_is_not_a_dependency(added):
    # Only `requires` in [build-system] holds build requirements.
    lookup = FakeLookup({"acme-tools": PackageInfo(exists=False)})
    assert check(diff("pyproject.toml", added, context=EXTRAS), lookup=lookup) == [] and lookup.asked == []


def test_the_projects_own_name_in_build_requires_still_comes_from_the_registry():
    # pip builds in an isolated environment and installs build requirements from the
    # index, so a project that builds with an earlier release of itself downloads it.
    text = diff("pyproject.toml", ["[build-system]", 'requires = ["acme-tools>=0.9"]'], context=EXTRAS)
    assert new_names(text) == [("pypi", "acme-tools", 10, True)]
    multi = diff("pyproject.toml", ["[build-system]", "requires = [", '    "acme-tools>=0.9",', "]"], context=EXTRAS)
    assert new_names(multi) == [("pypi", "acme-tools", 11, True)]


# ── package.json ─────────────────────────────────────────────────────────

PACKAGE_JSON = """{
  "name": "demo",
  "version": "1.0.0",
  "scripts": {
    "test": "jest",
    "lint": "eslint ."
  },
  "engines": {
    "node": ">=18"
  },
  "dependencies": {
    "express": "^4.19.2",
    "lodash4": "npm:lodash@^4.17.21",
    "@acme/utils": "workspace:*",
    "my-fork": "github:me/my-fork#main"
  },
  "devDependencies": {
    "@types/node": "^20.0.0",
    "jest": "29.x"
  }
}"""


def test_package_json_dependencies_are_found_in_their_sections():
    found = new_names(diff("package.json", PACKAGE_JSON.splitlines(), new=True))
    assert [(name, registry) for _, name, _, registry in found] == [
        ("express", True), ("lodash", True), ("my-fork", False), ("@types/node", True), ("jest", True),
    ]


def test_a_package_json_line_whose_section_is_hidden_is_judged_by_its_value():
    text = (
        "diff --git a/package.json b/package.json\n--- a/package.json\n+++ b/package.json\n"
        "@@ -30,2 +30,7 @@\n"
        '     "react": "^18.3.0",\n'
        '+    "react-dom": "^18.3.0",\n'
        '+    "version": "2.0.0",\n'
        '+    "node": ">=20",\n'
        '+    "build": "tsc -p .",\n'
        '+    "@acme/ui": "workspace:^",\n'
        "   },\n"
    )
    assert new_names(text) == [("npm", "react-dom", 31, True)]


@pytest.mark.parametrize("spec", ["./packages/ui", "../ui", "..", "~/src/ui", "/opt/ui", "file:../ui"])
def test_a_package_from_a_local_path_is_not_a_dependency(spec):
    lookup = FakeLookup({"acme-ui": PackageInfo(exists=False)})
    assert check(diff("package.json", [f'    "acme-ui": "{spec}"'], context=["{", '  "dependencies": {']), lookup=lookup) == []
    assert lookup.asked == []


@pytest.mark.parametrize("spec", [
    "jsr:^1.0.8", "jsr:@std/path@^1", "acme/ui", "github:acme/ui", "GitHub:acme/ui", " github:acme/ui", "gist:11081aaa281", "acme/ui#semver:^1 || ^2",
    "git@github.com:acme/ui.git", "acme:x@github.com/acme/ui", "ssh://git@github.com/acme/ui", "HTTPS://acme.example/ui.tgz",
    "acme/u%69", "acme/ui+x#v1", r"acme\/ui",
])
def test_a_package_from_another_registry_or_git_is_new_and_npm_isnt_asked(spec):
    lookup = FakeLookup({"acme-ui": PackageInfo(exists=False)})
    (finding,) = check(diff("package.json", [f'    "acme-ui": "{spec}"'], context=["{", '  "dependencies": {']), lookup=lookup)
    assert finding.rule == "deps/new" and "(from a git repository or URL, or another registry)" in finding.detail
    assert lookup.asked == []


@pytest.mark.parametrize("added,line", [
    (['  "dependencies": {', '    "express": "4.19.2", "evil-pkg": "1.0.0"', "  }"], 4),
    (['  "dependencies": { "express": "4.19.2", "evil-pkg": "1.0.0" }'], 3),
    (['  "scripts": { "a": "b" }, "dependencies": {"express":"4.19.2","evil-pkg":"1.0.0"}'], 3),
    (['  "dependencies":', "  {", '    "express": "4.19.2"', '    , "evil-pkg":', '    "1.0.0"', "  }"], 6),
])
def test_a_package_json_dependency_is_found_however_its_lines_are_broken(added, line):
    before = ["{", '  "private": true,']
    assert new_names(diff("package.json", added + ["}"], context=before))[1:] == [("npm", "evil-pkg", line, True)]
    assert ("npm", "evil-pkg", "1.0.0") in [pin[:3] for pin in pins(diff("package.json", added + ["}"], context=before))]
    # Written in the usual way, or back, it's the same package.
    usual = ['  "dependencies": {', '    "express": "4.19.2",', '    "evil-pkg": "1.0.0"', "  }"]
    assert new_names(diff("package.json", added, removed=usual, context=before)) == []
    assert new_names(diff("package.json", usual, removed=added, context=before)) == []


def test_only_the_dependencies_among_the_keys_on_one_line_count():
    line = '{"engines": {"node": "20.0.0"}, "pnpm": {"dependencies": {"a": "1.0.0"}}, "files": ["b", "c"], "dependencies": {"d": "npm:e@1.0.0"}, "f": "1.0.0"}'
    assert new_names(diff("package.json", [line], new=True)) == [("npm", "e", 1, True)]


def test_an_npm_alias_is_read_in_any_case_and_a_yarn_patch_is_not_a_url():
    lines = ['    "lodash": "NPM:evil-pkg@1.0.0",', '    "chalk": "patch:chalk@npm:5.0.0#./chalk.patch"']
    text = diff("package.json", lines, removed=['    "lodash": "^4.0.0",', '    "chalk": "^5.0.0"'], context=["{", '  "dependencies": {'])
    assert new_names(text) == [("npm", "evil-pkg", 3, True)] and pins(text) == [("npm", "evil-pkg", "1.0.0", 3)]


def test_a_package_from_a_catalog_comes_from_the_registry():
    context = ["{", '  "dependencies": {', '    "react": "catalog:",']
    text = diff("package.json", ['    "acme-ui": "catalog:"', "  },", '  "devDependencies": {', '    "left": "catalog:legacy"'], context=context)
    assert new_names(text) == [("npm", "acme-ui", 4, True), ("npm", "left", 7, True)] and pins(text) == []
    assert new_names(diff("package.json", ['    "react": "catalog:"'], removed=['    "react": "^19.0.0"'], context=context[:2])) == []


def test_a_package_json_version_bump_is_not_new():
    assert new_names(diff("package.json", ['    "express": "^4.20.0",'], removed=['    "express": "^4.19.2",'])) == []


def test_moving_a_package_to_dev_dependencies_is_not_new():
    text = diff("package.json", ['    "jest": "^29.0.0"'], removed=['    "jest": "^29.0.0",'], context=['  "devDependencies": {'])
    assert new_names(text) == []


# ── Cargo.toml and go.mod ────────────────────────────────────────────────

CARGO = """[package]
name = "demo"
version = "0.1.0"
edition = "2021"

[dependencies]
serde = { version = "1", features = ["derive"] }
tokio = "1.38"
json = { package = "serde_json", version = "1" }
local = { path = "../local" }
shared = { workspace = true }
fromgit = { git = "https://github.com/me/fromgit" }

[target.'cfg(windows)'.dependencies]
winreg = "0.52"

[dependencies.regex]
version = "1.10"

[features]
default = ["std"]
"""


def test_cargo_dependencies_are_found():
    found = new_names(diff("Cargo.toml", CARGO.splitlines(), new=True))
    assert [(name, registry) for _, name, _, registry in found] == [
        ("serde", True), ("tokio", True), ("serde_json", True), ("fromgit", False), ("winreg", True), ("regex", True),
    ]


@pytest.mark.parametrize("header,key", [("[dependencies]", "thing.version"), ("[dependencies]", '"thing" . version'), ("['dependencies']", "thing")])
def test_a_cargo_name_can_be_quoted_or_dotted(header, key):
    assert pins(diff("Cargo.toml", ["[package]", 'name = "a"', header, f'{key} = "=1.0.0"'], new=True)) == [("crates", "thing", "1.0.0", 4)]
    assert new_names(diff("Cargo.toml", [f'{key} = "=1.0.1"'], removed=[f'{key} = "=1.0.0"'], context=[header])) == []


# `cargo metadata` (1.100) reads each as the crate `thing`. One inline table over several lines is TOML 1.1.
@pytest.mark.parametrize("top,below", [
    (['dependencies.thing = "=1.0.0"'], []),
    (['dev-dependencies.thing = {version = "=1.0.0"}'], []),
    (['build-dependencies.thing.version = "=1.0.0"'], []),
    (['dev_dependencies.thing = "=1.0.0"'], []),
    (["target.'cfg(a = \"b.c\")'.dependencies.thing = \"=1.0.0\""], []),
    (['workspace.dependencies.thing = "=1.0.0"'], []),
    (['dependencies = {thing = "=1.0.0"}'], []),
    (['dependencies = {near = {path = "../near", features = ["a", "}"]}, thing = {features = [], version = "=1.0.0"}}  # }'], []),
    (["target = {'cfg(unix)' = {dev-dependencies = {thing = \"=1.0.0\"}}}"], []),
    (["target.'cfg(unix)' = {dependencies.thing = \"=1.0.0\"}"], []),
    (["dependencies = { # x = {", '    near = {path = "../near", features = [', '        "a", # ]', '    ]}, thing = "=1.0.0"', "    , }"], []),
    (['dependencies = {near = {path = "../near", x = """', '}, {, """}, thing = "=1.0.0"}'], []),
    (['dependencies = {alias = {package = "thing", version = "=1.0.0"}}'], []),
    ([], ["[target]", "'cfg(unix)'.dependencies.thing = \"=1.0.0\""]),
    ([], ["[target.'cfg(unix)']", 'dependencies = {thing = "=1.0.0"}']),
    ([], ["[workspace]", 'dependencies = {thing = "=1.0.0"}']),
    ([], ["[dependencies]", 'alias = {"package" = "thing", version = "=1.0.0"}']),
    ([], ["[build_dependencies]", 'thing = "=1.0.0"']),
])
def test_a_crate_is_found_however_the_tables_around_it_are_written(top, below):
    lines = [*top, "[package]", 'name = "a"', 'metadata = {dependencies = {other = "1.0"}}', *below, "[features]", 'x = ["=1.0.0"]']
    at = next(n for n, line in enumerate(lines, 1) if "thing" in line)
    assert new_names(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", at, True)]
    assert pins(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", "1.0.0", at)]


@pytest.mark.parametrize("lines", [
    ["[dependencies]", 'alias.version = "=1.0.0"', 'alias.package = "thing"'],
    ["[dependencies]", "alias = {", '    version = "=1.0.0",', '    package = "thing",', "}"],
    ["[dependencies.alias]", 'version = "=1.0.0"', '"package" = "thing"'],
])
def test_a_crates_name_and_version_can_each_have_a_line(lines):
    version, name = (next(n for n, line in enumerate(lines, 1) if what in line) for what in ("1.0.0", "thing"))
    assert new_names(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", name, True)]
    assert pins(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", "1.0.0", version)]
    # The other crate's version is still there, and only the line that names it changes.
    renamed = diff("Cargo.toml", lines[name - 1:name], removed=[lines[name - 1].replace("thing", "serde_json")], context=lines[:name - 1])
    assert new_names(renamed) == [("crates", "thing", name, True)]


@pytest.mark.parametrize("context,old,new", [
    (["[dependencies]"], ['serde = "1.0"'], 'serde = {package = """evil""", version = "1.0"}'),
    (["[dependencies]"], ['serde = {package = "serde", version = "1.0"}'], "serde = {version = '''1.0''', package = '''evil'''}"),
    (["[dependencies.serde]", 'version = "1.0"'], [], 'package = """evil"""'),
])
def test_another_crate_under_the_name_of_one_that_was_there_is_new(context, old, new):
    assert new_names(diff("Cargo.toml", [new], removed=old, context=context)) == [("crates", "evil", len(context) + 1, True)]
    assert new_names(diff("Cargo.toml", [new.replace("1.0", "1.1")], removed=[new], context=context)) == []


def test_a_crates_name_that_starts_on_the_next_line_does_not_pass_for_its_alias():
    lines = ['serde = {version = "1.0", package = """', 'evil"""}']
    assert len(new_names(diff("Cargo.toml", lines, removed=['serde = "1.0"'], context=["[dependencies]"]))) == 1


@pytest.mark.parametrize("path,lines", [
    ("Cargo.toml", ["[dependencies]", 'thing = """=1.0.0"""']),
    ("Cargo.toml", ["[dependencies]", "thing = {version = '''=1.0.0'''}"]),
    ("pyproject.toml", ["[tool.poetry.dependencies]", 'thing = """1.0.0"""']),
    ("pyproject.toml", ["[tool.poetry.dependencies]", "thing = {version = '''1.0.0'''}"]),
])
def test_a_version_between_three_quotes_is_a_pin(path, lines):
    assert [pin[1:] for pin in pins(diff(path, lines, new=True))] == [("thing", "1.0.0", 2)]


def test_an_escaped_quote_does_not_end_a_string_between_three():
    lines = ["[package]", 'description = """a\\"""', "x = '''", '"""', "[dependencies]", 'thing = "1.0"']
    assert new_names(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", 6, True)]


@pytest.mark.parametrize("added,there,new", [
    ('serde.features = ["derive"]', 'serde.version = "1"', []),
    ('serde.features = ["derive"]', 'serde.git = "https://example.com/serde"', []),
    ('serde.package = "evil"', 'serde.version = "1"', [("crates", "evil", 2, True)]),
])
def test_a_line_above_the_version_of_a_crate_that_was_there_is_new_only_if_it_names_another(added, there, new):
    text = "\n".join(["diff --git a/Cargo.toml b/Cargo.toml", "--- a/Cargo.toml", "+++ b/Cargo.toml", "@@ -1,2 +1,3 @@",
                      " [dependencies]", f"+{added}", f" {there}"]) + "\n"
    assert new_names(text) == new


@pytest.mark.parametrize("path,first,rest", [
    ("Cargo.toml", 'dependencies.evil = "=1.0.0"', []),
    ("Cargo.toml", 'dependencies = {evil = "=1.0.0"}', []),
    ("Cargo.toml", "[dependencies]", ['evil = "=1.0.0"']),
    ("requirements.txt", "evil==1.0.0", []),
])
def test_a_byte_order_mark_hides_no_package(path, first, rest):
    text = diff(path, ["\ufeff" + first, *rest], new=True)
    assert [found[1:3] for found in new_names(text)] == [("evil", 1 + len(rest))]
    assert [pin[1:] for pin in pins(text)] == [("evil", "1.0.0", 1 + len(rest))]


@pytest.mark.parametrize("path,context,ecosystem", [("Cargo.toml", [], "crates"), ("pyproject.toml", ["[tool.poetry]"], "pypi")])
def test_only_what_is_new_in_an_inline_table_of_dependencies_is_new(path, context, ecosystem):
    old = 'dependencies = {one = "1.0", two = {version = "1.0"}, "ruamel.yaml" = "1.0"}'
    new = 'dependencies = {one = "1.1", two = {version = "1.0"}, "ruamel.yaml" = "1.1", three = "1.0"}'
    assert new_names(diff(path, [new], removed=[old], context=context)) == [(ecosystem, "three", len(context) + 1, True)]
    apart = ['dependencies.one = "1.1"', 'dependencies.two = {version = "1.0"}']
    assert new_names(diff(path, apart, removed=[old], context=context)) == []


def test_a_bump_of_a_version_with_a_dotted_key_of_its_own_is_not_new():
    text = diff("Cargo.toml", ['dependencies.thing.version = "=1.0.1"'], removed=['dependencies.thing.version = "=1.0.0"'])
    assert new_names(text) == [] and pins(text) == [("crates", "thing", "1.0.1", 1)]


def test_a_cargo_line_whose_section_is_hidden_must_look_like_a_dependency():
    text = (
        "diff --git a/Cargo.toml b/Cargo.toml\n--- a/Cargo.toml\n+++ b/Cargo.toml\n"
        "@@ -12,1 +12,4 @@\n"
        ' anyhow = "1"\n'
        '+thiserror = "1.0"\n'
        '+edition = "2021"\n'
        '+lto = "fat"\n'
    )
    assert new_names(text) == [("crates", "thiserror", 13, True)]


def test_a_cargo_line_whose_section_is_hidden_can_name_its_section_itself():
    lines = ['json = {package = "serde_json", version = "1"}', 'dependencies.one = "1"', 'dependencies = {two = {version = "1"}}', "target.'cfg(unix)'.dependencies.three = \"1\""]
    for line, name in zip(lines, ["serde_json", "one", "two", "three"], strict=True):
        assert new_names(diff("Cargo.toml", [line], start=30)) == [("crates", name, 30, True)]


GO_MOD = """module example.com/demo

go 1.22

require github.com/spf13/cobra v1.8.0

require (
	golang.org/x/sync v0.7.0
	github.com/inconshreveable/mousetrap v1.1.0 // indirect
)

replace github.com/old/thing => github.com/new/thing v1.0.0
"""


def test_go_requirements_are_found_and_indirect_ones_left_out():
    found = new_names(diff("go.mod", GO_MOD.splitlines(), new=True))
    assert [(name, line) for _, name, line, _ in found] == [("github.com/spf13/cobra", 5), ("golang.org/x/sync", 8), ("github.com/old/thing", 12)]


@pytest.mark.parametrize("line", ['github.com/evil/pkg "v1.0.0"', '"github.com/evil/pkg" "v1.0.0"', '"github.com/evil/pkg""v1.0.0"', r'github.com/evil/pkg "\x761.0.0"'])
def test_a_go_requirement_can_have_quotes(line):
    for lines in ([f"require {line}"], ["require (", f"\t{line}", ")"]):
        text = diff("go.mod", ["module x", *lines], new=True)
        assert [name for _, name, *_ in new_names(text)] == ["github.com/evil/pkg"]
        assert [(name, version) for _, name, version, _ in pins(text)] == [("github.com/evil/pkg", "1.0.0")]
    assert new_names(diff("go.mod", [f"require {line}"], removed=["require github.com/evil/pkg v0.9.0"])) == []
    assert new_names(diff("go.mod", [f"require {line} // indirect"])) == []


GO_REQUIRES = ["module example.com/demo", "require (", "\tgithub.com/a/b v1.0.0", "\tgithub.com/c/d v1.0.0 // indirect", ")"]


@pytest.mark.parametrize("context,line", [
    ([], "replace github.com/a/b => github.com/evil/b v1.0.0"),
    ([], "replace github.com/a/b v1.0.0 => github.com/evil/b v1.0.1 // a fix"),
    ([], 'replace "github.com/a/b"=> "github.com/evil/b""v1.0.0"'),
    ([], "replace github.com/a/b => gopkg.in/evil/b.v1 v1.0.0"),
    (["replace ("], "\tgithub.com/a/b => github.com/evil/b v0.0.0-20261031204108-354976c37b37"),
    (["replace (", "\tgithub.com/x/y => ../y"], "\tgithub.com/c/d v1.0.0 => github.com/evil/d main"),
])
def test_a_go_module_replaced_by_another_has_a_new_source(context, line):
    context = GO_REQUIRES + context
    name = "github.com/c/d" if "c/d" in line else "github.com/a/b"
    local = line.partition("=>")[0] + "=> ../b"
    for text in (diff("go.mod", [line], context=context), diff("go.mod", [line], removed=[local], context=context), diff("go.mod", [line], start=40)):
        (finding,) = check(text)
        assert (finding.rule, finding.title, finding.severity) == ("deps/new", f"New source for `{name}`", "low")
        assert "from another owner's module" in finding.detail and "git" not in finding.detail.replace(name, "") and finding.needs_human
    # A replacement that was there already only changes its version, its major one too, or its place.
    for old in (name, f"{name}/v3"):
        assert check(diff("go.mod", [line], removed=[f"replace {old} => github.com/evil/b v0.9.0"], context=context)) == []


@pytest.mark.parametrize("line", [
    "replace github.com/a/b => ../b", "replace github.com/a/b => ../b // was v1", "replace github.com/a/b v1.0.0 => /src/b",
    "replace github.com/a/b => github.com/a/b v1.1.0", "replace github.com/a/b v1.0.0 => github.com/a/b/v2 v2.0.0",
    "// replace github.com/a/b => github.com/evil/b v1.0.0", "// github.com/a/b => github.com/evil/b v1.0.0",
    "exclude github.com/a/b v1.0.0", 'replace github.com/a/b => "../my forks/b"', "replace github.com/a/b => github.com/A/B v1.1.0",
    "replace github.com/a/b => github.com/a/all/b v1.1.0", "replace gopkg.in/b.v2 => gopkg.in/b.v3 v3.0.0",
])
def test_a_go_module_from_a_folder_its_own_account_or_another_version_has_no_new_source(line):
    assert check(diff("go.mod", [line], context=GO_REQUIRES)) == []
    assert check(diff("go.mod", [line], start=40)) == []


@pytest.mark.parametrize("end", [")", ") // keep", "\t)//"])
def test_a_go_block_ends_at_its_bracket_whatever_comment_follows(end):
    lines = ["module x", "exclude (", "\tgithub.com/x/y v1.0.0", end, "require github.com/evil/pkg v1.0.0"]
    assert new_names(diff("go.mod", lines, new=True)) == [("go", "github.com/evil/pkg", 5, True)]


def test_go_lines_whose_block_is_hidden():
    text = diff("go.mod", ["require github.com/spf13/pflag v1.0.5", "\tgithub.com/acme/thing v0.3.0", "\tgithub.com/a/b v1.0.0 // indirect"],
                context=["\tgolang.org/x/sync v0.7.0"], start=12)
    assert [name for _, name, _, _ in new_names(text)] == ["github.com/spf13/pflag", "github.com/acme/thing"]


@pytest.mark.parametrize("path,table", [("pyproject.toml", "[tool.poetry.dependencies]"), ("Cargo.toml", "[dependencies]")])
def test_a_source_in_a_comment_or_a_string_is_not_the_packages(path, table):
    lines = [table, 'one = { version = "1.0" }  # path = "../one"', 'two = { version = "1.0", markers = "url = \'x\', path = \'x\'" }',
             'three = { path = "../three" }  # git = "x"']
    assert [(name, registry) for _, name, _, registry in new_names(diff(path, lines, new=True))] == [("one", True), ("two", True)]


@pytest.mark.parametrize("extra", [
    'x-path = "y"', 'x.path = "y"', 'x . workspace = true', 'x = { path = "y" }', 'x = { a = 1, path = "y" }', 'x = [{ path = "y" }]',
    "x = 'a\\', y = ', path = 1'", 'x-git = "y"', '"x".url = "y"',
])
def test_a_key_that_only_ends_like_a_source_is_not_one(extra):
    lines = [f'thing = {{ version = "1.0", {extra} }}', 'local = { version = "1.0", path = "../local" }']
    assert new_names(diff("Cargo.toml", ["[dependencies]", *lines], new=True)) == [("crates", "thing", 2, True)]
    assert new_names(diff("pyproject.toml", ["[tool.poetry.dependencies]", *lines], new=True)) == [("pypi", "thing", 2, True)]
    lines = ["[tool.poetry.dependencies.thing]", 'version = "1.0"', extra]
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 1, True)]


def test_a_source_in_a_string_that_runs_over_lines_is_not_the_packages():
    lines = ["[tool.poetry.dependencies]", 'thing = [{ version = "1.0", markers = """', 'path = 1""" }]', 'near = { markers = """', '""", path = "../near" }']
    assert new_names(diff("pyproject.toml", lines, new=True)) == [("pypi", "thing", 2, True)]


@pytest.mark.parametrize("key,own", [("package", "serde"), ("version", "=1.0.0")])
def test_a_cargo_packages_name_and_version_come_from_its_own_whole_keys(key, own):
    fake = f'{key} = "{own}"'
    for extra in (f"x-{fake}", f"x . {fake}", f"x = {{ a = {{ b = 1 }}, {fake} }}", f"x = ', {fake}'"):
        lines = ["[dependencies]", 'serde = "=1.0.0"', f'thing = {{ {extra}, version = "=6.6.6" }}  # , {fake}']
        assert pins(diff("Cargo.toml", lines, new=True)) == [("crates", "serde", "1.0.0", 2), ("crates", "thing", "6.6.6", 3)], extra
    renamed = ["[dependencies]", 'json = { features = ["a", "}"], package = "serde_json", version = "=1.0.0" }']
    assert pins(diff("Cargo.toml", renamed, new=True)) == [("crates", "serde_json", "1.0.0", 2)]


@pytest.mark.parametrize("lines", [
    ["x = {a = 'C:\\', b = '{'}"],
    ["x = ['\\', '[']"],
    ['x = {a = """', '{ \\""" {', '""""}'],
    ['x = ["""', "[ ''' [", '""", \'\'\'', '[ """ \\', "'''']"],
    ['x = """', "y = [", '"""'],
    ["x = [  # not a string: \"\"\"", "]"],
])
@pytest.mark.parametrize("path,above,below", [
    ("Cargo.toml", "[package.metadata]", ["[dependencies]", 'thing = "=1.0.0"']),
    ("pyproject.toml", "[tool.other]", ["[project]", 'dependencies = ["thing==1.0.0"]']),
])
def test_a_bracket_in_a_string_hides_no_dependency_below(path, above, below, lines):
    text = diff(path, [above, *lines, *below], new=True)
    assert [(name, line) for _, name, line, _ in new_names(text)] == [("thing", len(lines) + 3)]
    assert [version for _, _, version, _ in pins(text)] == ["1.0.0"]


def test_a_go_version_bump_is_not_new():
    assert new_names(diff("go.mod", ["\tgolang.org/x/sync v0.8.0"], removed=["\tgolang.org/x/sync v0.7.0"], context=["require ("])) == []


@pytest.mark.parametrize("old,new", [
    ("github.com/google/go-github/v55 v55.0.0", "github.com/google/go-github/v56 v56.0.0"),
    ("github.com/me/lib v1.9.0", "github.com/me/lib/v2 v2.0.0"),
    ("gopkg.in/yaml.v2 v2.4.0", "gopkg.in/yaml.v3 v3.0.1"),
])
def test_a_go_major_version_bump_is_not_new(old, new):
    assert new_names(diff("go.mod", [f"\t{new}"], removed=[f"\t{old}"], context=["require ("])) == []
    # Next to the old one it's a second module to download, and another path is another module.
    assert len(new_names(diff("go.mod", [f"\t{new}"], context=["require (", f"\t{old}"]))) == 1
    assert len(new_names(diff("go.mod", [f"\t{new}"], removed=["\tgithub.com/you/lib/v2 v2.0.0"], context=["require ("]))) == 1


# ── names and versions with escapes ──────────────────────────────────────


@pytest.mark.parametrize("path,lines,line", [
    ("Cargo.toml", ["[dependencies]", '"\\u0065vil" = "=1.0.0"'], 2),
    ("Cargo.toml", ["[dependencies]", '"\\U00000065v\\x69l" = "=1.0\\u002e0"'], 2),
    ("Cargo.toml", ['["dep\\u0065ndencies"]', 'evil = "\\u003d1.0.0"'], 2),
    ("Cargo.toml", ["[dependencies]", 'serde = {"p\\u0061ckage" = "\\u0065vil", version = "=1.0.0"}'], 2),
    ("pyproject.toml", ["[project]", 'dependencies = ["\\u0065vil\\u003d=1.0.0"]'], 2),
    ("pyproject.toml", ["[tool.poetry.dependencies]", '"\\u0065vil" = {"v\\u0065rsion" = "1.0.0"}'], 2),
    ("package.json", ["{", '  "dependencies": {', '    "\\u0065vil": "\\u0031.0.0"', "  }", "}"], 3),
])
def test_a_name_or_a_version_written_with_escapes_is_read_as_the_package_manager_does(path, lines, line):
    ecosystem = {"Cargo.toml": "crates", "pyproject.toml": "pypi", "package.json": "npm"}[path]
    text = diff(path, lines, new=True)
    assert new_names(text) == [(ecosystem, "evil", line, True)] and pins(text) == [(ecosystem, "evil", "1.0.0", line)]


def test_a_package_in_its_own_table_can_have_escapes_in_its_name():
    text = diff("Cargo.toml", ['[dependencies."\\u0065vil"]', 'version = "=1.0.0"'], new=True)
    assert new_names(text) == [("crates", "evil", 1, True)] and pins(text) == [("crates", "evil", "1.0.0", 2)]


def test_writing_a_name_without_its_escapes_adds_no_package():
    assert new_names(diff("Cargo.toml", ['evil = "1"'], removed=['"\\u0065vil" = "1"'], context=["[dependencies]"])) == []
    assert new_names(diff("package.json", ['    "@acme/ui": "^1.0.0"'], removed=[r'    "@acme\/ui": "^1.0.0"'], context=["{", '  "dependencies": {'])) == []


# ── what changes the packages that something else asks for ────────────────

GIT = 'git = "https://github.com/acme/x"'


@pytest.mark.parametrize("path,lines,new,pinned", [
    ("go.work", ["use (", "\t./a", ")", "replace example.com/x => ./x", "replace github.com/a/b => github.com/evil/b v1.0.0"], [("github.com/a/b", 5, False)], []),
    ("hatch.toml", ["[envs.default]", 'dependencies = ["one"]', "[env]", 'requires = ["two==1.0"]', "[build.targets.wheel.hooks.custom]", 'dependencies = [', '  "three",', "]"],
     [("one", 2, True), ("two", 4, True), ("three", 7, True)], [("two", "1.0", 4)]),
    ("hatch.toml", ["envs.default.scripts = {a = 'b'}", "envs.default.extra-dependencies = ['one']"], [("one", 2, True)], []),
    ("package.json", ["{", '"overrides": {', '"a": "1.0.0",', '"b": {".": "1.0.1", "c@^2": "npm:evil@1.0.2"},', '"d": "github:acme/d", "e": "$a", "f": "file:../f"', "}}"],
     [("evil", 4, True), ("d", 5, False)], [("a", "1.0.0", 3), ("b", "1.0.1", 4), ("evil", "1.0.2", 4)]),
    ("package.json", ["{", '"resolutions": {', '"a": "1.0.0",', '"x/**/@s/b": "1.0.1", "c@npm:^2": "npm:2.0.0",', '"d": "npm:evil@^1", "e": "https://acme.example/e.tgz"', "}}"],
     [("evil", 5, True), ("e", 5, False)], [("a", "1.0.0", 3), ("@s/b", "1.0.1", 4), ("c", "2.0.0", 4)]),
    ("package.json", ["{", '"pnpm": {"overrides": {', '"a@<2": "1.0.0", "x@1>b": "npm:evil@1.0.1",', '"c": "github:acme/c", "d": "-", "e": "link:../e"', '}, "configDependencies": {"hooks": "1.0.2+sha512-aa=="}}}'],
     [("evil", 3, True), ("c", 4, False), ("hooks", 5, True)], [("a", "1.0.0", 3), ("evil", "1.0.1", 3), ("hooks", "1.0.2", 5)]),
    ("pnpm-workspace.yaml", ["packages:", "  - npm:x@1", "overrides:", "  a: 1.0.0  # npm:x@1", "  'x>@s/b@^1': npm:evil@1.0.1", "  c:", "    github:acme/c", "catalog: {d: ^1, e: 'npm:evil2@1.0.2'}",
                             "catalogs:", "  old:", "    f: 1.0.3", "configDependencies:", '  "h\\x6foks": 1.0.4'],
     [("evil", 5, True), ("c", 7, False), ("evil2", 8, True), ("hooks", 13, True)],
     [("a", "1.0.0", 4), ("evil", "1.0.1", 5), ("evil2", "1.0.2", 8), ("f", "1.0.3", 11), ("hooks", "1.0.4", 13)]),
    ("Cargo.toml", ["[patch.crates-io]", f"a = {{ {GIT} }}", 'b = { path = "../b" }', f'c = {{ package = "real-c", {GIT} }}', "[patch.crates-io.d]", GIT, '[patch."https://github.com/acme/y"]', 'e = "=1.0.0"', 'f = { version = "1", registry = "other" }'],
     [("a", 2, False), ("real-c", 4, False), ("d", 6, False), ("e", 8, True), ("f", 9, False)], [("e", "1.0.0", 8)]),
    ("Cargo.toml", ["[replace]", f'"a:0.1.0" = {{ {GIT} }}', f'"https://github.com/rust-lang/crates.io-index#b@1.0.0" = {{ {GIT} }}', '"c:0.1.0" = { path = "c" }'],
     [("a", 2, False), ("b", 3, False)], []),
    ("pyproject.toml", ["[tool.uv]", 'constraint-dependencies = ["a<2", "b==1.0"]', "override-dependencies = [", '  "c==1.1",', '  "d @ https://acme.example/d-1.0.tar.gz",', "]", 'build-constraint-dependencies = ["e @ git+https://github.com/acme/e"]'],
     [("d", 5, False), ("e", 7, False)], [("b", "1.0", 2), ("c", "1.1", 4)]),
    ("pyproject.toml", ["[tool.uv]", "[tool.uv.sources]", 'a = { index = "other" }', 'b = { index = "PyPI" }', 'c = { workspace = true }', "[tool.uv.sources.d]", 'index = "other"'],
     [("a", 3, False), ("d", 7, False)], []),
    ("uv.toml", ['constraint-dependencies = ["a<2", "b==1.0"]', "override-dependencies = [", '  "c @ git+https://github.com/acme/c",', "]", "[pip]", 'index-url = "https://pypi.org/simple"'], [("c", 3, False)], [("b", "1.0", 1)]),
])
@pytest.mark.parametrize("start,end", [("", ""), ("", "\r"), ("\ufeff", "")])
def test_only_what_brings_in_another_package_is_new_where_a_version_is_set_for_all(path, lines, new, pinned, start, end):
    text = diff(path, [start + lines[0] + end, *(line + end for line in lines[1:])], new=True)
    assert sorted((found[1:] for found in new_names(text)), key=lambda found: found[1]) == new
    assert sorted((pin[1:] for pin in pins(text)), key=lambda pin: pin[2]) == pinned
    # Each finding names the line, says whether the package itself is new, and is there once.
    found = [f for f in check(text) if f.rule == "deps/new"]
    assert sorted((f.line_start, f.title.split(" `")[0]) for f in found) == [(line, "New dependency:" if registry else "New source for") for _, line, registry in new]


@pytest.mark.parametrize("path,context,old,new", [
    ("package.json", ["{", '"overrides": {'], '"a": "npm:evil@1.0.0"', '"b": "npm:evil@1.0.1"'),
    ("package.json", ["{", '"overrides": {'], '"a": "github:acme/a#v1"', '"a": "github:acme/a#v2"'),
    ("package.json", [], '"x>a": "github:acme/a#v1"', '"x>a": "github:acme/a#v2"'),
    ("pnpm-workspace.yaml", ["overrides:"], "  a: npm:evil@1.0.0", "  'x>b': npm:evil@1.0.1"),
    ("pnpm-workspace.yaml", ["overrides:"], "  a: github:acme/a#v1", "  a: github:acme/a#v2"),
    ("pnpm-workspace.yaml", [], "  a: github:acme/a#v1", "  a: github:acme/a#v2"),
    ("pnpm-workspace.yaml", ["configDependencies:"], "  hooks: 1.0.0", "  hooks: 1.0.1"),
    ("Cargo.toml", ["[patch.crates-io]"], 'a = { git = "https://github.com/acme/a", tag = "1" }', 'a = { git = "https://github.com/acme/a", tag = "2" }'),
    ("uv.toml", [], 'override-dependencies = ["a @ git+https://github.com/acme/a@1"]', 'override-dependencies = ["a @ git+https://github.com/acme/a@2"]'),
    ("hatch.toml", ["[envs.default]"], 'dependencies = ["a==1.0"]', 'dependencies = ["a==1.1"]'),
    ("go.work", [], "replace github.com/a/b => github.com/c/b v1.0.0", "replace github.com/a/b => github.com/c/b v1.1.0"),
])
def test_a_bump_of_what_is_swapped_already_is_not_new(path, context, old, new):
    assert new_names(diff(path, [new], removed=[old], context=context, start=1 if context else 9)) == []
    assert len(new_names(diff(path, [new], context=context, start=1 if context else 9))) == 1


def test_a_package_whose_version_was_set_before_is_new_once_something_asks_for_it():
    text = diff("package.json", ['"dependencies": {"evil": "^1.0.0"}}'], context=["{", '"overrides": {"evil": "1.0.0"},'])
    assert new_names(text) == [("npm", "evil", 3, True)]
    text = diff("pyproject.toml", ["[project]", 'dependencies = ["evil"]'], context=["[tool.uv]", 'constraint-dependencies = ["evil<2"]'])
    assert new_names(text) == [("pypi", "evil", 4, True)]


@pytest.mark.parametrize("lines,context,start,new,pinned", [
    (["  a: npm:evil@1.0.0"], ["  b: 1.0.0"], 9, [("evil", 10, True)], [("evil", "1.0.0", 10)]),  # the section's name isn't shown
    (["  b: 1.0.1", "", "configDependencies:", "  hooks: 1.0.0"], ["  a: 1.0.0"], 9, [("hooks", 13, True)], [("b", "1.0.1", 10), ("hooks", "1.0.0", 13)]),
    (["  - lib/*", "catalog:", "  a: npm:evil@1.0.0"], ["  - app/*"], 9, [("evil", 12, True)], [("evil", "1.0.0", 12)]),
    (["overrides:", "  a: npm:evil@1.0.0", "\tb: ["], [], 1, [("evil", 2, True)], [("evil", "1.0.0", 2)]),  # YAML that isn't valid
    (["overrides: {", "  'x>a': 'npm:evil@1.0.0', b: 1.0.1 || 2.0.0", "}  # c: npm:other@1", "x: &a.b 1"], [], 1, [("evil", 2, True)], [("evil", "1.0.0", 2)]),  # YAML that PyYAML can't read
    (["overrides:", "  a:\t1.0.1", "  b: >-", "    npm:evil@1.0.0", "# \x07\x85\ufffe"], [], 1, [("evil", 3, True)], [("a", "1.0.1", 2), ("evil", "1.0.0", 3)]),
    (["overrides:", "  <<: *shared"], ["shared: &shared", "  a: npm:evil@1.0.0"], 1, [("evil", 4, True)], [("evil", "1.0.0", 4)]),
    (["overrides: {<<: [*one, *two]}"], ["one: &one {a: npm:evil@1.0.0}", "two: &two {b: 1.0.1}"], 1, [("evil", 3, True)], [("evil", "1.0.0", 3), ("b", "1.0.1", 3)]),
    (["overrides: {a: *evil}"], ["evil: &evil npm:evil@1.0.0"], 1, [("evil", 2, True)], [("evil", "1.0.0", 2)]),
    (["nodeVersion: 22.0.0", "peerDependencyRules:", "  allowedVersions:", "    a: npm:evil@1.0.0"], ["packages:", "  - app/*"], 1, [], []),
])
def test_a_pnpm_workspace_is_read_as_the_yaml_it_is(lines, context, start, new, pinned):
    text = diff("pnpm-workspace.yaml", lines, context=context, start=start)
    assert [found[1:] for found in new_names(text)] == new and [pin[1:] for pin in pins(text)] == pinned


@pytest.mark.parametrize("spec,name,version", [
    ("npm:^1.0.0", "a", None), ("npm:>=1 <2", "a", None), ("npm:=1.0.0", "a", "1.0.0"), ("npm:7zip@1.0.0", "7zip", "1.0.0"), ("npm:1.evil", "1.evil", None),
    ("patch:b@npm%3A1.0.0#./b.patch", "b", None), ("patch:a@npm%3Aevil@1.0.0#./a.patch", "evil", None),
])
def test_after_yarns_npm_a_range_is_of_the_same_package(spec, name, version):
    text = diff("package.json", [f'"a": "{spec}"'], context=["{", '"dependencies": {'])
    assert new_names(text) == [("npm", name, 3, True)] and [pin[1:3] for pin in pins(text)] == [(name, version)] * bool(version)


@pytest.mark.parametrize("version", ["1", "1.0.0", "1.0.0-rc.1", "1.x"])
def test_a_version_after_npm_is_of_the_same_package_only_where_yarn_reads_it(version):
    line = f'"a": "npm:{version}"'
    assert new_names(diff("package.json", [line], context=["{", '"resolutions": {'])) == []
    for section in ("dependencies", "overrides"):
        assert new_names(diff("package.json", [line], removed=['"a": "^1.0.0"'], context=["{", f'"{section}": {{'])) == [("npm", version, 3, True)]


def test_a_replaced_crate_is_named_without_its_version_when_the_diff_doesnt_show_its_table():
    lines = [f'"a:0.1.0" = {{ {GIT} }}', f'"https://github.com/rust-lang/crates.io-index#b@1.0.0" = {{ {GIT} }}']
    assert new_names(diff("Cargo.toml", lines, context=['"c:0.1.0" = { path = "c" }'], start=9)) == [("crates", "a", 10, False), ("crates", "b", 11, False)]


def test_other_tools_overrides_are_not_npms():
    lines = ["{", '"eslintConfig": {"overrides": [{"files": "a/b", "parser": "npm:x@1"}]},', '"overrides": [{"files": "*.ts", "extends": "acme/config"}],', '"x": {"resolutions": {"a": "acme/a"}}}']
    assert new_names(diff("package.json", lines, new=True)) == [] and pins(diff("package.json", lines, new=True)) == []


def test_an_escape_that_would_end_its_string_stays_one():
    lines = ["[dependencies]", 'near = {features = ["\\u0022", "\\\\u0022"], path = "../near"}', 'thing = "1.0"']
    assert new_names(diff("Cargo.toml", lines, new=True)) == [("crates", "thing", 3, True)]


# ── long lines ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("path,lines", [
    ("go.mod", ["require (", "." * 20_000, "example.com/thing v1.0.0"]),
    ("go.mod", ["a" * 40_000 + " " * 40_000 + "b" * 40_000, "a =>" + " " * 40_000 + "b" * 40_000 + " " * 40_000, "require example.com/thing v1.0.0"]),
    ("pyproject.toml", ["[tool.hatch.envs." + "a" * 50_000 + "]", *["x = [1]"] * 2_000, "[project]", 'dependencies = ["thing"]']),
    ("pyproject.toml", ["tool.hatch = {" + "a = {" * 8_000, "}" * 8_001, "[project]", 'dependencies = ["thing"]']),
    ("Cargo.toml", ["[dependencies]", "[a" + " " * 50_000 + "b", 'thing = "1.0"']),
    ("Cargo.toml", ["[target.a" + " " * 50_000 + "b.dependencies]", 'thing = "1.0"']),
    ("Cargo.toml", ["[dependencies]", "x = [" + " " * 60_000 + "1]", 'thing = "1.0"']),
    ("pyproject.toml", ["[project]", "dependencies = [", '\\"' * 25_000, '"thing"', "]"]),
    ("package.json", ["{", '"dependencies": {', '\\"' * 25_000, '"thing": "^1.0.0"', "}", "}"]),
    ("pyproject.toml", ["[project]", "optional-dependencies = {" + '"a" = ["b"], ' * 4_000 + "}", 'dependencies = ["thing"]']),
    ("pyproject.toml", ["[tool.poetry.dependencies]", "x = [" + "{path }, " * 5_000 + "]", 'thing = "1.0"']),
    ("pyproject.toml", ["[project]", "a." * 20_000 + "b", '"a".' * 10_000 + "b = 1", '["' + "a" * 40_000, 'dependencies = ["thing"]']),
    ("Cargo.toml", ["[dependencies]", "x = { " + "a, " * 13_000 + "}", "y = { version" + ' "a",' * 8_000 + " " * 20_000 + "}", 'thing = "1.0"']),
    ("Cargo.toml", ["[a]", 'x = ["""' + '\\"' * 20_000, "'''" * 13_000, '""" ' * 10_001, "]", "[dependencies]", 'thing = "1.0"']),
    ("pyproject.toml", ["[tool.poetry.dependencies]", "x = [{", *[""] * 20_000, 'version = "1.0"}]', 'thing = "1.0"']),
    # A table's long name isn't read again for each line under it.
    ("pyproject.toml", ["[tool.poetry.group." + "a" * 50_000 + ".dependencies.b]", *["x = [1]"] * 2_000, "[project]", 'dependencies = ["thing"]']),
    ("Cargo.toml", ["[target." + "a." * 50_000 + "b]", *["x = 1"] * 4_000, "[dependencies]", 'thing = "1.0"']),
    ("pyproject.toml", ["[tool.uv.sources." + "a." * 50_000 + "b]", *["path = 1"] * 2_000, "[tool.poetry.dependencies]", 'thing = "1.0"']),
    ("Cargo.toml", ["dependencies = {" + 'a = {path = "a"}, ' * 2_500 + 'thing = "1.0"}']),
    ("Cargo.toml", ["target = {" + "a = {" * 8_000, "}" * 8_000, "[dependencies]", 'thing = "1.0"']),
    ("Cargo.toml", ["target." + "a" * 20_000 + " = {" + "a = 1, " * 3_000 + "}", "dependencies = {" + "a, " * 13_000 + "}", 'dev-dependencies.thing = "1.0"']),
    ("pyproject.toml", ["[tool.poetry]", "group = {" + "a = {dependencies = {}}, " * 1_600 + 'b = {dependencies = {thing = "1.0"}}}']),
    ("requirements.txt", ["git+https://" + "a/" * 20_000 + "-1" * 20_000 + "#" + "&egg=" * 10_000, "-e " * 20_000, "--ed" + "a" * 40_000, "https://a/" + "-1" * 20_000 + ".zi", "thing"]),
    ("requirements.txt", ["a" * 40_000 + ":", "-" + " -" * 20_000, "a" + " " * 40_000 + "b", "https://" + "@" * 40_000, *["a \\"] * 40_000, "", "thing"]),
    ("Cargo.toml", ["[dependencies]", '"' + "\\\\" * 20_000 + '" = "1"', '"' + "\\u" * 20_000 + '" = "1"', 'thing = "1.0"']),
    ("Cargo.toml", ["[replace]", '"' + "a#" * 20_000 + "/" + '" = "1"', '"' + "a/" * 20_000 + '=" = "1"', "[dependencies]", 'thing = "1.0"']),
    ("package.json", ['{"overrides": {', '"' + "a>" * 20_000 + '": "1",', '"' + "a@ " * 20_000 + '>": "1",', '"' + "@a/" * 20_000 + '": "1", "b": "patch:' + "a@" * 20_000 + '"},', '"dependencies": {"thing": "1.0.0"}}']),
    ("pnpm-workspace.yaml", ["a0: &a0 {x: 1}", *(f"a{n}: &a{n} {{<<: *a{n - 1}, x: 1}}" for n in range(1, 2_000)), "overrides: *a1999", "configDependencies: {thing: 1.0.0}"]),
    ("pnpm-workspace.yaml", ["x: &x 'a", *["  a"] * 4_000, "  '", "overrides:", *(f"  a{n}: *x" for n in range(4_000)), "configDependencies: {thing: 1.0.0}"]),
    ("pnpm-workspace.yaml", ["overrides: {<<: &x [" + "{<<: *x}, " * 4_000 + "]}", "configDependencies: {thing: 1.0.0}"]),
    ("pnpm-workspace.yaml", ["x: &x " + "a>" * 100_000, "overrides:", *["  a: *x", "  *x : 1.0.0"] * 1_500, "configDependencies: {thing: 1.0.0}"]),
    ("pnpm-workspace.yaml", ["a:!x," * 40_000, "a: " + "! " * 40_000, "a" * 200_000, "a:" * 100_000 + " [", "configDependencies:", "  a: npm:thing@1"]),
    ("pnpm-workspace.yaml", [*["  a: " + "[" * 1_000] * 100, *["b: " + "[" * 400 + "]" * 400] * 50, "configDependencies:", "  a: npm:thing@1"]),
])
def test_a_long_line_of_a_manifest_is_read_fast(path, lines):
    start = time.process_time()
    assert new_names(diff(path, lines, new=True))[-1][1].endswith("thing")
    assert time.process_time() - start < 2


def test_a_long_line_removed_from_a_manifest_is_read_fast():
    old = "dependencies." + "a" * 30_000 + " = {" + "a = 1, " * 6_000 + "}"
    start = time.process_time()
    assert len(new_names(diff("pyproject.toml", ['thing = "1.0"'], removed=[old], context=["[tool.poetry.dependencies]"]))) == 1
    assert time.process_time() - start < 2


def test_a_dependency_on_a_long_line_is_still_found():
    name = "a." * 20_000 + "a/thing"
    assert new_names(diff("go.mod", ["require (", f"{name} v1.0.0"], new=True)) == [("go", name, 2, True)]


# ── findings for new dependencies ────────────────────────────────────────


def test_each_new_dependency_is_a_low_supply_chain_finding():
    (finding,) = check(diff("requirements.txt", ["flask==3.0"], context=["click==8"]))
    assert finding.rule == "deps/new" and finding.severity == "low" and finding.category == "supply-chain"
    assert finding.needs_human is True and finding.line_start == 2 and "`flask`" in finding.detail


# ── look-alike names ─────────────────────────────────────────────────────


@pytest.mark.parametrize("name,ecosystem,similar", [
    ("reqeusts", "pypi", "requests"),
    ("requets", "pypi", "requests"),
    ("tqmd", "pypi", "tqdm"),
    ("python_dateutil2", "pypi", "python-dateutil"),
    ("pythondateutil", "pypi", "python-dateutil"),
    ("requests-oauthlb", "pypi", "requests-oauthlib"),
    ("scikit-lean", "pypi", "scikit-learn"),
    ("djangorestframwork", "pypi", "djangorestframework"),
    ("reactdom", "npm", "react-dom"),
    ("expresss", "npm", "express"),
    ("@bable/core", "npm", "@babel/core"),
    ("tokioo", "crates", "tokio"),
    ("serde-json", "crates", None),  # the same crate: crates.io treats - and _ alike
    ("pytest-env", "pypi", None),  # a different plugin, not a typo of pytest-cov
    ("preact", "npm", None),
    ("authlib", "pypi", None),
    ("cchardet", "pypi", None),
    ("markdown2", "pypi", None),
    ("psycopg-binary", "pypi", None),
    ("pyaml", "pypi", None),
    ("pymssql", "pypi", None),
    ("scapy", "pypi", None),
    ("starlite", "pypi", None),
    ("cymysql", "pypi", None),  # one of SQLAlchemy's drivers for MySQL
    ("crc64fast", "crates", None),  # TiKV's
    ("color", "npm", None),
    ("enquirer", "npm", None),
    ("jsdoc", "npm", None),
    ("tslint", "npm", None),
    ("md5", "crates", None),
    ("sha-1", "crates", None),
    ("sha3", "crates", None),
    # Near a known package, but it isn't a comparison target (#251).
    ("scanpy", "pypi", None),
    ("oyaml", "pypi", None),
    ("pyamg", "pypi", None),
    ("pykml", "pypi", None),
    ("esdoc", "npm", None),
    ("colour", "npm", None),
    ("colog", "npm", None),
    ("numba", "pypi", None),
    ("cattrs", "pypi", None),  # a real package beside attrs
    ("requests", "pypi", None),
    ("cobra", "go", None),
    # Among the registries' most-downloaded packages (popular.ESTABLISHED), each one typo from a
    # name on the hand-kept lists, and flagged until those lists came in (#50, A3).
    ("ijson", "pypi", None),
    ("markitdown", "pypi", None),
    ("frozendict", "pypi", None),
    ("gaxios", "npm", None),
    ("commondir", "npm", None),
    ("humansize", "crates", None),
    ("manyhow", "crates", None),
    # In PyPI's top 10,000 because people install them for the package they look like (popular.MISTAKEN).
    ("attr", "pypi", "attrs"),
    ("beautifulsoup", "pypi", "beautifulsoup4"),
    ("websocket", "pypi", "websockets"),
])
def test_lookalike_names(name, ecosystem, similar):
    assert lookalike(name, ecosystem) == similar


def test_the_established_lists_are_the_generated_files():
    for registry, least in (("pypi", 10_000), ("npm", 10_000), ("crates", 8_000)):
        text = (Path(dependencies.__file__).parent / "popular" / f"{registry}.txt").read_text(encoding="utf-8")
        assert text.startswith(f"# The {least:,} most-downloaded packages on {registry}, from ")
        names = [line for line in text.splitlines() if not line.startswith("#")]
        assert names == sorted(set(names)) and len(names) >= least * 0.99  # sorted and unique; a few may share a normalised name
        assert ESTABLISHED[registry] == frozenset(names) - MISTAKEN.get(registry, frozenset())
    # A typosquat that copies one of them is still caught: nothing is compared against them.
    assert lookalike("reqeusts", "pypi") == "requests" and lookalike("crossenv", "npm") == "cross-env"


def test_every_exempt_lookalike_is_listed_for_review():
    # A new one shows in a short diff, not among 28,000 lines.
    text = (Path(dependencies.__file__).parent / "popular" / "lookalikes.txt").read_text(encoding="utf-8")
    listed = [line for line in text.splitlines() if not line.startswith("#")]
    assert listed == popular_packages.lookalikes()
    assert listed and all(lookalike(name, registry) is None for registry, name, _ in map(str.split, listed))


def test_a_lookalike_is_high_and_needs_a_maintainer():
    findings = check(diff("requirements.txt", ["reqeusts==2.31"]))
    finding = next(f for f in findings if f.rule == "deps/lookalike")
    assert finding.severity == "high" and finding.needs_human and "`reqeusts` looks like `requests`" == finding.title


def test_every_package_of_a_short_list_on_one_line_is_shown():
    lookup = FakeLookup({"made-up-pkg": PackageInfo(exists=False)})
    text = diff("pyproject.toml", ['dependencies = ["flask", "made-up-pkg", "reqeusts", "unknown-pkg"]'], removed=['dependencies = ["flask"]'], context=["[project]"])
    assert [finding.title for finding in dedupe(check(text, lookup=lookup))] == [
        "`made-up-pkg` isn't on PyPI", "`reqeusts` looks like `requests`", "New dependency: `unknown-pkg`",
    ]


@pytest.mark.parametrize("names", [
    ["opentelemetry-exporter-otlp-proto-http", "opentelemetry-exporter-otlp-proto-grpc"], ["lodash.merge", "lodash-merge"],
])
def test_two_packages_with_nearly_the_same_name_on_one_line_are_both_shown(names):
    text = diff("package.json", ['  "dependencies": {%s}' % ", ".join(f'"{name}": "1.0.0"' for name in names)], context=["{"])
    findings = check(text)
    assign_fingerprints(findings, parse_diff(text))
    assert [finding.title for finding in dedupe(findings)] == [f"New dependency: `{name}`" for name in names]


def test_a_dependency_from_git_gets_no_lookalike_check():
    assert rules(check(diff("requirements.txt", ["reqeusts @ git+https://example.org/r.git"]))) == ["deps/new"]


# ── registry lookups ─────────────────────────────────────────────────────


class FakeLookup:
    def __init__(self, answers):
        self.answers = answers
        self.asked = []

    def info(self, ecosystem, name):
        self.asked.append((ecosystem, name))
        answer = self.answers.get(name)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_a_package_missing_from_its_registry_is_high():
    lookup = FakeLookup({"fastjsonx": PackageInfo(exists=False)})
    findings = check(diff("requirements.txt", ["fastjsonx==1.0"]), lookup=lookup)
    finding = next(f for f in findings if f.rule == "deps/missing")
    assert finding.severity == "high" and finding.needs_human and "slopsquatting" in finding.detail
    assert "PyPI" in finding.title and lookup.asked == [("pypi", "fastjsonx")]


def test_a_packages_name_stays_in_its_code_span_in_every_finding():
    name = "x` @acme/admins `y"
    answers = {name: PackageInfo(exists=False)}, {name: PackageInfo(True, NOW)}
    manifest = diff("package.json", [f'    "{name}": "^1.0.0"'], context=["{", '  "dependencies": {'])
    findings = [f for answer in answers for f in check(manifest, lookup=FakeLookup(answer))]
    findings.append(dependencies._lookalike(dependencies.Dependency(name, "npm", "package.json", 3), "react"))
    assert {f.rule for f in findings} == {"deps/new", "deps/missing", "deps/young", "deps/lookalike"}
    for finding in findings:
        assert "`x @acme/admins y`" in finding.title
        for text in (finding.title, finding.detail, finding.suggestion):
            assert "@acme" not in "".join(text.split("`")[::2])


def test_a_brand_new_package_is_high_and_says_its_age():
    lookup = FakeLookup({"left-padx": PackageInfo(True, NOW - timedelta(days=3))})
    findings = check(diff("package.json", ['    "left-padx": "^1.0.0"'], context=["{", '  "dependencies": {']), lookup=lookup)
    finding = next(f for f in findings if f.rule == "deps/young")
    assert finding.severity == "high" and finding.needs_human and "3 days ago" in finding.detail
    assert lookup.asked == [("npm", "left-padx")]


def test_an_established_package_gets_no_registry_finding():
    lookup = FakeLookup({"flask": PackageInfo(True, NOW - timedelta(days=5000))})
    assert rules(check(diff("requirements.txt", ["flask==3.0"]), lookup=lookup)) == ["deps/new"]


def test_the_age_threshold_comes_from_the_policy():
    lookup = FakeLookup({"newish": PackageInfo(True, NOW - timedelta(days=45))})
    strict = replace(Policy(), dependencies=Dependencies(min_package_age_days=60))
    assert "deps/young" not in rules(check(diff("requirements.txt", ["newish==1"]), lookup=lookup))
    assert "deps/young" in rules(check(diff("requirements.txt", ["newish==1"]), strict, lookup=lookup))


@pytest.mark.parametrize("answer", [None, requests.ConnectionError("offline"), RuntimeError("bug in a lookup")])
def test_a_lookup_that_cant_answer_gives_no_finding(answer):
    lookup = FakeLookup({"flask": answer})
    assert rules(check(diff("requirements.txt", ["flask==3.0"]), lookup=lookup)) == ["deps/new"]


def test_go_modules_and_git_dependencies_are_not_looked_up():
    lookup = FakeLookup({})
    text = diff("go.mod", ["require github.com/spf13/cobra v1.8.0"]) + diff("requirements.txt", ["x @ git+https://e.org/x.git"])
    check(text, lookup=lookup)
    assert lookup.asked == []


def test_lookups_stop_at_the_cap(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_LOOKUPS", 2)
    lookup = FakeLookup({})
    check(diff("requirements.txt", ["aaa-one==1", "bbb-two==1", "ccc-three==1"]), lookup=lookup)
    assert [name for _, name in lookup.asked] == ["aaa-one", "bbb-two"]


# ── PackageLookup against fake registries ────────────────────────────────


class FakeResponse:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class FakeSession:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def get(self, url, timeout=None, headers=None):
        self.calls.append((url, timeout, headers))
        reply = self.replies[url]
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_pypi_reports_the_earliest_upload():
    url = "https://pypi.org/pypi/my-pkg/json"
    releases = {
        "1.0": [{"upload_time_iso_8601": "2024-03-01T10:00:00.000000Z"}],
        "0.1": [{"upload_time": "2023-01-15T08:30:00"}, {"upload_time_iso_8601": "2023-01-15T08:31:00Z"}],
        "0.0.1": [],
    }
    session = FakeSession({url: FakeResponse(200, {"releases": releases})})
    info = PackageLookup(session).info("pypi", "My_Pkg")
    assert info == PackageInfo(True, datetime(2023, 1, 15, 8, 30, tzinfo=timezone.utc))
    assert session.calls[0][1] == 10.0 and "stratum-open" in session.calls[0][2]["User-Agent"]


def test_npm_scoped_names_are_encoded_and_created_is_read():
    url = "https://registry.npmjs.org/@acme%2Fwidget"
    session = FakeSession({url: FakeResponse(200, {"time": {"created": "2026-10-30T12:00:00.000Z"}})})
    info = PackageLookup(session).info("npm", "@acme/widget")
    assert info.exists and info.first_published == datetime(2026, 10, 30, 12, tzinfo=timezone.utc)


def test_crates_io_gets_a_user_agent_and_created_at_is_read():
    url = "https://crates.io/api/v1/crates/serde"
    session = FakeSession({url: FakeResponse(200, {"crate": {"created_at": "2014-12-05T20:20:39.487502+00:00"}})})
    info = PackageLookup(session).info("crates", "serde")
    assert info.first_published.year == 2014
    assert session.calls[0][2]["User-Agent"].startswith("stratum-open/")


def test_a_404_means_missing():
    session = FakeSession({"https://pypi.org/pypi/nope-nope/json": FakeResponse(404)})
    assert PackageLookup(session).info("pypi", "nope-nope") == PackageInfo(exists=False)


@pytest.mark.parametrize("reply", [
    FakeResponse(500), FakeResponse(429), FakeResponse(200, ValueError("not json")), FakeResponse(200, ["odd"]),
    requests.Timeout("slow"), requests.ConnectionError("offline"),
])
def test_anything_else_is_unknown(reply):
    session = FakeSession({"https://pypi.org/pypi/flask/json": reply})
    assert PackageLookup(session).info("pypi", "flask") is None


def test_answers_are_cached_for_the_run():
    session = FakeSession({"https://pypi.org/pypi/flask/json": FakeResponse(200, {"releases": {}})})
    lookup = PackageLookup(session)
    assert lookup.info("pypi", "flask") == lookup.info("pypi", "Flask") == PackageInfo(True, None)
    assert len(session.calls) == 1


def test_go_modules_have_no_lookup():
    session = FakeSession({})
    assert PackageLookup(session).info("go", "github.com/spf13/cobra") is None and session.calls == []


# ── exact versions ───────────────────────────────────────────────────────


def pins(text, contents=None):
    return [(d.ecosystem, d.name, version, d.line) for d, version in find_pinned(parse_diff(text), contents)]


@pytest.mark.parametrize("path,table,old,new", [
    ("Cargo.toml", "[dependencies.zed]", "=1.0.0", "=1.0.1"),
    ("Cargo.toml", "[target.'cfg(unix)'.dev-dependencies.zed]", "=1.0.0", "=1.0.1"),
    ("pyproject.toml", "[tool.poetry.dependencies.zed]", "1.0.0", "1.0.1"),
    ("pyproject.toml", "[tool.poetry.group.dev.dependencies.zed]", "==1.0.0", "==1.0.1"),
])
def test_an_exact_version_in_a_dependencys_own_table_is_a_pin(path, table, old, new):
    ecosystem = "crates" if path == "Cargo.toml" else "pypi"
    after = [table, 'features = ["x"]', f'version = "{new}"', "", "[features]", 'version = "=9.9.9"']
    assert pins(diff(path, after, new=True)) == [(ecosystem, "zed", "1.0.1", 3)]
    bump = diff(path, after[2:3], removed=[f'version = "{old}"'], context=after[:2])
    assert pins(bump) == [(ecosystem, "zed", "1.0.1", 3)] and new_names(bump) == []
    # A version the PR didn't touch isn't one it sets.
    assert pins(diff(path, ["optional = true"], context=[table, f'version = "{new}"'])) == []


@pytest.mark.parametrize("other", [['x = """', 'version = "=1.0.0"', '"""'], ["x = '''", "[y]", "'''"], ["x = [", '    ["a"]', "]"]])
def test_a_tables_version_is_read_past_a_value_that_looks_like_one(other):
    lines = ["[dependencies.zed]", *other, 'version = "=6.6.6"']
    assert pins(diff("Cargo.toml", lines, new=True)) == [("crates", "zed", "6.6.6", len(lines))]


def test_a_table_without_a_version_has_no_pin():
    lines = ["[dependencies.zed]", "optional = true", "[dependencies.other]", 'version = "=1.0.1"', "[dependencies.last]"]
    assert pins(diff("Cargo.toml", lines, new=True)) == [("crates", "other", "1.0.1", 4)]
    assert pins(diff("Cargo.toml", lines[2:4] + ["git = 'https://github.com/me/other'"], new=True)) == []


def test_only_an_exact_requirement_is_a_pin():
    lines = [
        "requests==2.19.1", "Flask[async] == 3.0.0 ; python_version >= '3.9'  # web", "urllib3==1.26.5 \\", "    --hash=sha256:abcd",
        "idna==3.7 --hash=sha256:abcd", "django>=2.2", "numpy~=1.26.0", "click==8.*", "attrs==23.1.0,<24", "six===1.16.0", "pytz", "tzdata==banana",
        "mylib @ git+https://github.com/me/mylib.git@v1.0.0",
    ]
    assert pins(diff("requirements.txt", lines)) == [
        ("pypi", "requests", "2.19.1", 1), ("pypi", "Flask", "3.0.0", 2), ("pypi", "urllib3", "1.26.5", 3), ("pypi", "idna", "3.7", 5),
    ]


def test_a_pin_can_be_between_parentheses():
    lines = ["litellm (==1.82.8)", "rich[jupyter] ( == 13.0.0 ) ; python_version > '3.9'", "click (>=8,<9)", "flask (==3.0", "jinja2 ==3.0)", "six (===1.16.0)", "attrs (==23.1.0,<24)"]
    found = [("pypi", "litellm", "1.82.8"), ("pypi", "rich", "13.0.0")]
    assert [pin[:3] for pin in pins(diff("requirements.txt", lines))] == found
    assert [pin[:3] for pin in pins(diff("pyproject.toml", ["[project]", f"dependencies = {lines[:3]}".replace("'3.9'", "3.9")], new=True))] == found


def test_a_bump_is_a_pin_and_an_unchanged_line_is_not():
    text = diff("requirements.txt", ["requests==2.19.1"], removed=["requests==2.18.0"], context=["flask==0.12"])
    assert new_names(text) == []
    assert pins(text) == [("pypi", "requests", "2.19.1", 2)]


def test_pins_in_pyproject_are_pep_508_pins_and_bare_poetry_versions():
    lines = [
        "[project]", 'dependencies = ["requests==2.19.1", "click>=8"]', "[project.optional-dependencies]", "test = [", '    "pytest==8.0.0",', "]",
        "[tool.poetry.dependencies]", 'python = "^3.11"', 'rich = "13.0.0"', 'jinja2 = "==2.11.2"', 'httpx = "^0.27.0"',
        'pyyaml = { version = "5.3", optional = true }', 'mylocal = { path = "../mylocal" }',
    ]
    assert [(name, version) for _, name, version, _ in pins(diff("pyproject.toml", lines, new=True))] == [
        ("requests", "2.19.1"), ("pytest", "8.0.0"), ("rich", "13.0.0"), ("jinja2", "2.11.2"), ("pyyaml", "5.3"),
    ]


def test_pins_in_package_json_are_whole_versions_without_a_range():
    lines = [
        "{", '  "dependencies": {', '    "lodash": "4.17.15",', '    "minimist": "=1.2.0",', '    "lodash4": "npm:lodash@4.17.20",',
        '    "express": "^4.19.2",', '    "left-pad": "~1.3.0",', '    "react": "18.x",', '    "chalk": "4.1",', '    "debug": "latest",',
        '    "@acme/utils": "workspace:*",', '    "ms": "2.1.3 || 3.0.0"', "  }", "}",
    ]
    assert [(name, version) for _, name, version, _ in pins(diff("package.json", lines, new=True))] == [
        ("lodash", "4.17.15"), ("minimist", "1.2.0"), ("lodash", "4.17.20"),
    ]


def test_every_pin_of_a_long_line_of_requirements_is_read_fast():
    names = [f"thing{i}" for i in range(2_000)]
    start = time.process_time()
    found = pins(diff("pyproject.toml", ["[project]", f"dependencies = {[f'{name}==1.0' for name in names]}"], new=True))
    assert [name for _, name, _, _ in found] == names and time.process_time() - start < 2


def test_a_bare_cargo_version_is_a_range_and_a_go_requirement_is_a_pin():
    cargo = ["[dependencies]", 'smallvec = "=1.6.0"', 'time = { version = "= 0.1.43", features = ["std"] }', 'tokio = "1.38.0"', 'serde = "=1"']
    assert [(name, version) for _, name, version, _ in pins(diff("Cargo.toml", cargo, new=True))] == [("smallvec", "1.6.0"), ("time", "0.1.43")]
    go = ["require (", "\tgolang.org/x/crypto v0.1.0", "\tgithub.com/dgrijalva/jwt-go v3.2.0+incompatible", "\tgithub.com/a/b v1.0.0 // indirect", ")"]
    assert [(e, name, version) for e, name, version, _ in pins(diff("go.mod", go, new=True))] == [
        ("go", "golang.org/x/crypto", "0.1.0"), ("go", "github.com/dgrijalva/jwt-go", "3.2.0+incompatible"),
    ]


@pytest.mark.parametrize("ecosystem,ordered", [
    ("pypi", ["0.9", "1.0.dev1", "1.0a1", "1.0b2", "1.0rc1", "1.0", "1.0.post1", "1.0.1", "1.1", "1.10", "2.0", "1!0.1"]),
    ("npm", ["0.9.9", "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.2.0", "1.10.0", "2.0.0"]),
])
def test_versions_sort_as_their_ecosystem_sorts_them(ecosystem, ordered):
    keys = [dependencies.version_key(version, ecosystem) for version in ordered]
    assert None not in keys and keys == sorted(keys) and len(set(keys)) == len(keys)


def test_text_that_is_not_a_whole_version_has_no_key():
    assert dependencies.version_key("2.0", "pypi") == dependencies.version_key("2.0.0", "pypi") == dependencies.version_key("v2", "pypi")
    assert dependencies.version_key("1.0.0+build.5", "npm") == dependencies.version_key("v1.0.0", "go")
    for ecosystem, text in [("pypi", "banana"), ("pypi", ""), ("pypi", "2.*"), ("pypi", ">=2"), ("npm", "4.17"), ("npm", "banana"), ("npm", "^1.0.0"), ("go", "")]:
        assert dependencies.version_key(text, ecosystem) is None, (ecosystem, text)


@pytest.mark.parametrize("ecosystem,version", [("pypi", "1.{}"), ("pypi", "{}!1"), ("pypi", "1.0rc{}"), ("npm", "1.0.{}"), ("npm", "1.0.0-{}"), ("go", "v{}.0.0")])
def test_a_number_too_long_for_python_has_no_key(ecosystem, version):
    assert dependencies.version_key(version.format("1" * 4_300), ecosystem) is not None
    assert dependencies.version_key(version.format("1" * 4_301), ecosystem) is None


@pytest.mark.parametrize("ecosystem,version", [("crates", "1.0.0+{}"), ("crates", "1.0.0-a{}"), ("npm", "1.0.0-1-{}"), ("pypi", "1.0+{}")])
def test_long_digits_that_arent_read_as_a_number_dont_cost_a_version_its_key(ecosystem, version):
    assert dependencies.version_key(version.format("1" * 4_301), ecosystem) is not None


# ── findings for known vulnerabilities ───────────────────────────────────

VULNERABLE = replace(Policy(), dependencies=Dependencies(known_vulnerabilities=True))
GHSA = ("GHSA-x84v-xcm2-53pg", "GHSA-9hjg-9r4m-mvj7", "GHSA-9wx4-h78v-vm56", "GHSA-gc5v-m9x4-r6x2", "GHSA-j8r2-6x86-q33q")


class FakeAdvisories(FakeLookup):
    """A lookup that also answers for pinned versions, from a table."""

    def __init__(self, listed, answers=None):
        super().__init__(answers or {})
        self.listed = listed
        self.pins = []

    def advisories(self, pins):
        self.pins.append(list(pins))
        if isinstance(self.listed, Exception):
            raise self.listed
        return self.listed


def test_a_pin_with_advisories_is_a_finding_that_names_them_and_the_fix():
    lookup = FakeAdvisories({("pypi", "requests", "2.19.1"): Advisories(GHSA, "high", "2.33.0")})
    text = diff("requirements.txt", ["requests==2.19.1"], removed=["requests==2.18.0"], context=["flask==3.0.0"])
    (finding,) = check(text, VULNERABLE, lookup=lookup)
    assert finding.rule == "deps/vulnerable" and finding.severity == "high" and finding.category == "supply-chain"
    assert (finding.path, finding.line_start, finding.needs_human) == ("requirements.txt", 2, False)
    assert finding.title == "`requests` 2.19.1 has known vulnerabilities"
    assert "lists 5 security advisories for that version: GHSA-x84v-xcm2-53pg, GHSA-9hjg-9r4m-mvj7, GHSA-9wx4-h78v-vm56 and 2 more." in finding.detail
    assert "The most severe is rated high. 2.33.0 is the first version with all of them fixed." in finding.detail
    assert finding.suggestion == "Use 2.33.0, or a later release that has the fixes."
    assert lookup.pins == [[("pypi", "requests", "2.19.1")]], "only the added pin is asked about"


def test_one_advisory_with_no_severity_and_no_fix_is_medium_and_says_so():
    lookup = FakeAdvisories({("npm", "flatmap-stream", "0.1.1"): Advisories(("GHSA-mh6f-8j2x-4483",))})
    findings = check(diff("package.json", ['    "flatmap-stream": "0.1.1"'], context=["{", '  "dependencies": {']), VULNERABLE, lookup=lookup)
    finding = next(f for f in findings if f.rule == "deps/vulnerable")
    assert finding.severity == dependencies.UNRATED == "medium" and finding.title == "`flatmap-stream` 0.1.1 has a known vulnerability"
    assert "lists a security advisory for that version: GHSA-mh6f-8j2x-4483. OSV gives it no severity. OSV names no version with it fixed." in finding.detail
    assert "Check whether it applies" in finding.suggestion


@pytest.mark.parametrize("label", ["low", "medium", "high", "critical"])
def test_the_severity_is_the_one_osv_gives(label):
    lookup = FakeAdvisories({("pypi", "pyyaml", "5.3"): Advisories(("GHSA-6757-jp84-gxfx",), label, "5.4")})
    (finding,) = [f for f in check(diff("requirements.txt", ["pyyaml==5.3"]), VULNERABLE, lookup=lookup) if f.rule == "deps/vulnerable"]
    assert finding.severity == label and f"It is rated {label}. 5.4 is the first version with it fixed." in finding.detail


def test_a_version_too_long_to_read_costs_the_other_dependencies_nothing():
    lookup = FakeAdvisories({("pypi", "requests", "2.19.1"): Advisories(GHSA, "high", "2.33.0")}, {"nothere": PackageInfo(exists=False)})
    lines = ["requests==2.19.1", "nothere==1.0", "six==1." + "0" * 5_000]
    found = run_checks(parse_diff(diff("requirements.txt", lines, context=["flask==3.0"])), VULNERABLE, lookup=lookup)
    assert [(f.rule, f.line_start) for f in found if f.rule != "deps/new"] == [("deps/missing", 3), ("deps/vulnerable", 2)]
    assert [f.line_start for f in found if f.rule == "deps/new"] == [2, 3, 4]


def test_a_range_a_clean_pin_and_a_git_dependency_get_no_finding():
    lookup = FakeAdvisories({("pypi", "requests", "2.19.1"): Advisories(GHSA, "high", "2.33.0")})
    text = diff("requirements.txt", ["requests>=2.19.1", "urllib3==2.5.0", "requests @ git+https://github.com/psf/requests@v2.19.1"])
    assert "deps/vulnerable" not in rules(check(text, VULNERABLE, lookup=lookup))
    assert lookup.pins == [[("pypi", "urllib3", "2.5.0")]]


def test_known_vulnerabilities_are_off_unless_the_policy_turns_them_on():
    lookup = FakeAdvisories({("pypi", "requests", "2.19.1"): Advisories(GHSA, "high", "2.33.0")})
    text = diff("requirements.txt", ["requests==2.19.1"])
    assert rules(check(text, lookup=lookup)) == ["deps/new"] and lookup.pins == []
    assert rules(check(text, VULNERABLE)) == ["deps/new"], "no lookup, no question"
    assert parse_policy("").dependencies.known_vulnerabilities is False
    assert parse_policy("dependencies:\n  known_vulnerabilities: true\n").dependencies.known_vulnerabilities is True
    assert parse_policy("dependencies:\n  known_vulnerabilities: 1\n").errors == ("dependencies.known_vulnerabilities must be true or false.",)


def test_registry_lookup_off_means_osv_is_not_asked_either():
    lookup = FakeAdvisories({("pypi", "requests", "2.19.1"): Advisories(GHSA, "high", "2.33.0")})
    files = parse_diff(diff("requirements.txt", ["requests==2.19.1"]))
    off = replace(Policy(), dependencies=Dependencies(registry_lookup=False, known_vulnerabilities=True))
    assert rules(run_checks(files, off, lookup=lookup)) == ["deps/new"] and lookup.pins == []
    assert "deps/vulnerable" not in rules(dependencies.check(files, off, lookup=lookup)) and lookup.pins == [], "nor by the check called on its own"
    assert rules(run_checks(files, VULNERABLE, lookup=lookup)) == ["deps/new", "deps/vulnerable"]


@pytest.mark.parametrize("listed", [
    {}, None, ["odd"], {("pypi", "requests", "2.19.1"): "odd"}, {("pypi", "requests", "2.19.1"): Advisories(())},
    requests.ConnectionError("offline"), RuntimeError("bug in a lookup"),
])
def test_an_osv_answer_that_cant_be_used_gives_no_finding(listed):
    lookup = FakeAdvisories(listed)
    assert rules(check(diff("requirements.txt", ["requests==2.19.1"]), VULNERABLE, lookup=lookup)) == ["deps/new"]


def test_a_lookup_from_before_this_check_still_works():
    lookup = FakeLookup({"requests": PackageInfo(True, NOW - timedelta(days=5000))})  # it has `info` and nothing else
    assert rules(check(diff("requirements.txt", ["requests==2.19.1"]), VULNERABLE, lookup=lookup)) == ["deps/new"]

    class Older(PackageLookup):  # a subclass with its own constructor and its own way to fetch
        def __init__(self):
            self.asked = []

        def info(self, ecosystem, name):
            self.asked.append(name)
            return None

    older = Older()
    assert older.advisories([("pypi", "requests", "2.19.1")]) == {}
    assert rules(check(diff("requirements.txt", ["requests==2.19.1"]), VULNERABLE, lookup=older)) == ["deps/new"] and older.asked == ["requests"]


def test_the_same_pin_is_asked_once_and_pins_stop_at_the_cap(monkeypatch):
    lookup = FakeAdvisories({("pypi", "aaa", "1.0"): Advisories(("GHSA-aaaa-aaaa-aaaa",), "low", "1.1")})
    text = diff("requirements.txt", ["aaa==1.0", "bbb==1.0", "ccc==1.0"]) + diff("requirements-dev.txt", ["aaa==1.0"])
    monkeypatch.setattr(dependencies, "MAX_PINS", 2)
    found = [f for f in check(text, VULNERABLE, lookup=lookup) if f.rule == "deps/vulnerable"]
    assert lookup.pins == [[("pypi", "aaa", "1.0"), ("pypi", "bbb", "1.0")]]
    assert [(f.path, f.line_start) for f in found] == [("requirements.txt", 1), ("requirements-dev.txt", 1)]


# ── PackageLookup against a fake OSV ─────────────────────────────────────

BATCH, QUERY = "https://api.osv.dev/v1/querybatch", "https://api.osv.dev/v1/query"


class FakeOSV:
    """A session that answers OSV's two endpoints: each URL has a list of
    replies, handed out in order (the last one repeats)."""

    def __init__(self, batch=(), query=()):
        self.replies = {BATCH: list(batch), QUERY: list(query)}
        self.calls = []

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append((url, json, timeout, headers))
        replies = self.replies[url]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def record(id, *, aliases=(), label=None, spans=(), versions=(), name="requests", ecosystem="PyPI", kind="ECOSYSTEM", **extra):
    """An OSV record: `spans` are (introduced, fixed) pairs, each its own range, and `label` is the database's severity."""
    ranges = [{"type": kind, "events": [{"introduced": start}] + ([{"fixed": end}] if end else [])} for start, end in spans]
    return {
        "id": id, "aliases": list(aliases), "affected": [{"package": {"name": name, "ecosystem": ecosystem}, "ranges": ranges, "versions": list(versions)}],
        **({"database_specific": {"severity": label}} if label else {}), **extra,
    }


def listed(*ids):
    return {"vulns": [{"id": i, "modified": "2026-01-01T00:00:00Z"} for i in ids]}


REQUESTS_2_19_1 = [
    record("GHSA-x84v-xcm2-53pg", aliases=["CVE-2018-18074", "PYSEC-2018-28"], label="HIGH", spans=[("0", "2.20.0")]),
    record("PYSEC-2018-28", aliases=["CVE-2018-18074", "GHSA-x84v-xcm2-53pg"], spans=[("0", "2.20.0")], versions=["2.19.0", "2.19.1"]),
    record("GHSA-j8r2-6x86-q33q", aliases=["CVE-2023-32681"], label="MODERATE", spans=[("2.3.0", "2.31.0")]),
    record("PYSEC-2023-74", aliases=["CVE-2023-32681"], spans=[("2.3.0", "2.31.0")]),
]


def test_osv_is_sent_the_name_ecosystem_and_version_and_nothing_else():
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg"), {}, {}]})], query=[FakeResponse(200, {"vulns": REQUESTS_2_19_1})])
    found = PackageLookup(session).advisories([("pypi", "Requests", "2.19.1"), ("npm", "@babel/traverse", "7.23.2"), ("go", "golang.org/x/sync", "0.7.0")])
    assert found == {("pypi", "Requests", "2.19.1"): Advisories(("GHSA-x84v-xcm2-53pg", "GHSA-j8r2-6x86-q33q"), "high", "2.31.0")}
    asked = {"package": {"name": "requests", "ecosystem": "PyPI"}, "version": "2.19.1"}
    assert [(url, body) for url, body, _, _ in session.calls] == [
        (BATCH, {"queries": [
            asked,
            {"package": {"name": "@babel/traverse", "ecosystem": "npm"}, "version": "7.23.2"},
            {"package": {"name": "golang.org/x/sync", "ecosystem": "Go"}, "version": "0.7.0"},
        ]}),
        (QUERY, asked),  # the records are read only for the version the batch listed something for
    ]
    assert all(timeout == 10.0 and headers["User-Agent"].startswith("stratum-open/") for _, _, timeout, headers in session.calls)


def test_no_advisories_is_one_request_and_an_empty_answer():
    session = FakeOSV(batch=[FakeResponse(200, {"results": [{}, {}]})])
    assert PackageLookup(session).advisories([("pypi", "flask", "3.1.0"), ("npm", "react", "19.0.0"), ("pypi", "flask", "3.1.0")]) == {}
    assert len(session.calls) == 1
    assert PackageLookup(session).advisories([]) == {} and PackageLookup(session).advisories([("gems", "rails", "7.0.0")]) == {}
    # OSV answers for a version it can't read as if every version were meant, so one is never sent.
    assert PackageLookup(session).advisories([("npm", "lodash", "banana"), ("pypi", "requests", ""), ("npm", "lodash", "4.17")]) == {}
    assert len(session.calls) == 1, "nothing to ask, nothing sent"


def test_aliases_count_once_and_the_most_severe_comes_first():
    records = [
        record("PYSEC-2020-1", aliases=["CVE-2020-1"], spans=[("0", "1.5")]),
        record("GHSA-aaaa-aaaa-aaaa", aliases=["CVE-2020-1"], label="LOW", spans=[("0", "1.5")]),
        record("GHSA-bbbb-bbbb-bbbb", label="CRITICAL", spans=[("0", "1.2")]),
        record("PYSEC-2021-7", aliases=["CVE-2021-7"], spans=[("0", "1.1")]),  # no GHSA record: the CVE names it
        record("PYSEC-2022-9", spans=[("0", "1.3")]),
        record("GHSA-gone-gone-gone", label="CRITICAL", spans=[("0", "9.0")], withdrawn="2024-01-01T00:00:00Z"),
    ]
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("PYSEC-2020-1")]})], query=[FakeResponse(200, {"vulns": records})])
    assert PackageLookup(session).advisories([("pypi", "requests", "1.0")]) == {
        ("pypi", "requests", "1.0"): Advisories(("GHSA-bbbb-bbbb-bbbb", "GHSA-aaaa-aaaa-aaaa", "CVE-2021-7", "PYSEC-2022-9"), "critical", "1.5"),
    }


def test_no_severity_label_means_no_severity():
    records = [record("GO-2025-4116", aliases=["CVE-2025-47913"], spans=[("0", "0.43.0")], name="golang.org/x/crypto", ecosystem="Go", kind="SEMVER",
                      severity=[{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H"}])]
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GO-2025-4116")]})], query=[FakeResponse(200, {"vulns": records})])
    pin = ("go", "golang.org/x/crypto", "0.1.0")
    assert PackageLookup(session).advisories([pin]) == {pin: Advisories(("CVE-2025-47913",), None, "0.43.0")}


def test_the_fixed_version_is_clear_of_every_advisory():
    # 4.2.8 fixes the second advisory but is still inside the first one's 4.2 range, so the answer moves on to 4.2.11.
    records = [
        record("GHSA-aaaa-aaaa-aaaa", label="HIGH", spans=[("5.0", "5.0.3"), ("3.2", "3.2.25"), ("4.2", "4.2.11")], name="Django"),
        record("GHSA-bbbb-bbbb-bbbb", label="LOW", spans=[("0", "4.2.8")], name="django"),
    ]
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-aaaa-aaaa-aaaa")]})], query=[FakeResponse(200, {"vulns": records})])
    assert PackageLookup(session).advisories([("pypi", "django", "3.2.20")])[("pypi", "django", "3.2.20")].fixed == "4.2.11"


# Records of malware as api.osv.dev gave them on 2026-12-22, without their text, links and credits. MAL records
# have no severity, and their CWE sits under `affected`; GitHub's advisories list theirs at the top.
def on_npm(name, **affected):
    return {"package": {"name": name, "ecosystem": "npm", "purl": f"pkg:npm/{name}"}, **affected}


def on_pypi(name, **affected):
    return {"package": {"name": name, "ecosystem": "PyPI", "purl": f"pkg:pypi/{name}"}, **affected}


def github(severity, *cwes):
    return {"cwe_ids": list(cwes), "severity": severity, "github_reviewed": True}


CWE_506 = {"cwes": [{"cweId": "CWE-506", "name": "Embedded Malicious Code"}]}
LITELLM_1_82_8 = [
    {"id": "GHSA-53mr-6c8q-9789", "aliases": ["CVE-2026-35029", "PYSEC-2026-2597"], "database_specific": github("HIGH", "CWE-863"),
     "affected": [on_pypi("litellm", ranges=[{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.83.0"}]}])]},
    {"id": "GHSA-5mg7-485q-xm76", "database_specific": github("CRITICAL", "CWE-506"),
     "affected": [on_pypi("litellm", ranges=[{"type": "ECOSYSTEM", "events": [{"introduced": "1.82.7"}, {"last_affected": "1.82.8"}]}])]},
    {"id": "MAL-2026-2144", "aliases": ["PYSEC-2026-2"], "database_specific": {"malicious-packages-origins": []},
     "affected": [on_pypi("litellm", versions=["1.82.7", "1.82.8", "1.107.0"], database_specific=CWE_506)]},
    {"id": "PYSEC-2026-2", "aliases": ["MAL-2026-2144"],
     "affected": [on_pypi("litellm", versions=["1.82.7", "1.82.8"], ranges=[{"type": "ECOSYSTEM", "events": [{"introduced": "1.82.7"}, {"last_affected": "1.82.8"}]}])]},
    {"id": "PYSEC-2026-2597", "aliases": ["CVE-2026-35029", "GHSA-53mr-6c8q-9789"],
     "affected": [on_pypi("litellm", ranges=[{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.83.0"}]}])]},
]
DEBUG_4_4_2 = [
    {"id": "GHSA-4x49-vf9v-38px", "aliases": ["CVE-2025-59144", "GHSA-8mgj-vmr8-frr6", "MAL-2025-46974"], "database_specific": github("HIGH", "CWE-506"),
     "affected": [on_npm("debug", versions=["4.4.2"], ranges=[{"type": "SEMVER", "events": [{"introduced": "4.4.2"}, {"fixed": "4.4.3"}]}])]},
    {"id": "MAL-2025-46974", "aliases": ["CVE-2025-59144", "GHSA-4x49-vf9v-38px", "GHSA-8mgj-vmr8-frr6"], "database_specific": {"malicious-packages-origins": []},
     "affected": [on_npm("debug", versions=["4.4.2"], database_specific=CWE_506)]},
]
EVENT_STREAM_3_3_6 = [
    {"id": "GHSA-mh6f-8j2x-4483", "database_specific": github("CRITICAL", "CWE-506"),
     "affected": [on_npm("event-stream", versions=["3.3.6"], ranges=[{"type": "SEMVER", "events": [{"introduced": "3.3.6"}, {"fixed": "4.0.0"}]}]),
                  on_npm("flatmap-stream", ranges=[{"type": "SEMVER", "events": [{"introduced": "0"}]}])]},
]
FLATMAP_STREAM_0_1_1 = [
    {"id": "GHSA-9x64-5r7x-2q53", "database_specific": github("CRITICAL", "CWE-506"), "affected": [on_npm("flatmap-stream", versions=["0.1.1"])]},
    *EVENT_STREAM_3_3_6,
    {"id": "MAL-2025-20690", "database_specific": {"malicious-packages-origins": None},
     "affected": [on_npm("flatmap-stream", ranges=[{"type": "SEMVER", "events": [{"introduced": "0"}]}])]},
]
UA_PARSER_JS_0_7_29 = [
    {"id": "GHSA-pjwm-rvh2-c87w", "aliases": ["CVE-2021-4229"], "database_specific": github("HIGH", "CWE-506", "CWE-912"),
     "affected": [on_npm("ua-parser-js", versions=[bad], ranges=[{"type": "SEMVER", "events": [{"introduced": bad}, {"fixed": good}]}])
                  for bad, good in (("0.7.29", "0.7.30"), ("0.8.0", "0.8.1"), ("1.0.0", "1.0.1"))]},
]


def osv_findings(ecosystem, name, version, records):
    """What the check says of one pin when OSV answers with `records`."""
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed(*(r["id"] for r in records))]})], query=[FakeResponse(200, {"vulns": records})])
    text = diff("requirements.txt", [f"{name}=={version}"]) if ecosystem == "pypi" else diff("package.json", ["{", '  "dependencies": {', f'    "{name}": "{version}"', "  }", "}"])
    return [f for f in check(text, VULNERABLE, lookup=PackageLookup(session)) if f.rule not in ("deps/new", "deps/lookalike")]


@pytest.mark.parametrize("ecosystem,name,version,records,named", [
    ("pypi", "litellm", "1.82.8", LITELLM_1_82_8, "GHSA-5mg7-485q-xm76, MAL-2026-2144"),
    ("npm", "debug", "4.4.2", DEBUG_4_4_2, "MAL-2025-46974"),  # GitHub's record is an alias: one record, under its MAL id
    ("npm", "event-stream", "3.3.6", EVENT_STREAM_3_3_6, "GHSA-mh6f-8j2x-4483"),  # these two have no MAL record
    ("npm", "ua-parser-js", "0.7.29", UA_PARSER_JS_0_7_29, "GHSA-pjwm-rvh2-c87w"),
    ("npm", "flatmap-stream", "0.1.1", FLATMAP_STREAM_0_1_1, "GHSA-9x64-5r7x-2q53, GHSA-mh6f-8j2x-4483, MAL-2025-20690"),
])
def test_a_version_osv_lists_as_malicious_is_critical_and_not_to_be_installed(ecosystem, name, version, records, named):
    (finding,) = osv_findings(ecosystem, name, version, records)
    assert (finding.rule, finding.severity, finding.category, finding.needs_human) == ("deps/malicious", "critical", "supply-chain", True)
    assert finding.title == f"`{name}` {version} is listed as malicious"
    assert f"lists that version as malicious: {named}. " in finding.detail
    assert finding.suggestion.startswith("Don't install it. Use a version ")
    assert "Unless you know and trust `" in finding.suggestion


def test_a_malicious_versions_other_advisories_are_counted_apart():
    (finding,) = osv_findings("pypi", "litellm", "1.82.8", LITELLM_1_82_8)
    assert finding.detail.endswith("OSV also lists another security advisory for that version.") and "GHSA-53mr-6c8q-9789" not in finding.detail
    (finding,) = osv_findings("npm", "debug", "4.4.2", DEBUG_4_4_2)
    assert "OSV also lists" not in finding.detail


def test_a_withdrawn_malware_record_doesnt_count():
    ghsa, mal = DEBUG_4_4_2
    withdrawn = {**mal, "withdrawn": "2025-10-01T00:00:00Z"}
    assert osv_findings("npm", "debug", "4.4.2", [withdrawn]) == []
    ordinary = {**ghsa, "database_specific": github("HIGH", "CWE-79")}  # still names the withdrawn record as an alias
    (finding,) = osv_findings("npm", "debug", "4.4.2", [ordinary, withdrawn])
    assert (finding.rule, finding.severity, finding.needs_human) == ("deps/vulnerable", "high", False) and "GHSA-4x49-vf9v-38px" in finding.detail


def test_a_version_with_a_mal_id_is_read_before_the_ordinary_ones(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_VULNERABLE", 1)
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg"), listed(*(r["id"] for r in LITELLM_1_82_8))]})],
                      query=[FakeResponse(200, {"vulns": LITELLM_1_82_8})])
    found = PackageLookup(session).advisories([("pypi", "requests", "2.19.1"), ("pypi", "litellm", "1.82.8")])
    assert list(found) == [("pypi", "litellm", "1.82.8")]
    assert [body.get("version") for _, body, _, _ in session.calls] == [None, "1.82.8"]


class FakeRegistryAndOSV(FakeOSV):
    """One package on its registry, with OSV's records that match its newest version."""

    def __init__(self, data, records=()):
        super().__init__(batch=[FakeResponse(200, {"results": [listed(*(r["id"] for r in records)) if records else {}]})], query=[FakeResponse(200, {"vulns": list(records)})])
        self.data = data

    def get(self, url, timeout=None, headers=None):
        return FakeResponse(200, self.data)

    def asked(self):
        return [(q["package"]["name"], q["version"]) for url, body, _, _ in self.calls if url == BATCH for q in body["queries"]]


def on_pypi_now(newest, *versions, yanked=(), uploaded="2020-01-01T00:00:00Z"):
    return {"info": {"version": newest}, "releases": {v: [{"upload_time_iso_8601": uploaded, "yanked": v in yanked}] for v in versions}}


def on_npm_now(newest, *versions, created="2020-01-01T00:00:00Z"):
    return {"dist-tags": {"latest": newest}, "versions": {v: {} for v in versions}, "time": {"created": created}}


def package_json(name, spec):
    return diff("package.json", ["{", '  "dependencies": {', f'    "{name}": "{spec}"', "  }", "}"])


FONTUS = [{"id": "MAL-2026-18271", "affected": [on_pypi("fontus", versions=["0.0.1", "0.0.2", "0.0.3"])]}]  # half of PyPI's MAL records only list versions
ELECTORN = [{"id": "MAL-2025-19413", "affected": [on_npm("electorn", ranges=[{"type": "SEMVER", "events": [{"introduced": "0"}]}])]}]
LITELLM_TODAY = on_pypi_now("1.114.2", "1.82.6", "1.114.2")


@pytest.mark.parametrize("text,data,records,registry", [
    (diff("requirements.txt", ["fontus>=0.0.1"]), on_pypi_now("0.0.3", "0.0.1", "0.0.2", "0.0.3"), FONTUS, "PyPI"),
    (diff("requirements.txt", ["fontus"]), on_pypi_now("0.0.3", "0.0.3", "0.1.0", yanked=["0.1.0"]), FONTUS, "PyPI"),  # no range installs a yanked version
    (package_json("electorn", "^1.0.0"), on_npm_now("1.0.1", "1.0.0", "1.0.1", created="2026-11-09T00:00:00Z"),
     [*ELECTORN, record("GHSA-aaaa-aaaa-aaaa", name="electorn", ecosystem="npm", kind="SEMVER", spans=[("0", None)])], "npm"),
])
def test_a_new_package_whose_every_version_is_malicious_is_critical_whatever_the_range(text, data, records, registry):
    session = FakeRegistryAndOSV(data, records)
    (finding,) = dedupe(check(text, VULNERABLE, lookup=PackageLookup(session)))  # in place of deps/new, deps/lookalike and deps/young
    name = records[0]["affected"][0]["package"]["name"]
    assert (finding.rule, finding.severity, finding.needs_human, finding.title) == ("deps/malicious", "critical", True, f"`{name}` is listed as malicious")
    assert f"lists every version of it on {registry} as malicious: {records[0]['id']}. " in finding.detail
    assert finding.suggestion.startswith("Don't install it. ") and ("If you meant `electron`, fix the name." in finding.suggestion) == (name == "electorn")
    assert "Unless you know" not in finding.suggestion and "OSV also lists" not in finding.detail
    assert len(session.calls) == 2


def test_a_good_package_whose_newest_version_is_malicious_is_high_and_names_it():
    """litellm on 24 March 2026, before PyPI removed the two bad versions."""
    session = FakeRegistryAndOSV(on_pypi_now("1.82.8", "1.82.6", "1.82.7", "1.82.8"), LITELLM_1_82_8)
    (finding,) = dedupe(check(diff("requirements.txt", ["litellm>=1.80"]), VULNERABLE, lookup=PackageLookup(session)))
    assert (finding.rule, finding.severity, finding.needs_human) == ("deps/malicious", "high", True)
    assert finding.title == "The newest version of `litellm` is listed as malicious"
    assert "lists 1.82.8, the newest on PyPI, as malicious: GHSA-5mg7-485q-xm76, MAL-2026-2144. " in finding.detail
    assert finding.suggestion.startswith("Don't install 1.82.8. Pin `litellm` to a version those records don't cover.")


DPDGROUP_CSS = [{"id": "MAL-2026-13444", "affected": [on_npm("dpdgroup-css", versions=["2.0.1"])]}]  # malicious as a whole; 2.0.0 is the same publisher's


@pytest.mark.parametrize("spec", ["^2.0.0", "2.0.1"])
def test_a_record_for_some_versions_doesnt_vouch_for_the_others(spec):
    session = FakeRegistryAndOSV(on_npm_now("2.0.1", "2.0.0", "2.0.1", created="2026-11-01T00:00:00Z"), DPDGROUP_CSS)
    findings = check(package_json("dpdgroup-css", spec), VULNERABLE, lookup=PackageLookup(session))
    assert rules(findings) == ["deps/new", "deps/young", "deps/malicious"]
    assert "Unless you know and trust `dpdgroup-css`, don't use it at all: " in findings[-1].suggestion
    assert rules(dedupe(findings)) == ["deps/malicious"]  # what a review shows of them


def test_a_package_with_every_release_yanked_isnt_called_malicious_as_a_whole():
    session = FakeRegistryAndOSV(on_pypi_now("0.0.3", "0.0.3", yanked=["0.0.3"]), FONTUS)
    (finding,) = dedupe(check(diff("requirements.txt", ["fontus"]), VULNERABLE, lookup=PackageLookup(session)))
    assert (finding.severity, finding.title) == ("high", "The newest version of `fontus` is listed as malicious")


def test_a_bad_release_that_is_gone_says_nothing_about_a_range():
    """OSV is asked about the newest version: by name alone, it gives litellm's MAL record for good."""
    session = FakeRegistryAndOSV(LITELLM_TODAY)
    assert rules(check(diff("requirements.txt", ["litellm>=1.80"]), VULNERABLE, lookup=PackageLookup(session))) == ["deps/new"]
    assert session.asked() == [("litellm", "1.114.2")]


def test_ordinary_advisories_say_nothing_about_a_range():
    session = FakeRegistryAndOSV(on_pypi_now("2.19.1", "2.19.1"), REQUESTS_2_19_1)
    assert rules(check(diff("requirements.txt", ["requests>=2"]), VULNERABLE, lookup=PackageLookup(session))) == ["deps/new"]


@pytest.mark.parametrize("spec", ["^0.0.1-security", "latest"])
def test_a_range_that_gets_npms_empty_placeholder_is_not_malware(spec):
    session = FakeRegistryAndOSV(on_npm_now("0.0.1-security", "0.0.1-security", "0.0.0", "0.0.2"), FS)
    assert rules(check(package_json("fs", spec), VULNERABLE, lookup=PackageLookup(session))) == ["deps/new"] and session.calls == []


def test_a_pinned_new_package_is_asked_about_at_its_pin_and_gets_one_finding():
    session = FakeRegistryAndOSV(LITELLM_TODAY, LITELLM_1_82_8)
    (finding,) = dedupe(check(diff("requirements.txt", ["litellm==1.82.8"]), VULNERABLE, lookup=PackageLookup(session)))
    assert session.asked() == [("litellm", "1.82.8")] and finding.title == "`litellm` 1.82.8 is listed as malicious"


def test_the_other_packages_in_the_file_keep_their_findings():
    listing = {("npm", "electorn", "1.0.1"): Advisories(("MAL-2025-19413",), malicious=("MAL-2025-19413",), malicious_spans=(((), None, None),))}
    lookup = FakeAdvisories(listing, {"electorn": PackageInfo(True, None, "1.0.1", ("1.0.1",)), "ghost": PackageInfo(False), "chalk": PackageInfo(True, None, "6.0.1", ("6.0.1",))})
    text = diff("package.json", ["{", '  "dependencies": {', '    "electorn": "^1.0.0",', '    "ghost": "^1.0.0",', '    "chalk": "^6.0.0"', "  }", "}"])
    findings = check(text, VULNERABLE, lookup=lookup)
    assert [(f.rule, f.line_start) for f in findings if f.line_start != 3] == [("deps/new", 4), ("deps/missing", 4), ("deps/new", 5)]
    assert [f.rule for f in dedupe(findings) if f.line_start == 3] == ["deps/malicious"]
    assert lookup.pins == [[("npm", "electorn", "1.0.1"), ("npm", "chalk", "6.0.1")]]
    lookup.pins.clear()
    assert "deps/malicious" not in rules(check(text, lookup=lookup)) and lookup.pins == [], "off unless the policy asks"


def test_the_newest_version_is_the_registrys_own_choice():
    def info(ecosystem, data):
        found = PackageLookup(FakeRegistryAndOSV(data)).info(ecosystem, "x")
        return found.newest, found.versions

    assert info("pypi", on_pypi_now("1.1", "1.0", "1.1", "2.0rc1", "1.2", yanked=["1.2"])) == ("1.1", ("1.0", "1.1", "2.0rc1"))
    assert info("npm", on_npm_now("1.1.0", "1.0.0", "1.1.0", "2.0.0-beta.1")) == ("1.1.0", ("1.0.0", "1.1.0", "2.0.0-beta.1"))
    crate = {"crate": {"default_version": "0.1.10"}, "versions": [{"num": "0.1.10", "yanked": False}, {"num": "0.1.9", "yanked": True}]}
    assert info("crates", crate) == ("0.1.10", ("0.1.10",))
    for odd in ({}, {"dist-tags": "odd"}, {"dist-tags": {"latest": 7}, "versions": {}}, {"time": {"unpublished": {}}}):
        assert info("npm", odd) == (None, ())


FS = [{"id": "MAL-2025-21003", "affected": [on_npm("fs", ranges=[{"type": "SEMVER", "events": [{"introduced": "0"}]}])]}]


CROSSENV = [{"id": "GHSA-c2m4-w5hm-vqjw", "aliases": ["CVE-2017-16074"], "database_specific": github("HIGH", "CWE-506"),
             "affected": [on_npm("crossenv", ranges=[{"type": "SEMVER", "events": [{"introduced": "0"}, {"last_affected": "1.0.1"}]}])]}]


def test_a_pin_to_npms_empty_placeholder_is_not_malware():
    """OSV's record for `fs` covers every version, and `"fs": "0.0.1-security"` is in thousands of package.json files."""
    assert osv_findings("npm", "fs", "0.0.1-security", FS) == [] == osv_findings("npm", "electorn", "0.0.1-security.1", FS)
    assert osv_findings("npm", "crossenv", "0.0.2-security", CROSSENV) == [], "npm's own placeholder isn't always 0.0.1"


@pytest.mark.parametrize("odd", [["odd"], [{"modified": "no id"}], 7])
def test_an_odd_entry_in_the_batch_answer_doesnt_cost_the_other_pins_theirs(odd):
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg"), {"vulns": odd}]})],
                      query=[FakeResponse(200, {"vulns": REQUESTS_2_19_1}), FakeResponse(400)])
    found = PackageLookup(session).advisories([("pypi", "requests", "2.19.1"), ("pypi", "flask", "3.1.0")])
    assert list(found) == [("pypi", "requests", "2.19.1")]


@pytest.mark.parametrize("records", [
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", None)])],  # every version is affected
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", "2.0")]), record("GHSA-bbbb-bbbb-bbbb", spans=[("0", None)])],  # one of two has no fix
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", "2.0")], name="another-package")],  # the range is for a different package
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", "2.0")], ecosystem="npm")],
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", "c45d7c49ea75133e52ab22a8e9e13173938e36ff")], kind="GIT")],  # commits, not versions
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("0", "the next release")])],
    [record("GHSA-aaaa-aaaa-aaaa", spans=[("1.5", "2.0")])],  # listed for 1.0, but by no range around it
    [{"id": "GHSA-aaaa-aaaa-aaaa", "affected": "odd"}],
    [{"id": "GHSA-aaaa-aaaa-aaaa", "affected": [{"package": {"name": "requests", "ecosystem": "PyPI"}, "ranges": [
        {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"last_affected": "1.4"}]}]}]}],
])
def test_no_fixed_version_is_named_unless_osv_states_one_for_every_advisory(records):
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-aaaa-aaaa-aaaa")]})], query=[FakeResponse(200, {"vulns": records})])
    (found,) = PackageLookup(session).advisories([("pypi", "requests", "1.0")]).values()
    assert found.fixed is None and found.ids[0] == "GHSA-aaaa-aaaa-aaaa"


@pytest.mark.parametrize("reply", [
    FakeResponse(200, ValueError("not json")), FakeResponse(200, ["odd"]), FakeResponse(200, {"results": "odd"}), FakeResponse(200, {"results": []}),
    FakeResponse(200, {"results": [{}, {}]}), FakeResponse(200, {}), FakeResponse(400, {"code": 3, "message": "invalid ecosystem"}), FakeResponse(404),
])
def test_an_odd_answer_from_osv_is_unknown_and_is_not_asked_again(reply):
    session = FakeOSV(batch=[reply])
    assert PackageLookup(session).advisories([("pypi", "requests", "2.19.1")]) == {}
    assert len(session.calls) == 1


@pytest.mark.parametrize("failure", [requests.Timeout("slow"), requests.ConnectionError("offline"), FakeResponse(500), FakeResponse(429)])
def test_osv_out_of_reach_is_tried_once_more_and_then_left(failure):
    session = FakeOSV(batch=[failure])
    assert PackageLookup(session).advisories([("pypi", "requests", "2.19.1")]) == {}
    assert [url for url, _, _, _ in session.calls] == [BATCH, BATCH]

    answers = FakeResponse(200, {"vulns": REQUESTS_2_19_1})
    session = FakeOSV(batch=[failure, FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg")]})], query=[answers])
    assert len(PackageLookup(session).advisories([("pypi", "requests", "2.19.1")])) == 1, "the second try answered"


def test_one_retry_covers_the_whole_call():
    hits = {"results": [listed("GHSA-x84v-xcm2-53pg")] * 3}
    session = FakeOSV(batch=[requests.Timeout("slow"), FakeResponse(200, hits)], query=[FakeResponse(200, {"vulns": REQUESTS_2_19_1}), requests.Timeout("slow")])
    found = PackageLookup(session).advisories([("pypi", "requests", version) for version in ("2.19.1", "2.19.0", "2.18.4")])
    assert list(found) == [("pypi", "requests", "2.19.1")]
    assert [url for url, _, _, _ in session.calls] == [BATCH, BATCH, QUERY, QUERY], "the retry was spent, so the first failure after it ends the asking"


def test_records_are_read_for_a_capped_number_of_versions(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_VULNERABLE", 2)
    versions = ["2.19.1", "2.19.0", "2.18.4"]
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg")] * 3})], query=[FakeResponse(200, {"vulns": REQUESTS_2_19_1})])
    found = PackageLookup(session).advisories([("pypi", "requests", version) for version in versions])
    assert [version for _, _, version in found] == versions[:2] and len(session.calls) == 3


@pytest.mark.parametrize("reply", [
    FakeResponse(200, {"vulns": REQUESTS_2_19_1, "next_page_token": "more"}), FakeResponse(200, {"vulns": "odd"}), FakeResponse(200, {}),
    FakeResponse(200, {"vulns": [{"modified": "no id"}, "odd"]}), FakeResponse(400),
])
def test_records_that_cant_be_read_in_full_give_no_answer(reply):
    session = FakeOSV(batch=[FakeResponse(200, {"results": [listed("GHSA-x84v-xcm2-53pg")]})], query=[reply])
    assert PackageLookup(session).advisories([("pypi", "requests", "2.19.1")]) == {}


def test_a_session_that_can_only_get_gives_no_advisories():
    session = FakeSession({})  # built for the registries: it has no `post`
    assert PackageLookup(session).advisories([("pypi", "requests", "2.19.1")]) == {}
