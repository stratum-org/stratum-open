"""GitHub's merge queue: a queued PR's commit gets Stratum's result for that PR, from the Action and from the App."""

from __future__ import annotations

import json

import pytest

from stratum_open import merge_queue
from stratum_open.github.api import GitHubError

from conftest import DIFF, SQL_LINE, head_of
from contract import run_stratum
from fake_model import Response, finding, json_reply
from test_cli_process import action_env, pr_payload
from test_h_app import _review_through_the_app, call, wait_for

HEAD, QUEUED = head_of(7), "c" * 40


def reported(fake, sha=QUEUED):
    """The one check on the queued commit: its conclusion, title and text."""
    [run] = fake.check_runs_for(sha)
    assert run["name"] == "Stratum" and run["status"] == "completed"
    return run["conclusion"], run["output"]["title"], run["output"]["summary"]


def results(gh, *conclusions, head=HEAD):
    """Stratum's check runs on the PR's newest commit, oldest first; None is one still in progress."""
    return [gh.check_run(head, "Stratum", c, f"found: {c}", "", "", []) if c else gh.start_check_run(head, "Stratum", "Model: still running.", "")
            for c in conclusions]


@pytest.mark.parametrize("severity, conclusion, title", [("critical", "failure", "1 critical, 1 high"), ("medium", "neutral", "1 high, 1 medium"),
                                                         (None, "success", "No findings")])
def test_the_action_reports_a_queued_prs_own_result(fake_github, fake_model, tmp_path, severity, conclusion, title):
    fake_github.add_pull(7, diff=DIFF if severity else DIFF.replace(SQL_LINE, "cur = 1"))
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5, severity=severity)] if severity else [])))
    run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, pr_payload()))
    [own], comments, calls = fake_github.check_runs_for(HEAD), json.dumps(fake_github.issue_comments), len(fake_model.calls)
    assert (own["conclusion"], own["output"]["title"]) == (conclusion, title)
    result = run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, fake_github.merge_group(7), "merge_group"))
    assert result.returncode == 0 and f"Merge queue: reported the pull request's result ({conclusion})." in result.stdout, result.stdout + result.stderr
    got, said, text = reported(fake_github)
    assert (got, said) == (conclusion, f"#7: {title}")
    assert f"[Stratum's check]({own['html_url']}) on #7's newest commit, {HEAD}." in text
    # No model, no second review, and nothing on the PR.
    assert len(fake_model.calls) == calls and json.dumps(fake_github.issue_comments) == comments and len(fake_github.check_runs_for(HEAD)) == 1


def test_a_finding_a_maintainer_ignored_doesnt_fail_the_pr_in_the_queue(fake_github, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.permissions["mona"] = "write"
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5, severity="critical")])))
    run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, pr_payload()))
    comment = {"action": "created", "repository": {"default_branch": "main", "full_name": fake_github.repo}, "issue": {"number": 7, "pull_request": {}},
               "comment": {"id": 1, "body": "/stratum ignore model:unknown-id", "user": {"login": "mona", "type": "User"}}}
    run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, comment, "issue_comment"))
    assert [run["conclusion"] for run in fake_github.check_runs_for(HEAD)] == ["failure", "neutral"]  # GitHub lets it into the queue now
    run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, fake_github.merge_group(7), "merge_group"))
    assert reported(fake_github)[:2] == ("neutral", "#7: 1 high")


@pytest.mark.parametrize("runs, conclusion, title", [
    (["success"], "success", "#7: found: success"), (["neutral"], "neutral", "#7: found: neutral"),
    # The newest one is the PR's result: a neutral one after a failure is what's left once a maintainer ignored a finding.
    (["success", "failure"], "failure", "#7: found: failure"), (["failure", "neutral"], "neutral", "#7: found: neutral"),
    (["failure", "success"], "success", "#7: found: success"), (["neutral", "failure", "neutral"], "neutral", "#7: found: neutral"),
    # A review that isn't done doesn't hold up the queue, and may still find something.
    ([None], "failure", "#7: not reviewed yet"), (["success", None], "failure", "#7: not reviewed yet"), (["failure", None], "failure", "#7: not reviewed yet"),
    ([], "neutral", "#7: no result"),
])
def test_what_the_queued_commit_gets(fake_github, gh, runs, conclusion, title):
    fake_github.add_pull(7, diff=DIFF)
    results(gh, "failure", head="b" * 40)  # an older commit's says nothing of the newest
    results(gh, *runs)
    assert merge_queue.report_queued(gh, fake_github.merge_group(7), "main") == conclusion
    assert reported(fake_github)[:2] == (conclusion, title)


def test_only_a_run_stratum_made_counts(fake_github, gh):
    """Another App's run and a workflow's job can have the check's name too. GitHub makes a job's run as the Action's own App."""
    fake_github.add_pull(7, diff=DIFF)
    [own] = results(gh, "failure")
    job = {**own, "id": own["id"] + 1, "conclusion": "success", "html_url": "https://github.com/acme/widget/actions/runs/12/job/34"}
    other = {**own, "id": own["id"] + 2, "conclusion": "success", "app": {"slug": "someone-elses"}, "check_suite": {"id": 3}}
    fake_github.ci_runs[HEAD] = [job, other]
    assert merge_queue.report_queued(gh, fake_github.merge_group(7), "main") == "failure"
    # Not "not reviewed yet": the job's run is in the same suite, and GitHub lists only the newest there unless it's asked for all.
    assert reported(fake_github)[1] == "#7: found: failure"
    fake_github.check_runs.remove(own)  # Stratum's review isn't done, and theirs may be why GitHub queued the PR
    assert merge_queue.report_queued(gh, fake_github.merge_group(7, sha="e" * 40), "main") == "failure"
    assert reported(fake_github, "e" * 40)[1] == "#7: not reviewed yet"


@pytest.mark.parametrize("base, branch, number", [
    ("main", "main/pr-7-0123abc", 7), ("release/1.x", "release/1.x/pr-7-0123abc", 7),
    ("main/pr-8-abc", "main/pr-8-abc/pr-7-0123abc", 7),  # a base branch named like a queued one
    ("main", "release/pr-7-0123abc", None), ("main", "main/pr-8-abc/pr-7-0123abc", None), ("main", "main/pr-7-fix", None), ("m.in", "main/pr-7-0123abc", None),
])
def test_the_pr_is_read_from_the_branch_github_names(fake_github, gh, base, branch, number):
    fake_github.add_pull(7, diff=DIFF, title="Merge pull request #8 from someone/pr-8-abc")
    results(gh, "success")
    payload = fake_github.merge_group(7)
    payload["merge_group"].update(base_ref=f"refs/heads/{base}", head_ref=f"refs/heads/gh-readonly-queue/{branch}")
    assert merge_queue.queued_pull(payload["merge_group"]) == number
    assert merge_queue.report_queued(gh, payload, "main") == ("success" if number else "failure")
    assert reported(fake_github)[1] == ("#7: found: success" if number else "No pull request found")


def test_each_queued_pr_answers_for_itself(fake_github, gh):
    """The commit of a PR also holds the PRs ahead of it. Each has a commit and a check of its own."""
    fake_github.add_pull(7, diff=DIFF)
    fake_github.add_pull(8, diff=DIFF)
    results(gh, "failure")
    results(gh, "success", head=head_of(8))
    ahead, behind = fake_github.merge_group(7), fake_github.merge_group(8, sha="e" * 40)
    behind["merge_group"].update(base_sha=QUEUED, head_ref=f"refs/heads/gh-readonly-queue/main/pr-8-{QUEUED}")
    assert [merge_queue.report_queued(gh, group, "main") for group in (ahead, behind)] == ["failure", "success"]


def test_the_check_has_the_policys_name(fake_github, gh):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.set_policy("review:\n  check_name: Review\n")
    results(gh, "success")  # from before it was renamed
    gh.check_run(HEAD, "Review", "failure", "1 critical", "", "", [])
    assert merge_queue.report_queued(gh, fake_github.merge_group(7), "main") == "failure"
    [run] = fake_github.check_runs_for(QUEUED)
    assert (run["name"], run["output"]["title"]) == ("Review", "#7: 1 critical")


@pytest.mark.parametrize("path", [r"/contents/", r"/pulls/7$", r"/commits/.*/check-runs$"])
def test_a_result_that_cant_be_read_is_a_failure_and_never_a_pass(fake_github, gh, fake_model, tmp_path, path):
    fake_github.add_pull(7, diff=DIFF)
    results(gh, "success")
    fake_github.fail("GET", path, 403, times=0)
    with pytest.raises(GitHubError):
        merge_queue.report_queued(gh, fake_github.merge_group(7), "main")
    conclusion, title, text = reported(fake_github)  # the run it started, completed: none is left waiting
    assert (conclusion, title) == ("failure", "Stratum couldn't report the pull request's result")
    assert "GitHub answered 403" in text and "add the pull request to the merge queue again" in text
    result = run_stratum(["action"], env=action_env(fake_github, fake_model, tmp_path, fake_github.merge_group(7, sha="e" * 40), "merge_group"))
    assert result.returncode == 1 and result.stdout.count("::error::Stratum couldn't finish: GitHub answered 403") == 1 and "Traceback" not in result.stderr
    assert reported(fake_github, "e" * 40)[0] == "failure"


def test_a_result_github_doesnt_take_leaves_no_check_waiting(fake_github, gh):
    fake_github.add_pull(7, diff=DIFF)
    results(gh, "success")
    fake_github.fail("PATCH", r"/check-runs/", 500)  # not tried again, since GitHub may have applied it
    with pytest.raises(GitHubError):
        merge_queue.report_queued(gh, fake_github.merge_group(7), "main")
    assert reported(fake_github)[0] == "failure"


def test_the_app_reports_a_queued_prs_own_result(fake_github, fake_model, tmp_path, monkeypatch):
    fake_github.add_pull(7, diff=DIFF)
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5, severity="critical")])))
    logs: list[str] = []
    server = _review_through_the_app(fake_github, fake_model, tmp_path, monkeypatch, logs)
    monkeypatch.setattr(server, "checkout", lambda *args: pytest.fail("cloned the repo"))
    calls, comments = len(fake_model.calls), json.dumps(fake_github.issue_comments)
    payload = fake_github.merge_group(7)
    assert call(server, json.dumps(payload).encode(), event="merge_group", delivery="d-2") == ("202 Accepted", {"queued": True})
    wait_for(lambda: any(job["event"] == "merge_group" for job in server.storage.export("acme/widget")["jobs"]))
    assert reported(fake_github)[:2] == ("failure", "#7: 1 critical, 1 high")
    job = server.storage.export("acme/widget")["jobs"][-1]
    assert (job["pr"], job["event"], job["outcome"]) == (7, "merge_group", "failure")
    assert len(fake_model.calls) == calls and json.dumps(fake_github.issue_comments) == comments and logs == []

