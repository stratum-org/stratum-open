"""Every pattern that reads a PR's text or the model's answer takes time in proportion to its length. Each case
is the shape that made one of them start over from every character of a long line."""

from __future__ import annotations

import time

import pytest

from stratum_open.areas import _BUILD_OUTPUT, areas
from stratum_open.checks import patterns, tests_weakened
from stratum_open.checks.common import is_test_path
from stratum_open.model import _FENCE_ANYWHERE, parse_json, salvage
from stratum_open.policy import _FORBID
from stratum_open.replay import closing_issues
from stratum_open.repo import hotspots, unknown_names
from stratum_open.repo.graph import parse_imports
from stratum_open.triage import description_length

LENGTH = 80_000


def line(start: str, unit: str, end: str = "", length: int = LENGTH) -> str:
    return start + unit * (length // len(unit)) + end


CASES = {
    "areas": (areas, line("", "spec/")),
    "areas test name": (areas, line("", ".spec", "/a")),
    "build output": (_BUILD_OUTPUT.search, line("//# sourceMappingURL=", " ", "\nx")),
    "test path": (is_test_path, line("", ".spec", "/a")),
    "secret without quotes": (patterns._UNQUOTED.findall, line("", "#token=", "'")),
    "secret without a value": (patterns._UNQUOTED.findall, line("ENV TOKEN", " ", "'")),
    "generated value": (patterns._generated, line("", "a12")),
    "shell option": (patterns._JS_SHELL_OPTION.findall, line("", "spawn(")),
    "go shell": (patterns._GO_SHELL.search, line("", "exec.Command(")),
    "sql": (patterns._SQL.search, line("", "select ")),
    "uppercase sql": (patterns._SQL_UPPER.search, line("", "SELECT ")),
    "own sql tag": (patterns._OWN_SQL_TAG.search, line("", "sql=(", length=3 * LENGTH)),
    "cors header": (patterns._CORS[0].search, line("access-control-allow-origin", " ", "x")),
    "cors origins": (patterns._CORS[1].search, line("origins:", " ", "x")),
    "cors options": (patterns._CORS[3].search, line("", "cors({")),
    "test function": (tests_weakened._FUNCTION["javascript"].match, line("const a = (", "):")),
    "assertion": (tests_weakened._ASSERTION["javascript"].search, line("", "assert.")),
    "pytest marker": (tests_weakened._PY_MARK.search, line("", "mark.")),
    "test callback": (tests_weakened._JS_CALLBACK.match, line("", " ", "x")),
    "go subtest": (tests_weakened._GO_SUBTEST.search, line("", ".Run(")),
    "tolerance": (tests_weakened._tolerances, line("InDelta(,", "0", "x")),
    "tolerance calls": (tests_weakened._tolerances, line("", "InDelta(1, ")),
    "fence in the answer": (_FENCE_ANYWHERE.findall, line("", "```\nx")),
    "brackets in the answer": (parse_json, line("", "{", "}", length=LENGTH // 8)),
    "findings in the answer": (salvage, line('"findings":', " ")),
    "backslashes in the answer": (parse_json, line('{"findings": "', "\\d")),
    "boundary rule": (_FORBID.match, line("a -> b", " ", "!")),
    "comment in a PR body": (description_length, line("", "<!--")),
    "code in a PR body": (description_length, line("", "```` `")),
    "blank lines in a PR body": (description_length, line("x", "\n", "x")),
    "closing keyword": (lambda text: closing_issues({"body": text}, "main", "owner/repo"), line("", "<!--")),
    "python string": (lambda text: parse_imports("a.py", text), line("import a\n", "\\'")),
    "python double quotes": (lambda text: parse_imports("a.py", text), line("import a\n", '\\"')),
    "python import": (lambda text: parse_imports("a.py", text), line("from ", ".", "- import a")),
    "python import spaces": (lambda text: parse_imports("a.py", text), line("from ", " ", "- import a")),
    "python import unclosed": (lambda text: parse_imports("a.py", text), line("", "from a import (\n", length=4 * LENGTH)),
    "python import continued": (lambda text: parse_imports("a.py", text), line("", "import a \\\n")),
    "javascript string": (lambda text: parse_imports("a.js", text), line("import 'a'\n", "\\'")),
    "javascript double quotes": (lambda text: parse_imports("a.js", text), line("import 'a'\n", '\\"')),
    "javascript backticks": (lambda text: parse_imports("a.js", text), line("import 'a'\n", "\\`")),
    "javascript comment": (lambda text: parse_imports("a.js", text), line("import 'a'\n", "/* ")),
    "javascript import": (lambda text: parse_imports("a.js", text), line("import ", " ")),
    "javascript imports": (lambda text: parse_imports("a.js", text), line("", "import ")),
    "javascript names": (lambda text: parse_imports("a.js", text), line("", "reimport ")),
    "measured python": (lambda text: hotspots._code("a.py", text), line("", "\\'")),
    "measured javascript": (lambda text: hotspots._code("a.js", text), line("", "\\'")),
    "measured double quotes": (lambda text: hotspots._code("a.js", text), line("", '\\"')),
    "measured template": (lambda text: hotspots._code("a.js", text), line("", "`\\")),
    "measured continued template": (lambda text: hotspots._code("a.js", text), line("", "`\\", "\n")),
    "python version": (unknown_names._VERSION_ITEM.match, line("", " ", "x")),
}


@pytest.mark.parametrize("case", CASES)
def test_a_long_line_is_read_in_linear_time(case):
    read, text = CASES[case]
    started = time.process_time()
    read(text)
    assert time.process_time() - started < 1
