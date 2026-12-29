"""I. Triage labels and the queue issue."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import requests

from stratum_open.github import publish
from stratum_open.github.api import GitHubError
from stratum_open.platform import CI
from stratum_open.runner import review_pull
from stratum_open.sarif import to_sarif
from stratum_open.triage import FAILING, HELD
from stratum_open.triage_queue import TITLE, update_queue

from conftest import DIFF, SQL_LINE, head_of
from contract import assert_contract
from fake_model import Response, finding, json_reply

HEAD = head_of(7)
ON = "triage:\n  enabled: true\n"


def test_queue_with_no_open_prs(fake_github, make_context):
    body = update_queue(make_context(model=None), post=True)
    assert body.startswith("Open PRs sorted by Stratum.")
    assert [i["title"] for i in fake_github.issues] == [TITLE]


def test_the_queue_groups_open_prs_that_close_the_same_issue_from_its_one_query(fake_github, make_context):
    fake_github.add_pull(4, diff=DIFF, title="Fix the parser", body=None, linked_issues=[12])
    fake_github.add_pull(5, diff=DIFF, title="Fix the parser too", body=None, linked_issues=[12, 13])
    fake_github.add_pull(6, diff=DIFF, title="Something else", body=None, linked_issues=[13])
    fake_github.add_pull(7, diff=DIFF, title="Unlinked", body=None, linked_issues=[])
    body = update_queue(make_context(model=None), post=False)
    assert ("### Open PRs for the same issue (2)\n\n- #12: #4 (not reviewed yet), #5 (not reviewed yet)\n"
            "- #13: #5 (not reviewed yet), #6 (not reviewed yet)\n") in body
    assert "- #5 Fix the parser too · same issue as #4, #6\n" in body and "- #7 Unlinked\n" in body
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 1
    assert [r for r in fake_github.requests if r["path"] != "/graphql"] == []


def test_the_queue_names_prs_that_change_the_same_lines_from_their_summaries(fake_github, make_context):
    other = DIFF.replace("@@ -1,4 +1,7 @@", "@@ -21,4 +21,7 @@").replace("{user_id}", "{int(user_id)}")  # from another commit
    for number, author, diff in ((4, "carol", DIFF), (5, "dave", other), (6, "erin", DIFF)):
        fake_github.add_pull(number, diff=diff, author=author, linked_issues=[])
    comment(fake_github, 6, summary("ready"), fake_github.bot)  # an older release's, which kept no lines
    on = "triage:\n  overlapping_prs: true\n"
    for number in (4, 5):
        assert review_pull(make_context(model=None, policy_text=on), number).status == "published"
    fake_github.requests.clear()
    found = lines(update_queue(make_context(model=None, policy_text=on), post=False))
    assert "· changes some of the same lines as #5 ·" in found[4] and "· changes some of the same lines as #4 ·" in found[5]
    assert "same lines" not in found[6]
    assert [r["path"] for r in fake_github.requests] == ["/graphql"]
    # Turned off again, the queue doesn't say it, and the next review drops what was kept.
    assert "same lines" not in update_queue(make_context(model=None), post=False)
    for policy, kept in ((on, True), (None, False)):
        review_pull(make_context(model=None, policy_text=policy), 4, full=True)
        state = publish.current_state(make_context().gh.issue_comments(4), fake_github.bot)[1]
        assert bool(state.triage["lines"]) == kept


def approved(login: str = "erin", **more) -> dict:
    return {"state": "APPROVED", "login": login, **more}


def requested(login: str = "erin", **more) -> dict:
    return {"state": "CHANGES_REQUESTED", "login": login, **more}


def lines(body: str) -> dict[int, str]:
    """Each PR's own line in the queue."""
    return {int(found[1]): found[0] for found in re.finditer(r"^- #(\d+) [^(\n].*$", body, re.M)}


def test_each_line_of_the_queue_says_whose_turn_it_is(fake_github, make_context):
    old = "0" * 40
    says = {
        1: ([requested()], "waiting for the author: changes requested"),
        2: ([approved()], "approved by a maintainer"),
        3: ([], ""),
        4: ([requested(commit=old)], ""),  # pushed to since: nobody has said anything of what's there now
        5: ([approved(commit=old)], ""),
        6: ([approved(writes=False)], ""),  # neither counts from someone without write access
        7: ([requested(writes=False)], ""),
        8: ([{"state": "DISMISSED", "login": "erin"}], ""),
        9: ([approved(), requested("frank", commit=old)], ""),  # still asked for: GitHub doesn't let it be merged
        10: ([approved("helper[bot]")], ""),
        11: ([approved(), requested("frank")], "waiting for the author: changes requested"),
    }
    for number, (opinions, _) in says.items():
        fake_github.add_pull(number, diff=DIFF, title="Add a thing")
        fake_github.opinions[number] = opinions
    fake_github.add_pull(12, diff=DIFF, draft=True)
    fake_github.opinions[12] = [approved()]
    body = update_queue(make_context(model=None), post=False)
    assert lines(body) == {n: f"- #{n} Add a thing" + (f" · {turn}" if turn else "") for n, (_, turn) in says.items()}
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 1
    assert "erin" not in body and "frank" not in body


def test_a_conflict_github_hasnt_worked_out_yet_is_asked_about_once_more(fake_github, make_context, monkeypatch):
    waits = []
    monkeypatch.setattr("stratum_open.github.api.time", SimpleNamespace(sleep=waits.append))  # not for the threads other tests left
    for number, says in {1: ["CONFLICTING"], 2: ["UNKNOWN", "CONFLICTING"], 3: ["UNKNOWN", "MERGEABLE"], 4: ["UNKNOWN"], 5: ["MERGEABLE"]}.items():
        fake_github.add_pull(number, diff=DIFF, title="Add a thing")
        fake_github.mergeable[number], fake_github.opinions[number] = says, [approved()]
    fake_github.add_pull(6, diff=DIFF, draft=True)
    fake_github.mergeable[6] = ["UNKNOWN"]
    conflict, merge = " · merge conflict for the author to resolve", " · approved by a maintainer"
    assert lines(update_queue(make_context(model=None), post=False)) == {
        n: f"- #{n} Add a thing{turn}" for n, turn in {1: conflict, 2: conflict, 3: merge, 4: "", 5: merge}.items()}
    [_, again] = fake_github.requests_to("POST", r"^/graphql$")
    assert waits == [5] and all(f"p{n}:" in again["body"]["query"] for n in (2, 3, 4)) and "p6:" not in again["body"]["query"]


@pytest.mark.parametrize("connected", [True, False])
def test_the_queue_is_rebuilt_when_github_wont_say_which_prs_conflict(fake_github, make_context, monkeypatch, connected):
    ctx = make_context(model=None)

    def refuse(*args, **kwargs):
        raise requests.ConnectionError("reset by peer")

    def sleep(seconds):
        if connected:
            fake_github.fail("POST", r"^/graphql$", 403)
        else:
            monkeypatch.setattr(ctx.gh.session, "request", refuse)

    monkeypatch.setattr("stratum_open.github.api.time", SimpleNamespace(sleep=sleep))
    fake_github.add_pull(1, diff=DIFF, title="Add a thing")
    fake_github.mergeable[1], fake_github.opinions[1] = ["UNKNOWN", "MERGEABLE"], [approved()]
    ctx.gh.log = (logged := []).append
    assert lines(update_queue(ctx, post=False)) == {1: "- #1 Add a thing"}
    assert len(logged) == 1 and logged[0].startswith("GitHub didn't say which open PRs conflict")


def test_an_open_thread_or_an_answer_leaves_it_unsaid_whose_turn_it_is(fake_github, make_context):
    for number, opinions in {1: [approved()], 2: [approved()], 3: [requested()], 4: [requested()]}.items():
        fake_github.add_pull(number, diff=DIFF, title="Add a thing", author="carol")
        fake_github.opinions[number] = opinions
    for number in (1, 2):
        fake_github.review_comments.append({"id": number, "pull_request_number": number, "body": "Why?", "user": {"login": "frank"}})
    fake_github.resolved.add(2)
    for number, login, day in ((3, "carol", 3), (4, "frank", 3), (4, "carol", 1)):  # changes were requested on the 2nd
        comment(fake_github, number, "I'd rather not: see the issue.", login)
        fake_github.issue_comments[number][-1]["created_at"] = f"2026-01-0{day}T00:00:00Z"
    assert lines(update_queue(make_context(model=None), post=False)) == {
        1: "- #1 Add a thing", 2: "- #2 Add a thing · approved by a maintainer",
        3: "- #3 Add a thing", 4: "- #4 Add a thing · waiting for the author: changes requested"}


def test_a_pr_whose_issue_was_done_since_is_asked_about_and_left_open(fake_github, make_context):
    done, before = ("COMPLETED", "2026-02-01T00:00:00Z"), ("COMPLETED", "2025-12-01T00:00:00Z")  # the PRs were opened on 1 January
    fake_github.issue_ends = {11: done, 12: done, 13: ("NOT_PLANNED", done[1]), 14: before, 15: ("REOPENED", None)}
    for number, issues in {1: [11], 2: [11, 12], 3: [11, 99], 4: [13], 5: [14], 6: [15], 7: [99], 8: []}.items():
        fake_github.add_pull(number, diff=DIFF, title="Add a thing", linked_issues=issues)
    fake_github.add_pull(9, diff=DIFF, draft=True, linked_issues=[12])
    body = update_queue(make_context(model=None), post=True)
    assert ("### May be done already? (2)\n\nThe issues these PRs close were closed as completed after the PR was opened.\n\n"
            "- #2 (not reviewed yet): #11, #12\n- #1 (not reviewed yet): #11\n\n") in body
    assert len(lines(body)) == 8 and fake_github.closed == []


def ci(conclusion: str | None = "success", *, name: str = "tests", run: int = 50, started: str = "10:00") -> dict:
    """The check run of a job in workflow run `run`."""
    return {"id": run, "name": name, "check_suite": {"id": run}, "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
            "started_at": f"2026-01-01T{started}:00Z", "app": {"slug": "github-actions"},
            "html_url": f"https://github.com/acme/widget/actions/runs/{run}/job/{run}"}


def workflow(conclusion: str | None, *, run: int = 60, event: str = "pull_request", workflow_id: int = 1, created: str = "09:00") -> dict:
    return {"id": run, "workflow_id": workflow_id, "event": event, "conclusion": conclusion, "check_suite_id": run,
            "created_at": f"2026-01-01T{created}:00Z"}


def add_mergeable(fake_github, number: int, *, key: str = "ready", reasons: tuple[str, ...] = (), stratum: str | None = "success") -> str:
    """An open PR with all it takes to be ready to merge, for a test to take something from. Returns its newest commit."""
    fake_github.add_pull(number, diff=DIFF, title="Add a thing", linked_issues=[])
    head = head_of(number)
    fake_github.opinions[number] = [approved()]
    fake_github.ci_runs[head] = [ci()]
    comment(fake_github, number, summary(key, reasons=reasons, reviewed=head), fake_github.bot)
    fake_github.check_runs.append({"id": 900 + number, "head_sha": head, "name": "Stratum", "status": "completed" if stratum else "in_progress",
                                   "conclusion": stratum, "app": {"slug": fake_github.bot.removesuffix("[bot]")}, "check_suite": {"id": 1},
                                   "html_url": f"https://github.com/acme/widget/runs/{900 + number}"})
    return head


def ready_to_merge(body: str) -> list[int]:
    """The PRs in the queue's first section, in its order, or [] when that's another one."""
    first = body.split("\n### ")[1]
    return [int(n) for n in re.findall(r"^- #(\d+) ", first, re.M)] if first.startswith("Ready to merge (") else []


def test_a_pr_is_ready_to_merge_only_when_nothing_is_left_to_do(fake_github, make_context):
    ready = {1: {}, 2: {"stratum": "neutral"}, 3: {"key": "needs_human"}, 4: {"key": "low_effort"}}
    left = {5: {"key": "needs_work"}, 6: {"stratum": "failure"}, 7: {"stratum": None}}
    for number, more in {**ready, **left, **{n: {} for n in range(8, 20)}}.items():
        add_mergeable(fake_github, number, **more)
    old = "0" * 40
    fake_github.opinions |= {8: [], 9: [approved(commit=old)], 10: [approved(writes=False)], 11: [approved("helper[bot]")],
                             12: [approved(), requested("frank")], 13: [approved(), requested("frank", commit=old)]}
    fake_github.mergeable |= {14: ["CONFLICTING"], 15: ["UNKNOWN"]}
    fake_github.review_comments.append({"id": 1, "pull_request_number": 16, "body": "Why?", "user": {"login": "frank"}})
    fake_github.issue_comments[17] = []
    comment(fake_github, 17, summary("ready", reviewed=old), fake_github.bot)  # pushed to since Stratum's review
    # Not Stratum's check: a workflow's job of that name, and another App's run.
    [run] = fake_github.check_runs_for(head_of(18))
    run["html_url"] = "https://github.com/acme/widget/actions/runs/1/job/2"
    [run] = fake_github.check_runs_for(head_of(19))
    run["app"] = {"slug": "someone-elses"}
    fake_github.pulls[20] = {**fake_github.pulls[1], "number": 20, "draft": True}

    body = update_queue(make_context(model=None), post=False)
    assert ready_to_merge(body) == [1, 2, 3, 4]
    assert "- #1 Add a thing · +3/−1 · sorted as ready\n" in body
    # Every PR is listed once, and the others say what they said before.
    assert sorted(int(n) for n in re.findall(r"^- #(\d+) ", body, re.M)) == list(range(1, 20))
    assert "- #17 Add a thing · +3/−1 · approved by a maintainer · sorted as ready\n" in body
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 2  # the PRs, and once more whether #15 conflicts
    assert [r for r in fake_github.requests if r["path"] != "/graphql"] == []


@pytest.mark.parametrize("ready, runs, statuses, workflows", [
    pytest.param(True, [ci(), ci("skipped", name="deploy"), ci("neutral", name="lint")], ["success"], [], id="passed"),
    pytest.param(True, [], ["success"], [], id="only a status, passed"),
    pytest.param(False, [], [], [], id="no CI"),
    pytest.param(False, [ci("skipped")], [], [], id="only skipped"),
    pytest.param(False, [ci(), ci(None, name="lint")], [], [], id="running"),
    pytest.param(False, [ci(), ci("stale", name="lint")], [], [], id="given up on"),
    pytest.param(False, [ci(), ci("failure", name="lint")], [], [], id="failed"),
    pytest.param(False, [ci(), ci("timed_out", name="lint")], [], [], id="timed out"),
    pytest.param(False, [ci(), ci("startup_failure", name="lint")], [], [], id="couldn't start"),
    pytest.param(False, [ci()], ["pending"], [], id="status pending"),
    pytest.param(False, [ci()], ["expected"], [], id="required status not reported yet"),
    pytest.param(False, [ci()], ["failure"], [], id="status failed"),
    pytest.param(False, [ci()], [], [workflow("action_required")], id="a workflow waits for approval"),
    pytest.param(False, [ci()], [], [workflow(None)], id="a workflow has no job yet"),
    pytest.param(False, [ci()], [], [workflow("startup_failure")], id="a workflow failed without a job"),
    pytest.param(True, [ci()], [], [workflow("failure", workflow_id=2), workflow("success", run=61, workflow_id=2, created="09:30")], id="run again and passed"),
    pytest.param(True, [ci("failure", run=60), ci(run=61, started="11:00")], [], [workflow("failure"), workflow("success", run=61, created="09:30")],
                 id="a failed job that passed in a newer run"),
    pytest.param(False, [ci(name=f"tests {n}") for n in range(101)], [], [], id="more checks than are read"),
    # Stratum's own jobs and results aren't CI, and its workflow is still running while it rebuilds the queue.
    pytest.param(True, [ci(), ci(None, name="stratum", run=60), ci(None, name="Stratum triage queue", run=60)], [], [workflow(None, event="pull_request_target")],
                 id="Stratum still running"),
    pytest.param(True, [ci()], [], [workflow(None, event="pull_request_review_comment")], id="Stratum running for a reply"),
    pytest.param(True, [ci(), ci("cancelled", name="Stratum triage queue", run=60), ci("failure", name="Stratum Open", run=61)], [], [], id="Stratum's own results"),
    pytest.param(False, [ci(None, name="stratum", run=60)], [], [], id="only Stratum's"),
])
def test_only_a_pr_whose_ci_passed_on_its_newest_commit_is_ready_to_merge(fake_github, make_context, ready, runs, statuses, workflows):
    head = add_mergeable(fake_github, 7)
    fake_github.ci_runs[head], fake_github.workflow_runs[head] = runs, workflows
    fake_github.statuses[head] = [{"context": f"ci/{n}", "state": state} for n, state in enumerate(statuses)]
    body = update_queue(make_context(model=None), post=False)
    assert ready_to_merge(body) == ([7] if ready else [])
    assert ("· approved by a maintainer" in body) is not ready


def test_ci_that_passed_since_the_review_no_longer_keeps_a_pr_out(fake_github, make_context):
    for number, key, reasons in ((1, "needs_work", (FAILING,)), (2, "needs_human", (HELD,)), (3, "needs_human", (FAILING, "New dependency (`a.txt`).")),
                                 (4, "needs_work", (FAILING, "1 serious finding to fix: Secret in code."))):
        add_mergeable(fake_github, number, key=key, reasons=reasons)
    add_mergeable(fake_github, 5, key="needs_work", reasons=(FAILING,))
    fake_github.ci_runs[head_of(5)] = [ci("failure")]
    body = update_queue(make_context(model=None), post=False)
    assert ready_to_merge(body) == [1, 2, 3]
    assert "- #1 Add a thing · +3/−1\n- #2 Add a thing · +3/−1\n- #3 Add a thing · +3/−1 · New dependency (`a.txt`).\n" in body
    assert "- #4 Add a thing · +3/−1 · CI is failing.; 1 serious finding" in body and "- #5 Add a thing · +3/−1 · CI is failing.\n" in body


def test_the_pr_approved_first_is_the_first_one_ready_to_merge(fake_github, make_context):
    days = {1: [4], 2: [5, 2], 3: [3], 4: [3]}
    for number, approvals in days.items():
        add_mergeable(fake_github, number)
        fake_github.opinions[number] = [approved(login, at=f"2026-01-0{day}T00:00:00Z") for login, day in zip(("erin", "frank"), approvals)]
    # An approval of older code, and a bot's, don't move it up.
    fake_github.opinions[1] += [approved("gina", at="2026-01-01T00:00:00Z", commit="0" * 40), approved("helper[bot]", at="2026-01-01T00:00:00Z")]
    assert ready_to_merge(update_queue(make_context(model=None), post=False)) == [2, 3, 4, 1]


def test_the_check_counts_under_the_name_the_policy_gives_it(fake_github, make_context):
    add_mergeable(fake_github, 7)
    policy = "review:\n  check_name: Review gate\n"
    assert ready_to_merge(update_queue(make_context(model=None, policy_text=policy), post=False)) == []
    fake_github.check_runs[0]["name"] = "Review gate"
    assert ready_to_merge(update_queue(make_context(model=None, policy_text=policy), post=False)) == [7]


@pytest.mark.slow
def test_queue_with_a_thousand_open_prs_is_capped(fake_github, make_context):
    for n in range(1, 1001):
        fake_github.add_pull(n, diff=DIFF, title=f"PR {n}", body=None, linked_issues=[])
    body = update_queue(make_context(model=None), post=False)
    assert "Not reviewed yet (100)" in body and "#1000 PR 1000" in body and "#900 " not in body  # the newest 100
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 2  # 50 PRs a query
    assert fake_github.requests_to("GET", r"/issues/\d+/comments") == []


def test_drafts_do_not_count_toward_the_queue_cap(fake_github, make_context):
    for n in range(1, 121):
        fake_github.add_pull(n, diff=DIFF, title=f"PR {n}", body=None, linked_issues=[], draft=n > 90)
    # A draft with >100 comments must not trigger extra comment-pagination queries either.
    for c in range(110):
        comment(fake_github, 120, f"Draft comment {c}", "erin")
    body = update_queue(make_context(model=None), post=False)
    assert "Not reviewed yet (90)" in body
    assert "#90 PR 90" in body and "#1 PR 1" in body and "#120 " not in body and "#91 " not in body
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 3  # 50 + 50 + 20, zero draft comment pages


def summary(key: str, *, additions: int = 3, reasons: tuple[str, ...] = (), reviewed: str = "") -> str:
    """A summary as Stratum posts it, with the triage the queue reads back."""
    state = publish.State(head="a" * 40, reviewed=reviewed, triage={"key": key, "reasons": list(reasons) or [f"sorted as {key}"], "evidence": [],
                                                                    "score": 1.0, "additions": additions, "deletions": 1})
    return f"{publish.SUMMARY_MARKER}\n### Stratum review\n\n{state.encode()}"


def comment(fake_github, number: int, body: str, login: str) -> None:
    fake_github.issue_comments.setdefault(number, []).append(
        {"id": fake_github.next_id(), "body": body, "user": {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}})


def add_reviewed_pulls(fake_github, count: int) -> None:
    for n in range(1, count + 1):
        fake_github.add_pull(n, diff=DIFF, title=f"PR {n}")
        comment(fake_github, n, "Thanks, looking.", "erin")
        comment(fake_github, n, summary("ready"), fake_github.bot)


def test_a_rebuild_with_a_hundred_open_prs_makes_two_rest_calls(fake_github, make_context):
    ctx = make_context(model=None)
    update_queue(ctx, post=True)  # the queue issue, opened before the PRs it lists
    add_reviewed_pulls(fake_github, 101)
    fake_github.requests.clear()
    body = update_queue(ctx, post=True)
    rest = [(r["method"], r["path"], r["query"].get("page")) for r in fake_github.requests if r["path"] != "/graphql"]
    [queue] = fake_github.issues
    issues = f"/repos/{fake_github.repo}/issues"
    assert rest == [("GET", issues, None), ("PATCH", f"{issues}/{queue['number']}", None)]
    assert len(fake_github.requests_to("POST", r"^/graphql$")) == 2
    assert "### triage: ready (100)" in body and "#101 PR 101 · +3/−1 · sorted as ready" in body
    assert "#1 PR 1 " not in body  # the oldest of 101: past the cap of 100, as before


@pytest.mark.parametrize("status", [200, 502])  # GitHub's GraphQL error for a timeout, or the gateway's
def test_a_page_github_gives_up_on_is_asked_again_smaller(fake_github, make_context, monkeypatch, status):
    monkeypatch.setattr("stratum_open.github.api.time.sleep", lambda seconds: None)  # the client's own retries of a 502
    add_reviewed_pulls(fake_github, 101)
    fake_github.pulls_page_limit, fake_github.pulls_page_timeout = 10, status
    logged = []
    ctx = make_context(model=None)
    ctx.gh.log = logged.append
    body = update_queue(ctx, post=False)
    asked = [r["body"]["variables"]["first"] for r in fake_github.requests_to("POST", r"^/graphql$")]
    assert asked == [50] * (1 if status == 200 else 3) + [10] * 10  # the rest of the pages stay small
    assert "### triage: ready (100)" in body and "#101 PR 101 ·" in body and "#2 PR 2 ·" in body and "#1 PR 1 " not in body
    assert [line.split(" (")[0] for line in logged] == ["GitHub didn't answer a query for 50 open PRs and their comments"]

    fake_github.pulls_page_limit = 5  # 10 at a time is too many as well: the rebuild fails, as any other read would
    with pytest.raises(GitHubError):
        update_queue(ctx, post=False)


def test_a_pr_with_more_comments_than_one_page_is_read_to_its_last_summary(fake_github, make_context):
    fake_github.add_pull(7, diff=DIFF)
    comment(fake_github, 7, summary("needs_work"), fake_github.bot)  # two summaries: two runs raced, and the last one counts
    for n in range(230):
        comment(fake_github, 7, f"Comment {n}", "erin")
    comment(fake_github, 7, summary("ready", additions=9), fake_github.bot)
    comment(fake_github, 7, summary("low_effort"), "mallory")  # not Stratum's
    body = update_queue(make_context(model=None), post=False)
    assert "### triage: ready (1)" in body and "#7 Add a thing · +9/−1" in body and "needs work" not in body
    pages = [r["body"]["variables"].get("cursor") for r in fake_github.requests_to("POST", r"^/graphql$")]
    assert pages == [None, "100", "200"]  # the PRs, then the rest of PR 7's 233 comments, 100 a query
    assert fake_github.requests_to("GET", r"/issues/\d+/comments") == []


def test_prs_with_no_ci_tests_or_issue_are_sorted_and_explained(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=DIFF, body="x", linked_issues=[])
    outcome = review_pull(make_context(policy_text=ON), 7)
    assert outcome.triage.key == "needs_work"  # the SQL check is a serious finding
    reasons = " ".join(outcome.triage.reasons)
    assert "serious finding" in reasons
    body = update_queue(make_context(model=None, policy_text=ON), post=True)
    assert "### triage: needs work (1)" in body and "#7 Add a thing" in body
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_ci_waiting_for_approval_is_not_a_pass(fake_github, make_context, fake_model, logs):
    # A first-time contributor's PR from a fork: GitHub holds `tests` for approval, so it made no check runs; the CLA check ran.
    clean = DIFF.replace(f"+    {SQL_LINE}", '+    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))')
    fake_github.add_pull(7, diff=clean, fork=True, linked_issues=[3])
    fake_github.ci_runs[HEAD] = [{"name": "cla", "status": "completed", "conclusion": "success"}]
    fake_github.workflow_runs[HEAD] = [{"id": 1, "workflow_id": 1, "name": "tests", "event": "pull_request", "status": "completed",
                                        "conclusion": "action_required", "created_at": "2026-01-01T12:00:00Z"}]
    fake_model.queue(Response.ok(json_reply([])))
    outcome = review_pull(make_context(policy_text=ON), 7)
    assert outcome.triage.key == "needs_human" and "CI passes." not in outcome.triage.evidence
    assert "CI hasn't run: a maintainer needs to approve the workflows. Comment `/stratum review` once they've run to sort it again." in outcome.triage.reasons
    assert fake_github.labels_on(7) == ["triage: needs a maintainer"]
    asked = fake_github.requests_to("GET", r"/actions/runs$")
    assert [(r["query"]["head_sha"], r["query"]["event"]) for r in asked] == [(HEAD, "pull_request")]
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_a_review_names_the_other_open_prs_that_close_its_issues(fake_github, make_context, fake_model, logs):
    clean = DIFF.replace(f"+    {SQL_LINE}", '+    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))')
    fake_github.add_pull(4, diff=clean, title="Fix it", body=None, linked_issues=[12])
    fake_github.add_pull(5, diff=clean, title="Fix it too", body=None, linked_issues=[12, 13])
    fake_github.add_pull(7, diff=clean, linked_issues=[12, 14])
    fake_model.queue(Response.ok(json_reply([])))
    review_pull(make_context(policy_text=ON), 7)
    [body] = [c["body"] for c in fake_github.issue_comments[7] if publish.SUMMARY_MARKER in c["body"]]
    assert [line for line in body.split("\n") if line.startswith("**Same issue:**")] == [
        "**Same issue:** #4 and #5, open when this was reviewed, close #12 too."]
    asked = [r for r in fake_github.requests_to("POST", r"^/graphql$") if "closedByPullRequestsReferences" in r["body"]["query"]]
    assert len(asked) == 1  # one query for all of the PR's issues
    assert "{nodes{number state repository{nameWithOwner}}}" in asked[0]["body"]["query"]


CLEAN = DIFF.replace(f"+    {SQL_LINE}", '+    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))')
PASSED = [{"name": "tests", "status": "completed", "conclusion": "success"}]


def test_code_scannings_check_run_for_stratums_own_sarif_is_not_ci(fake_github, make_context, logs):
    # The name is the SARIF file's tool, as README.md says it was on one upload; it fails on Stratum's own findings.
    fake_github.add_pull(7, diff=CLEAN, linked_issues=[3])
    fake_github.ci_runs[HEAD] = PASSED + [{"name": to_sarif([])["runs"][0]["tool"]["driver"]["name"], "status": "completed", "conclusion": "failure"}]
    outcome = review_pull(make_context(model=None, policy_text=ON), 7)
    assert outcome.triage.key == "ready" and "CI passes." in outcome.triage.evidence
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


@pytest.mark.parametrize("last, state", [("failure", CI.FAILED), ("error", CI.FAILED), ("pending", CI.PENDING), ("success", CI.PASSED)])
def test_a_status_past_githubs_first_page_counts(fake_github, gh, last, state):
    fake_github.statuses[HEAD] = [{"context": f"ci/{n}", "state": "success"} for n in range(34)] + [{"context": "ci/last", "state": last}]
    assert gh.ci_state(HEAD, ignore=set()) == state
    assert len(fake_github.requests_to("GET", "/status$")) == 1


def test_ready_min_evidence_doesnt_count_running_ci_against_a_pr(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=CLEAN, linked_issues=[3])
    fake_github.ci_runs[HEAD] = [{"name": "tests", "status": "in_progress", "conclusion": None}]
    ctx = make_context(model=None, policy_text=ON + "  ready_min_evidence: 2\n")
    assert review_pull(ctx, 7).triage.key == "ready"  # when the PR is opened, its CI has only started
    fake_github.ci_runs[HEAD] = []
    assert review_pull(ctx, 7).triage.key == "low_effort"
    assert fake_github.labels_on(7) == ["triage: low effort"]
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_ready_min_evidence_keeps_a_pr_ready_when_the_model_gives_no_verdict(fake_github, make_context, fake_model, logs):
    fake_github.add_pull(7, diff=CLEAN, linked_issues=[])
    fake_github.ci_runs[HEAD] = PASSED
    ctx = make_context(policy_text=ON + "  ready_min_evidence: 2\n")
    fake_model.default = Response.status(500)
    assert review_pull(ctx, 7).triage.key == "ready"  # the call failed: whether it matches its description isn't known
    fake_model.default = Response.ok(json_reply([]))
    assert review_pull(ctx, 7).triage.evidence == ["CI passes.", "The change matches its description (AI-generated)."]
    calls = len(fake_model.chat_calls)
    again = review_pull(ctx, 7, at=HEAD).triage  # CI ran again: the same head, and no model call
    assert (again.key, again.evidence) == ("ready", ["CI passes.", "The change matches its description (AI-generated)."])
    assert len(fake_model.chat_calls) == calls and fake_github.labels_on(7) == ["triage: ready"]
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_ready_min_evidence_expects_no_verdict_with_the_model_off(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=CLEAN, linked_issues=[])
    fake_github.ci_runs[HEAD] = PASSED
    off = "review:\n  endpoint: off\n" + ON
    outcome = review_pull(make_context(model=None, policy_text=off + "  ready_min_evidence: 2\n"), 7)
    assert outcome.triage.key == "low_effort"  # no model will ever say it matches, so one thing is all it has
    assert review_pull(make_context(model=None, policy_text=off + "  ready_min_evidence: 1\n"), 7).triage.key == "ready"
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_label_exists_with_a_different_colour_and_is_not_recreated(fake_github, make_context, logs):
    fake_github.labels["triage: needs work"] = {"name": "triage: needs work", "color": "ffffff", "description": "ours"}
    fake_github.add_pull(7, diff=DIFF)
    review_pull(make_context(policy_text=ON), 7)
    assert fake_github.requests_to("POST", r"/repos/[^/]+/[^/]+/labels$") == []  # the label itself was not recreated
    assert fake_github.labels["triage: needs work"]["color"] == "ffffff"
    assert fake_github.labels_on(7) == ["triage: needs work"]


def test_label_missing_and_cannot_be_created(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.fail("POST", r"/labels$", 403, body={"message": "Resource not accessible by integration"}, times=0)
    outcome = review_pull(make_context(policy_text=ON), 7)
    assert outcome.status == "published" and fake_github.labels_on(7) == []
    assert any("couldn't apply the triage label" in line for line in logs)
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_label_created_by_a_racing_run_is_fine(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.fail("GET", r"/labels/triage", 404, times=1)
    fake_github.labels["triage: needs work"] = {"name": "triage: needs work", "color": "d93f0b", "description": ""}
    review_pull(make_context(policy_text=ON), 7)
    assert fake_github.labels_on(7) == ["triage: needs work"]
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_label_changes_with_new_commits_and_the_stale_one_goes(fake_github, make_context, fake_model, logs):
    fake_github.add_pull(7, diff=DIFF, labels=["triage: ready", "bug", "triage: low effort"])
    ctx = make_context(policy_text=ON)
    review_pull(ctx, 7)
    assert sorted(fake_github.labels_on(7)) == ["bug", "triage: needs work"]
    fixed = DIFF.replace(f"+    {SQL_LINE}", '+    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))')
    fake_github.move_head(7, "b" * 40, fixed, changed=["app/users.py"])
    fake_model.queue(Response.ok(json_reply([])))
    outcome = review_pull(ctx, 7)
    assert outcome.triage.key in ("ready", "low_effort")
    triage_labels = [n for n in fake_github.labels_on(7) if n.startswith("triage:")]
    assert len(triage_labels) == 1 and triage_labels != ["triage: needs work"]
    assert_contract(fake_github, number=7, head="b" * 40, logs=logs)


def test_triage_off_labels_and_closes_nothing(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=DIFF, body="x", linked_issues=[])
    review_pull(make_context(policy_text="triage:\n  enabled: false\n  require_linked_issue: true\n  close_without_issue: true\n"), 7)
    assert fake_github.labels_on(7) == [] and fake_github.closed == []
    assert "labels are off in this project's policy" in fake_github.summary_comments(7)[0]["body"]


def test_triage_on_with_close_without_issue_closes_and_says_why(fake_github, make_context, fake_model, logs):
    fake_github.add_pull(7, diff=DIFF.replace("+    cur = conn.execute(f\"SELECT * FROM users WHERE id = {user_id}\")", "+    cur = 1"), body="x", linked_issues=[])
    fake_model.queue(Response.ok(json_reply([])))
    review_pull(make_context(policy_text=ON + "  require_linked_issue: true\n  close_without_issue: true\n"), 7)
    assert fake_github.closed == [7]
    assert any("Closing this PR" in c["body"] for c in fake_github.issue_comments[7])
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_a_pr_without_a_required_section_is_labelled_told_which_and_never_closed(fake_github, make_context, logs):
    body = "Adds a thing that the issue asked for, with tests.\n\n## AI disclosure\n<!-- Which tools? -->\n"
    fake_github.add_pull(7, diff=DIFF.replace(SQL_LINE, "cur = 1"), body=body, linked_issues=[3])
    ctx = make_context(policy_text=ON + "  require_linked_issue: true\n  close_without_issue: true\n  require_sections: [AI disclosure]\n"
                                        "  contributor_note: Stuck? Ask in the chat.\n", model=None)
    review_pull(ctx, 7)
    reason = "The description doesn't have every section this project asks for: fill in `AI disclosure`."
    assert fake_github.labels_on(7) == ["triage: needs work"] and fake_github.closed == []
    said = fake_github.summary_comments(7)[0]["body"]
    assert f"**Triage:** `triage: needs work`\n- {reason}\n" in said and "\n\n**From the maintainers:** Stuck? Ask in the chat.\n\n" in said
    assert reason in update_queue(ctx, post=False)
    fake_github.pulls[7]["body"] = body + "None used.\n"
    review_pull(ctx, 7, full=True)
    assert "triage: needs work" not in fake_github.labels_on(7) and not re.search("AI disclosure|From the maintainers", fake_github.summary_comments(7)[0]["body"])
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_the_queue_issue_is_updated_in_place(fake_github, make_context, logs):
    fake_github.add_pull(7, diff=DIFF)
    ctx = make_context(policy_text=ON)
    review_pull(ctx, 7)
    update_queue(ctx, post=True)
    fake_github.add_pull(8, diff=DIFF, title="Second")
    review_pull(ctx, 8)
    update_queue(ctx, post=True)
    assert [i["title"] for i in fake_github.issues] == [TITLE]
    assert "#8 Second" in fake_github.issues[0]["body"] and fake_github.requests_to("PATCH", r"/issues/\d+$")
    assert_contract(fake_github, number=8, head=head_of(8), logs=logs)


def test_the_queue_issue_is_found_in_one_request_among_many_newer_issues(fake_github, make_context):
    ctx = make_context(model=None)
    update_queue(ctx, post=True)
    for n in range(2000, 2300):
        fake_github.issues.append({"number": n, "title": f"Issue {n}", "body": "", "state": "open", "user": {"login": "erin"}})
        fake_github.opened.append(("issue", n))
    fake_github.requests.clear()
    update_queue(ctx, post=True)
    assert len(fake_github.requests_to("GET", r"/issues$")) == 1 and len(fake_github.requests_to("PATCH", r"/issues/\d+$")) == 1


def test_a_queue_issue_by_someone_else_is_not_edited(fake_github, make_context):
    fake_github.issues.append({"number": 50, "title": TITLE, "body": "mine", "state": "open", "user": {"login": "mallory"}})
    update_queue(make_context(model=None), post=True)
    assert len(fake_github.issues) == 2 and fake_github.issues[0]["body"] == "mine"


# ── PRs written by coding agents (triage.agent_prs) ──────────────────────

AGENT_LABEL = ON + "  agent_prs:\n    label: true\n"
COPILOT_COMMIT = {"sha": HEAD, "commit": {"message": "Keep the row", "author": {"name": "copilot-swe-agent[bot]",
                                                                              "email": "198982749+Copilot@users.noreply.github.com"}}}


def test_a_coding_agents_pr_gets_the_label_and_the_line_and_costs_one_request(fake_github, make_context, fake_model, logs):
    fake_github.add_pull(7, diff=DIFF, author="Copilot")
    fake_github.pr_commits[7] = [COPILOT_COMMIT]
    fake_model.queue(Response.ok(json_reply([])))
    review_pull(make_context(policy_text=AGENT_LABEL), 7)
    assert "triage: agent-written" in fake_github.labels_on(7) and "triage: agent-written" in fake_github.labels
    body = fake_github.summary_comments(7)[0]["body"]
    assert ("**Likely written by a coding agent:** the author is `Copilot` (GitHub Copilot); its commit is by or co-authored by "
            "GitHub Copilot.") in body
    assert len(fake_github.requests_to("GET", r"/pulls/7/commits$")) == 1
    assert "Likely written by a coding agent" in fake_github.check_runs_for(HEAD)[-1]["output"]["summary"]
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)


def test_with_the_agent_keys_off_the_commits_arent_read(fake_github, make_context, fake_model, logs):
    fake_github.add_pull(7, diff=DIFF, author="Copilot")
    fake_github.pr_commits[7] = [COPILOT_COMMIT]
    fake_model.queue(Response.ok(json_reply([])))
    review_pull(make_context(policy_text=ON), 7)
    assert fake_github.requests_to("GET", r"/pulls/7/commits$") == []
    assert "triage: agent-written" not in fake_github.labels_on(7) and "coding agent" not in fake_github.summary_comments(7)[0]["body"]
