"""Several reviews of one PR: a finding is dropped, closed or stops asking for
a maintainer only when what it says is no longer so."""

import inspect
import itertools
import json
import re
from datetime import datetime, timezone

import pytest
import requests
from fakes import FakeGitHub, FakeModel

from stratum_open.checks import PackageInfo, PackageLookup, bandit, dependencies
from stratum_open.github import commands, publish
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
