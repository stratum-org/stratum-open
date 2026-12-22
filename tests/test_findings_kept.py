"""Several reviews of one PR: a finding is dropped, closed or stops asking for
a maintainer only when what it says is no longer so."""

import itertools
import json

from fakes import FakeGitHub, FakeModel

from stratum_open.github import publish
from stratum_open.policy import parse_policy
from stratum_open.runner import Context, review_pull

BOT = "stratum[bot]"


def new_file(path, *lines):
    return f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def said(code, title, severity="medium", category="bug", path="app/a.py"):
    """One finding in a model's reply."""
    return {"file": path, "code": code, "title": title, "severity": severity, "category": category, "detail": f"{title}, said the model."}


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

    def threads(self):
        """Each thread's title, and the reason it was closed for ("" while it's open)."""
        shown = [t["comments"][0]["body"].split("\n") for t in self.gh.threads]
        return [(lines[0].strip("~").replace("**", "").split(": ", 1)[1], lines[2].strip("*") if publish.RESOLVED_MARKER in lines else "") for lines in shown]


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
