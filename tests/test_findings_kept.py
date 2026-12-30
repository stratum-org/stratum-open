"""Several reviews of one PR: a finding is dropped, closed or stops asking for
a maintainer only when what it says is no longer so."""

import base64
import collections
import copy
import dataclasses
import inspect
import itertools
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from fakes import FakeGitHub, FakeModel

from stratum_open import runner
from stratum_open.checks import PackageInfo, PackageLookup, bandit, dependencies, run_checks
from stratum_open.diff import WITHHELD, parse_diff
from stratum_open.engine import PATH_RULES, analyze, settle
from stratum_open.findings import Finding
from stratum_open.github import commands, publish
from stratum_open.github.api import GitHubError
from stratum_open.gitlab.api import _git_diff
from stratum_open.policy import parse_policy
from stratum_open.runner import Context, post_early, review_pull
from stratum_open.storage import SQLiteStorage

BOT = "stratum[bot]"


def new_file(path, *lines):
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def said(code, title, severity="medium", category="bug", path="app/a.py"):
    """One finding in a model's reply."""
    return {"file": path, "code": code, "title": title, "severity": severity, "category": category, "detail": f"{title}, said the model."}


class Registry:
    def __init__(self, missing=()):
        self.missing = missing

    def info(self, ecosystem, name):
        return PackageInfo(name not in self.missing)


class PR:
    def __init__(self, diff, policy="", **context):
        self.gh = FakeGitHub(diff=diff)
        self.heads = (f"{n:040x}" for n in itertools.count(1))
        self.context = {"policy": parse_policy("triage:\n  enabled: true\n" + policy), "log": print, **context}

    def push(self, diff, *changed):
        old, new = self.gh.pulls[7]["head"]["sha"], next(self.heads)
        self.gh.move_head(7, new, diff)
        self.gh.compare[old, new] = list(changed)

    def ctx(self, *findings):
        """A model that gives `findings` once, and nothing when it's asked again."""
        return Context(gh=self.gh, bot=BOT, model=FakeModel(json.dumps({"summary": "s", "matches_description": "yes", "findings": findings})), **self.context)

    def review(self, *findings, **kwargs):
        """The findings of a review, by rule, and the label and conclusion it gives."""
        outcome = review_pull(self.ctx(*findings), 7, **kwargs)
        return [f.rule for f in outcome.findings], *self.gh.labels[7], self.gh.checks[-1]["conclusion"]

    def review_of(self, head, diff, *findings):
        """`review` of a commit that is no longer the PR's head, as when the push comes while it's posting."""
        now = self.gh.pulls[7]["head"]["sha"], self.gh.diff
        self.gh.move_head(7, head, diff)
        self.review(*findings)
        self.gh.move_head(7, *now)

    def comment(self, body, reply_to=""):
        """A maintainer's comment on the PR, or in the thread with the title `reply_to`."""
        self.gh.permissions["erin"] = "write"
        comment = {"id": 555, "body": body, "user": {"login": "erin", "type": "User"}}
        event, payload = "issue_comment", {"issue": {"number": 7, "pull_request": {}}}
        if reply_to:
            comment["in_reply_to_id"] = self.gh.threads[[title for title, _ in self.threads()].index(reply_to)]["comments"][0]["id"]
            event, payload = "pull_request_review_comment", {"pull_request": {"number": 7}}
        commands.handle(self.ctx(), event, {"action": "created", "comment": comment, **payload})

    def state(self):
        return publish.State.decode(self.gh.issue_comments(7)[-1]["body"])

    def midway(self, run):
        """Calls `run` during the next review, once the engine is done."""
        def linked_issues(number):
            del self.gh.linked_issues
            run()
            return self.gh.linked_issues(number)

        self.gh.linked_issues = linked_issues

    def ignore_midway(self, rule, fingerprint=None):
        self.midway(lambda: commands._record_ignore(self.gh, 7, BOT, fingerprint=fingerprint, rule=rule))

    def threads(self):
        """Each thread's title, and the reason it was closed for ("" while it's open)."""
        shown = [t["comments"][0]["body"].split("\n") for t in self.gh.threads]
        return [(lines[0].strip("~").replace("**", "").replace("`", "").split(": ", 1)[1], lines[2].strip("*") if publish.RESOLVED_MARKER in lines else "") for lines in shown]


def fail_once(gh, method):
    """The next call of `method` fails, as when GitHub answers 502 to each try."""
    def fail(*args, **kwargs):
        delattr(gh, method)
        raise GitHubError(502, "Server Error")

    setattr(gh, method, fail)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(commands, "_pause", lambda seconds: None)


HUMAN, READY = "triage: needs a maintainer", "triage: ready"


def test_what_the_model_says_of_a_new_dependency_doesnt_make_the_pr_ready():
    for category in ("dependency", "security"):
        pr = PR(new_file("requirements.txt", "leftpadx"))
        unpinned = said("leftpadx", "Not pinned", category=category, path="requirements.txt")
        assert pr.review(unpinned) == (["model:not-pinned", "deps/new"], HUMAN, "success")


def test_a_finding_on_a_line_that_starts_like_a_diffs_marks_stays_while_the_line_does():
    for line, changed in (("        100 - rate", "        rate"), ("+ item one", "item one")):
        code = new_file("app/a.py", "first", line, "last")
        pr = PR(code)
        assert pr.review(said(line, "Negative over 100"))[0] == ["model:negative-over-100"]
        pr.push(code + new_file("b.txt", "b"), "b.txt")
        assert pr.review()[0] == ["model:negative-over-100"] and pr.threads() == [("Negative over 100", "")]
        pr.push(code.replace(line, changed), "app/a.py")
        assert pr.review()[0] == [] and pr.threads() == [("Negative over 100", "Resolved: the code this was about has changed.")]


def test_a_finding_on_a_file_that_replaced_a_symlink_stays():
    # git writes the change as two entries for one path: the link deleted, then the file added.
    link = "diff --git a/conf.py b/conf.py\ndeleted file mode 120000\n--- a/conf.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-shared/conf.py\n\\ No newline at end of file\n"
    code = link + new_file("conf.py", "import os", "DEBUG = os.environ.get('DBUG')")
    pr = PR(code)
    assert pr.review(said("DEBUG = os.environ.get('DBUG')", "Debug is never on", path="conf.py"))[0] == ["model:debug-is-never-on"]
    pr.push(code + new_file("b.txt", "b"), "b.txt")
    assert pr.review()[0] == ["model:debug-is-never-on"] and pr.threads() == [("Debug is never on", "")]
    pr.push(code.replace("DBUG", "DEBUG"), "conf.py")
    assert pr.review()[0] == [] and pr.threads() == [("Debug is never on", "Resolved: the code this was about has changed.")]


def test_a_finding_on_long_code_stays_until_any_of_it_changes():
    # The state holds only the start of the code: a few of the lines, part of the only one, all but the last.
    for lines in ([f"    total_{n} = rate_{n} * {'x' * 60}" for n in range(6)], ["    rows = [" + "1, " * 200 + "]"], ["y" * 299, "z = 1"]):
        pr = PR(new_file("app/a.py", "def f():", *lines))
        kept = (["model:returns-other-people-s-rows"], "triage: needs work", "failure")
        assert pr.review(said("\n".join(lines), "Returns other people's rows", "critical", "security")) == kept
        assert pr.review() == kept  # the same commit again, as when CI finishes
        moved = new_file("app/a.py", "import os", "", "def f():", *lines)
        pr.push(moved, "app/a.py")
        assert pr.review() == kept and pr.threads() == [("Returns other people's rows", "")]
        pr.push(moved.replace("\n+" + lines[-1], "\n+\n+" + lines[-1]).replace(f"+1,{len(lines) + 3} @@", f"+1,{len(lines) + 4} @@"), "app/a.py")
        assert pr.review() == kept and pr.threads() == [("Returns other people's rows", "")]  # a blank line isn't a fix
        pr.push(moved.replace(lines[-1], lines[-1] + "  # fixed"), "app/a.py")
        assert pr.review() == ([], READY, "success")
        assert pr.threads() == [("Returns other people's rows", "Resolved: the code this was about has changed.")]


SHELL = ["def pack(name):", '    subprocess.run("tar xf " + name, shell=True)', "    return name"]
COVERED = "Covered by another finding on the same lines."


@pytest.mark.parametrize("after", [
    "diff --git a/app/a.py b/app/a.py\ndeleted file mode 100644\n--- a/app/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 0\n",
    "diff --git a/app/a.py b/app/a.py\nnew file mode 100644\nindex 0000000..e69de29\n",
    "diff --git a/app/a.py b/app/a.py\nold mode 100644\nnew mode 100755\n",
    "diff --git a/app/a.py b/app/a.py\nnew file mode 160000\n--- /dev/null\n+++ b/app/a.py\n@@ -0,0 +1 @@\n+Subproject commit 1234567\n",
], ids=["deleted", "emptied", "mode", "submodule"])
def test_a_finding_about_a_whole_file_goes_once_nothing_of_the_file_is_left_to_read(after):
    other = new_file("app/b.py", "y = 2")
    pr = PR(new_file("app/a.py", "x = 1") + other)
    first = pr.review(said("", "Nothing closes the socket", "critical"))
    assert first == (["model:nothing-closes-the-socket"], "triage: needs work", "failure")
    pr.push(new_file("app/a.py", "x = 1") + other + new_file("c.txt", "c"), "c.txt")
    assert pr.review() == first
    pr.push(after + other, "app/a.py", "c.txt")
    assert pr.review() == ([], READY, "success")


def test_a_finding_that_takes_the_place_of_the_last_reviews_closes_its_thread():
    lines = ["def total(prices, seats):", "    first = prices.get(seats)", "    return first * seats"]
    pr = PR(new_file("app/a.py", *lines))
    pr.review(said("\n".join(lines[1:]), "None times seats"))
    pr.push(new_file("app/a.py", *lines, "", "x = 1"), "app/a.py")
    assert pr.review(said(lines[1], "Crash without a price"))[0] == ["model:crash-without-a-price"]
    assert pr.threads() == [("None times seats", COVERED), ("Crash without a price", "")]
    pr.push(new_file("app/a.py", "x = 1"), "app/a.py")
    assert pr.review()[0] == [] and [bool(closed) for _, closed in pr.threads()] == [True, True]


TOTAL = ["def total(prices, seats, n):", "    first = prices.get(seats)", "    whole = first * seats", "    half = whole // 2", "    return half / n"]


@pytest.mark.parametrize("how", ["fixed", "ignored", "ignored midway"])
def test_a_finding_another_covers_is_back_once_the_other_is_gone(how):
    zero, rounded = said(TOTAL[4], "Division by zero"), said("\n".join(TOTAL[3:]), "Rounded too early", "medium")
    crash = said("\n".join(TOTAL[1:]), "Crash without a price", "high")
    pr = PR(new_file("app/a.py", *TOTAL))
    for n, finding in enumerate((zero, rounded, crash)):  # each covers those before it
        pr.push(new_file("app/a.py", *TOTAL, f"x = {n}"), "app/a.py")
        pr.review(finding)
    assert pr.threads() == [("Division by zero", COVERED), ("Rounded too early", COVERED), ("Crash without a price", "")]
    if how == "fixed":
        fixed = [TOTAL[0], "    first = prices[seats]", TOTAL[2], "    half = whole / 2", TOTAL[4]]
        pr.push(new_file("app/a.py", *fixed), "app/a.py")
        assert pr.review()[0] == ["model:division-by-zero"]
    elif how == "ignored":
        pr.comment("/stratum ignore", reply_to="Crash without a price")
    else:
        fingerprint = publish.thread_fingerprint(pr.gh.threads[2], BOT)
        pr.ignore_midway(None, fingerprint)
        assert pr.review()[0] == ["model:rounded-too-early"]
    back = "Division by zero" if how == "fixed" else "Rounded too early"
    assert pr.threads()[2][1] and pr.threads()[3:] == [(back, "")]
    pr.push(new_file("app/a.py", "x = 1"), "app/a.py")
    assert pr.review()[0] == [] and all(closed for _, closed in pr.threads())


def test_what_says_an_ignored_finding_in_other_words_isnt_kept_for_later():
    crash, again = said("\n".join(TOTAL[1:3]), "Crash without a price", "high"), said(TOTAL[2], "None times seats")
    pr = PR(new_file("app/a.py", *TOTAL))
    assert pr.review(crash, again)[0] == ["model:crash-without-a-price"]
    pr.comment("/stratum ignore", reply_to="Crash without a price")
    for n in range(2):
        pr.push(new_file("app/a.py", *TOTAL, f"x = {n}"), "app/a.py")
        assert pr.review()[0] == [] and len(pr.threads()) == 1


def test_a_reported_finding_covered_after_an_ignore_midway_is_closed_and_kept():
    lines = [*SHELL[:2], "    token = md5(name)", SHELL[2]]
    pr = PR(new_file("app/a.py", *lines))
    assert pr.review(said(lines[2], "Weak hash", category="security"))[0] == ["code/shell", "model:weak-hash"]
    pr.push(new_file("app/a.py", *lines, "x = 1"), "app/a.py")
    pr.ignore_midway("code/shell")  # which covered what the model says of both lines now
    assert pr.review(said("\n".join(lines[1:3]), "Unsafe name", "high", "security"))[0] == ["model:unsafe-name"]
    assert pr.threads() == [("Command run through a shell", "Ignored on this PR."), ("Weak hash", COVERED), ("Unsafe name", "")]
    pr.push(new_file("app/a.py", lines[0], "    pack_safely(name)", *lines[2:]), "app/a.py")
    assert pr.review()[0] == ["model:weak-hash"] and pr.threads()[2:] == [("Unsafe name", "Resolved: the code this was about has changed."), ("Weak hash", "")]


def test_a_checks_thread_isnt_called_fixed_when_the_model_reports_the_same_line():
    pr = PR(new_file("app/a.py", *SHELL))
    assert pr.review()[0] == ["code/shell"]
    pr.push(new_file("app/a.py", *SHELL, "x = 1"), "app/a.py")
    injection = said(SHELL[1], "Command injection through name", "critical", "security")
    assert pr.review(injection)[0] == ["model:command-injection-through-name"]
    assert pr.threads() == [("Command run through a shell", COVERED), ("Command injection through name", "")]
    pr.push(new_file("app/a.py", SHELL[0], SHELL[2]), "app/a.py")
    assert pr.review()[0] == []
    assert pr.threads() == [("Command run through a shell", COVERED), ("Command injection through name", "Resolved: the code this was about has changed.")]


def test_a_checks_thread_is_called_fixed_once_the_check_finds_nothing():
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review()
    pr.push(new_file("app/a.py", SHELL[0], SHELL[2]), "app/a.py")
    assert pr.review()[0] == [] and pr.threads() == [("Command run through a shell", "Fixed: the check no longer finds this.")]


INJECTION = said(SHELL[1], "Command injection through name", "medium", "security")


def test_a_muted_rule_takes_nothing_else_on_its_line_along(tmp_path):
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    pr = PR(new_file("app/a.py", *SHELL), storage=storage, feedback=True)
    storage.mute("acme/widget", "code/shell", by="erin")
    assert pr.review(INJECTION)[0] == ["model:command-injection-through-name"]
    # A new package that isn't on the registry is still a new package.
    pr = PR(new_file("requirements.txt", "nosuchpkg"), storage=storage, feedback=True, lookup=Registry(missing={"nosuchpkg"}))
    assert pr.review() == (["deps/missing"], HUMAN, "neutral")
    storage.mute("acme/widget", "deps/missing", by="erin")
    assert pr.review() == (["deps/new"], HUMAN, "success")
    assert pr.threads() == [("nosuchpkg isn't on PyPI", "Muted in this repository."), ("New dependency: nosuchpkg", "")]


@pytest.mark.parametrize("how", ["/stratum ignore code/shell", "midway"])
def test_ignoring_a_rule_later_brings_back_what_the_model_said_of_the_line(how):
    pr = PR(new_file("app/a.py", *SHELL))
    assert pr.review(INJECTION)[0] == ["code/shell"]
    pr.push(new_file("app/a.py", *SHELL) + new_file("b.txt", "b"), "b.txt")
    if how == "midway":
        pr.ignore_midway("code/shell")
        assert pr.review()[0] == ["model:command-injection-through-name"]
    else:
        assert pr.review()[0] == ["code/shell"]
        assert "Command injection" not in str(commands._ask_prompt(pr.ctx(), 7, "Why?", None))  # nobody has seen it yet
        pr.comment(how)  # which has the PR's checks run again, and makes no model call
    assert pr.threads() == [("Command run through a shell", "Ignored on this PR."), ("Command injection through name", "")]
    pr.push(new_file("app/a.py", SHELL[0], SHELL[2]), "app/a.py")
    assert pr.review()[0] == [] and pr.threads()[1][1] == "Resolved: the code this was about has changed."


@pytest.mark.parametrize("how", ["reply", "rule", "midway"])
def test_ignoring_a_missing_package_leaves_the_new_dependency_to_a_maintainer(how):
    pr = PR(new_file("requirements.txt", "nosuchpkg"), lookup=Registry(missing={"nosuchpkg"}))
    assert pr.review() == (["deps/missing"], HUMAN, "neutral")
    if how == "reply":
        pr.comment("/stratum ignore", reply_to="nosuchpkg isn't on PyPI")
    elif how == "rule":
        pr.comment("/stratum ignore deps/missing")
    else:
        pr.ignore_midway("deps/missing")
    assert pr.review(full=True) == (["deps/new"], HUMAN, "success")
    assert pr.threads() == [("nosuchpkg isn't on PyPI", "Ignored on this PR."), ("New dependency: nosuchpkg", "")]
    pr.comment("/stratum ignore deps/new")
    assert pr.review() == ([], READY, "success")


def test_an_ignored_finding_doesnt_come_back_in_other_words_but_takes_no_reported_one_along():
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review(INJECTION)
    pr.comment("/stratum ignore", reply_to="Command run through a shell")
    for lines in (SHELL, [*SHELL, "x = 1"]):  # the model's words for it, kept from the first review or said again
        pr.push(new_file("app/a.py", *lines), "app/a.py")
        assert pr.review(INJECTION)[0] == [] and pr.threads() == [("Command run through a shell", "Ignored on this PR.")]

    lines = ["def total(prices, seats):", "    first = prices.get(seats)", "    return first * seats"]
    crash, wrong = said(lines[1], "Crash without a price"), said("\n".join(lines[1:]), "Seats counted twice")
    pr = PR(new_file("app/a.py", *lines))
    pr.review(crash)
    pr.comment("/stratum ignore", reply_to="Crash without a price")
    for n, finding in enumerate((wrong, crash, wrong, crash)):  # once it's reported, the ignored one doesn't hide it
        pr.push(new_file("app/a.py", *lines, f"x = {n}"), "app/a.py")
        assert pr.review(finding)[0] == ["model:seats-counted-twice"]
    assert pr.threads() == [("Crash without a price", "Ignored on this PR."), ("Seats counted twice", "")]


@pytest.mark.parametrize("ignored, other", [("critical", "high"), ("critical", "medium"), ("high", "medium")])
def test_an_ignored_finding_doesnt_hide_a_less_severe_one_that_goes_past_its_lines(ignored, other):
    crash, again = said("\n".join(TOTAL[1:3]), "Crash without a price", ignored), said(TOTAL[2], "None times seats", other)
    halved = said("\n".join(TOTAL[2:4]), "Halves what is charged", other)
    for first in ([crash], [crash, halved]):  # it's found once the other was ignored, or was covered by it until then
        pr = PR(new_file("app/a.py", *TOTAL))
        assert pr.review(*first)[0] == ["model:crash-without-a-price"]
        pr.comment("/stratum ignore", reply_to="Crash without a price")
        for n, said_now in enumerate(([halved, again], [crash, again], [])):
            pr.push(new_file("app/a.py", *TOTAL, f"x = {n}"), "app/a.py")
            assert pr.review(*said_now)[0] == ["model:halves-what-is-charged"]
            assert pr.threads() == [("Crash without a price", "Ignored on this PR."), ("Halves what is charged", "")]


def test_an_ignored_finding_of_another_kind_doesnt_count_as_the_same_in_other_words():
    crash, leak = said("\n".join(TOTAL[1:3]), "Crash without a price", "high"), said("\n".join(TOTAL[1:]), "Leaks the price", "high", "security")
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(crash, leak)
    pr.comment("/stratum ignore", reply_to="Crash without a price")
    pr.comment("/stratum ignore", reply_to="Leaks the price")
    pr.push(new_file("app/a.py", *TOTAL, "x = 1"), "app/a.py")
    assert pr.review(said("\n".join(TOTAL[2:4]), "Halves what is charged"))[0] == ["model:halves-what-is-charged"]


def test_an_ignored_finding_hides_only_what_lies_within_its_lines():
    def found(line_start, line_end, path="app/a.py", category="bug", severity="high"):
        return Finding(f"{severity} {line_start}", "", severity, category, path, line_start, line_end, fingerprint=f"{severity} {path} {line_start}")

    crash, halves = found(2, 3), found(3, 4, severity="medium")  # crash is ignored, and shares a line with the other
    for other, hides in ((found(1, 4), True), (found(3, 4), True), (found(4, 5), False), (found(1, 3), False), (found(1, 9, category="security"), False),
                         (found(1, 9, path="app/b.py"), False), (found(None, None), False), (found(None, None, path=""), False)):
        ignored = {crash.fingerprint, other.fingerprint}
        assert settle([other, crash, halves], ignored, ())[0] == [halves] * (not hides), other
        assert found(None, None, severity="medium") in settle([other, crash, found(None, None, severity="medium")], ignored, ())[0]


def test_ignoring_what_the_model_says_of_a_line_leaves_the_checks_finding():
    sql = '    conn.execute("SELECT * FROM t WHERE id=" + uid)'
    bypass = said(sql, "Login bypass", "critical", "security")
    other = new_file("app/b.py", *SHELL)
    pr = PR(new_file("app/a.py", "def find(conn, uid):", sql) + other)
    assert pr.review(bypass)[0] == ["model:login-bypass", "code/shell"]
    pr.comment("/stratum ignore", reply_to="Login bypass")
    pr.comment("/stratum ignore", reply_to="Command run through a shell")  # elsewhere, and a check's: no reason to hide this one
    for n in range(4):  # the model says it again on every other push
        pr.push(new_file("app/a.py", "def find(conn, uid):", sql, f"x = {n}") + other, "app/a.py")
        assert pr.review(*[bypass] * (n % 2)) == (["code/sql"], "triage: needs work", "neutral")
    assert pr.threads()[2:] == [("SQL built from strings", "")]


@pytest.mark.parametrize("how", ["muted", "midway"])
def test_bandits_copy_of_a_muted_finding_doesnt_take_its_place(monkeypatch, tmp_path, how):
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [{
        "path": "app/a.py", "line": 2, "lines": [2], "test_id": "B602", "test_name": "subprocess_popen_with_shell_equals_true",
        "text": "shell=True identified.", "severity": "HIGH", "confidence": "HIGH"}])
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    pr = PR(new_file("app/a.py", *SHELL), storage=storage, feedback=True)
    pr.gh.files["app/a.py", pr.gh.pulls[7]["head"]["sha"]] = "\n".join(SHELL) + "\n"
    assert pr.review()[0] == ["code/shell"]
    if how == "midway":
        pr.ignore_midway("code/shell")
    else:
        storage.mute("acme/widget", "code/shell", by="erin")
    assert pr.review() == ([], READY, "success")


class Reply:
    def __init__(self, data, status_code=200):
        self.data, self.status_code = data, status_code

    def json(self):
        return self.data


class Internet:
    """PyPI, which has never heard of `nosuchpkg` and got `newpkg` today, and
    OSV, with an advisory for `oldpkg` 1.0 and a malware record for the last
    version of `badpkg` and for all of `allbad`. Either can be `down`."""

    def __init__(self):
        self.down, self.missing = (), {"nosuchpkg"}
        self.advisories = [{"id": "GHSA-aaaa", "database_specific": {"severity": "CRITICAL"}}]
        self.served, self.malware = {"badpkg": ["1.0", "1.1"]}, {"badpkg": ["1.1"], "allbad": ["1.0"]}

    def get(self, url, **_):
        if "pypi" in self.down:
            raise requests.Timeout
        name = url.split("/")[-2]
        first = datetime.now(timezone.utc).isoformat() if name == "newpkg" else "2015-01-01T00:00:00Z"
        served = self.served.get(name, ["1.0"])
        return Reply({}, 404) if name in self.missing else Reply({
            "info": {"version": served[-1]}, "releases": {version: [{"upload_time_iso_8601": first, "yanked": False}] for version in served}})

    def post(self, url, json, **_):
        if "osv" in self.down or ("osv records" in self.down and url.endswith("/query")):
            raise requests.Timeout
        answers = [{"vulns": self.records(q["package"]["name"], q["version"])} for q in json.get("queries", [json])]
        return Reply({"results": answers} if "queries" in json else answers[0])

    def records(self, name, version):
        bad = self.malware.get(name, [])
        if version in bad:
            return [{"id": "MAL-2026-1", "affected": [{"package": {"name": name, "ecosystem": "PyPI"}, "versions": bad}]}]
        return self.advisories if (name, version) == ("oldpkg", "1.0") else []


def asked(pr, internet, *down):
    """A review with these services down."""
    internet.down = down
    pr.context["lookup"] = PackageLookup(internet)
    return pr.review()


OSV_ON = "dependencies:\n  known_vulnerabilities: true\n"
FIXED = "Fixed: the check no longer finds this."
CHANGED = "Resolved: the code this was about has changed."


@pytest.mark.parametrize("line, rule, down, conclusion", [
    ("nosuchpkg", "deps/missing", "pypi", "neutral"),
    ("newpkg", "deps/young", "pypi", "neutral"),
    ("oldpkg==1.0", "deps/vulnerable", "osv", "failure"),
    ("oldpkg==1.0", "deps/vulnerable", "osv records", "failure"),
])
def test_a_dependencys_finding_stays_while_nobody_answers_about_it(line, rule, down, conclusion):
    pr, internet = PR(new_file("requirements.txt", line), OSV_ON), Internet()
    first = asked(pr, internet)
    assert rule in first[0] and first[1:] == (HUMAN, conclusion)
    threads = pr.threads()
    for n, outage in enumerate(((down,), ("pypi", "osv"), ())):
        diff = new_file("requirements.txt", *["# needed"] * n, line)  # it's found on the line it's on now
        pr.push(diff, "requirements.txt")
        assert asked(pr, internet, *outage) == first and pr.threads() == threads
        assert ("Not checked at the package registry or OSV: `" in pr.gh.issue_comments(7)[-1]["body"]) == bool(outage)
    pr.push(new_file("requirements.txt", "requests"), "requirements.txt")
    assert rule not in asked(pr, internet, "pypi", "osv")[0]  # no answer is needed to see that the line is gone
    assert (threads[first[0].index(rule)][0], FIXED) in pr.threads()


def test_a_dependencys_finding_goes_once_the_answer_is_another_one():
    pr, internet = PR(new_file("requirements.txt", "nosuchpkg", "oldpkg==1.0"), OSV_ON), Internet()
    asked(pr, internet)
    internet.missing = set()  # it has been published
    assert "deps/missing" in asked(pr, internet, "pypi")[0]
    assert "deps/missing" not in asked(pr, internet)[0] and ("nosuchpkg isn't on PyPI", FIXED) in pr.threads()
    pr.push(new_file("requirements.txt", "nosuchpkg", "oldpkg==2.0"), "requirements.txt")
    assert "deps/vulnerable" not in asked(pr, internet, "osv")[0]  # that was about version 1.0
    assert ("oldpkg 1.0 has a known vulnerability", FIXED) in pr.threads()


@pytest.mark.parametrize("line, title, conclusion, outages", [
    ("badpkg==1.1", "badpkg 1.1 is listed as malicious", "failure", ["osv", "osv records"]),
    ("badpkg>=1.0", "The newest version of badpkg is listed as malicious", "neutral", ["osv", "osv records", "pypi"]),
    ("allbad", "allbad is listed as malicious", "failure", ["osv", "osv records", "pypi"]),
])
def test_a_malicious_packages_finding_stays_in_place_of_the_others_while_nobody_answers(line, title, conclusion, outages):
    pr, internet = PR(new_file("requirements.txt", line), OSV_ON), Internet()
    first = asked(pr, internet)
    assert first == (["deps/malicious"], HUMAN, conclusion) and pr.threads() == [(title, "")]
    for outage in [(down,) for down in outages] + [("pypi", "osv")]:
        assert asked(pr, internet, *outage) == first and pr.threads() == [(title, "")]
        assert "Not checked at the package registry or OSV: `" in pr.gh.issue_comments(7)[-1]["body"]
    internet.malware = {}  # the record was withdrawn
    assert asked(pr, internet) == (["deps/new"], HUMAN, "success") and (title, FIXED) in pr.threads()


@pytest.mark.parametrize("line, title", [
    ("badpkg==1.1", "badpkg 1.1 is listed as malicious"), ("badpkg", "The newest version of badpkg is listed as malicious")])
@pytest.mark.parametrize("how", ["muted", "reply", "midway"])
def test_ignoring_a_malware_record_leaves_the_new_dependency_to_a_maintainer(tmp_path, line, title, how):
    storage, internet = SQLiteStorage(str(tmp_path / "s.db")), Internet()
    pr = PR(new_file("requirements.txt", line), OSV_ON, storage=storage, feedback=True)
    assert asked(pr, internet, "osv") == (["deps/new"], HUMAN, "success")
    assert asked(pr, internet)[0] == ["deps/malicious"]
    assert pr.threads() == [("New dependency: badpkg", COVERED), (title, "")]  # which isn't fixed
    if how == "muted":
        storage.mute("acme/widget", "deps/malicious", by="erin")
    elif how == "reply":
        pr.comment("/stratum ignore", reply_to=title)
    else:
        pr.ignore_midway("deps/malicious")
    assert asked(pr, internet) == (["deps/new"], HUMAN, "success")
    assert asked(pr, internet, "pypi", "osv") == (["deps/new"], HUMAN, "success")


@pytest.mark.parametrize("before, after, newest, down, stays", [
    ("badpkg==1.1", "badpkg==1.0", None, ["osv"], False),
    ("badpkg==1.1", "badpkg>=1.0", None, ["pypi", "osv"], False),  # who knows what that installs
    ("badpkg==1.1", "badpkg>=1.0", None, ["osv"], True),  # 1.1 still
    ("badpkg", "badpkg==1.0", None, ["osv"], False),
    ("badpkg", "badpkg==1.0", None, ["pypi"], False),  # OSV's answer is enough for a pin
    ("badpkg", "badpkg==1.1", None, ["osv"], True),
    ("badpkg", "badpkg", "1.2", ["osv"], False),
    ("allbad", "allbad==1.0", None, ["osv"], True),
    ("allbad", "allbad", "1.1", ["osv"], True),
])
def test_a_malicious_versions_finding_isnt_repeated_about_another_version(before, after, newest, down, stays):
    pr, internet = PR(new_file("requirements.txt", before), OSV_ON), Internet()
    asked(pr, internet)
    if newest:
        internet.served[after] = ["1.0", newest]
    pr.push(new_file("requirements.txt", after), "requirements.txt")
    rules, label, _ = asked(pr, internet, *down)
    assert (rules, label) == (["deps/malicious" if stays else "deps/new"], HUMAN)


def test_a_malicious_versions_finding_outlasts_the_registry_too_once_it_was_the_newest():
    pr, internet = PR(new_file("requirements.txt", "badpkg==1.1"), OSV_ON), Internet()
    kept = asked(pr, internet)
    pr.push(new_file("requirements.txt", "badpkg>=1.0"), "requirements.txt")
    for down in (["osv"], ["pypi"], ["osv"], ["pypi", "osv"]):  # the PR stays the same, and nobody says it's gone
        assert asked(pr, internet, *down) == kept == (["deps/malicious"], HUMAN, "failure")
        assert pr.threads()[1:] == [("badpkg 1.1 is listed as malicious", "")]
    internet.served["badpkg"].append("1.2")
    assert asked(pr, internet, "osv") == (["deps/new"], HUMAN, "success")


@pytest.mark.parametrize("before, path, line, stays", [
    ("badpkg==1.1", "requirements.txt", "BadPkg==1.1", True),
    ("badpkg==1.1", "requirements.txt", "badpkg==1.1.0", True),
    ("badpkg==1.1", "requirements/prod.txt", "badpkg==1.1", True),
    ("badpkg==1.1", "requirements/prod.txt", "badpkg==1.0", False),
    ("nosuchpkg", "requirements/prod.txt", "NoSuchPkg", True),
    ("nosuchpkg", "package.json", '{\n"dependencies": {\n"nosuchpkg": "^1.0.0"\n}\n}', False),  # npm's is another package
])
def test_a_dependencys_finding_stays_however_and_wherever_the_pr_writes_it(before, path, line, stays):
    pr, internet = PR(new_file("requirements.txt", before), OSV_ON), Internet()
    first = asked(pr, internet)
    pr.push(new_file(path, *line.split("\n")), path)
    assert asked(pr, internet, "pypi", "osv") == (first if stays else (["deps/new"], HUMAN, "success"))


def test_each_manifest_repeats_its_own_finding_about_a_dependency():
    pr, internet = PR(new_file("requirements.txt", "badpkg==1.1") + new_file("requirements/prod.txt", "badpkg==1.1.0"), OSV_ON), Internet()
    internet.malware["badpkg"].append("1.1.0")
    first, threads = asked(pr, internet), pr.threads()
    assert first[0] == ["deps/malicious"] * 2 and asked(pr, internet, "osv") == first and pr.threads() == threads


def test_an_advisorys_thread_isnt_called_fixed_when_its_version_turns_out_to_be_malicious():
    pr, internet = PR(new_file("requirements.txt", "oldpkg==1.0"), OSV_ON), Internet()
    assert "deps/vulnerable" in asked(pr, internet)[0]
    internet.malware["oldpkg"] = ["1.0", "2.0"]
    assert asked(pr, internet) == (["deps/malicious"], HUMAN, "failure")
    assert ("oldpkg 1.0 has a known vulnerability", COVERED) in pr.threads()
    pr, internet = PR(new_file("requirements.txt", "oldpkg==1.0"), OSV_ON), Internet()
    asked(pr, internet)
    internet.malware["oldpkg"] = ["2.0"]
    pr.push(new_file("requirements.txt", "oldpkg==2.0"), "requirements.txt")
    assert asked(pr, internet)[0] == ["deps/malicious"] and ("oldpkg 1.0 has a known vulnerability", FIXED) in pr.threads()


def test_an_unpinned_dependency_with_a_finding_is_asked_about_before_the_pins(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_VULNERABLE", 1)
    pr, internet = PR(new_file("requirements.txt", "oldpkg==1.0", "allbad"), OSV_ON), Internet()
    assert "deps/malicious" in asked(pr, internet)[0]
    internet.records = lambda name, version: internet.advisories  # its malware record withdrawn, an ordinary advisory left
    assert "deps/malicious" not in asked(pr, internet)[0] and ("allbad is listed as malicious", FIXED) in pr.threads()


def test_a_manifest_with_a_finding_is_read_before_those_past_the_limit():
    lines = ["[tool.poetry]", 'name = "x"', "[tool.poetry.dependencies]", 'a = "^1"', 'nosuchpkg = "^1"']  # the diff doesn't show the table's name
    own = f"diff --git a/z/pyproject.toml b/z/pyproject.toml\n--- a/z/pyproject.toml\n+++ b/z/pyproject.toml\n@@ -4 +4,2 @@\n {lines[3]}\n+{lines[4]}\n"
    pr, internet, read = PR(own), Internet(), []
    file_text = pr.gh.file_text
    pr.gh.file_text = lambda path, ref, **how: "\n".join(lines) if read.append(path) or path == "z/pyproject.toml" else file_text(path, ref, **how)
    assert "deps/missing" in asked(pr, internet)[0]
    bump = "".join(f"diff --git a/a{n}/requirements.txt b/a{n}/requirements.txt\n--- a/a{n}/requirements.txt\n+++ b/a{n}/requirements.txt\n@@ -1 +1 @@\n-a==1.0\n+a==1.1\n" for n in range(25))
    new = "".join(new_file(f"b{n}/requirements.txt", f"b{n}") for n in range(25))
    for others in (bump, new, new + "\n"):  # by the last one, each of the new files has a finding too
        read.clear()
        pr.push(others + own, "b.txt")
        assert "deps/missing" in asked(pr, internet)[0] and "z/pyproject.toml" in read and len(read) == 20
    internet.missing = set()  # it has been published
    asked(pr, internet)
    assert ("nosuchpkg isn't on PyPI", FIXED) in pr.threads()


def test_a_manifest_with_a_dependencys_finding_is_read_before_others_and_no_manifest_before_a_workflow():
    def edited(path, old, new):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -2 +2 @@\n-{old}\n+{new}\n"

    # The first 25 get a finding about their path, and those in `new` one about a dependency.
    protected = "".join(edited(f"a{n}/requirements.txt", "a==1.0", "a==1.1") for n in range(25))
    new = "".join(edited(f"b{n}/requirements.txt", "a==1.0", f"b{n}==1.0") for n in range(19))
    pr, read = PR(protected + new, "always_human:\n  paths: ['a*/**']\n"), []
    pr.gh.file_text = lambda path, ref, **how: read.append(path)
    for last in ("", edited("z/action.yml", "a: 1", "a: 2")):
        assert pr.review()[1] == HUMAN
        read.clear()
        pr.push(protected + new + last, "b.txt")
    pr.review()
    assert len(read) == 20 and set(read) == {"z/action.yml", *(f"b{n}/requirements.txt" for n in range(19))}


POETRY = ["[tool.poetry]", 'name = "x"', "[tool.poetry.dependencies]", 'a = "^1"', 'b = "^1"']


@pytest.mark.parametrize("path, lines, first, now, listed", [
    ("pyproject.toml", [*POETRY, 'nosuchpkg = "^1"'], "deps/missing", "deps/new", None),
    ("pyproject.toml", [*POETRY, 'nosuchpkg = "^1"'], "deps/missing", "deps/malicious", "nosuchpkg is listed as malicious"),
    ("pyproject.toml", [*POETRY, 'newpkg = "^1"'], "deps/young", "deps/malicious", "newpkg is listed as malicious"),
    ("pyproject.toml", [*POETRY, 'plain = "^1"'], "deps/new", "deps/malicious", "plain is listed as malicious"),
    ("pyproject.toml", [*POETRY, 'plain = "1.0"'], "deps/new", "deps/malicious", "plain 1.0 is listed as malicious"),
    ("pyproject.toml", [*POETRY, 'oldpkg = "1.0"'], "deps/vulnerable", "deps/malicious", "oldpkg 1.0 is listed as malicious"),
    ("pyproject.toml", ["[tool.poetry.dependencies.oldpkg]", 'python = "^3"', "optional = true", 'version = "1.0"'], "deps/vulnerable", "deps/malicious", "oldpkg 1.0 is listed as malicious"),
    ("pyproject.toml", ["[tool.poetry]", 'name = "x"', 'version = "1"', 'dependencies.nosuchpkg = "^1"'], "deps/missing", "deps/malicious", "nosuchpkg is listed as malicious"),
    ("pyproject.toml", ["[project]", 'name = "x"', "dependencies = [", '  "a",', '  "b",', '  "newpkg",'], "deps/young", "deps/malicious", "newpkg is listed as malicious"),
    ("hatch.toml", ["[envs.default]", "dependencies = [", '  "a",', '  "b",', '  "newpkg",'], "deps/young", "deps/malicious", "newpkg is listed as malicious"),
])
def test_a_dependency_with_a_finding_is_looked_up_again_though_its_file_cant_be_read(monkeypatch, path, lines, first, now, listed):
    last = len(lines)
    pr = PR(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{last - 1} +{last - 1},2 @@\n {lines[-2]}\n+{lines[-1]}\n", OSV_ON)
    internet = Internet()
    pr.gh.files[path, "a" * 40] = "\n".join(lines) + "\n"
    before = asked(pr, internet)
    assert first in before[0]
    opened = pr.threads()
    pr.push(pr.gh.diff, path)  # its text can't be read from here on
    assert asked(pr, internet) == before and asked(pr, internet, "pypi", "osv") == before and pr.threads() == opened
    with monkeypatch.context() as broken:
        broken.setattr(dependencies, "check", boom)
        assert sorted(asked(pr, internet)[0]) == sorted([*before[0], "checks/error"]) and pr.threads() == opened
    internet.missing = set()  # it has been published
    if listed:
        internet.malware = {name: ["1.0"] for name in ("nosuchpkg", "newpkg", "plain", "oldpkg")}
    rules, _, conclusion = asked(pr, internet)
    assert rules == [now] and conclusion == ("failure" if listed else "success")
    open_now = [title for title, closed in pr.threads() if not closed]
    assert open_now == [listed or "New dependency: nosuchpkg"]
    assert all(closed == (FIXED if "isn't on PyPI" in title else COVERED) for title, closed in pr.threads() if closed)
    assert "Kept from an earlier review" not in pr.gh.issue_comments(7)[-1]["body"]


@pytest.mark.parametrize("before, left", [("", ["deps/new"]), ('-plain = "0.9"\n', [])])
def test_a_new_dependency_is_back_when_a_malware_record_goes_though_its_file_cant_be_read(before, left):
    path, lines = "pyproject.toml", [*POETRY, 'plain = "1.0"']
    pr, internet = PR(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -5,{1 + bool(before)} +5,2 @@\n {lines[4]}\n{before}+{lines[5]}\n", OSV_ON), Internet()
    pr.gh.files[path, "a" * 40] = "\n".join(lines) + "\n"
    internet.malware = {"plain": ["1.0"]}
    assert asked(pr, internet)[0] == ["deps/malicious"]
    pr.push(pr.gh.diff, path)
    internet.malware = {}
    assert asked(pr, internet)[0] == left and ("plain 1.0 is listed as malicious", FIXED) in pr.threads()


def test_a_finding_to_repeat_doesnt_take_the_place_of_a_malware_record(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_VULNERABLE", 1)
    pr, internet = PR(new_file("requirements.txt", "oldpkg==1.0"), OSV_ON), Internet()
    asked(pr, internet)
    pr.push(new_file("requirements.txt", "oldpkg==1.0", "badpkg==1.1"), "requirements.txt")
    assert {"deps/malicious", "deps/vulnerable"} <= set(asked(pr, internet)[0])


def test_a_dependency_whose_name_would_leave_its_code_span_keeps_its_finding_too():
    name = "x` @acme/admins `y"
    pr = PR(new_file("package.json", "{", '  "dependencies": {', f'    "{name}": "^1.0.0"', "  }", "}"), lookup=Registry(missing={name}))
    first = pr.review()
    assert "deps/missing" in first[0]
    pr.context["lookup"] = type("Down", (), {"info": lambda *_: None})()
    threads = pr.threads()
    assert pr.review() == first and pr.threads() == threads
    comment = pr.gh.issue_comments(7)[-1]
    assert "Not checked at the package registry or OSV: `x @acme/admins y`." in comment["body"]
    state = publish.State.decode(comment["body"])  # as an older release saved it
    state.findings = []
    comment["body"] = publish.replace_state(comment["body"], state)
    pr.review()
    assert ("x @acme/admins y isn't on npm", "") in pr.threads()


def test_the_checks_posted_early_keep_a_dependencys_finding_too():
    pr, internet = PR(new_file("requirements.txt", "nosuchpkg")), Internet()
    asked(pr, internet)
    pr.push(new_file("requirements.txt", "# needed", "nosuchpkg"), "requirements.txt")
    pr.gh.start_check_run = lambda *_: {"id": 1}
    internet.down = ("pypi",)
    pr.context["lookup"] = PackageLookup(internet)
    assert [f.rule for f in post_early(pr.ctx(), 7).findings] == ["deps/missing"]
    assert pr.threads() == [("nosuchpkg isn't on PyPI", "")]


def test_an_advisory_another_finding_covers_outlasts_an_outage():
    pr, internet = PR(new_file("requirements.txt", "oldpkg==1.0", "other"), OSV_ON), Internet()
    internet.advisories[0]["database_specific"]["severity"] = "HIGH"  # less than the model's
    assert "deps/vulnerable" in asked(pr, internet)[0]
    internet.down = ()
    pr.push(new_file("requirements.txt", "oldpkg==1.0", "other", "# x"), "requirements.txt")
    pr.context["lookup"] = PackageLookup(internet)
    hashes = said("oldpkg==1.0\nother", "No hashes", "critical", "dependency", "requirements.txt")
    assert "deps/vulnerable" not in pr.review(hashes)[0] and ("oldpkg 1.0 has a known vulnerability", COVERED) in pr.threads()
    pr.push(new_file("requirements.txt", "oldpkg==1.0", "other==2.0", "# x"), "requirements.txt")
    rules, _, conclusion = asked(pr, internet, "osv")
    assert "deps/vulnerable" in rules and conclusion == "neutral"


def test_a_dependency_with_a_finding_is_looked_up_before_the_limit_is_reached(monkeypatch):
    monkeypatch.setattr(dependencies, "MAX_LOOKUPS", 1)
    monkeypatch.setattr(dependencies, "MAX_PINS", 1)
    for line, rule, left_out in (("nosuchpkg", "deps/missing", "`requests`"), ("oldpkg==1.0", "deps/vulnerable", "`oldpkg`, `requests`"),
                                 ("badpkg", "deps/malicious", "`requests`"), ("badpkg==1.1", "deps/malicious", "`requests`")):
        pr, internet = PR(new_file("requirements.txt", line), OSV_ON), Internet()
        asked(pr, internet)
        pr.push(new_file("requirements.txt", "requests==2.0", line), "requirements.txt")
        assert rule in asked(pr, internet)[0]
        assert f"Not checked at the package registry or OSV: {left_out}." in pr.gh.issue_comments(7)[-1]["body"]
        internet.missing, internet.advisories, internet.malware = set(), [], {}  # it has been published, and OSV's records withdrawn
        assert rule not in asked(pr, internet)[0] and FIXED in [closed for _, closed in pr.threads()]


def test_a_thread_the_state_says_nothing_of_isnt_called_fixed_during_an_outage():
    pr, internet = PR(new_file("requirements.txt", "nosuchpkg")), Internet()
    asked(pr, internet)
    comment = pr.gh.issue_comments(7)[-1]  # as an older release saved it: only the model's findings
    state = publish.State.decode(comment["body"])
    state.findings = []
    comment["body"] = publish.replace_state(comment["body"], state)
    asked(pr, internet, "pypi")
    assert ("nosuchpkg isn't on PyPI", "") in pr.threads()
    assert "deps/missing" in asked(pr, internet)[0] and ("nosuchpkg isn't on PyPI", "") in pr.threads()
    internet.missing = set()
    asked(pr, internet)
    assert ("nosuchpkg isn't on PyPI", FIXED) in pr.threads()


def test_no_answer_about_one_dependency_doesnt_keep_the_thread_of_one_taken_out():
    pr, internet = PR(new_file("requirements.txt", "nosuchpkg")), Internet()
    asked(pr, internet)
    comment = pr.gh.issue_comments(7)[-1]  # as an older release saved it
    state = publish.State.decode(comment["body"])
    state.findings = []
    comment["body"] = publish.replace_state(comment["body"], state)
    pr.push(new_file("requirements.txt", "requests"), "requirements.txt")
    asked(pr, internet, "pypi")
    assert ("nosuchpkg isn't on PyPI", FIXED) in pr.threads()


def test_every_rule_that_takes_an_answer_is_one_that_outlasts_an_outage():
    rules = set(re.findall(r'"(deps/\w+)"', inspect.getsource(dependencies)))
    assert rules - {"deps/new", "deps/lookalike"} == {*dependencies.REGISTRY_RULES, *dependencies.OSV_RULES}


def test_the_summary_says_that_a_drafts_label_isnt_applied():
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    assert pr.review()[1] == READY and "not applied" not in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    pr.gh.pulls[7]["draft"] = True
    assert pr.review(DIVISION, full=True)[1:] == (READY, "failure")
    assert "**Triage:** `triage: needs work` (not applied: this PR is a draft, so the label stays as it was)" in pr.gh.issue_comments(7)[-1]["body"]
    pr.gh.pulls[7]["draft"] = False
    assert pr.review()[1] == "triage: needs work" and "not applied" not in pr.gh.issue_comments(7)[-1]["body"]


# ── a call to GitHub that fails once ─────────────────────────────────────


@pytest.mark.parametrize("call", ["edit_review_comment", "review_threads", "edit_comment"])
def test_a_models_comment_is_closed_by_a_later_review_when_one_couldnt(call):
    fixed = new_file("app/a.py", *TOTAL[:4], "    return half / n if n else 0")
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    if call == "edit_comment":  # the summary, with what the review found
        fail_once(pr.gh, call)
    pr.review(DIVISION)
    assert pr.threads() == OPEN[:1]
    pr.push(fixed, "app/a.py")
    if call != "edit_comment":
        fail_once(pr.gh, call)
        assert pr.review()[0] == [] and pr.threads() == OPEN[:1]
    assert pr.review() == ([], READY, "success") and pr.threads() == [("Division by zero", "Resolved: the review no longer reports this.")]


def test_a_models_comment_stays_open_while_nothing_says_its_finding_is_gone():
    code = new_file("app/a.py", *TOTAL)

    def open_after(change, *findings):
        pr = PR(code + new_file("z.txt", "z"))
        pr.review(DIVISION)
        body = pr.gh.issue_comments(7)[-1]
        data = json.loads(base64.b64decode(publish._STATE.search(body["body"])[1]))
        change(pr, data)
        body["body"] = publish._STATE.sub(f"<!-- stratum:state {base64.b64encode(json.dumps(data).encode()).decode()} -->", body["body"])
        for n in range(3):
            pr.push(code + new_file("z.txt", f"z{n}"), "z.txt")
            pr.review()
        return pr.threads() == OPEN[:1]

    def lost(pr, data, **fields):
        data.update(findings=[], **fields)
        for key in [key for key, value in fields.items() if value is None]:
            del data[key]

    assert open_after(lambda pr, data: None)
    assert open_after(lambda pr, data: lost(pr, data, lost=True))  # it had no room
    assert open_after(lambda pr, data: lost(pr, data, lost=None, cut=True))  # an older release's, and v0.3.0's
    assert open_after(lambda pr, data: lost(pr, data, lost=None, cut=None))
    assert open_after(lambda pr, data: lost(pr, data, lost=None, cut=False))  # the release that reset it on the next review
    assert not open_after(lambda pr, data: lost(pr, data, lost=False))


def test_a_models_comment_stays_open_while_its_file_is_unread():
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    fail_once(pr.gh, "edit_comment")
    pr.review(DIVISION)
    context = pr.ctx()
    context.model = None
    review_pull(context, 7)
    assert pr.state().unread == ["app/a.py"] and pr.threads() == OPEN[:1]


# ── a finding that's hidden for a while ──────────────────────────────────


@pytest.mark.parametrize("how, reason", [
    ("mute", "Muted in this repository."),
    ("min_severity: high", "Hidden: this project shows the model's findings from high severity up."),
    ("quiet: true", "Hidden: this project's reviews leave out comments like this one, which don't name a defect."),
])
def test_a_finding_that_was_hidden_is_back_once_nothing_hides_it(tmp_path, how, reason):
    title, category = ("Unclear name for the total", "bug") if how == "quiet: true" else ("Division by zero", "bug")
    found = said(TOTAL[4], title, "medium", category)
    code, storage = new_file("app/a.py", *TOTAL), SQLiteStorage(str(tmp_path / "s.db"))
    pr = PR(code + new_file("z.txt", "z"), storage=storage, feedback=True)
    first, policy = pr.review(found), pr.context["policy"]
    [rule] = first[0]

    def hide(hidden):
        if how == "mute":
            (storage.mute if hidden else storage.unmute)("acme/widget", rule, *["erin"] * hidden)
        else:
            pr.context["policy"] = parse_policy(f"triage:\n  enabled: true\nreview:\n  {how}\n") if hidden else policy

    hide(True)
    for n in range(2):
        assert pr.review()[0] == [] and pr.threads() == [(title, reason)]
        pr.push(code + new_file("z.txt", f"z{n}"), "z.txt")
    hide(False)
    assert pr.review() == pr.review() == first and pr.threads() == [(title, reason), (title, "")]
    hide(True)
    pr.review()
    pr.push(new_file("app/a.py", *TOTAL[:4]), "app/a.py", "z.txt")
    pr.review()
    hide(False)
    assert pr.review()[0] == []  # its code is gone by now


def test_a_finding_first_found_while_its_rule_was_muted_shows_after_the_unmute(tmp_path):
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    pr = PR(new_file("app/a.py", *TOTAL), storage=storage, feedback=True)
    storage.mute("acme/widget", "model:division-by-zero", "erin")
    assert pr.review(DIVISION) == ([], READY, "success") and pr.threads() == []
    storage.unmute("acme/widget", "model:division-by-zero")
    assert pr.review()[0] == ["model:division-by-zero"] and pr.threads() == OPEN[:1]


# ── a file that moves ────────────────────────────────────────────────────


DIVISION = said(TOTAL[4], "Division by zero", "critical")
OPEN = [("Division by zero", ""), ("Command run through a shell", "")]
WHOLE_FILE = {"file": "app/a.py", "title": "No tests for this", "severity": "high", "category": "bug", "detail": "It has none."}


def renamed(old, path, *lines):
    """As git shows a file the default branch has under its old name."""
    return new_file(path, *lines).replace("new file mode 100644\n--- /dev/null", f"similarity index 60%\nrename from {old}\nrename to {path}\n--- a/{old}")


def ids(pr):
    """The findings, and the open comments, by fingerprint."""
    state = pr.state()
    return {f["fingerprint"] for f in state.findings if not f.get("covered")}, {publish.thread_fingerprint(t, BOT) for t in pr.gh.threads if publish.is_open(t, BOT)}


@pytest.mark.parametrize("how", ["added", "renamed", "rewritten", "force-pushed", "before an ignore", "/stratum review"])
def test_a_finding_and_its_comment_stay_when_the_file_moves(how):
    code = [*TOTAL, *SHELL]
    edited = new_file("app/a.py", *code).replace("new file mode 100644\n--- /dev/null", "--- a/app/a.py")
    pr = PR(edited if how in ("renamed", "rewritten") else new_file("app/a.py", *code))
    first = pr.review(DIVISION)
    assert first == (["model:division-by-zero", "code/shell"], "triage: needs work", "failure") and pr.threads() == OPEN
    after = {"renamed": renamed("app/a.py", "app/core/a.py", "import os", *code),
             "rewritten": "diff --git a/app/a.py b/app/a.py\ndeleted file mode 100644\n--- a/app/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
                          + new_file("app/core/a.py", *code)}.get(how, new_file("app/core/a.py", *code))
    pr.push(after, "app/a.py", "app/core/a.py")
    if how == "force-pushed":
        pr.gh.compare.clear()
    if how == "before an ignore":  # it draws the summary again, and no model is asked
        pr.comment("/stratum ignore some/rule")
    for _ in range(2):
        assert pr.review(full=how == "/stratum review") == first and pr.threads() == OPEN
        assert {f["path"] for f in pr.state().findings} == {"app/core/a.py"}
        assert len(ids(pr)[0]) == 2 and ids(pr)[0] == ids(pr)[1]
    assert pr.review({**DIVISION, "file": "app/core/a.py"}, full=True) == first and pr.threads() == OPEN  # the model says it again
    pr.push(new_file("app/core/a.py", *TOTAL[:4], SHELL[0]), "app/core/a.py")
    assert pr.review() == ([], READY, "success") and pr.threads() == [("Division by zero", CHANGED), ("Command run through a shell", FIXED)]


def test_a_finding_whose_code_changed_as_its_file_moved_is_closed():
    for diff in (renamed("app/a.py", "app/b.py", *TOTAL[:4]), new_file("app/b.py", *TOTAL[:4])):
        pr = PR(new_file("app/a.py", *TOTAL))
        pr.review(DIVISION)
        pr.push(diff, "app/a.py", "app/b.py")
        assert pr.review() == ([], READY, "success") and pr.threads()[0][1].startswith("Resolved: ")


def test_a_finding_about_a_whole_file_moves_with_it():
    pr = PR(new_file("app/a.py", "x = 1").replace("new file mode 100644\n--- /dev/null", "--- a/app/a.py"))
    first = pr.review(said("", "Nothing closes the socket", "critical"))
    pr.push(renamed("app/a.py", "app/b.py", "x = 1"), "app/a.py", "app/b.py")
    assert pr.review(retry=False) == first  # no model reads it, as when it's down
    assert pr.state().findings[0]["path"] == "app/b.py"


def test_a_finding_about_a_whole_file_the_model_no_longer_says_is_closed_as_the_file_moves():
    pr = PR(new_file("app/a.py", "x = 1").replace("new file mode 100644\n--- /dev/null", "--- a/app/a.py"))
    pr.review(said("", "Nothing closes the socket", "critical"))
    pr.push(renamed("app/a.py", "app/b.py", "x = 1"), "app/a.py", "app/b.py")
    assert pr.review() == ([], READY, "success")


def test_a_finding_on_long_code_moves_with_its_file():
    lines = [f"    total_{n} = rate_{n} * {'x' * 60}" for n in range(6)]
    pr = PR(new_file("app/a.py", "def f():", *lines))
    first = pr.review(said("\n".join(lines), "Returns other people's rows", "critical", "security"))
    pr.push(new_file("lib/b.py", "import os", "def f():", *lines), "app/a.py", "lib/b.py")
    assert pr.review() == pr.review() == first and pr.threads() == [("Returns other people's rows", "")]


def test_what_a_person_ignored_or_resolved_stays_so_when_the_file_moves():
    for how in ("ignored", "ignored midway", "resolved", "voted down"):
        pr = PR(new_file("app/a.py", *TOTAL, *SHELL), "review:\n  learn_from_history: true\n" if how == "voted down" else "")
        pr.review(DIVISION)
        if how == "ignored":
            pr.comment("/stratum ignore", reply_to="Division by zero")
            pr.comment("/stratum ignore", reply_to="Command run through a shell")
        elif how == "voted down":
            pr.gh.permissions["erin"] = "write"
            pr.gh.reactions_[pr.gh.threads[0]["comments"][0]["id"]] = [{"content": "-1", "user": {"login": "erin"}}]
            pr.gh.review_comments_[0]["reactions"] = {"-1": 1}
            assert pr.review()[0] == ["code/shell"]
        elif how == "resolved":
            for thread in pr.gh.threads:
                thread["resolved"] = True
        before = pr.review()
        threads = pr.threads()
        pr.push(new_file("app/b.py", *TOTAL, *SHELL), "app/a.py", "app/b.py")
        if how == "ignored midway":  # by a reply to the comment, which has the old fingerprint still
            pr.ignore_midway(None, publish.thread_fingerprint(pr.gh.threads[0], BOT))
            before, threads = (["code/shell"], "triage: needs work", "neutral"), [("Division by zero", "Ignored on this PR."), OPEN[1]]
        for _ in range(3):
            assert pr.review({**DIVISION, "file": "app/b.py"}, full=True) == before, how
            assert pr.threads() == threads, how


def test_a_finding_voted_down_as_its_file_moves_is_closed_and_named_as_hidden():
    pr = PR(new_file("app/a.py", *TOTAL, *SHELL), "review:\n  learn_from_history: true\n")
    pr.review(DIVISION)
    pr.gh.permissions["erin"] = "write"
    pr.gh.reactions_[pr.gh.threads[0]["comments"][0]["id"]] = [{"content": "-1", "user": {"login": "erin"}}]
    pr.gh.review_comments_[0]["reactions"] = {"-1": 1}
    pr.push(new_file("app/b.py", *TOTAL, *SHELL), "app/a.py", "app/b.py")
    for _ in range(2):
        assert pr.review()[0] == ["code/shell"]
        assert pr.threads() == [("Division by zero", "Hidden: maintainers rejected comments like this one on this PR."), OPEN[1]]
        summary = pr.gh.issue_comments(7)[-1]["body"]
        assert "**Hidden:** 1 comment like ones maintainers rejected on this PR." in summary and "Left out for that: Division by zero (AI-generated) (`app/b.py` line 5)." in summary


def test_a_moved_finding_goes_to_the_file_it_was_in():
    # Two files with the same line move at once, and only one has a finding.
    old, new = ["app/pay/total.py", "app/tax/total.py"], ["core/tax/total.py", "core/pay/total.py"]
    pr = PR("".join(new_file(path, *TOTAL) for path in old))
    pr.review({**DIVISION, "file": old[0]})
    pr.push("".join(new_file(path, *TOTAL) for path in new), *old, *new)
    assert pr.review()[0] == ["model:division-by-zero"]
    assert pr.state().findings[0]["path"] == "core/pay/total.py"


def test_a_finding_on_a_file_that_left_the_pr_doesnt_go_to_one_that_was_there():
    other = new_file("app/b.py", *TOTAL)
    pr = PR(new_file("app/a.py", *TOTAL) + other)
    pr.review(DIVISION)
    pr.push(other + new_file("c.txt", "c"), "app/a.py", "c.txt")
    assert pr.review() == ([], READY, "success") and pr.threads() == [("Division by zero", "Resolved: this file is no longer changed by the PR.")]


@pytest.mark.parametrize("moved_to", [None, "app/io/load.py"])
@pytest.mark.parametrize("force", [False, True])
def test_a_finding_on_a_common_line_doesnt_go_to_another_file_that_has_it(moved_to, force):
    load = ["def load(path):", "    if not exists(path):", "        return None", "    return read(path)"]
    pr = PR(new_file("app/load.py", *load))
    pr.gh.files["app/load.py", "a" * 40] = "\n".join(load)
    pr.review(said(load[2], "A missing file reads as empty", "critical", path="app/load.py"))
    queue = new_file("app/queue.py", "def pop(self):", "    if not self.items:", "        return None", "    return self.items.pop()")
    fixed = new_file(moved_to, *load[:2], "        raise NotFound(path)", load[3]) if moved_to else ""  # it's fixed as it moves
    pr.push(queue + fixed, "app/load.py", "app/queue.py", *[moved_to] * bool(moved_to))
    if force:
        pr.gh.compare.clear()
    assert pr.review() == ([], READY, "success") and pr.threads()[0][1] == "Resolved: this file is no longer changed by the PR."


@pytest.mark.parametrize("how", ["an ignore", "a review that left too much unread"])
def test_a_finding_that_moved_is_compared_with_the_file_it_moved_to(monkeypatch, how):
    load = ["def load(path):", "    if not exists(path):", "        return None", "    return read(path)"]
    queue = ["def pop(self):", "    if not self.items:", "        return None", "    return self.items.pop()"]
    for there, then, stays in (({}, new_file("app/queue.py", *queue), []),  # it's dropped, and another file has that line
                               ({"app/store.py": queue}, new_file("lib/store.py", *load), ["lib/store.py"])):  # it moves again
        files = {"app/load.py": load, **there}
        pr = PR("".join(new_file(path, *lines) for path, lines in files.items()))
        pr.gh.files.update({(path, "a" * 40): "\n".join(lines) for path, lines in files.items()})
        pr.review(said(load[2], "A missing file reads as empty", "critical", path="app/load.py"))
        pr.push(new_file("app/store.py", *load), "app/load.py", "app/store.py")
        pr.gh.files["app/store.py", pr.gh.pulls[7]["head"]["sha"]] = "\n".join(load)
        if how == "an ignore":
            pr.comment("/stratum ignore some/rule")
        else:
            monkeypatch.setattr(runner, "MAX_UNREAD_BYTES", 10)
            context = pr.ctx()
            context.model = FakeModel("not JSON", "not JSON")
            review_pull(context, 7)
        state = pr.state()
        assert state.head != state.reviewed and state.findings[0]["path"] == "app/store.py"
        pr.push(then, "app/store.py", "app/queue.py", "lib/store.py")
        pr.gh.compare.clear()  # a force-push
        assert len(pr.review()[0]) == len(stays) and [f["path"] for f in pr.state().findings] == stays


def test_a_finding_of_a_first_review_that_left_too_much_unread_is_compared_too(monkeypatch):
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.gh.files["app/a.py", "a" * 40] = "\n".join(TOTAL)
    file_text = pr.gh.file_text

    def refuses(path, ref, **kwargs):  # as GitLab answers when it's asked for no commit
        if not ref:
            raise GitHubError(400, "ref is empty")
        return file_text(path, ref, **kwargs)

    pr.gh.file_text = refuses
    monkeypatch.setattr(runner, "MAX_UNREAD_BYTES", 10)
    context = pr.ctx()
    context.model = FakeModel(json.dumps({"summary": "s", "findings": [DIVISION]})[:-1] + ", {")  # cut off after the finding
    review_pull(context, 7)
    assert pr.state().head == "" and pr.threads() == OPEN[:1]
    pr.push(new_file("app/b.py", "def share(half, n):", TOTAL[4]), "app/a.py", "app/b.py")
    assert pr.review() == ([], READY, "success") and pr.threads()[0][1] == "Resolved: this file is no longer changed by the PR."


def test_a_finding_moves_with_its_code_when_the_file_is_split_or_joined_to_another():
    rest = [f"RATE_{n} = {n}" for n in range(20)]
    for old, new in ((TOTAL + rest, TOTAL), (TOTAL, TOTAL + rest)):
        pr = PR(new_file("app/a.py", *old))
        pr.gh.files["app/a.py", "a" * 40] = "\n".join(old)
        first = pr.review(DIVISION)
        pr.push(new_file("lib/total.py", *new) + new_file("lib/other.py", "x = 1"), "app/a.py", "lib/total.py", "lib/other.py")
        assert pr.review() == first and pr.threads() == OPEN[:1] and pr.state().findings[0]["path"] == "lib/total.py"


def test_a_finding_on_a_renamed_file_with_no_diff_stays_with_it():
    pr = PR(new_file("app/a.py", *TOTAL))
    first = pr.review(DIVISION)
    pr.push(unsent("lib/a.py", old="app/a.py") + new_file("app/copy.py", *TOTAL), "app/a.py", "lib/a.py", "app/copy.py")
    for _ in range(2):
        assert pr.review()[0] == first[0] and pr.state().findings[0]["path"] == "lib/a.py"


def test_a_finding_doesnt_move_to_a_file_the_model_is_never_sent():
    for diff in (new_file("vendor/a.py", *TOTAL), renamed("app/a.py", "vendor/a.py", *TOTAL)):
        pr = PR(new_file("app/a.py", *TOTAL))
        pr.review(DIVISION)
        pr.push(diff, "app/a.py", "vendor/a.py")
        assert pr.review() == ([], READY, "success") and pr.threads()[0][1] == "Resolved: this file is no longer changed by the PR."


@pytest.mark.parametrize("git_calls_it", ["added", "renamed"])
def test_a_checks_finding_moves_to_a_file_the_model_is_never_sent(git_calls_it):
    ci = ["on: push", "permissions:", "  contents: read", "jobs:", "  t:", "    runs-on: ubuntu-latest", "    steps:", "      - uses: acme/setup@v3"]
    for old, new, lines, title in ((".github/workflows/ci.yml", ".github/workflows/build.yml", ci, "Action not pinned to a commit"),
                                   ("app/a.py", "vendor/a.py", [*TOTAL, *SHELL], "Command run through a shell")):
        for how in ("open", "resolved", "ignored"):
            pr = PR(new_file(old, *lines))
            pr.review(*[DIVISION] * (old == "app/a.py"))
            if how == "resolved":
                pr.gh.threads[-1]["resolved"] = True
            elif how == "ignored":
                pr.comment("/stratum ignore", reply_to=title)
            rules, threads = pr.review()[0], pr.threads()
            assert threads[-1] == (title, "Ignored on this PR." if how == "ignored" else "")
            pr.push(renamed(old, new, *lines) if git_calls_it == "renamed" else new_file(new, *lines), old, new)
            if old == "app/a.py":  # what the model said there doesn't go along
                rules.remove("model:division-by-zero")
                threads[0] = threads[0][0], "Resolved: this file is no longer changed by the PR."
            for _ in range(2):
                assert pr.review()[0] == rules and pr.threads() == threads


@pytest.mark.parametrize("before, after", [(["app/a.py", "app/b.py"], "app/b.py"), (["app/a.py", "app/b.py"], "app/c.py")])
def test_two_files_that_become_one_leave_one_comment_open(before, after):
    pr = PR("".join(new_file(path, *TOTAL) for path in before))
    pr.review(*({**DIVISION, "file": path} for path in before))
    assert pr.threads() == OPEN[:1] * 2
    pr.push(new_file(after, *TOTAL))
    pr.gh.compare.clear()  # a force-push
    for _ in range(2):
        assert pr.review()[0] == ["model:division-by-zero"] and pr.state().findings[0]["path"] == after
        assert sorted(why for _, why in pr.threads()) == ["", "Resolved: this file is no longer changed by the PR."]


def test_a_comment_that_couldnt_be_moved_with_its_file_is_posted_again():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(DIVISION)
    pr.push(new_file("app/b.py", *TOTAL), "app/a.py", "app/b.py")
    fail_once(pr.gh, "edit_review_comment")
    assert pr.review()[0] == ["model:division-by-zero"] and ids(pr)[0] <= ids(pr)[1]


# ── two reviews at once ──────────────────────────────────────────────────


@pytest.mark.parametrize("second", ["/stratum review", "an ignore", "a push"])
def test_what_another_review_found_meanwhile_stays(second):
    code = new_file("app/a.py", *TOTAL)
    pr = PR(code)
    crash, unused = said(TOTAL[1], "Crash without a price"), said(TOTAL[2], "Counts a seat twice")
    pr.review(crash)
    pr.midway(lambda: pr.review(DIVISION, crash, full=True))  # it started first, or answers sooner
    if second == "/stratum review":
        pr.review(crash, unused, full=True)
    elif second == "an ignore":
        pr.comment("/stratum ignore some/rule")
    else:
        code += new_file("b.txt", "b")
        pr.push(code, "b.txt")
        pr.review()
    both = ["Division by zero", "Crash without a price"] + ["Counts a seat twice"] * (second == "/stratum review")
    for n in range(2):
        assert sorted(pr.threads()) == sorted((title, "") for title in both)
        assert sorted(f["title"] for f in pr.state().findings) == sorted(both)
        assert (pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == (["triage: needs work"], "failure")
        pr.push(code + new_file("c.txt", f"{n}"), "c.txt")
        pr.review()
    pr.push(new_file("app/a.py", *TOTAL[:2]), "app/a.py", "c.txt")
    assert pr.review()[0] == ["model:crash-without-a-price"] and dict(pr.threads())["Division by zero"] == CHANGED


def test_what_another_review_says_of_the_same_code_meanwhile_stands_when_its_worse_or_the_other_is_ignored():
    known = said(TOTAL[4], "Rounds the share")
    for last, now, ignored in (([known], [], ""), ([known], [known], ""), ([], [said(TOTAL[4], "Unsafe division", "critical")], "/stratum ignore model:unsafe-division")):
        pr = PR(new_file("app/a.py", *TOTAL))
        pr.review(*last)
        if ignored:
            pr.comment(ignored)
        pr.midway(lambda: pr.review(DIVISION, full=True))
        for said_now in (now, []):
            assert pr.review(*said_now, full=True) == (["model:division-by-zero"], "triage: needs work", "failure")
            assert [why for _, why in pr.threads()] == [""]


def test_what_a_review_of_the_commit_before_found_meanwhile_moves_or_goes_with_its_code():
    fixed = [*TOTAL[:1], "    first = prices[seats]", *TOTAL[2:]]
    pr = PR(old := new_file("app/a.py", *TOTAL))
    pr.push(new_file("app/b.py", *fixed), "app/a.py", "app/b.py")

    def other():
        pr.review_of("a" * 40, old, DIVISION, said(TOTAL[1], "Crash without a price"), said(TOTAL[2], "Counts a seat twice"))
        commands._record_ignore(pr.gh, 7, BOT, fingerprint=publish.thread_fingerprint(pr.gh.threads[2], BOT), rule=None)

    pr.midway(other)
    for _ in range(2):
        assert pr.review()[0] == ["model:division-by-zero"]
        assert [why for _, why in pr.threads()] == ["", "Resolved: this file is no longer changed by the PR.", "Ignored on this PR."]
        assert {f["path"] for f in pr.state().findings} == {"app/b.py"} and ids(pr)[0] == ids(pr)[1]


def test_what_a_review_of_the_commit_before_found_meanwhile_stays_on_a_file_nobody_can_read_now():
    pr = PR(old := new_file("app/a.py", *TOTAL))
    pr.push(unsent("app/a.py"), "app/a.py")
    pr.midway(lambda: pr.review_of("a" * 40, old, DIVISION))
    assert pr.review()[0] == ["model:division-by-zero"] and pr.threads() == OPEN[:1]
    pr.push(new_file("app/a.py", "import os", *TOTAL), "app/a.py")
    assert pr.review()[0] == ["model:division-by-zero"] and pr.threads() == OPEN[:1]


def test_what_another_run_heard_from_a_registry_meanwhile_isnt_called_fixed_without_an_answer():
    for answer, why in ((None, ""), (PackageInfo(True), FIXED)):
        registry = Registry(missing={"nosuchpkg"})
        pr = PR(new_file("requirements.txt", "nosuchpkg"), lookup=registry)

        def other():
            registry.info = lambda *_: PackageInfo(False)
            pr.review()

        registry.info = lambda *_: answer
        pr.midway(other)
        pr.review()
        assert dict(pr.threads())["nosuchpkg isn't on PyPI"] == why


def test_comments_another_review_posted_and_had_no_room_to_save_stay_open():
    diff, found = divisions(45, "It's 0 at first.")
    pr = PR(diff, "review:\n  max_inline_comments: 200\n")
    pr.midway(lambda: pr.review(*found))
    pr.review()
    assert len(pr.threads()) == len(found) > saved(pr)[0]["model"] and not any(why for _, why in pr.threads())


# ── a file with no diff to read ──────────────────────────────────────────


FORMS = ["github", "gitlab", "github, binary", "gitlab, binary"]


def unsent(path, old="", form="github"):
    """The file's part of the diff when its hunks are left out, or when git calls it binary, as each client gives it."""
    old, renamed, binary = old or path, bool(old), f"Binary files a/{old or path} and b/{path} differ\n"
    if form.startswith("gitlab"):
        return _git_diff({"old_path": old, "new_path": path, "renamed_file": renamed, "diff": binary if "binary" in form else "", "too_large": "binary" not in form})
    if form == "github":
        return f"diff --git a/{old} b/{path}\n--- a/{old}\n+++ b/{path}\n{WITHHELD}\n"
    return f"diff --git a/{old} b/{path}\n" + (f"similarity index 90%\nrename from {old}\nrename to {path}\n" if renamed else "") + f"index 1111111..2222222 100644\n{binary}"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("path, lines, model, rules, label, conclusion", [
    ("requirements.txt", ["badpkg==1.1"], [], {"deps/malicious"}, HUMAN, "failure"),
    ("requirements.txt", ["leftpadx"], [], {"deps/new"}, HUMAN, "success"),
    ("app/a.py", SHELL, [], {"code/shell"}, "triage: needs work", "neutral"),
    ("app/a.py", TOTAL, [said(TOTAL[4], "Division by zero", "critical")], {"model:division-by-zero"}, "triage: needs work", "failure"),
])
def test_a_finding_stays_while_nobody_is_sent_the_files_diff(form, path, lines, model, rules, label, conclusion):
    pr = PR(new_file(path, *lines), OSV_ON, lookup=PackageLookup(Internet()))
    found, *verdict = pr.review(*model)
    assert set(found) == rules and verdict == [label, conclusion]
    threads = pr.threads()
    for _ in range(2):  # the second time, it's known from a review that couldn't read the file either
        pr.push(unsent(path, form=form), path)
        assert pr.review() == (found, label, conclusion.replace("success", "neutral")) and pr.threads() == threads
        assert "read it. What an earlier review found there stays." in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(new_file(path, "# moved", *lines), path)
    assert pr.review() == (found, label, conclusion) and pr.threads() == threads
    pr.push(unsent(path, form=form), path)
    pr.review()
    pr.push(new_file(path, "# nothing"), path)
    assert pr.review() == ([], READY, "success") and all(closed for _, closed in pr.threads())


@pytest.mark.parametrize("form", FORMS)
def test_a_file_whose_diff_isnt_sent_at_first_is_read_once_it_is(form):
    shell, other = new_file("app/a.py", *SHELL), new_file("b.txt", "b")
    pr = PR(unsent("app/a.py", form=form) + other)
    assert pr.review() == ([], READY, "neutral")  # as when the model doesn't answer: it isn't known what's in there
    pr.gh.start_check_run = lambda *_: {"id": 1}
    assert post_early(pr.ctx(), 7).status == "skipped"  # a re-run of the same commit
    pr.push(shell + other.replace("+b\n", "+c\n"), "b.txt")  # the PR is smaller now, and that file is as it was
    split = said(SHELL[2], "Returns the wrong name", "medium")
    assert pr.review(split) == (["code/shell", "model:returns-the-wrong-name"], "triage: needs work", "neutral")
    assert "and the 1 file the last review couldn't read" in pr.gh.issue_comments(7)[-1]["body"]


@pytest.mark.parametrize("form", ["github, binary", "gitlab, binary"])
def test_a_file_git_calls_binary_is_named_when_its_name_says_its_text(form):
    ordinary = ["assets/logo.png", "assets/logo.icns", "fonts/a.woff2", "data.zip", "bin/tool", "docs/plan.xlsx", "bun.lockb", "config.bin", "dist/app.js", "yarn.lock"]
    pr = PR("".join(unsent(path, form=form) for path in ordinary))
    assert pr.review() == ([], READY, "success")
    body = pr.gh.issue_comments(7)[-1]["body"]
    assert "no diff" not in body and "The checks ran on all 10 files changed." in body
    assert publish.State.decode(body).unread == ["bin/tool", "bun.lockb"]  # by their names, these could be text later

    text = ["app/a.py", "tests/a_test.go", "requirements.txt", ".github/workflows/ci.yml", "Dockerfile", "settings.toml"]
    pr = PR(files := "".join(unsent(path, form=form) for path in ordinary + text))
    named = "GitHub sent no diff for " + ", ".join(f"`{path}`" for path in text) + ", as for a binary file (one NUL byte is enough"
    assert pr.review()[1:] == (HUMAN, "neutral")  # a workflow is a protected path
    body = pr.gh.issue_comments(7)[-1]["body"]
    assert named in body and "so neither the checks nor the model read them." in body and "The checks ran on 10 of the 16 files changed." in body
    pr.push(files, *text)
    pr.gh.start_check_run = lambda *_: {"id": 1}
    assert named in post_early(pr.ctx(), 7).summary


@pytest.mark.parametrize("path, others", [
    ("templates/a.html", [f"assets/{n:03}.png" for n in range(300)]),
    ("bin/deploy", []),
    ("src/a.py", [f"assets/{n:03}.dat" for n in range(300)]),  # what the summary named comes first
])
def test_a_file_that_was_binary_is_read_once_it_has_a_diff_whatever_its_name(path, others):
    filler = "".join(unsent(other, form="github, binary") for other in others)
    pr = PR(new_file(".gitattributes", f"{path} -diff") + filler + unsent(path, form="github, binary"))
    pr.review()
    pr.push(filler + new_file(path, "total = 1") + new_file("b.txt", "b"), ".gitattributes", "b.txt")  # the file itself is as it was
    review_pull(ctx := pr.ctx(), 7)
    assert "total = 1" in ctx.model.prompts[0][1]
    assert "and the 1 file the last review couldn't read" in pr.gh.issue_comments(7)[-1]["body"]


def test_a_finding_stays_when_its_file_becomes_binary_whatever_its_name():
    key = 'aws_key = "AKIAIOSFODNN7REALKEY"'
    for path in ("deploy/prod.tfvars", "vendor/lib/keys.go"):  # no list has its extension; the policy keeps it from the model
        pr = PR(new_file(path, key))
        first = pr.review()
        assert first == (["code/secret"], "triage: needs work", "failure")
        pr.push(unsent(path, form="github, binary"), path)
        assert pr.review() == first and not any(closed for _, closed in pr.threads())
        pr.push(f"diff --git a/{path} b/{path}\ndeleted file mode 100644\nindex 1111111..0000000\nBinary files a/{path} and /dev/null differ\n", path)
        assert pr.review() == ([], READY, "success") and all(closed for _, closed in pr.threads())


def test_what_a_check_says_of_an_images_path_goes_with_the_policy():
    pr = PR(unsent("assets/logo.png", form="github, binary"), "always_human:\n  paths: ['assets/**']\n")
    assert pr.review() == (["paths/always-human"], HUMAN, "success")
    pr.context["policy"] = parse_policy("triage:\n  enabled: true\n")
    assert pr.review() == ([], READY, "success")


def test_the_rules_about_a_path_alone_are_those_an_image_gets():
    folders = ("auth", "config", "db/migrations", ".github/workflows", "requirements", "tests", ".claude")
    files = parse_diff("".join(unsent(f"{folder}/logo.png", form="github, binary") for folder in folders))
    policy = parse_policy("always_human:\n  paths: ['**']\nchecks:\n  heuristics: true\n")
    assert {f.rule for f in run_checks(files, policy)} == set(PATH_RULES)


def test_a_file_moved_to_the_code_is_named_when_its_text_turns_out_to_be_binary():
    move = "diff --git a/tests/{0} b/app/{0}\nsimilarity index 100%\nrename from tests/{0}\nrename to app/{0}\n"
    pr = PR(move.format("run.py") + move.format("blob.dat"))
    for name in ("run.py", "blob.dat"):
        pr.gh.files[f"app/{name}", "a" * 40] = "# \0\neval(x)\n"
    assert pr.review() == ([], READY, "neutral")
    assert "GitHub sent no diff for `app/run.py`, as for a binary file" in pr.gh.issue_comments(7)[-1]["body"]


def test_a_moved_file_git_calls_text_is_read_wherever_its_nul_is():
    code = ["# " + "é" * 5000, "# \0", "eval(x)"]  # past the 8,000 bytes git looks at, not past 8,000 characters
    pr = PR("diff --git a/tests/run.py b/app/run.py\nsimilarity index 50%\nrename from tests/run.py\nrename to app/run.py\n"
            "--- a/tests/run.py\n+++ b/app/run.py\n@@ -0,0 +1,3 @@\n" + "".join(f"+{line}\n" for line in code))
    pr.gh.files["app/run.py", "a" * 40] = "\n".join(code) + "\n"
    review_pull(ctx := pr.ctx(), 7)
    assert "eval(x)" in ctx.model.prompts[0][1]


def test_a_lock_file_nobody_could_read_takes_nothing_from_a_pr():
    pr = PR(new_file("app/a.py", "x = 1"))
    pr.review()
    for n in range(2):
        pr.push(new_file("app/a.py", f"x = {n}") + unsent("package-lock.json"), "app/a.py", "package-lock.json")
        assert pr.review() == ([], READY, "neutral")
        assert publish.State.decode(pr.gh.issue_comments(7)[-1]["body"]).unread == []  # it isn't sent to the model anyway


def test_many_files_nobody_could_read_dont_have_the_rest_read_again():
    many = "".join(unsent(f"app/generated/module_{n:03}.py") for n in range(300))
    pr = PR(new_file("app/a.py", "x = 1") + many, "review:\n  profile: large\n")
    pr.review()
    comment = pr.gh.issue_comments(7)[-1]["body"]
    state = publish.State.decode(comment)
    assert state.head == "a" * 40 and 0 < len(state.unread) == len(state.tries) < 300 and len(comment) < 12_000
    ctx = pr.ctx()
    review_pull(ctx, 7)
    assert ctx.model.prompts == []


@pytest.mark.parametrize("form", FORMS)
def test_a_finding_stays_when_its_file_is_renamed_too_but_not_when_its_gone(form):
    edited = new_file("app/a.py", *SHELL).replace("new file mode 100644\n--- /dev/null", "--- a/app/a.py")
    injection = said(SHELL[2], "Returns the wrong name", "critical")
    pr = PR(edited)
    first = pr.review(injection)
    threads = pr.threads()
    pr.push(unsent("app/pack.py", old="app/a.py", form=form), "app/a.py", "app/pack.py")
    assert pr.review() == first and pr.threads() == threads
    assert {f["path"] for f in publish.State.decode(pr.gh.issue_comments(7)[-1]["body"]).findings} == {"app/pack.py"}
    pr.push(unsent("app/other.py", form=form), "app/pack.py", "app/other.py")
    assert pr.review() == ([], READY, "neutral") and all(closed for _, closed in pr.threads())


def test_findings_stay_when_the_checks_read_a_file_without_its_diff():
    moved = "diff --git a/docs/run.txt b/app/run.py\nrename from docs/run.txt\nrename to app/run.py\n--- a/docs/run.txt\n+++ b/app/run.py\n@@ -0,0 +1,{} @@\n+{}\n"
    code = [*SHELL, 'admin = "user\u202e"', "print(name)"]

    def text(lines):
        pr.gh.files["app/run.py", pr.gh.pulls[7]["head"]["sha"]] = "\n".join(lines) + "\n"

    pr = PR(moved.format(len(code), "\n+".join(code)))
    text(code)
    rules, *verdict = pr.review(said("print(name)", "Prints the name", "critical", path="app/run.py"))
    assert rules == ["model:prints-the-name", "unicode/hidden", "code/shell"] and verdict == [HUMAN, "failure"]
    # It moved to where most checks do more, so they read all of its text. The one for hidden Unicode reads only the diff.
    for lines in (code, [SHELL[0], SHELL[2], "print(name)"]):
        pr.push(unsent("app/run.py", old="docs/run.txt", form="gitlab"), "app/run.py")
        text(lines)
        assert pr.review() == (rules, *verdict) and not any(closed for _, closed in pr.threads())
        assert "so the model didn't read it. What an earlier review found there stays." in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(moved.format(2, SHELL[0] + "\n+" + SHELL[2]), "app/run.py")
    text([SHELL[0], SHELL[2]])
    assert pr.review() == ([], READY, "success") and all(closed for _, closed in pr.threads())


@pytest.mark.parametrize("path, old", [
    ("app/a.py", ""),
    ("app/b.py", "app/a.py"),
    ("app/a.py", "docs/a.txt"),  # the checks read its text
])
def test_a_thread_the_state_says_nothing_of_stays_open_while_its_file_has_no_diff(path, old):
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review()
    comment = pr.gh.issue_comments(7)[-1]  # as an older release saved it: only the model's findings
    state = {**vars(publish.State.decode(comment["body"])), "findings": []}
    del state["cut"]
    comment["body"] = publish.SUMMARY_MARKER + f"\n<!-- stratum:state {base64.b64encode(json.dumps(state).encode()).decode()} -->"
    for _ in range(2):
        pr.push(unsent(path, old, form="gitlab"), "app/a.py", path)
        pr.gh.files[path, pr.gh.pulls[7]["head"]["sha"]] = f"{SHELL[0]}\n{SHELL[2]}\n"
        pr.review()
        assert pr.threads() == [("Command run through a shell", "")]
        assert "Some of what an earlier review found there may be missing" in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(new_file(path, SHELL[0], SHELL[2]), "app/a.py", path)
    pr.review()
    assert pr.threads() == [("Command run through a shell", FIXED)]


def test_the_checks_posted_early_keep_what_they_found_in_a_file_nobody_can_read():
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review()
    pr.push(unsent("app/a.py"), "app/a.py")
    pr.gh.start_check_run = lambda *_: {"id": 1}
    early = post_early(pr.ctx(), 7)
    assert [f.rule for f in early.findings] == ["code/shell"] and "**Found by the checks:** 1 high" in early.summary
    assert pr.threads() == [("Command run through a shell", "")]


@pytest.mark.parametrize("review", [{"full": True}, {"retry": False}], ids=["a review", "a redraw"])
def test_an_ignore_made_while_a_review_posts_its_comments_stays(review):
    """That can take longer than an ignore waits before it reads back what it wrote. The file has moved, too."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(DIVISION)
    [fp] = ids(pr)[0]
    pr.push(new_file("app/b.py", *TOTAL), "app/a.py", "app/b.py")
    threads = pr.gh.review_threads

    def ignored_meanwhile(number):
        for ignored in ({"fingerprint": fp, "rule": None}, {"fingerprint": None, "rule": "code/sql"}):
            commands._record_ignore(pr.gh, 7, BOT, **ignored)
        return threads(number)

    pr.gh.review_threads = ignored_meanwhile
    pr.review(DIVISION, **review)
    pr.gh.review_threads = threads
    [moved] = ids(pr)[0]
    assert moved != fp and (pr.state().ignored, pr.state().ignored_rules) == ([moved], ["code/sql"])
    assert pr.review(retry=False)[0] == [] and pr.threads() == [("Division by zero", "Ignored on this PR.")]


def test_a_review_that_cant_read_its_summary_again_is_still_posted():
    pr = PR(new_file("app/a.py", *TOTAL))
    threads = pr.gh.review_threads

    def then_fail(number):
        pr.gh.review_threads = threads
        fail_once(pr.gh, "issue_comments")
        return threads(number)

    pr.gh.review_threads = then_fail
    assert pr.review(DIVISION) == (["model:division-by-zero"], "triage: needs work", "failure")
    assert len(pr.state().findings) == 1


@pytest.mark.parametrize("first", ["the redraw", "the review"])
def test_a_redraw_keeps_what_a_review_running_beside_it_posts(first):
    """It closed the review's new comments, which it didn't know, and wrote the summary and the check run without them:
    a failing check passed."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    threads, create = pr.gh.review_threads, pr.gh.create_review

    def then_review(number):  # the redraw has looked at the summary, and lists the comments
        pr.gh.review_threads = threads
        pr.review(DIVISION, full=True)
        return threads(number)

    def then_redraw(*args):  # the review has posted its comments, and not its summary
        pr.gh.create_review = create
        create(*args)
        pr.review(retry=False)

    if first == "the redraw":
        pr.gh.review_threads = then_review
        pr.review(retry=False)
    else:
        pr.gh.create_review = then_redraw
        pr.review(DIVISION, full=True)
    assert [f["title"] for f in pr.state().findings] == ["Division by zero"] and pr.gh.checks[-1]["conclusion"] == "failure"
    assert pr.threads() == OPEN[:1]


def test_a_redraw_leaves_the_summary_a_review_wrote_after_it():
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    edit = pr.gh.edit_comment

    def then_review(comment_id, body):
        edit(comment_id, body)
        pr.gh.edit_comment = edit
        pr.review(DIVISION)

    pr.gh.edit_comment = then_review
    pr.review(retry=False)
    assert ([f["title"] for f in pr.state().findings], pr.state().unread) == (["Division by zero"], [])


@pytest.mark.parametrize("step", ["linked_issues", "review_threads"])  # it reads the summary again after each
def test_a_redraw_that_started_over_keeps_what_a_review_posts_then(step):
    """It had read the review's summary, and still wrote its older copy of what's reviewed and unread over it."""
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    read, others = getattr(pr.gh, step), iter([lambda: pr.review(retry=False), lambda: pr.review(DIVISION)])

    def meanwhile(number):
        setattr(pr.gh, step, read)
        next(others, lambda: None)()
        setattr(pr.gh, step, meanwhile)
        return read(number)

    setattr(pr.gh, step, meanwhile)
    pr.review(retry=False)
    state = pr.state()
    assert [f["title"] for f in state.findings] == ["Division by zero"] and pr.gh.checks[-1]["conclusion"] == "failure"
    assert (state.reviewed, state.unread) == (pr.gh.pulls[7]["head"]["sha"], []) and pr.threads() == OPEN[:1]


def test_a_redraw_of_a_damaged_summary_doesnt_start_over_forever():
    """With one finding in it twice, rated otherwise, it has something new each time it's read."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(DIVISION)
    summary, state, reads, comments = pr.gh.issue_comments(7)[-1], pr.state(), [], pr.gh.issue_comments
    state.findings.append({**state.findings[0], "severity": "low"})
    pr.gh.edit_comment(summary["id"], publish.replace_state(summary["body"], state))

    def counted(number):
        reads.append(number)
        assert len(reads) < 10
        return comments(number)

    pr.gh.issue_comments = counted
    assert pr.review(retry=False) == (["model:division-by-zero"], "triage: needs work", "failure")
    assert len(pr.state().findings) == 1


@pytest.mark.parametrize("times", [1, 3])
def test_a_review_whose_summary_a_redraw_replaces_writes_it_again(times):
    """The redraw read the summary just before the review wrote it, and wrote its own just after."""
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    older, edit, replaced = pr.gh.issue_comments(7)[-1]["body"], pr.gh.edit_comment, []

    def then_replaced(comment_id, body):
        edit(comment_id, body)
        if len(replaced) < times:
            replaced.append(body)
            state = publish.State.decode(older)
            state.ignored_rules = ["code/sql"]
            edit(comment_id, publish.replace_state(older, state))

    pr.gh.edit_comment = then_replaced
    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    assert pr.review(DIVISION)[2] == "failure" and pr.threads() == OPEN[:1]
    state = pr.state()
    assert [f["title"] for f in state.findings] == ["Division by zero"] and state.ignored_rules == ["code/sql"]
    assert (state.reviewed, state.unread) == (pr.gh.pulls[7]["head"]["sha"], [])
    assert len(pr.gh.checks) == 2 + times  # and no more once it stays


@pytest.mark.parametrize("why, drawn", [("refused", 1), ("not found", 1), ("cut off", 1), ("always replaced", 4)])
def test_a_review_whose_summary_never_stays_isnt_drawn_again_forever(why, drawn, capsys):
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    older, edit = pr.gh.issue_comments(7)[-1]["body"], pr.gh.edit_comment

    def edit_comment(comment_id, body):
        if why == "refused":
            raise GitHubError(403, "Resource not accessible by integration")
        if why == "cut off":  # the network, once the review is posted
            pr.gh.issue_comments = cut_off
        return edit(comment_id, older)

    def cut_off(number):
        raise requests.ConnectionError("Connection reset by peer")

    pr.gh.edit_comment = edit_comment
    ctx = pr.ctx(DIVISION)
    if why == "not found":  # STRATUM_BOT_LOGIN isn't who the token posts as
        ctx.bot = "acme[bot]"
    review_pull(ctx, 7, full=True)
    assert len(pr.gh.checks) == 1 + drawn and pr.gh.checks[-1]["conclusion"] == "failure"
    assert ("couldn't check that the summary stayed" in capsys.readouterr().out) == (why == "cut off")


def after_the_summary(pr, run):
    """Calls `run` right after the next time a summary is written."""
    edit = pr.gh.edit_comment

    def edit_comment(comment_id, body):
        pr.gh.edit_comment = edit
        edit(comment_id, body)
        run()

    pr.gh.edit_comment = edit_comment


def test_an_ignores_write_that_lands_after_the_reviews_first_look_doesnt_undo_the_review():
    """The ignore read the summary before the review wrote it. Its edit was still on its way when the review looked."""
    pr = PR(new_file("app/a.py", *TOTAL[:2]))
    pr.review()
    comments = pr.gh.issue_comments
    older = copy.deepcopy(comments(7))

    def look(number):
        seen, reads = copy.deepcopy(comments(number)), iter([older])
        pr.gh.issue_comments = lambda number: next(reads, None) or comments(number)
        commands._record_ignore(pr.gh, 7, BOT, fingerprint=None, rule="code/sql")
        return seen

    pr.push(new_file("app/a.py", *TOTAL), "app/a.py")
    after_the_summary(pr, lambda: setattr(pr.gh, "issue_comments", look))
    assert pr.review(DIVISION)[2] == "failure"
    state = pr.state()
    assert [f["title"] for f in state.findings] == ["Division by zero"] and state.ignored_rules == ["code/sql"]
    assert (state.reviewed, state.unread) == (pr.gh.pulls[7]["head"]["sha"], []) and pr.threads() == OPEN[:1]


@pytest.mark.parametrize("title", ["Add a total", "Another title"])
def test_a_review_that_writes_its_summary_again_takes_nothing_back_from_the_older_one(title):
    """What it says of the PR stands, even when the text was edited meanwhile, and what it no longer found stays gone."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.gh.pulls[7]["title"] = "Add a total"
    pr.review(WHOLE_FILE)
    summary = pr.gh.issue_comments(7)[-1]
    older = publish.replace_state(summary["body"], dataclasses.replace(pr.state(), lost=True))

    def replaced():
        pr.gh.pulls[7]["title"] = title
        pr.gh.edit_comment(summary["id"], older)

    after_the_summary(pr, replaced)
    ctx = pr.ctx()
    ctx.model = FakeModel(json.dumps({"summary": "Adds a mean.", "matches_description": "no", "mismatch": "It isn't a total.", "findings": [DIVISION]}))
    review_pull(ctx, 7, full=True)
    state = pr.state()
    assert [f["title"] for f in state.findings] == ["Division by zero"] and state.lost is False
    assert (state.model_summary, state.matches_description, state.mismatch) == ("Adds a mean.", "no", "It isn't a total.")


def test_a_review_leaves_the_summary_of_a_newer_commits_review():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()

    def pushed():
        pr.push(new_file("app/a.py", *TOTAL, "print(n)"), "app/a.py")
        assert pr.review() == ([], READY, "success")

    after_the_summary(pr, pushed)
    pr.review(WHOLE_FILE, full=True)
    head, state = pr.gh.pulls[7]["head"]["sha"], pr.state()
    assert (state.findings, state.unread, state.reviewed) == ([], [], head)
    assert [c["conclusion"] for c in pr.gh.checks if c["head"] == head] == ["success"]


def test_a_run_that_reads_nothing_keeps_what_a_review_beside_it_posts():
    """As when CI finishes during a `/stratum review`."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(WHOLE_FILE)
    after_the_summary(pr, lambda: pr.review(DIVISION, full=True))
    pr.review()
    assert [f["title"] for f in pr.state().findings] == ["Division by zero"]  # and not the one that review dropped

    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    threads = pr.gh.review_threads

    def then_review(number):
        pr.gh.review_threads = threads
        pr.review(DIVISION, full=True)
        return threads(number)

    pr.gh.review_threads = then_review
    assert pr.review()[2] == "failure" and OPEN[0] in pr.threads()


@pytest.mark.parametrize("how", [{}, {"retry": False}, {"edited": True}])
def test_a_run_that_reads_nothing_leaves_the_label_and_the_check_run_of_a_review_beside_it(how):
    """As when CI finishes, or for an ignore or an edit. The review writes its summary right after this run's, and this
    run's label and check run come last."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    after_the_summary(pr, lambda: pr.review(DIVISION, full=True))
    pr.review(**how)
    assert [f["title"] for f in pr.state().findings] == ["Division by zero"]
    assert (pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == (["triage: needs work"], "failure")


@pytest.mark.parametrize("beside", [PR.midway, after_the_summary])
def test_what_a_review_dropped_stays_gone_when_the_run_beside_it_reads_nothing(beside):
    """The review says the same of the PR as the one before it, so the finding is all that's gone."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review({**WHOLE_FILE, "severity": "critical"})
    beside(pr, lambda: pr.review(full=True))
    pr.review()
    assert (pr.state().findings, pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == ([], [READY], "success")


def test_an_older_copy_doesnt_undo_a_review_without_a_model():
    """CI finishing and an edit sort only a commit that's been reviewed."""
    pr = PR(new_file("app/a.py", *SHELL), "review:\n  endpoint: off\n")
    ctx = dataclasses.replace(pr.ctx(), model=None)
    review_pull(ctx, 7)
    older = copy.deepcopy(pr.gh.issue_comments(7)[-1])
    pr.push(new_file("app/a.py", *SHELL, "print(1)"), "app/a.py")
    after_the_summary(pr, lambda: pr.gh.edit_comment(older["id"], older["body"]))
    review_pull(ctx, 7)
    assert pr.state().reviewed == pr.gh.pulls[7]["head"]["sha"]


@pytest.mark.parametrize("summary", ["s", "Adds a total."])  # the model can say the same of the PR, and find something else
def test_two_reviews_of_a_commit_that_end_together_keep_what_the_second_found(summary):
    """A finding about a whole file has no code to look for, so it looked like one the first had dropped."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    second = pr.ctx()
    second.model = FakeModel(json.dumps({"summary": summary, "matches_description": "yes", "findings": [{**WHOLE_FILE, "severity": "critical"}]}))
    after_the_summary(pr, lambda: review_pull(second, 7, full=True))
    pr.review(full=True)
    assert [f["title"] for f in pr.state().findings] == ["No tests for this"]
    assert (pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == (["triage: needs work"], "failure")


def before(pr, call, run):
    """Calls `run` once the next `call` is on its way, before it's done."""
    method = getattr(pr.gh, call)

    def then(*args, **kwargs):
        setattr(pr.gh, call, method)
        run()
        return method(*args, **kwargs)

    setattr(pr.gh, call, then)


@pytest.mark.parametrize("model", [True, False])
@pytest.mark.parametrize("replied, left", [([], [0]), ([1], [1]), ([0, 1], [0, 1])])
def test_two_reviews_that_end_together_leave_one_comment_on_a_finding(model, replied, left):
    """Neither saw the other's, as both had listed the comments before either posted. One that's been answered stays."""
    ids, diff, policy = [], *((TOTAL, "") if model else (SHELL, "review:\n  endpoint: off\n"))
    pr = PR(new_file("app/a.py", *diff), policy)

    def review():
        ctx = pr.ctx(DIVISION)
        review_pull(ctx if model else dataclasses.replace(ctx, model=None), 7, full=True)

    create = pr.gh.create_review

    def create_review(*args):
        create(*args)
        ids.append(pr.gh.threads[-1]["id"])
        if len(ids) - 1 in replied:
            pr.gh.threads[-1]["comments"].append({"id": 0, "body": "It can't be 0.", "author": "mona"})

    pr.gh.create_review = create_review
    before(pr, "create_review", review)
    review()
    assert len(ids) == 2 and [t["id"] for t in pr.gh.threads] == [ids[n] for n in left]
    assert len(pr.gh.issue_comments(7)) == 1 and not any(why for _, why in pr.threads())


def test_a_comment_posted_twice_that_couldnt_be_deleted_goes_with_the_next_review():
    pr = PR(new_file("app/a.py", *TOTAL))
    before(pr, "create_review", lambda: pr.review(DIVISION, full=True))
    fail_once(pr.gh, "delete_review_comment")
    pr.review(DIVISION, full=True)
    assert pr.threads() == OPEN[:1] * 2
    pr.review()
    assert pr.threads() == OPEN[:1]


@pytest.mark.parametrize("call", ["review_threads", "comment"])  # it's looked at the summary once, or for the last time
def test_two_first_reviews_that_end_together_leave_one_summary(call):
    pr = PR(new_file("app/a.py", *TOTAL))
    before(pr, call, lambda: pr.review(WHOLE_FILE, full=True))
    pr.review(DIVISION, full=True)
    *older, last = pr.gh.issue_comments(7)
    assert [c["body"] for c in older] == [publish.OLDER_SUMMARY] * (call == "comment") and last["body"].startswith(publish.SUMMARY_MARKER)
    pr.review()
    assert len(pr.gh.issue_comments(7)) == 1 + len(older)


def test_what_another_review_wrote_while_this_one_posted_its_comments_stays():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    before(pr, "create_review", lambda: pr.review({**WHOLE_FILE, "severity": "critical"}, full=True))
    pr.review(DIVISION, full=True)
    assert {f["title"] for f in pr.state().findings} == {"No tests for this", "Division by zero"}
    assert (pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == (["triage: needs work"], "failure")


def test_a_review_leaves_the_summary_of_a_newer_commit_written_while_it_posted_its_comments():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()

    def push():
        pr.push(new_file("app/a.py", *SHELL), "app/a.py")
        pr.review()

    before(pr, "create_review", push)
    assert review_pull(pr.ctx(DIVISION), 7, full=True).status == "superseded"
    assert (pr.state().reviewed, [f["rule"] for f in pr.state().findings]) == (pr.gh.pulls[7]["head"]["sha"], ["code/shell"])
    assert pr.gh.labels[7] == ["triage: needs work"]
    pr.review()
    assert pr.threads() == [("Command run through a shell", ""), ("Division by zero", "Resolved: the review no longer reports this.")]


def test_a_finding_a_newer_commits_review_posted_meanwhile_too_keeps_one_comment():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()

    def push():
        pr.push(new_file("app/a.py", *TOTAL, "print(n)"), "app/a.py")
        pr.review(DIVISION)

    before(pr, "create_review", push)
    pr.review(DIVISION, full=True)
    assert pr.state().reviewed == pr.gh.pulls[7]["head"]["sha"] and pr.threads() == OPEN[:1]


@pytest.mark.parametrize("call, status", [("pull", "published"), ("review_threads", "superseded")])
def test_a_review_ends_when_github_fails_while_it_looks_for_a_newer_commits(call, status):
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()

    def fail(*args):
        raise GitHubError(502, "Bad Gateway")

    def push():
        pr.push(new_file("app/a.py", *TOTAL, "print(n)"), "app/a.py")
        pr.review(DIVISION)
        before(pr, "issue_comments", lambda: before(pr, call, fail))

    before(pr, "create_review", push)
    assert review_pull(pr.ctx(DIVISION), 7, full=True).status == status


def test_the_label_is_a_newer_commits_when_its_review_ends_before_an_older_one_sets_its_own():
    pr = PR(new_file("app/a.py", *TOTAL))
    for call in ("pull", "issue_comments"):  # answers, which a later change doesn't reach
        setattr(pr.gh, call, lambda number, read=getattr(pr.gh, call): copy.deepcopy(read(number)))
    pr.review()

    def push():
        pr.push(new_file("app/a.py", *TOTAL[:2]), "app/a.py")
        pr.review()

    before(pr, "add_labels", push)
    pr.review(DIVISION, full=True)
    assert (pr.state().reviewed, pr.state().triage["key"]) == (pr.gh.pulls[7]["head"]["sha"], "ready")
    assert pr.gh.labels[7] == [READY]


def test_the_label_is_an_ignores_when_it_ends_before_the_review_sets_its_own():
    pr = PR(new_file("app/a.py", *TOTAL))
    for call in ("pull", "issue_comments"):  # answers, which a later change doesn't reach
        setattr(pr.gh, call, lambda number, read=getattr(pr.gh, call): copy.deepcopy(read(number)))
    before(pr, "add_labels", lambda: pr.comment("/stratum ignore", reply_to="Division by zero"))
    pr.review(DIVISION)
    assert (pr.state().triage["key"], pr.gh.labels[7]) == ("ready", [READY])


def test_a_review_that_writes_its_summary_again_keeps_what_it_knew_only_from_another_ones_comment():
    """The other's summary came after its comment, which this one had closed as nothing it knew of."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    [summary] = pr.gh.issue_comments(7)
    older = summary["body"]

    def comment():
        pr.review(DIVISION, full=True)
        newer, summary["body"] = summary["body"], older

        def replaced():
            summary["body"] = older
            pr.midway(lambda: summary.update(body=newer))

        after_the_summary(pr, replaced)

    before(pr, "review_threads", comment)
    pr.review(WHOLE_FILE, full=True)
    assert {f["title"] for f in pr.state().findings} == {"No tests for this", "Division by zero"}
    assert ("Division by zero", "") in pr.threads()


def test_the_label_is_the_last_summarys_when_one_review_drops_what_another_keeps():
    pr, found = PR(new_file("app/a.py", *TOTAL)), {**WHOLE_FILE, "severity": "critical"}
    for call in ("pull", "issue_comments"):  # answers, which a later change doesn't reach
        setattr(pr.gh, call, lambda number, read=getattr(pr.gh, call): copy.deepcopy(read(number)))
    pr.review(found)
    before(pr, "review_threads", lambda: pr.review(full=True))
    pr.review(found, full=True)
    assert (pr.state().triage["key"], pr.gh.labels[7]) == ("needs_work", ["triage: needs work"])


def test_a_review_that_writes_its_summary_again_keeps_what_another_one_found():
    """An ignore's late write replaced the first's, and the second ended before the first had written its own again."""
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review()
    summary = copy.deepcopy(pr.gh.issue_comments(7)[-1])

    def replaced():
        pr.gh.edit_comment(summary["id"], summary["body"])
        pr.midway(lambda: pr.review({**WHOLE_FILE, "severity": "critical"}, full=True))

    after_the_summary(pr, replaced)
    pr.review(DIVISION, full=True)
    assert {f["title"] for f in pr.state().findings} == {"No tests for this", "Division by zero"}
    assert (pr.gh.labels[7], pr.gh.checks[-1]["conclusion"]) == (["triage: needs work"], "failure")


def test_an_edit_sorts_a_pr_with_no_model_after_an_ignores_late_write_undid_its_review():
    """The ignore's own redraw comes after that write, and reads all that the review did."""
    pr = PR(new_file("app/a.py", *SHELL), "review:\n  endpoint: off\n")
    ctx = dataclasses.replace(pr.ctx(), model=None)
    review_pull(ctx, 7)
    older = copy.deepcopy(pr.gh.issue_comments(7)[-1])
    pr.push(new_file("app/a.py", *SHELL, "print(1)"), "app/a.py")
    review_pull(ctx, 7)
    pr.gh.edit_comment(older["id"], older["body"])
    review_pull(ctx, 7, retry=False)
    assert pr.state().reviewed == pr.gh.pulls[7]["head"]["sha"] and review_pull(ctx, 7, edited=True).status == "published"


def test_a_comment_the_summary_doesnt_know_is_closed_when_its_ignored():
    pr = PR(new_file("app/a.py", *TOTAL))
    pr.review(DIVISION)
    summary = pr.gh.issue_comments(7)[-1]
    pr.gh.edit_comment(summary["id"], publish.replace_state(summary["body"], dataclasses.replace(pr.state(), findings=[])))
    pr.review(retry=False)
    assert pr.threads() == OPEN[:1]
    pr.comment("/stratum ignore", reply_to="Division by zero")
    assert pr.threads() == [("Division by zero", "Resolved: the review no longer reports this.")]


def test_a_finding_kept_for_a_file_nobody_can_read_can_be_ignored():
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review()
    pr.push(unsent("app/a.py"), "app/a.py")
    pr.review()
    pr.comment("/stratum ignore", reply_to="Command run through a shell")
    assert pr.review() == ([], READY, "neutral") and pr.threads() == [("Command run through a shell", "Ignored on this PR.")]


def shells(count):
    return [f'    subprocess.run("tar xf " + name{n}, shell=True)' for n in range(count)]


def test_the_summary_names_the_files_past_the_size_limit_until_they_are_read():
    def named(pr):
        [line] = [x for x in pr.gh.issue_comments(7)[-1]["body"].split("\n") if x.startswith("- Not read by the model (")] or [""]
        return line.partition("(")[2].partition(" past")[0], re.findall("`(.*?)`", line)

    code = {f"app/m{n}.py": new_file(f"app/m{n}.py", *(f"def step_{n}_{i}(rows, total): return total + {i}" for i in range(150))) for n in range(5)}
    pr = PR("".join(code.values()) + new_file("z.txt", *["y" * 60] * 140), "review:\n  profile: small\n  context_tokens: 8000\n  max_chunks: 2\n")
    for _ in range(3):  # then CI finishes, twice
        pr.review()
        assert named(pr) == ("4 files", ["app/m2.py", "app/m3.py", "app/m4.py", "z.txt"])
    pr.push("".join(code.values()) + new_file("z.txt", *["z" * 60] * 140), "z.txt")
    pr.review()
    assert named(pr) == ("3 files", ["app/m2.py", "app/m3.py", "app/m4.py"])
    code["app/m3.py"] = code["app/m3.py"].replace("total + 7", "total - 7")  # it's read now, and another leaves the PR
    del code["app/m2.py"]
    pr.push("".join(code.values()) + new_file("z.txt", *["z" * 60] * 140), "app/m2.py", "app/m3.py")
    for retry in (False, True):  # until then it's one the next review reads
        pr.review(retry=retry)
        assert named(pr) == ("1 file", ["app/m4.py"]) and pr.state().unread == ["app/m3.py"] * (not retry)
    pr.push(code["app/m4.py"], "app/m0.py", "app/m1.py", "app/m3.py", "z.txt")
    pr.review(full=True)
    assert named(pr) == ("", [])


def test_a_long_list_of_files_past_the_size_limit_stays_within_its_room():
    pr = PR("".join(new_file(f"app/{'long' * 20}/m{n:03}.py", *(f"def step_{n}_{i}(rows, total): return total + {i}" for i in range(9))) for n in range(300)),
            "review:\n  profile: small\n  context_tokens: 8000\n  max_chunks: 1\n")
    pr.review()
    count = len(pr.state().omitted) + pr.state().omitted_more
    assert 250 < count < 300 and f"Not read by the model ({count} files past" in pr.gh.issue_comments(7)[-1]["body"]
    for model in (True, False, True):
        context = pr.ctx()
        context.model = context.model if model else None
        review_pull(context, 7, full=not model)
        assert f"Not read by the model (about {count} files past" in pr.gh.issue_comments(7)[-1]["body"]
        assert 0 < len(json.dumps(pr.state().omitted)) <= runner.MAX_UNREAD_BYTES
    pr.push(new_file("app/a.py", "x = 1"), "app/a.py")  # the others are gone
    pr.review()
    assert "past the review's size limit" not in pr.gh.issue_comments(7)[-1]["body"]


def long_file(path, lines=900):
    return new_file(path, *(f"def step_{i}(rows, total): return total + {i}" for i in range(lines)))


def in_part(pr):
    """The files the summary says were read in part."""
    return re.findall("`(.*?)`", "".join(x for x in pr.gh.issue_comments(7)[-1]["body"].split("\n") if x.startswith("- Read in part (")))


SMALL = "review:\n  profile: small\n  context_tokens: 8000\n"


def test_the_summary_names_a_file_read_in_part_until_it_is_read_whole_or_leaves():
    pr = PR(long_file("app/a.py") + new_file("z.txt", "z"), SMALL)
    for _ in range(3):  # then CI finishes, twice
        pr.review()
        assert in_part(pr) == ["app/a.py"]
    model_off = pr.ctx()
    model_off.model = None
    review_pull(model_off, 7, full=True)
    assert in_part(pr) == ["app/a.py"]
    pr.push(long_file("app/a.py") + long_file("app/b.py") + new_file("z.txt", "zz"), "app/b.py", "z.txt")
    pr.review()
    assert sorted(in_part(pr)) == ["app/a.py", "app/b.py"]
    pr.push(long_file("app/a.py", 901) + long_file("app/b.py") + new_file("z.txt", "zz"), "app/a.py")
    for retry in (False, True):  # until then none of what it is now was read
        pr.review(retry=retry)
        assert sorted(in_part(pr)) == ["app/a.py"] * retry + ["app/b.py"] and pr.state().unread == ["app/a.py"] * (not retry)
    pr.push(long_file("app/a.py", 9) + long_file("app/b.py") + new_file("z.txt", "zz"), "app/a.py")
    pr.review()
    assert in_part(pr) == ["app/b.py"] and "The model read 1 file in 1 call." in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(long_file("app/a.py", 9) + new_file("z.txt", "zz"), "app/b.py")
    pr.review()
    assert in_part(pr) == [] == pr.state().clipped


def test_a_file_read_in_part_before_isnt_called_that_once_it_is_ignored_or_past_the_limit():
    pr = PR(long_file("app/a.py") + new_file("z.txt", "z"), SMALL + "  max_chunks: 1\n")
    pr.review()
    assert in_part(pr) == ["app/a.py"]
    pr.push(long_file("app/a.py", 899) + long_file("app/b.py") + new_file("z.txt", "z"), "app/a.py", "app/b.py")
    pr.review()  # the longer one takes the only call
    assert in_part(pr) == ["app/b.py"] and pr.state().omitted == ["app/a.py"]
    pr.context["policy"] = parse_policy(SMALL + "  max_chunks: 1\n  ignore_paths: [app/b.py]\n")
    pr.review()  # so there's room for the other
    assert in_part(pr) == ["app/a.py"] and pr.state().omitted == ["z.txt"]
    pr.context["policy"] = parse_policy(SMALL + "  ignore_paths: [app/b.py]\n  large_patch: skip\n")
    pr.gh.pulls[7]["title"] = "Add the steps"  # so all of it is read again
    pr.review()
    assert in_part(pr) == [] and pr.state().omitted == ["app/a.py"]


def test_a_file_only_its_own_call_read_the_start_of_is_named_while_it_waits_for_a_push():
    pr = PR(long_file("app/a.py"), "review:\n  profile: large\n  lens_files: 0\n  walkthrough: false\n")
    for run in range(4):  # each time the chunked call's answer is cut off, until the file isn't sent any more
        context = pr.ctx()
        context.model = FakeModel("{}", '{"bad": ')
        review_pull(context, 7)
        assert len(context.model.prompts) == (2 if run < 2 else 0) and pr.state().unread == ["app/a.py"]
        assert in_part(pr) == ["app/a.py"] and ("Stopped sending `app/a.py`" in pr.gh.issue_comments(7)[-1]["body"]) == (run > 0)


@pytest.mark.parametrize("pushed", [True, False])
def test_a_file_whose_next_call_fails_isnt_named_as_read_in_part(pushed):
    pr = PR(long_file("app/a.py"), SMALL)
    pr.review()
    if pushed:
        pr.push(long_file("app/a.py", 901), "app/a.py")
    else:  # the model is asked again, about the new description
        pr.gh.pulls[7]["body"] = "Adds the steps."
    for _ in range(3):
        context = pr.ctx()
        context.model = FakeModel('{"bad": ')
        review_pull(context, 7)
        assert in_part(pr) == [] and pr.state().unread == ["app/a.py"]


def test_the_files_read_in_part_have_the_first_places_in_the_state(monkeypatch):
    pr = PR(long_file("app/a.py") + "".join(new_file(f"app/{'long' * 20}/m{n:03}.py", "x = 1") for n in range(300)), SMALL + "  max_chunks: 1\n")
    pr.review()
    for _ in range(2):
        pr.review()
        state = pr.state()
        assert in_part(pr) == state.clipped == ["app/a.py"] and state.omitted and len(state.omitted) + state.omitted_more == 300
        assert len(json.dumps(state.clipped + state.omitted)) <= runner.MAX_UNREAD_BYTES

    # With no room for all of them, the rest are counted as not read rather than forgotten.
    monkeypatch.setattr(runner, "MAX_UNREAD_BYTES", 30)
    pr = PR("".join(long_file(f"app/{name}.py") for name in "abc") + new_file("z.txt", "z"), SMALL + "  max_chunks: 3\n")
    pr.review()
    assert in_part(pr) == ["app/a.py", "app/b.py", "app/c.py"]
    for _ in range(2):
        pr.review()
        assert in_part(pr) == ["app/a.py", "app/b.py"] and "- Not read by the model (about 2 files past" in pr.gh.issue_comments(7)[-1]["body"]


def test_a_file_named_as_read_in_part_isnt_counted_as_not_read_too():
    many = [f"app/{'long' * 20}/m{n:03}.py" for n in range(100)]
    pr = PR(long_file("app/a.py") + "".join(new_file(path, "x = 1") for path in many), SMALL + "  max_chunks: 1\n")
    pr.review()
    assert pr.state().omitted_more > 0
    pr.push(long_file("app/a.py") + new_file("z.txt", "z"), "z.txt", *many)  # they leave
    pr.review()
    assert in_part(pr) == ["app/a.py"] and "Not read by the model" not in pr.gh.issue_comments(7)[-1]["body"]


def test_a_file_read_in_part_is_named_after_a_review_that_left_too_many_unread_to_list():
    many = [f"app/{'long' * 20}/m{n:03}.py" for n in range(60)]
    pr = PR(long_file("app/a.py"), SMALL)
    pr.review()
    pr.push(long_file("app/a.py") + "".join(new_file(path, "x = 1") for path in many), *many)
    context = pr.ctx()
    context.model = FakeModel('{"bad": ')
    review_pull(context, 7)
    assert pr.state().head == "a" * 40 and pr.state().unread == []  # so the next one reads everything since then
    for _ in range(2):
        pr.review()
        assert in_part(pr) == ["app/a.py"] and "Not read by the model" not in pr.gh.issue_comments(7)[-1]["body"]


def test_a_state_from_before_the_files_read_in_part_were_kept_is_read_as_it_was():
    pr = PR(long_file("app/a.py") + new_file("z.txt", "z"), SMALL)
    pr.review(said("z", "Says nothing", path="z.txt"))
    now = pr.state()
    comment = pr.gh.issue_comments(7)[-1]
    data = json.loads(base64.b64decode(publish._STATE.search(comment["body"]).group(1)))
    assert data.pop("clipped") == ["app/a.py"]
    pr.gh.issue_comments_[7][-1]["body"] = publish._STATE.sub(
        f"<!-- stratum:state {base64.b64encode(json.dumps(data).encode()).decode()} -->", comment["body"])
    assert pr.state() == dataclasses.replace(now, clipped=[]) and pr.state().findings
    assert pr.review()[0] == ["model:says-nothing"] and in_part(pr) == []  # nobody noted it, and it isn't sent again
    pr.review(full=True)
    assert in_part(pr) == ["app/a.py"]


def divisions(files, detail):
    """Files that divide three times each, and what the model says of them."""
    code = {f"app/a{n:02}.py": [f"    total_{k} = rate_{k} / hours_{n}" for k in range(3)] for n in range(files)}
    return "".join(new_file(path, "def total():", *lines) for path, lines in code.items()), [
        {**said(line, "Division by zero in" + line, path=path), "detail": detail} for path, lines in code.items() for line in lines]


def saved(pr):
    state = publish.State.decode(pr.gh.issue_comments(7)[-1]["body"])
    return collections.Counter(f["source"] for f in state.findings), state.cut


def test_the_models_findings_have_the_first_places_in_the_state():
    pr = PR(new_file("app/a.py", "def pack():", *shells(publish.MAX_STATE_FINDINGS), "    return name"))
    pr.review(said("    return name", "Returns the wrong name", "medium"))
    pr.push(unsent("app/a.py"), "app/a.py")
    rules = pr.review()[0]
    assert "model:returns-the-wrong-name" in rules and "code/shell" in rules


def test_every_finding_that_fits_stays_when_nobody_can_read_its_file():
    diff, found = divisions(34, "It's 0 at first.")
    pr = PR(diff)
    pr.review(*found)
    assert saved(pr) == ({"model": len(found)}, False)
    pr.push("".join(unsent(f["file"]) for f in found[::3]), *(f["file"] for f in found[::3]))
    assert len(pr.review()[0]) == len(found) == 102 and "may be missing" not in pr.gh.issue_comments(7)[-1]["body"]


def test_a_comment_with_no_room_for_all_findings_drops_the_other_checks_first():
    diff, found = divisions(15, "The count is 0 on the first run. " * 12)
    diff += new_file("app/b.py", "def pack():", *shells(30))
    pr = PR(diff)
    pr.review(*found)
    kept, cut = saved(pr)
    assert kept["model"] == 45 and 0 < kept["check"] < 30 and cut
    pr.push(diff + new_file("z.txt", "z"), "z.txt")
    assert sum(rule.startswith("model:") for rule in pr.review()[0]) == 45


def test_the_summary_says_when_some_of_the_models_findings_had_no_room_until_all_is_read_again():
    missing = "An earlier review found more than this comment has room to keep, so some of what the model found is missing here."
    for files, detail in ((20, "The count is 0 on the first run. " * 12), (45, "It's 0 at first.")):  # long ones, and short ones
        diff, found = divisions(files, detail)
        pr = PR(diff + new_file("z.txt", "z"))
        assert len(pr.review(*found)[0]) == len(found) and missing not in pr.gh.issue_comments(7)[-1]["body"]
        assert saved(pr)[0]["model"] < len(found)
        for n in range(3):  # CI finishes, then two pushes elsewhere
            context = pr.ctx()
            context.model = None  # a full review, but nobody reads anything
            review_pull(context, 7, full=True)
            assert missing + "\n" in pr.gh.issue_comments(7)[-1]["body"]  # and a command wouldn't change that
            kept = len(pr.review()[0])
            assert kept < len(found) and missing + " Comment `/stratum review`" in pr.gh.issue_comments(7)[-1]["body"]
            pr.push(diff + new_file("z.txt", f"z{n}") + unsent("y.py"), "z.txt", "y.py")
            assert pr.review() and "Some of what an earlier review found there may be missing" in pr.gh.issue_comments(7)[-1]["body"]
            pr.push(diff + new_file("z.txt", f"z{n}{n}"), "z.txt", "y.py")
        pr.push(diff + unsent("y.py"), "z.txt", "y.py")
        for full in (True, False):  # it reads all the others again, but not this one
            assert pr.review(full=full) and "Some of what an earlier review found there may be missing" in pr.gh.issue_comments(7)[-1]["body"]
        pr.push(diff + new_file("z.txt", "z"), "z.txt", "y.py")
        assert len(pr.review(*found, full=True)[0]) == len(found) and missing not in pr.gh.issue_comments(7)[-1]["body"]
        pr.push(few := new_file("app/a00.py", "x = 1") + new_file("z.txt", "z"), *(f["file"] for f in found))
        pr.review(full=True)
        pr.push(few + new_file("c.txt", "c"), "c.txt")
        assert pr.review() == ([], READY, "success") and missing not in pr.gh.issue_comments(7)[-1]["body"]


def test_nothing_is_called_missing_when_only_what_the_checks_find_again_had_no_room():
    code = new_file("app/a.py", "def pack():", *shells(publish.MAX_STATE_FINDINGS))
    pr = PR(code + new_file("z.txt", "z"))
    first = pr.review()
    assert saved(pr)[1]
    pr.push(code + new_file("z.txt", "zz"), "z.txt")
    assert pr.review() == first and "missing" not in pr.gh.issue_comments(7)[-1]["body"]


@pytest.mark.parametrize("others, found", [
    (new_file("app/a.py", "def pack():", *shells(publish.MAX_STATE_FINDINGS)), []),  # past the most that are looked at, too
    divisions(45, "It's 0 at first."),
])
def test_the_summary_says_when_a_finding_on_a_file_nobody_can_read_may_be_lost(others, found):
    deploy = new_file("z/deploy.py", *SHELL)
    pr = PR(deploy + others)
    pr.review(*found)
    assert saved(pr)[1]
    for _ in range(2):
        pr.push(unsent("z/deploy.py"), "z/deploy.py")
        assert pr.review() == ([], READY, "neutral")
        assert "read it. Some of what an earlier review found there may be missing, since not all of it could be saved." in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(deploy, "z/deploy.py")
    assert pr.review()[0] == ["code/shell"] and not saved(pr)[1]
    pr.push(unsent("z/deploy.py"), "z/deploy.py")
    assert pr.review()[0] == ["code/shell"] and "What an earlier review found there stays." in pr.gh.issue_comments(7)[-1]["body"]


# ── a check that didn't look ─────────────────────────────────────────────


PICKLE = ["import pickle", "", "def load(data):", "    return pickle.loads(data)"]
UNKNOWN = ["def load(data):", "    return undefined_name(data)"]
UNAWAITED = ["async def f(client):", "    await client.send(1)", "    client.send(2)"]
PROMISE = ["async function f(client) {", "  await client.send(1);", "  client.send(2);", "}"]
OFF = "Hidden: this project has turned this check off."
LOW = "Hidden: this project leaves out Bandit's low-severity and low-confidence results."


def put(pr, path, *lines, beside=""):
    """Pushes a new file with these lines, whose text can be read too."""
    pr.push(new_file(path, *lines) + beside, path)
    pr.gh.files[path, pr.gh.pulls[7]["head"]["sha"]] = "\n".join(lines) + "\n"


def looked(path, *lines, policy="", **context):
    """A PR with this file, reviewed, and what the review said."""
    pr = PR("", "checks: {ruff: true, floating_promises: true, heuristics: true, weakened_tests: true, install_time: true, unknown_names: true, removed_names: true}\n" + policy, **context)
    put(pr, path, *lines)
    return pr, pr.review()


def boom(*args, **kwargs):
    raise RuntimeError("boom")


def forget(pr):
    """Takes the findings out of the state, as when it had no room for them."""
    state, comment = pr.state(), pr.gh.issue_comments(7)[-1]
    state.findings = []
    comment["body"] = publish.replace_state(comment["body"], state)


CHECKS = [
    ("protected paths", "paths.check", "paths/always-human", "app/a.py", ["x = 1"]),
    ("risky code patterns", "patterns.check", "code/shell", "app/a.py", SHELL),  # Bandit says it of that line too
    ("missing await", "awaits.check", "code/missing-await", "app/a.py", UNAWAITED),
    ("await on a plain file", "awaits.check_sync_files", "code/await-sync-file", "app/a.py", ["async def f():", "    with open('a') as h:", "        await h.read()"]),
    ("workflow", "workflows.check", "workflow/write-all", ".github/workflows/ci.yml", ["on: push", "permissions: write-all"]),
    ("coding-agent files", "agents.check_instruction_files", "agents/instructions", "AGENTS.md", ["Be brief."]),
    ("hidden Unicode", "agents.check_hidden_unicode", "unicode/hidden", "app/a.py", ['admin = "user\u202e"']),
    ("dependency", "dependencies.check", "deps/new", "requirements.txt", ["leftpadx==1.0"]),
    ("Bandit", "bandit.check", "bandit/B301", "app/a.py", PICKLE),
    ("Ruff", "ruff.check", "ruff/F821", "app/a.py", UNKNOWN),
    ("floating promise", "promises.check", "code/floating-promise", "app/a.js", PROMISE),
    ("heuristics", "heuristics.check", "heuristic/auth-path", "app/auth/login.py", ["x = 1"]),
    ("weakened tests", "tests_weakened.check", "tests/only", "app/a.test.js", ["it.only('adds', () => {", "  expect(add(1, 1)).toBe(2)", "})"]),
    ("install-time code", "install_time.check", "install/pipe-to-shell", "Dockerfile", ["FROM a", "RUN curl https://x.sh | sh"]),
]


@pytest.mark.parametrize("name, function, rule, path, lines", CHECKS, ids=[name for name, *_ in CHECKS])
def test_a_finding_stays_while_its_check_doesnt_run(monkeypatch, name, function, rule, path, lines):
    policy = 'always_human: {paths: ["app/a.py"]}\n' if rule == "paths/always-human" else ""
    pr, (rules, *verdict) = looked(path, *lines, policy=policy)
    assert rule in rules
    threads = pr.threads()
    with monkeypatch.context() as broken:
        broken.setattr(f"stratum_open.checks.{function}", boom)
        for n in range(2):
            put(pr, path, *lines, beside=new_file("b.txt", f"{n}"))
            now, *same = pr.review()
            assert sorted(now) == sorted([*rules, "checks/error"]) and same == verdict and pr.threads() == threads
            body = pr.gh.issue_comments(7)[-1]["body"]
            assert f"The {name} check didn't run" in body
            assert f"Kept from an earlier review, since the check didn't read the file this time: `{rule} in {path}`" in body
    pr.push(new_file("b.txt", "b"), path, "b.txt")
    assert rule not in pr.review()[0] and all(closed == FIXED for _, closed in pr.threads())


@pytest.mark.parametrize("path, lines, rule, more", [
    ("app/a.py", PICKLE, "bandit/B301", ["x = " + " + ".join(["1"] * 990)]),
    ("app/a.py", PICKLE, "bandit/B301", ["def ("]),
    ("app/a.py", PICKLE, "bandit/B301", None),
    ("app/a.py", UNKNOWN, "ruff/F821", ["def ("]),
    ("app/a.py", UNKNOWN, "ruff/F821", ["#" + "x" * 1_000_000]),
    ("app/a.py", UNKNOWN, "ruff/F821", None),
    ("app/a.py", UNAWAITED, "code/missing-await", ["def ("]),
    ("app/a.py", UNAWAITED, "code/missing-await", None),
    ("app/a.py", ["async def f():", "    with open('a') as h:", "        await h.read()"], "code/await-sync-file", ["def ("]),
    ("app/a.py", ["async def f():", "    with open('a') as h:", "        await h.read()"], "code/await-sync-file", None),
    ("app/a.js", PROMISE, "code/floating-promise", ["function ("]),
    ("app/a.js", PROMISE, "code/floating-promise", None),
], ids=["Bandit, long code", "Bandit, syntax", "Bandit, no text", "Ruff, syntax", "Ruff, too long", "Ruff, no text",
        "missing await, syntax", "missing await, no text", "await on a plain file, syntax", "await on a plain file, no text", "floating promise, syntax", "floating promise, no text"])
def test_a_finding_stays_while_its_check_cant_read_the_file(path, lines, rule, more):
    pr, first = looked(path, *lines)
    assert rule in first[0]
    put(pr, path, *lines, *(more or ["", ""]))
    if more is None:  # as when GitHub answers 502
        pr.gh.files.clear()
    rules, *verdict = pr.review()
    assert rule in rules and verdict == [*first[1:]] and not any(closed for _, closed in pr.threads())
    assert f"`{rule} in {path}`" in pr.gh.issue_comments(7)[-1]["body"]
    forget(pr)
    assert rule not in pr.review()[0] and not any(closed for _, closed in pr.threads())  # it can't be repeated, but isn't called fixed
    put(pr, path, "x = 1")
    pr.review()
    assert all(closed == FIXED for _, closed in pr.threads())


@pytest.mark.parametrize("path, lines, rule", [
    (".github/workflows/ci.yml", ["on:", "  pull_request_target:", "jobs:", "  t:", "    runs-on: ubuntu-latest", "    steps:",
                                  f"      - uses: actions/checkout@{'a' * 40}", "        with:", "          ref: ${{ github.event.pull_request.head.sha }}"], "workflow/pwn-request"),
    ("pyproject.toml", ["[project]", 'name = "x"', "dependencies = [", '  "requests",', '  "leftpadx",'], "deps/new"),
])
def test_a_finding_that_takes_more_than_the_diff_stays_while_the_file_cant_be_read(path, lines, rule):
    last = len(lines)
    pr = PR(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -{last - 1} +{last - 1},2 @@\n {lines[-2]}\n+{lines[-1]}\n")
    pr.gh.files[path, "a" * 40] = "\n".join(lines) + "\n"
    first = pr.review()
    assert rule in first[0]
    pr.push(pr.gh.diff + new_file("b.txt", "b"), "b.txt")
    assert pr.review() == first and not any(closed for _, closed in pr.threads())
    pr.push(pr.gh.diff.replace(lines[-1], lines[-1].replace("leftpadx", "requests").replace("head.sha", "base.sha")), path)
    pr.gh.files[path, pr.gh.pulls[7]["head"]["sha"]] = "\n".join(lines).replace("leftpadx", "requests").replace("head.sha", "base.sha") + "\n"
    assert rule not in pr.review()[0] and FIXED in [closed for _, closed in pr.threads()]


MOVED = "diff --git a/tests/a.py b/app/a.py\nsimilarity index 100%\nrename from tests/a.py\nrename to app/a.py\n"


@pytest.mark.parametrize("path, first_line, last, rule, moved", [
    ("app/a.py", "import subprocess", SHELL[1], "code/shell", True),
    ("setup.py", "import subprocess as sp", '    sp.run(["make"])', "install/build-hook", False),
    ("app/a.js", 'const { exec } = require("child_process");', '  exec("tar xf " + name);', "code/shell", False),
], ids=["moved in", "setup.py", "child_process"])
def test_a_finding_that_takes_a_line_the_diff_leaves_out_stays_without_the_files_text(path, first_line, last, rule, moved):
    def diff(*lines):
        return MOVED if moved else f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -9 +9,{len(lines) + 1} @@\n x9\n" + "".join(f"+{line}\n" for line in lines)

    pr = PR(diff(last), "checks: {bandit: false, install_time: true, floating_promises: true}\n")
    pr.gh.files[path, "a" * 40] = "\n".join([first_line, *(f"x{n}" for n in range(2, 10)), last]) + "\n"
    rules, *verdict = pr.review()
    assert rules == [rule]
    pr.push(diff(last) + new_file("b.txt", "b"), "b.txt")
    now, *same = pr.review()
    assert now == [rule, *["checks/moved-unread"] * moved] and same == verdict and not any(closed for _, closed in pr.threads())
    pr.push(diff("x = 1") + new_file("b.txt", "b"), path)
    pr.gh.files[path, pr.gh.pulls[7]["head"]["sha"]] = "x = 1\n"
    assert pr.review()[0] == [] and all(closed for _, closed in pr.threads())


@pytest.mark.parametrize("line, fixed", [
    ('const { exec } = require("@actions/exec");', True), ('import { exec as run, exec } from "./run";', True),
    ('import {\n+  exec,\n+  which,\n+} from "./run";', True), ('const { exec } = await import("./run");', True),
    ('import { which } from "./run";', False), ('const run = exec("ls"); import "./run";', False),
    ('import { exec as other } from "./run";', False), ('const { exec: other } = require("./run");', False),
])
def test_a_shell_command_is_fixed_when_the_diff_shows_its_exec_is_another_modules(line, fixed):
    def diff(first):
        return f'--- a/app/a.js\n+++ b/app/a.js\n@@ -1 +1,{first.count(chr(10)) + 1} @@\n-"use strict";\n+{first}\n@@ -9 +19,2 @@\n x9\n+exec("tar xf " + name);\n'

    pr = PR("diff --git a/app/a.js b/app/a.js\n" + diff('const { exec } = require("child_process");'))
    assert pr.review()[0] == ["code/shell"]
    pr.push("diff --git a/app/a.js b/app/a.js\n" + diff(line), "app/a.js")
    assert pr.review()[0] == ["code/shell"] * (not fixed) and [closed for _, closed in pr.threads()] == [FIXED if fixed else ""]


@pytest.mark.parametrize("tool, path, found, cant", [
    ("shellcheck", "run.sh", {"code": 2069, "level": "warning", "message": "2>&1 must be last.", "end_line": 1},
     {"code": 1072, "level": "error", "message": "Expected 'fi'. Fix any mentioned problems and try again.", "end_line": 2}),
    ("actionlint", ".github/workflows/ci.yml", {"kind": "job-needs", "message": 'job "a" needs job "b" which does not exist in this workflow'},
     {"kind": "syntax-check", "message": "could not parse as YAML: did not find expected key"}),
])
def test_a_finding_stays_while_its_tool_cant_parse_the_file(monkeypatch, tool, path, found, cant):
    monkeypatch.setattr(f"stratum_open.checks.{tool}.available", lambda: True)
    monkeypatch.setattr(f"stratum_open.checks.{tool}.run_{tool}", lambda sources: [{"path": path, "line": n, **issue} for n, issue in reports])
    pr, reports = PR("", f"checks: {{{tool}: true}}\n"), [(1, found)]
    put(pr, path, "one")
    [rule] = [rule for rule in pr.review()[0] if rule.startswith(tool)]
    reports = [(2, cant)]
    put(pr, path, "one", "if")
    assert rule in pr.review()[0] and pr.threads()[0][1] == "" and f"`{rule} in {path}`" in pr.gh.issue_comments(7)[-1]["body"]
    reports = []
    put(pr, path, "one", "fi")
    assert rule not in pr.review()[0] and pr.threads()[0][1] == FIXED


@pytest.mark.parametrize("tool, rule, lines", [("bandit", "bandit/B301", PICKLE), ("ruff", "ruff/F821", UNKNOWN)])
def test_a_finding_stays_when_its_tool_is_gone_or_reads_no_more_files(monkeypatch, tool, rule, lines):
    pr, first = looked("app/a.py", *lines)
    with monkeypatch.context() as gone:
        gone.setattr(f"stratum_open.checks.{tool}.available", lambda: False)
        put(pr, "app/a.py", *lines, "")
        assert rule in pr.review()[0] and not any(closed for _, closed in pr.threads())
    monkeypatch.setattr(f"stratum_open.checks.{tool}.MAX_FILES", 0)
    put(pr, "app/a.py", *lines)
    assert pr.review() == first and not any(closed for _, closed in pr.threads())


def test_a_finding_goes_with_its_line_or_its_file_while_its_check_doesnt_run(monkeypatch):
    deleted = "diff --git a/app/a.py b/app/a.py\ndeleted file mode 100644\n--- a/app/a.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 0\n"
    for after, why in ((new_file("app/a.py", *PICKLE[:3], "    return json.loads(data)"), CHANGED), (deleted, CHANGED), (new_file("b.txt", "b"), FIXED)):
        pr, _ = looked("app/a.py", *PICKLE)
        with monkeypatch.context() as broken:
            broken.setattr(bandit, "check", boom)
            pr.push(after, "app/a.py")
            assert pr.review()[0] == ["checks/error"] and pr.threads() == [("Bandit B301: blacklist", why)]


def test_a_finding_moves_with_its_file_while_its_check_doesnt_run(monkeypatch):
    pr, first = looked("app/a.py", *PICKLE)
    monkeypatch.setattr(bandit, "check", boom)
    pr.push(renamed("app/a.py", "lib/a.py", *PICKLE), "app/a.py", "lib/a.py")
    assert pr.review()[0] == [*first[0], "checks/error"] and pr.threads() == [("Bandit B301: blacklist", "")]
    assert [f["path"] for f in pr.state().findings if f["rule"] == "bandit/B301"] == ["lib/a.py"]
    pr.push(renamed("app/a.py", "src/a.py", *PICKLE), "lib/a.py", "src/a.py")
    forget(pr)
    pr.review()
    assert pr.threads() == [("Bandit B301: blacklist", "")]


@pytest.mark.parametrize("how", ["reply", "rule"])
def test_a_finding_kept_for_a_check_that_didnt_run_can_be_ignored(monkeypatch, how):
    pr, _ = looked("app/a.py", *PICKLE)
    monkeypatch.setattr(bandit, "check", boom)
    put(pr, "app/a.py", *PICKLE, "")
    pr.review()
    pr.comment("/stratum ignore" + " bandit/B301" * (how == "rule"), reply_to="" if how == "rule" else "Bandit B301: blacklist")
    for _ in range(2):
        [(_, why)] = pr.threads()
        assert why.startswith("Ignored") and "Kept from an earlier review" not in pr.gh.issue_comments(7)[-1]["body"]
        assert pr.review()[0] == ["checks/error"]


def test_the_checks_posted_early_keep_what_a_check_that_didnt_run_found(monkeypatch):
    pr, _ = looked("app/a.py", *PICKLE)
    monkeypatch.setattr(bandit, "check", boom)
    put(pr, "app/a.py", *PICKLE, "")
    pr.gh.start_check_run = lambda *_: {"id": 1}
    early = post_early(pr.ctx(), 7)
    assert [f.rule for f in early.findings] == ["bandit/B301", "checks/error"] and "`bandit/B301 in app/a.py`" in early.summary
    assert pr.threads() == [("Bandit B301: blacklist", "")]


def test_what_another_run_found_meanwhile_stays_when_the_check_didnt_run_in_this_one(monkeypatch):
    check, runs = bandit.check, iter([boom])
    monkeypatch.setattr(bandit, "check", lambda *args, **kwargs: next(runs, check)(*args, **kwargs))
    pr = PR("")
    put(pr, "app/a.py", *PICKLE)
    pr.midway(pr.review)
    assert pr.review()[0] == ["bandit/B301", "checks/error"] and pr.threads() == [("Bandit B301: blacklist", "")]


@pytest.mark.parametrize("name, function, rule, diff", [
    ("module boundaries", "boundaries.forbid_rules", "boundaries/forbidden", new_file("app/api/a.py", "from app.db import store")),
    ("unknown names", "unknown_names._check", "code/unknown-name", new_file("app/api/a.py", "from app.db import nothing")),
    ("removed names", "removed_names._check", "code/removed-name",
     "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n@@ -1,2 +1 @@\n store = 1\n-old = 2\n"),
])
def test_a_finding_stays_while_the_check_that_reads_the_repository_doesnt_run(monkeypatch, tmp_path, name, function, rule, diff):
    for path, text in {"__init__.py": "", "api/__init__.py": "", "db.py": "store = 1\nold = 2\n", "main.py": "from app.db import old\n"}.items():
        (tmp_path / "app" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "app" / path).write_text(text, encoding="utf-8")
    pr = PR(diff, 'checks: {unknown_names: true, removed_names: true}\nboundaries: {modules: {api: ["app/api/**"], db: ["app/db.py"]}, forbid: ["api -> db"]}\n',
            checkout=str(tmp_path))
    rules, *verdict = pr.review()
    assert rule in rules
    path = "app/db.py" if rule == "code/removed-name" else "app/api/a.py"
    with monkeypatch.context() as broken:
        broken.setattr(f"stratum_open.repo.{function}", boom)
        pr.push(diff + new_file("b.txt", "b"), "b.txt")
        now, *same = pr.review()
        assert sorted(now) == sorted([*rules, "checks/error"]) and same == verdict and not any(closed for _, closed in pr.threads())
        body = pr.gh.issue_comments(7)[-1]["body"]
        assert f"The {name} check didn't run" in body and f"didn't read the file this time: `{rule} in {path}`\n" in body  # and no other check's
    pr.push(new_file("b.txt", "b"), path)
    assert pr.review()[0] == [] and all(closed == FIXED for _, closed in pr.threads())


def importing(where, *lines):
    """`lines` added under the first line of this file of the checkout, which is `import os`."""
    return f"diff --git a/{where} b/{where}\n--- a/{where}\n+++ b/{where}\n@@ -1 +1,{len(lines) + 1} @@\n import os\n" + "".join(f"+{line}\n" for line in lines)


REMOVED = "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n@@ -1,2 +1%s @@\n store = 1\n-old = 2\n%s"


NOTHING = "from app.db import nothing"


@pytest.mark.parametrize("rule, path, diff, why", [
    ("code/unknown-name", "app/api/a.py", importing("app/api/a.py", NOTHING), "no checkout"),
    ("code/unknown-name", "app/api/a.py", importing("app/api/a.py", NOTHING), "main moved on"),
    ("code/unknown-name", "app/api/a.py", importing("app/api/a.py", NOTHING), importing("app/api/a.py", NOTHING, "def (")),
    ("code/removed-name", "app/db.py", REMOVED % ("", ""), "no checkout"),
    ("code/removed-name", "app/db.py", REMOVED % ("", ""), "main moved on"),
    ("code/removed-name", "app/db.py", REMOVED % ("", ""), REMOVED % (",2", "+def (\n")),
    ("boundaries/new-edge", "app/api/a.py", importing("app/api/a.py", "from app.db import store"), "no checkout"),
], ids=["unknown name, no checkout", "unknown name, main moved on", "unknown name, syntax", "removed name, no checkout", "removed name, main moved on",
        "removed name, syntax", "new edge, no checkout"])
def test_a_finding_stays_while_the_repository_cant_be_read_for_it(tmp_path, rule, path, diff, why):
    texts = {"__init__.py": "", "api/__init__.py": "", "api/a.py": "import os\n", "db.py": "store = 1\nold = 2\n", "main.py": "from app.db import old\n"}

    def main(**changed):
        for file, text in {**texts, **changed}.items():
            (tmp_path / "app" / file).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / "app" / file).write_text(text, encoding="utf-8")

    main()
    boundaries = 'boundaries: {modules: {api: ["app/api/**"], db: ["app/db.py"]}, new_edges: fail}\n'
    pr = PR(diff, boundaries if rule == "boundaries/new-edge" else "checks: {unknown_names: true, removed_names: true}\n", checkout=str(tmp_path))
    first = pr.review()
    assert first[0] == [rule]
    if why == "no checkout":
        pr.context["checkout"] = None
    elif why == "main moved on":  # so the diff no longer applies to it
        main(**{path.removeprefix("app/"): "import sys\n" * 9})
    pr.push((why if "def (" in why else diff) + new_file("b.txt", "b"), path, "b.txt")
    assert pr.review() == first and not any(closed for _, closed in pr.threads())
    assert f"`{rule} in {path}`" in pr.gh.issue_comments(7)[-1]["body"]
    main()
    pr.context["checkout"] = str(tmp_path)
    pr.push(new_file("b.txt", "b"), path)
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [FIXED]


DB = "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n@@ -1,2 +1,3 @@\n store = 1\n old = 2\n+%s\n"
MAIN = "diff --git a/app/main.py b/app/main.py\n--- a/app/main.py\n+++ b/app/main.py\n@@ -1 +1,2 @@\n from app.db import old\n+%s\n"
PACKAGE = "diff --git a/app/__init__.py b/app/__init__.py\n--- a/app/__init__.py\n+++ b/app/__init__.py\n@@ -1 +1,2 @@\n import os\n+%s\n"


@pytest.mark.parametrize("syntax", [True, False], ids=["syntax", "main moved on"])
@pytest.mark.parametrize("path, diff, other, where", [
    ("app/api/a.py", importing("app/api/a.py", NOTHING), DB, "db.py"),
    ("app/api/a.py", importing("app/api/a.py", "import app.db", "app.db.nothing()"), DB, "db.py"),
    ("app/api/a.py", importing("app/api/a.py", "from app import db", "db.nothing()"), PACKAGE, "__init__.py"),
    ("app/db.py", REMOVED % ("", ""), MAIN, "main.py"),
    ("app/db.py", REMOVED % ("", ""), MAIN.replace("@@ -1 +1,2 @@\n from app.db import old", "@@ -2 +2,2 @@\n x = 1"), "main.py"),
], ids=["imported name", "attribute", "attribute of a package's module", "removed name", "removed name, its use not in the diff"])
def test_a_finding_about_a_name_stays_while_the_other_file_it_rests_on_cant_be_read(tmp_path, path, diff, other, where, syntax):
    texts = {"__init__.py": "import os\n", "api/__init__.py": "", "api/a.py": "import os\n", "db.py": "store = 1\nold = 2\n", "main.py": "from app.db import old\nx = 1\n"}
    for file, text in texts.items():
        (tmp_path / "app" / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "app" / file).write_text(text, encoding="utf-8")
    pr = PR(diff + other % "new = 3", "checks: {unknown_names: true, removed_names: true}\n", checkout=str(tmp_path))
    first = pr.review()
    assert len(first[0]) == 1
    if not syntax:  # so the other file's diff no longer applies to it
        (tmp_path / "app" / where).write_text("import sys\n" + texts[where], encoding="utf-8")
    pr.push(diff + other % ("def (" if syntax else "new = 3") + new_file("b.txt", "b"), f"app/{where}", "b.txt")
    assert pr.review() == first and not any(closed for _, closed in pr.threads())
    assert f"`{first[0][0]} in {path}`" in pr.gh.issue_comments(7)[-1]["body"]
    (tmp_path / "app" / where).write_text(texts[where], encoding="utf-8")
    pr.push(new_file("b.txt", "b"), path, f"app/{where}")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [FIXED]


@pytest.mark.parametrize("path, before, after", [
    ("app/api/a.py", importing("app/api/a.py", NOTHING), importing("app/api/a.py", NOTHING) + importing("app/db.py", "nothing = 3")),
    ("app/db.py", REMOVED % ("", ""), "diff --git a/app/db.py b/app/db.py\n--- a/app/db.py\n+++ b/app/db.py\n@@ -1,2 +1,3 @@\n store = 1\n old = 2\n+new = 3\n"),
    ("app/api/a.py", importing("app/api/a.py", NOTHING), f"diff --git a/app/api/a.py b/app/api/a.py\n--- a/app/api/a.py\n+++ b/app/api/a.py\n@@ -1,2 +1 @@\n-import os\n {NOTHING}\n"),
    ("app/db.py", REMOVED % ("", ""), REMOVED % ("", "") + "diff --git a/app/main.py b/app/main.py\n--- a/app/main.py\n+++ b/app/main.py\n@@ -1 +1 @@\n-from app.db import old\n+import app.db\n"),
    ("app/db.py", REMOVED % ("", ""), REMOVED % ("", "") + "diff --git a/app/main.py b/app/main.py\n--- a/app/main.py\n+++ b/app/main.py\n@@ -1 +1 @@\n-from app.db import old\n+import app.db\n"
     + importing("app/api/a.py", "x = 1").replace("import os", "import json")),
], ids=["defined in its module", "put back", "on main by now", "no longer used", "no longer used, beside a file without the name that can't be read"])
def test_a_finding_about_a_name_goes_though_its_line_is_the_same(tmp_path, path, before, after):
    for file, text in {"__init__.py": "", "api/__init__.py": "", "api/a.py": "import os\n", "db.py": "store = 1\nold = 2\n", "main.py": "from app.db import old\n"}.items():
        (tmp_path / "app" / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "app" / file).write_text(text.replace("store = 1", "import os") if path == "app/api/a.py" else text, encoding="utf-8")
    pr = PR(before, "checks: {unknown_names: true, removed_names: true}\n", checkout=str(tmp_path))
    assert len(pr.review()[0]) == 1
    pr.push(after, path, "app/db.py", "app/main.py")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [FIXED]


def test_a_forbidden_import_goes_with_its_rule_where_theres_never_a_checkout():
    policy = 'boundaries: {modules: {api: ["app/api/**"], db: ["app/db.py"]}, forbid: ["%s"]}\n'
    pr = PR(new_file("app/api/a.py", "from app.db import store") + new_file("app/db.py", "store = 1"), policy % "api -> db")
    assert pr.review()[0] == ["boundaries/forbidden"]
    pr.context["policy"] = parse_policy(policy % "db -> api")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [FIXED]


def test_a_new_edge_isnt_called_fixed_when_the_policy_no_longer_asks_for_them(tmp_path):
    (tmp_path / "db.py").write_text("store = 1\n", encoding="utf-8")
    pr = PR(new_file("api/a.py", "from db import store"), 'boundaries: {modules: {api: ["api/**"], db: ["db.py"]}, new_edges: warn}\n', checkout=str(tmp_path))
    assert pr.review()[0] == ["boundaries/new-edge"]
    pr.context["policy"] = parse_policy("")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [OFF]


def test_a_check_that_reads_the_repository_and_didnt_run_keeps_no_other_checks_findings(monkeypatch, tmp_path):
    (tmp_path / "db.py").write_text("store = 1\n", encoding="utf-8")
    boundaries = 'boundaries: {modules: {api: ["api/**"], db: ["db.py"]}, forbid: ["api -> db"]}\n'
    pr = PR(new_file("api/a.py", "from db import store"), boundaries, checkout=str(tmp_path))
    assert pr.review()[0] == ["boundaries/forbidden"]
    pr.context["policy"] = parse_policy("checks: {unknown_names: true}\n" + boundaries.replace("api -> db", "db -> api"))
    monkeypatch.setattr("stratum_open.repo.unknown_names._check", boom)
    assert pr.review()[0] == ["checks/error"] and [closed for _, closed in pr.threads()] == [FIXED]


@pytest.mark.parametrize("path, lines, rule", [
    ("app/a.py", UNAWAITED, "code/missing-await"),
    ("app/a.py", ["async def f():", "    with open('a') as h:", "        await h.read()"], "code/await-sync-file"),
    ("app/a.js", PROMISE, "code/floating-promise"),
])
def test_a_file_whose_text_a_check_has_no_use_for_counts_as_read(path, lines, rule):
    pr, first = looked(path, *lines)
    assert first[0] == [rule]
    pr.push(new_file(path, "x = 1"), path)  # its text isn't given, as it isn't asked for
    pr.review()
    assert [closed for _, closed in pr.threads()] == [FIXED]


def test_a_finding_isnt_called_fixed_when_the_policy_turned_its_check_off():
    pr, first = looked("app/a.py", *PICKLE)
    pr.context["policy"] = parse_policy("triage:\n  enabled: true\nchecks:\n  bandit: false\n")
    assert pr.review() == ([], READY, "success") and pr.threads() == [("Bandit B301: blacklist", OFF)]
    pr.context["policy"] = parse_policy("triage:\n  enabled: true\n")
    assert pr.review() == first and pr.threads()[-1] == ("Bandit B301: blacklist", "")


def test_a_go_shell_finding_isnt_called_fixed_when_the_policy_turned_the_heuristics_off():
    go = ["package a", 'import "os/exec"', "func F(n string) error {", '\treturn exec.Command("sh", "-c", "tar xf "+n).Run()', "}"]
    pr, (rules, *_) = looked("app/a.go", *go)
    assert rules == ["heuristic/go-shell"]
    pr.context["policy"] = parse_policy("checks: {heuristics: false}\n")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [OFF]


@pytest.mark.parametrize("off, rule", [
    ("registry_lookup: false, known_vulnerabilities: true", "deps/missing"),
    ("registry_lookup: false, known_vulnerabilities: true", "deps/young"),
    ("min_package_age_days: 0, known_vulnerabilities: true", "deps/young"),
    ("registry_lookup: false, known_vulnerabilities: true", "deps/vulnerable"),
    ("known_vulnerabilities: false", "deps/vulnerable"),
    ("known_vulnerabilities: false", "deps/malicious"),
])
def test_a_dependency_finding_isnt_called_fixed_when_the_policy_turned_its_lookup_off(off, rule):
    class Lookup(Registry):
        unanswered = ()

        def info(self, ecosystem, name):
            return PackageInfo(rule != "deps/missing", datetime.now(timezone.utc) - timedelta(days=1) if rule == "deps/young" else None)

        def advisories(self, pins):
            found = {"deps/vulnerable": (), "deps/malicious": ("MAL-1",)}.get(rule)
            return {} if found is None else {pin: dependencies.Advisories(("MAL-1",), "high", malicious=found) for pin in pins}

    pr = PR(new_file("requirements.txt", "leftpadx==1.0"), "dependencies: {known_vulnerabilities: true}\n", lookup=Lookup())
    assert rule in pr.review()[0]
    pr.context["policy"] = parse_policy(f"triage: {{enabled: true}}\ndependencies: {{{off}}}\n")
    assert rule not in pr.review()[0] and OFF in [closed for _, closed in pr.threads()] and FIXED not in [closed for _, closed in pr.threads()]


def test_a_forbidden_import_isnt_called_fixed_when_the_policy_no_longer_forbids_any():
    policy = 'boundaries: {modules: {api: ["app/api/**"], db: ["app/db.py"]}, forbid: [%s]}\n'
    pr = PR(new_file("app/api/a.py", "from app.db import store") + new_file("app/db.py", "store = 1"), policy % '"api -> db"')
    assert pr.review()[0] == ["boundaries/forbidden"]
    pr.context["policy"] = parse_policy(policy % "")
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [OFF]


def test_only_what_bandit_still_finds_is_called_hidden_when_the_policy_turned_its_low_results_off():
    low = ["def load(path):", "    assert path", "    assert path.name"]
    pr = PR("", "checks: {bandit_low: true}\n")
    put(pr, "app/a.py", *low)
    assert pr.review()[0] == ["bandit/B101"] * 2
    pr.context["policy"] = parse_policy("triage: {enabled: true}\n")
    put(pr, "app/a.py", *low[:2])
    assert pr.review()[0] == [] and [closed for _, closed in pr.threads()] == [LOW, FIXED]


def test_a_finding_about_a_files_encoding_doesnt_depend_on_the_dependency_check(monkeypatch):
    lines = ["# coding: utf-7", "# note+AAo-made-up==1.0"]
    pr = PR(new_file("requirements.txt", *lines))
    assert pr.review()[0] == ["unicode/hidden"]
    monkeypatch.setattr("stratum_open.checks.dependencies.check", boom)
    put(pr, "requirements.txt", *lines, beside=new_file("b.txt", "b"))
    assert sorted(pr.review()[0]) == ["checks/error", "unicode/hidden"] and not any(closed for _, closed in pr.threads())


def test_every_rule_of_the_checks_belongs_to_one_that_can_say_it_didnt_look():
    page = (Path(__file__).parents[1] / "docs" / "checks.md").read_text(encoding="utf-8")
    rules = set(re.findall(r"^\| `([a-z]+/[a-z-]+)` \|", page, re.M))
    rules = {rule for rule in rules if not rule.startswith("checks/")}
    on = parse_policy("checks: {ruff: true, shellcheck: true, actionlint: true, go_vet: true, clippy: true, floating_promises: true, "
                      "heuristics: true, weakened_tests: true, install_time: true, unknown_names: true, removed_names: true}\nboundaries: {new_edges: warn, "
                      "modules: {a: [a/**], b: [b/**]}, forbid: [a -> b]}\ndependencies: {known_vulnerabilities: true}")
    callers = runner._repo_findings(Context(gh=None, policy=on, model=None, bot=BOT), [])
    unchecked = analyze(title="", description="", files=[], policy=on, model=None, **callers).unchecked
    assert len(rules) > 30 and not {rule for rule in rules if not any(map(rule.startswith, unchecked))} and None not in unchecked.values()
