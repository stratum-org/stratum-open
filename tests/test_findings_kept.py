"""Several reviews of one PR: a finding is dropped, closed or stops asking for
a maintainer only when what it says is no longer so."""

import base64
import collections
import inspect
import itertools
import json
import re
from datetime import datetime, timezone

import pytest
import requests
from fakes import FakeGitHub, FakeModel

from stratum_open.checks import PackageInfo, PackageLookup, bandit, dependencies, run_checks
from stratum_open.diff import WITHHELD, parse_diff
from stratum_open.engine import PATH_RULES
from stratum_open.github import commands, publish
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

    def comment(self, body, reply_to=""):
        """A maintainer's comment on the PR, or in the thread with the title `reply_to`."""
        self.gh.permissions["erin"] = "write"
        comment = {"id": 555, "body": body, "user": {"login": "erin", "type": "User"}}
        event, payload = "issue_comment", {"issue": {"number": 7, "pull_request": {}}}
        if reply_to:
            comment["in_reply_to_id"] = self.gh.threads[[title for title, _ in self.threads()].index(reply_to)]["comments"][0]["id"]
            event, payload = "pull_request_review_comment", {"pull_request": {"number": 7}}
        commands.handle(self.ctx(), event, {"action": "created", "comment": comment, **payload})

    def ignore_midway(self, rule, fingerprint=None):
        """A rule or a finding ignored during the next review, once the engine is done."""
        def linked_issues(number):
            del self.gh.linked_issues
            commands._record_ignore(self.gh, number, BOT, fingerprint=fingerprint, rule=rule)
            return self.gh.linked_issues(number)

        self.gh.linked_issues = linked_issues

    def threads(self):
        """Each thread's title, and the reason it was closed for ("" while it's open)."""
        shown = [t["comments"][0]["body"].split("\n") for t in self.gh.threads]
        return [(lines[0].strip("~").replace("**", "").replace("`", "").split(": ", 1)[1], lines[2].strip("*") if publish.RESOLVED_MARKER in lines else "") for lines in shown]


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


def test_a_finding_kept_for_a_file_nobody_can_read_can_be_ignored():
    pr = PR(new_file("app/a.py", *SHELL))
    pr.review()
    pr.push(unsent("app/a.py"), "app/a.py")
    pr.review()
    pr.comment("/stratum ignore", reply_to="Command run through a shell")
    assert pr.review() == ([], READY, "neutral") and pr.threads() == [("Command run through a shell", "Ignored on this PR.")]


def shells(count):
    return [f'    subprocess.run("tar xf " + name{n}, shell=True)' for n in range(count)]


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


def test_a_comment_with_no_room_for_all_findings_drops_the_other_checks_first():
    diff, found = divisions(15, "The count is 0 on the first run. " * 12)
    diff += new_file("app/b.py", "def pack():", *shells(30))
    pr = PR(diff)
    pr.review(*found)
    kept, cut = saved(pr)
    assert kept["model"] == 45 and 0 < kept["check"] < 30 and cut
    pr.push(diff + new_file("z.txt", "z"), "z.txt")
    assert sum(rule.startswith("model:") for rule in pr.review()[0]) == 45


@pytest.mark.parametrize("others, found, kept", [
    (new_file("app/a.py", "def pack():", *shells(publish.MAX_STATE_FINDINGS - 1)), [], None),  # too long for the comment
    (*divisions(27, "It's 0 at first."), {"model": publish.MAX_STATE_FINDINGS}),  # too many
])
def test_the_summary_says_when_a_finding_on_a_file_nobody_can_read_may_be_lost(others, found, kept):
    deploy = new_file("z/deploy.py", *SHELL)
    pr = PR(deploy + others)
    pr.review(*found)
    assert saved(pr) == (kept or saved(pr)[0], True)
    for _ in range(2):
        pr.push(unsent("z/deploy.py"), "z/deploy.py")
        assert pr.review() == ([], READY, "neutral")
        assert "read it. Some of what an earlier review found there may be missing, since not all of it could be saved." in pr.gh.issue_comments(7)[-1]["body"]
    pr.push(deploy, "z/deploy.py")
    assert pr.review()[0] == ["code/shell"] and not saved(pr)[1]
    pr.push(unsent("z/deploy.py"), "z/deploy.py")
    assert pr.review()[0] == ["code/shell"] and "What an earlier review found there stays." in pr.gh.issue_comments(7)[-1]["body"]
