"""benchmark/triage_labels.py: the rules that leave a PR out, the pinned list,
the collector and the scorer. No network: GitHub is a fake, and every label
scored here is made up."""

import csv
import json
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from fakes import FakeGitHub

from stratum_open.github.api import GitHubError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmark"))

import triage_labels  # noqa: E402

PINNED = triage_labels.HERE / "results" / "2026-12-23-triage-labels"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(self, method, url, **kwargs):
        raise AssertionError(f"a request left for {url}")

    monkeypatch.setattr(requests.Session, "request", refuse)


# ── the rules ────────────────────────────────────────────────────────────


def person(login, kind="User"):
    return {"login": login, "__typename": kind}


def listed(merged=True, by="maria", said=(), **fields):
    """A PR as GitHub lists it, opened by carol and decided on by maria."""
    who = by if by is None or isinstance(by, dict) else person(by)
    closer = fields.pop("closer", None)
    return {
        "number": 7, "title": "Parse dates with spaces", "body": "", "createdAt": "2026-06-01T10:00:00Z", "closedAt": "2026-06-03T10:00:00Z",
        "merged": merged, "lastEditedAt": None, "isDraft": False, "baseRefName": "main", "headRefName": "fix-dates", "author": person("carol"),
        "authorAssociation": "NONE", "mergedBy": who if merged else None, "labels": {"nodes": []},
        "closed": {"nodes": [{"actor": who, "closer": closer}]},
        "comments": {"nodes": [{"author": person(login) if isinstance(login, str) else login, "body": body} for login, body in said]}, **fields,
    }


@pytest.mark.parametrize(("rule", "pull"), [
    ("", listed()),
    ("", listed(merged=False)),
    ("", listed(merged=False, said=[("maria", "Thanks, but we don't want this.")])),
    ("a bot's", listed(author=person("renovate", "Bot"))),
    ("a bot's", listed(author=person("k8s-ci-robot"))),
    ("", listed(author=person("abbott"))),
    ("no author", listed(author=None)),
    ("a draft", listed(merged=False, isDraft=True)),
    ("another base branch", listed(baseRefName="release-1.2")),
    ("a backport", listed(title="[Backport 1.2] Parse dates with spaces")),
    ("", listed(title="[4.x] Parse dates with spaces")),
    ("a backport", listed(headRefName="backport/1.2/411")),
    ("a revert", listed(title='Revert "Parse dates"')),
    ("a revert", listed(title="fix(dates): re-land the parser")),
    ("a release", listed(title="chore: release 1.4.0")),
    ("a release", listed(title="Prepare the 2.0 release")),
    ("", listed(title="Release the lock before waiting")),
    ("", listed(title="Bump the timeout to 30s")),
    ("merged by its author", listed(by="carol")),
    ("merged by a bot for a maintainer", listed(by=person("github-merge-queue", "Bot"), author=person("maria"))),
    ("", listed(by=person("github-merge-queue", "Bot"))),
    ("closed by its author", listed(merged=False, by="carol")),
    ("closed by nobody known", listed(merged=False, by=None)),
    ("edited after it was closed", listed(lastEditedAt="2026-06-04T10:00:00Z")),
    ("edited after it was closed", listed(merged=False, lastEditedAt="2026-06-04T10:00:00Z")),
    ("", listed(lastEditedAt="2026-06-02T10:00:00Z")),
    ("landed by hand", listed(merged=False, closer={"__typename": "Commit"})),
    ("landed by hand", listed(merged=False, said=[("maria", "Thanks! Merged in 1a2b3c4d.")])),
    ("landed by hand", listed(merged=False, labels={"nodes": [{"name": "Merged"}]})),
    ("", listed(merged=False, said=[("carol", "Rebased and merged as 1a2b3c4d on my branch.")])),
    ("", listed(merged=False, said=[("maria", "Also merged latest `upstream/main` (`1a2b3c4d`).")])),
    ("landed by hand", listed(merged=False, said=[("maria", "Your work has been merged and will be in the next release")])),
    ("landed by hand", listed(merged=False, said=[("maria", "The `parse` fixes have already been integrated into our 2.3 branch.")])),
    ("", listed(merged=False, said=[("maria", "The change in #12 has been merged, and it's still not something we want.")])),
    ("superseded", listed(merged=False, closer={"__typename": "PullRequest"})),
    ("superseded", listed(merged=False, said=[("maria", "Included by https://github.com/a/b/pull/12 thank you")])),
    ("superseded", listed(merged=False, said=[("maria", "Fixed via https://github.com/a/b/commit/b4e73d46.")])),
    ("superseded", listed(merged=False, said=[("maria", "There are 60 more, so #12 will fix it in one pass.")])),
    ("superseded", listed(merged=False, said=[("carol", "Superseded by #12.")])),
    ("superseded", listed(merged=False, said=[("maria", "Closing in favour of #12, thanks.")])),
    ("superseded", listed(merged=False, said=[("maria", "This was already fixed in main by someone else.")])),
    ("superseded", listed(merged=False, said=[("maria", "Thanks! #12 made the same change (and tests it).")])),
    ("superseded", listed(merged=False, said=[("maria", "Thanks, we've addressed this differently.")])),
    ("superseded", listed(merged=False, said=[("carol", "Thanks for fixing this in #12.")])),
    ("superseded", listed(merged=False, said=[("maria", "This fix was merged in here - https://github.com/a/b/pull/12.")])),
    ("superseded", listed(merged=False, said=[("maria", "duplicate with #12")])),
    ("superseded", listed(merged=False, said=[("maria", "I've continued it in #12, with your commits.")])),
    ("superseded", listed(merged=False, said=[("maria", "We are fixing #3 with a slightly different implementation.")])),
    ("superseded", listed(merged=False, said=[("maria", "`main` already sends it once, so I close this.")])),
    ("superseded", listed(merged=False, said=[("maria", "Merged #12 instead.")])),
    ("superseded", listed(merged=False, said=[("maria", "Thanks. #12 addresses this as well.")])),
    ("superseded", listed(merged=False, said=[("maria", "已在 #12 中修复")])),
    ("superseded", listed(merged=False, said=[("maria", "The scrolling is now on `main`, the rest we don't need.")])),
    ("superseded", listed(merged=False, said=[("maria", "I put the tests directly on main.")])),
    ("superseded", listed(merged=False, said=[("maria", "#12 does both, so I'm closing this one in its favour.")])),
    ("superseded", listed(merged=False, said=[("maria", "Thanks for the PR, it was merged as part of #12.")])),
    ("superseded", listed(merged=False, said=[("maria", "Continues to #12")])),
    ("superseded", listed(merged=False, said=[("maria", "The code of the other one has been selected instead.")])),
    ("superseded", listed(merged=False, said=[("maria", "It ships today, and you're its co-author.")])),
    ("superseded", listed(merged=False, said=[("maria", "I took the filter, credited to you.")])),
    ("superseded", listed(merged=False, said=[("maria", "It's in 2.1, and you're credited in the notes.")])),
    ("", listed(merged=False, said=[("maria", "It conflicts with main, and the bug isn't in main either.")])),
    ("", listed(merged=False, said=[("maria", "We list no more products. The notice is on main: https://github.com/a/b/commit/1a2b3c4d")])),
    ("", listed(merged=False, said=[("maria", "Closing this, I'd be more in favor of rejecting such requests.")])),
    ("", listed(merged=False, said=[("maria", "The root cause must be fixed differently.")])),
    ("", listed(merged=False, said=[("maria", "Closing, this needs to be fixed differently.")])),
    ("", listed(merged=False, said=[("maria", "Closing for the same reason as #12.")])),
    ("", listed(merged=False, said=[(person("coderabbitai", "Bot"), "Superseded by #12.")])),
    ("superseded", listed(merged=False, number=9)),
    ("closed by a bot or as stale", listed(merged=False, by=person("stale", "Bot"))),
    ("closed by a bot or as stale", listed(merged=False, said=[("maria", "Closing this as stale.")])),
])
def test_a_rule_leaves_out_the_prs_whose_outcome_says_nothing(rule, pull):
    assert triage_labels.left_out(pull, "main", inside={"maria"}, taken_over={9}) == rule
    assert not rule or rule in triage_labels.RULES


@pytest.mark.parametrize("name, lessons", [("discourse/discourse", False), ("0xZ0F/Z0FCourse_ReverseEngineering", True), ("a/course-material", True)])
def test_a_project_whose_name_says_course_is_lessons_but_discourse_isnt(name, lessons):
    assert bool(triage_labels.COLLECTION.search(name)) == lessons


def test_who_has_write_access_is_seen_from_what_they_merge_and_close():
    pulls = [listed(number=1), listed(number=2, merged=False, by="omar"), listed(number=3, author=person("dana"), by="dana"),
             listed(number=4, author=person("lee"), authorAssociation="MEMBER", title="Continues #2", body="It takes over from #1.")]
    inside, why = triage_labels.sift(pulls, "main")
    assert inside == {"maria", "omar", "lee"}
    assert why == {1: "", 2: "superseded", 3: "merged by its author", 4: ""}


def test_a_sweep_judges_none_of_the_prs_it_closes():
    def closings(most, **fields):
        return [listed(number=n, merged=False, **fields) for n in range(20, 20 + most)]

    other_day = listed(number=1, merged=False, closedAt="2026-06-04T10:00:00Z")
    landed = listed(number=2, merged=False, closer={"__typename": "Commit"})
    why = triage_labels.sift([other_day, listed(number=3), landed, *closings(triage_labels.SWEEP - 1)], "main")[1]
    assert why == {1: "", 2: "landed by hand", 3: "", **{n: "closed in a sweep" for n in range(20, 19 + triage_labels.SWEEP)}}
    her_own, someone_elses = listed(number=4, merged=False, author=person("maria")), listed(number=5, merged=False, by="omar")
    assert "closed in a sweep" not in triage_labels.sift([her_own, someone_elses, *closings(triage_labels.SWEEP - 1)], "main")[1].values()
    assert set(triage_labels.sift(closings(triage_labels.SWEEP, by="carol"), "main")[1].values()) == {"closed by its author"}


@pytest.mark.parametrize(("same", "since"), [
    (True, {}),
    (True, {"lastEditedAt": "2026-06-01T10:20:00Z"}),
    (False, {"lastEditedAt": "2026-06-02T10:00:00Z"}),
    (False, {"commits": {"nodes": [{"commit": {"committedDate": "2026-06-02T10:00:00Z"}}]}}),
    (False, {"forced": {"nodes": [{"createdAt": "2026-06-02T10:00:00Z"}]}}),
])
def test_a_pr_is_as_it_was_opened_until_a_push_or_an_edit(same, since):
    pull = {**listed(), "commits": {"nodes": [{"commit": {"committedDate": "2026-05-31T10:00:00Z"}}]}, "forced": {"nodes": []}, **since}
    assert triage_labels.unchanged(pull) is same


# ── the pinned list ──────────────────────────────────────────────────────


def test_the_pinned_list_is_what_the_protocol_says():
    prs = json.loads((PINNED / "prs.json").read_text(encoding="utf-8"))
    with (PINNED / "projects.csv").open(encoding="utf-8", newline="") as handle:
        chosen = {row["repo"]: row for row in csv.DictReader(handle) if not row["left_out"]}
    assert len({(pr["repo"], pr["pr"]) for pr in prs}) == len(prs)
    assert {pr["repo"] for pr in prs} == set(chosen)
    assert not {repo.lower() for repo in chosen} & triage_labels.used()
    for repo, row in chosen.items():
        for stratum in triage_labels.DRAW:
            mine = [pr for pr in prs if (pr["repo"], pr["stratum"]) == (repo, stratum)]
            assert len(mine) == int(row[f"drawn: {stratum}"]) == min(triage_labels.DRAW[stratum], int(row[f"in: {stratum}"]))
            assert sum(pr["weight"] for pr in mine) == pytest.approx(int(row[f"in: {stratum}"]), abs=0.01)
            assert all(pr["first"] for pr in mine) if stratum == "merged, first" else not any(pr["first"] and pr["stratum"] == "merged, other" for pr in mine)


# ── the collector ────────────────────────────────────────────────────────


DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n x = 1\n+y = 2\n"


class Pulls(FakeGitHub):
    def __init__(self):
        super().__init__(diff=DIFF)
        self.pulls.clear()
        self.read: list[int] = []
        self.broken: dict[int, Exception] = {}
        self.answers: dict[int, list[int]] = {}
        for number in (1, 2, 3):
            self.pulls[number] = {
                "number": number, "state": "closed", "draft": False, "title": "Add y", "body": "", "user": {"login": "carol"}, "labels": [],
                "head": {"sha": f"{number:040x}", "ref": "y", "repo": None}, "base": {"ref": "main", "repo": {"default_branch": "main"}}, "closed_at": "2026-06-03T10:00:00Z",
                "merged_at": "2026-06-03T10:00:00Z" if number < 3 else None, "html_url": "",
            }

    def pull(self, number):
        self.read.append(number)
        if number in self.broken:
            raise self.broken.pop(number)
        while self.answers.get(number):
            self.session.request("GET", "https://api.github.com/repos/acme/widget/contents/a.py", params={"ref": "y"})
        return self.pulls[number]


@pytest.fixture
def collect(tmp_path, monkeypatch):
    """Runs the collector on three pinned PRs of a fake project."""
    gh = Pulls()
    prs = [{"repo": "acme/widget", "pr": n, "head": f"{n:040x}", "stratum": "declined" if n == 3 else "merged, other", "weight": 1.0,
            "first": False, "inside": False, "unchanged": True} for n in (1, 2, 3)]
    (tmp_path / "prs.json").write_text(json.dumps(prs))
    monkeypatch.setattr(triage_labels, "GitHub", lambda token, repo, session, log: setattr(gh, "session", session) or gh)
    monkeypatch.setattr(triage_labels, "_token", lambda: "t")
    monkeypatch.setattr(triage_labels, "same_version", lambda path: None)
    monkeypatch.setattr(triage_labels, "OPENED", (datetime.now().isoformat(), ""))

    def run(reserve=1500, **options):
        return triage_labels._run(tmp_path, reserve, **options)

    run.gh, run.out = gh, tmp_path
    run.saved = lambda: {path.name: json.loads(path.read_text()) for path in sorted((tmp_path / "raw").glob("*.json"))}
    return run


def test_each_pinned_pr_is_replayed_once_and_no_label_is_said(collect, capsys):
    assert collect() == 0
    saved = collect.saved()
    assert list(saved) == [f"acme__widget__{n}.json" for n in (1, 2, 3)]
    assert {row["row"]["key"] for row in saved.values()} <= set(triage_labels.KEYS)
    assert [row["row"]["outcome"] for row in saved.values()] == ["merged", "merged", "closed unmerged"]
    assert "carol" not in json.dumps(saved)
    said = capsys.readouterr()
    assert "3 of 3 PRs saved" in said.out
    for word in ("ready", "low", "effort", "needs", "evidence"):
        assert word not in said.out + said.err
    assert collect() == 0 and collect.gh.read == [1, 2, 3]  # a second run has nothing left to read


def test_a_stopped_run_goes_on_where_it_was(collect):
    collect.gh.broken[2] = GitHubError(502, "no")
    assert collect() == 2
    assert list(collect.saved()) == ["acme__widget__1.json", "acme__widget__3.json"]
    assert collect() == 0
    assert collect.gh.read == [1, 2, 3, 2]


def test_a_lost_connection_is_waited_for_and_loses_one_pr_at_a_time(collect, monkeypatch):
    slept = []
    # Not time.sleep itself: the threads of an App that another test started call that too.
    monkeypatch.setattr(triage_labels, "time", SimpleNamespace(sleep=slept.append))
    collect.gh.broken[2] = requests.ConnectionError("no route")
    assert collect(give_up=True) == 2  # GitHub wasn't asked, so there's nothing to give up on
    assert slept == [triage_labels.OFFLINE]
    assert list(collect.saved()) == ["acme__widget__1.json", "acme__widget__3.json"]


def test_a_pr_that_was_read_in_part_gets_no_label(collect, monkeypatch):
    """The checks go on without a file GitHub gave no answer about."""
    def answer(session, method, url, **kwargs):
        response = requests.Response()
        response.status_code = collect.gh.answers[collect.gh.read[-1]].pop(0)
        return response

    monkeypatch.setattr(requests.Session, "request", answer)
    collect.gh.answers = {1: [502, 200], 2: [502, 502], 3: [403, 403]}
    assert collect() == 2
    assert list(collect.saved()) == ["acme__widget__1.json"]  # the second try got an answer
    collect.gh.answers = {2: [502, 502], 3: [403, 403]}
    assert collect(give_up=True) == 0
    assert [row.get("unread") for row in collect.saved().values()] == [None, True, True]


def test_it_doesnt_start_once_github_has_dropped_the_runs_nobody_approved(collect, monkeypatch):
    monkeypatch.setattr(triage_labels, "OPENED", ((datetime.now() - timedelta(days=triage_labels.HELD_KEPT + 1)).isoformat(), ""))
    with pytest.raises(SystemExit, match="nobody approved"):
        collect()
    assert not collect.gh.read


def test_the_prs_of_another_period_are_asked_for_anew(tmp_path, monkeypatch):
    asked = []

    def ask(gh, query, **variables):
        asked.append(query + variables.get("q", ""))
        return {"search": {"nodes": [], "pageInfo": {"hasNextPage": False}}, **{f"r0c{n}": {"issueCount": 0} for n in range(3)}}

    monkeypatch.setattr(triage_labels, "CACHE", tmp_path)
    monkeypatch.setattr(triage_labels, "ask", ask)
    for period in (("2026-01-01", "2026-02-01"), ("2026-03-01", "2026-04-01")):
        monkeypatch.setattr(triage_labels, "OPENED", period)
        triage_labels.listing(None, "a/b", 100)
        triage_labels.counts(None, "Go large", ["a/b"])
    assert ["2026-01-01..2026-02-01" in query for query in asked] == [True, True, False, False]


def test_a_pr_that_isnt_what_was_pinned_gets_no_label(collect):
    collect.gh.pulls[1]["head"]["sha"] = "f" * 40
    collect.gh.pulls[3]["merged_at"] = "2026-12-24T10:00:00Z"
    collect.gh.broken[2] = GitHubError(404, "gone")
    assert collect() == 0
    assert [("row" in row, row.get("changed")) for row in collect.saved().values()] == [(False, True)] * 3


class Clock:
    """Stands in for `time` in the module under test alone."""

    def __init__(self, session):
        self.now, self.slept, self.session = 1000.0, [], session

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        self.session.remaining = 5000

    def __getattr__(self, name):
        import time
        return getattr(time, name)


def test_it_waits_for_the_next_hour_below_the_reserve_and_after_a_rate_limit(monkeypatch):
    session = triage_labels.replay.ReadOnlySession()
    clock = Clock(session)
    monkeypatch.setattr(triage_labels, "time", clock)
    session.remaining, session.reset = 1499, 1600
    assert triage_labels.patiently(session, 1500, lambda: "read") == "read"
    assert clock.slept == [605]

    answers = [GitHubError(403, "limit", rate_limited=True), "read"]
    session.remaining, session.reset = 0, 2000

    def read():
        answer = answers.pop(0)
        if isinstance(answer, GitHubError):
            raise answer
        return answer

    assert triage_labels.patiently(session, 0, read) == "read"
    assert clock.slept[1:] == [pytest.approx(400)]
    with pytest.raises(GitHubError):
        triage_labels.patiently(session, 0, lambda: (_ for _ in ()).throw(GitHubError(404, "gone")))


# ── the scorer ───────────────────────────────────────────────────────────


def made_up(out, label, *, size=lambda i: i * 7 % 60):
    """12 projects, each with 35 merged PRs drawn from 70, 12 of them by
    first-time contributors, and 25 declined ones drawn from 25. `label(merged,
    i)` is the label of the i-th, and its size says nothing of its outcome."""
    (out / "raw").mkdir()
    prs = []
    for project in range(12):
        for i in range(60):
            merged = i < 35
            pr = {"repo": f"acme/p{project}", "pr": i, "head": "", "stratum": "declined" if not merged else "merged, first" if i < 12 else "merged, other",
                  "weight": 2.0 if merged else 1.0, "first": i < 12, "inside": False, "unchanged": i % 2 == 0}
            prs.append(pr)
            row = {"key": label(merged, i), "ci": "passed", "additions": size(i), "deletions": 0, "note": ""}
            triage_labels.raw_path(out, pr).write_text(json.dumps({**pr, "row": row}))
    (out / "prs.json").write_text(json.dumps(prs))


def scored(out, monkeypatch):
    monkeypatch.setattr(triage_labels, "DRAWS", 200)
    prs, missing, _ = triage_labels.load(out)
    found = triage_labels.numbers(prs)
    return prs, missing, found, triage_labels.verdicts(prs, found, triage_labels.numbers([pr for pr in prs if pr["unchanged"]]))


def test_the_draw_is_undone(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: "ready" if merged or i >= 50 else "needs_work", size=lambda i: i)
    prs, missing, found, verdicts = scored(tmp_path, monkeypatch)
    assert missing == 0 and len(prs) == 720
    # 70 merged and 25 declined in the project, not the 35 and 25 that were drawn.
    assert found["base ready"][0] == pytest.approx(70 / 95)
    assert found["right ready"][0] == pytest.approx(70 / 80)
    assert found["lift ready"][0] == pytest.approx(70 / 80 - 70 / 95)
    assert found["share ready"][0] == pytest.approx(80 / 95)
    assert found["right needs_work"][0] == pytest.approx(1)
    # The 45 smallest of each project: all 35 merged and 10 declined.
    assert found["over size ready"][0] == pytest.approx(0)
    assert verdicts["ready"][0] == "not to be trusted" and "size alone" in verdicts["ready"][1][0]
    assert verdicts["low_effort"] == ("too few to say", ["0 PRs of 0 projects have it"])


def test_a_label_that_is_only_more_common_where_more_is_merged_tells_nothing(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: "ready" if i % 5 < 4 else "low_effort")
    pinned = json.loads((tmp_path / "prs.json").read_text())
    for pr in pinned:
        if pr["repo"] in {f"acme/p{n}" for n in range(6)}:  # half the projects merge few PRs, and there the labels change places
            pr["weight"] = 0.2 if pr["stratum"] != "declined" else 1.0
            path = triage_labels.raw_path(tmp_path, pr)
            path.write_text(path.read_text().replace("ready", "-").replace("low_effort", "ready").replace('"-"', '"low_effort"'))
    (tmp_path / "prs.json").write_text(json.dumps(pinned))
    found = scored(tmp_path, monkeypatch)[2]
    assert found["right ready"][0] > found["base ready"][0] + 0.1
    for name in ("lift ready", "lift low_effort"):
        assert found[name] == pytest.approx((0, 0, 0))


def test_what_a_maintainers_approval_tells_isnt_ready_telling_it(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: "ready" if merged or i < 45 else "needs_human")
    found = scored(tmp_path, monkeypatch)[2]
    assert found["lift ready"][1] > 0.1
    assert found["over judged ready"] == pytest.approx((0, 0, 0))


def test_a_big_project_counts_no_more_than_a_small_one(tmp_path):
    made_up(tmp_path, lambda merged, i: "ready")
    pinned = json.loads((tmp_path / "prs.json").read_text())
    for pr in pinned:
        pr["weight"] *= 10 if pr["repo"] == "acme/p0" else 1
    (tmp_path / "prs.json").write_text(json.dumps(pinned))
    weights = Counter()
    for pr in triage_labels.load(tmp_path)[0]:
        weights[pr["repo"]] += pr["weight"]
    assert len(weights) == 12 and all(weight == pytest.approx(1) for weight in weights.values())


def test_a_label_that_tells_the_two_apart_holds_up(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: "ready" if merged and i >= 20 else "low_effort" if not merged and i < 50 else "needs_human")
    verdicts = scored(tmp_path, monkeypatch)[3]
    assert verdicts == {"ready": ("holds up", []), "low_effort": ("holds up", [])}


def test_low_effort_on_first_prs_that_were_merged_isnt_trusted(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: "low_effort" if i in (0, 2) or 35 <= i < 50 else "ready")
    _, _, found, verdicts = scored(tmp_path, monkeypatch)
    assert found["low effort if merged, first-time contributors"][0] == pytest.approx(2 / 12)
    assert found["low effort if merged, others from outside"][0] == 0
    assert verdicts["low_effort"] == ("not to be trusted", ["it may be on 10% or more of the merged PRs by first-time contributors"])


def test_a_label_no_better_than_chance_isnt_trusted(tmp_path, monkeypatch):
    made_up(tmp_path, lambda merged, i: ("ready", "low_effort")[i % 5 == 0])
    verdicts = scored(tmp_path, monkeypatch)[3]
    for verdict, against in verdicts.values():
        assert verdict == "not to be trusted" and "it isn't shown to be right more often than giving every PR the label would be" in against


def test_the_summary_says_what_is_missing_and_keeps_to_labels_and_shares(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(triage_labels, "DRAWS", 200)
    made_up(tmp_path, lambda merged, i: "ready" if merged else "low_effort")
    (tmp_path / "raw" / "acme__p0__0.json").unlink()
    changed = tmp_path / "raw" / "acme__p0__1.json"
    changed.write_text(json.dumps({**json.loads(changed.read_text()), "row": None, "changed": True}))
    unread = tmp_path / "raw" / "acme__p0__2.json"
    unread.write_text(json.dumps({"unread": True}))
    triage_labels._score(tmp_path)
    text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "**1 of the pinned PRs aren't collected yet" in text and "1 (changed or gone since it was pinned)" in text and "1 (GitHub gave no answer)" in text
    assert "| `ready` | 417 (74%) | 0 (0%) | 74% (74% to 74%) |" in text
    assert "| `low effort`: declined | 100% (100% to 100%) |" in text


@pytest.fixture
def sampled(tmp_path, monkeypatch):
    """The sample drawn from 720 made-up PRs, a quarter of them with each label."""
    out, to = tmp_path / "out", tmp_path / "to"
    out.mkdir()
    made_up(out, lambda merged, i: triage_labels.KEYS[i % 4])
    (out / "reading.md").write_text("How to read.")
    monkeypatch.setattr(triage_labels, "_token", lambda: "t")

    class One:
        def __init__(self, token, repo):
            pass

        def pull(self, number):
            return {"title": f"Change {number}", "body": "Words.", "merged_at": "2026-06-03T10:00:00Z", "state": "closed"}

        def pull_diff(self, number):
            return "+" * triage_labels.READ_DIFF + "the end"

    monkeypatch.setattr(triage_labels, "GitHub", One)
    assert triage_labels._sample(out, to) == 0
    return out, to


def table(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def test_the_two_readers_get_no_label_no_outcome_and_not_each_others_marks(sampled):
    out, to = sampled
    drawn = table(out / "read.csv")
    labels = {(pr["repo"], str(pr["pr"])): pr["key"] for pr in triage_labels.load(out)[0]}
    order = [labels[row["repo"], row["pr"]] for row in drawn]
    assert Counter(order) == triage_labels.READ and len(set(order[:20])) == 4  # shuffled, or the order would tell the label
    assert max(Counter(zip(order, (row["repo"] for row in drawn))).values()) <= triage_labels.READ_PER_PROJECT
    assert sorted(path.name for path in to.iterdir()) == ["reader-1", "reader-2"]
    for folder in to.iterdir():
        assert sorted(path.name for path in folder.iterdir()) == ["README.md", "marks.csv", "pages"]
        assert table(folder / "marks.csv") == [{"no": row["no"], "start_review": "", "checked": "", "note": ""} for row in drawn]
        pages = [path.read_text(encoding="utf-8") for path in sorted((folder / "pages").iterdir())]
        assert len(pages) == len(drawn)
        for page, row in zip(pages, drawn):
            assert page.startswith(f"# {row['no']}. ") and row["repo"] in page and "/pull/" not in page
            assert "the end" not in page and page.endswith("+\n\n(The diff goes on for 7 more characters.)\n")
            assert not any(word in page for word in ("merged", "closed", "declined", *triage_labels.KEYS))
    with pytest.raises(SystemExit):  # drawing again would lose the marks
        triage_labels._sample(out, to)


def test_the_readers_folder_isnt_in_the_repository(tmp_path):
    with pytest.raises(SystemExit, match="outside the repository"):
        triage_labels._sample(tmp_path, triage_labels.HERE / "results" / "x")


def test_both_readers_marks_are_counted_and_said_to_be_an_agents(sampled):
    out, _ = sampled
    prs, drawn = triage_labels.load(out)[0], table(out / "read.csv")
    assert "**Not finished: 0 of 2 readers' marks are in, with 0 answers missing.**" in triage_labels.read_marks(out, prs)
    ready = {(pr["repo"], str(pr["pr"])) for pr in prs if pr["key"] == "ready"}
    for reader in triage_labels.READERS:
        rows = [(row["no"], "yes" if (row["repo"], row["pr"]) in ready or reader == 2 else "no", "can't tell", "") for row in drawn]
        triage_labels._write(out / f"read-{reader}.csv", ["no", "start_review", "checked", "note"], rows)
    marks = triage_labels.read_marks(out, prs)
    assert "**No person read them.**" in marks[3] and "A maintainer's reading would be worth more." in marks[3]
    assert "| `ready` | 40 | 40 of 40 (91% to 100%), 0 can't tell | 40 of 40 (91% to 100%), 0 can't tell | 40 |" in marks
    assert "| `low_effort` | 40 | 0 of 40 (0% to 9%), 0 can't tell | 40 of 40 (91% to 100%), 0 can't tell | 0 |" in marks
    assert "The two gave the same answer on 33% of the PRs; by chance it would be 33%." in marks
    assert "The two gave the same answer on 100% of the PRs; by chance it would be 100%." in marks
    triage_labels._write(out / "read-2.csv", ["no", "start_review", "checked", "note"], [(row["no"], "yes", "maybe", "") for row in drawn])
    assert "**Not finished: 2 of 2 readers' marks are in, with 120 answers missing.**" in triage_labels.read_marks(out, prs)
