import pytest
import requests

from stratum_open.findings import Finding
from stratum_open.github import publish
from stratum_open.github.api import WRITE, GitHub, GitHubError, _login, ci_passed
from stratum_open.platform import CI


def test_graphql_bot_logins_match_rest_ones_only_for_real_bots():
    assert _login({"login": "github-actions", "__typename": "Bot"}) == "github-actions[bot]"
    assert _login({"login": "stratum-open", "__typename": "User"}) == "stratum-open"  # a person, not the App
    assert _login(None) == ""


def test_same_issue_pulls_keeps_this_repositorys_other_open_prs(monkeypatch):
    gh = GitHub("token", "Acme/Widget")
    here, there = {"nameWithOwner": "acme/widget"}, {"nameWithOwner": "acme/other"}
    issues = [
        {"number": 132, "repository": here, "closedByPullRequestsReferences": {"nodes": [
            {"number": 7, "state": "OPEN", "repository": here}, {"number": 253, "state": "OPEN", "repository": here},
            {"number": 165, "state": "OPEN", "repository": here}, {"number": 165, "state": "OPEN", "repository": here},
            {"number": 170, "state": "MERGED", "repository": here}, {"number": 9, "state": "OPEN", "repository": there}]}},
        {"number": 140, "repository": here, "closedByPullRequestsReferences": {"nodes": [{"number": 7, "state": "OPEN", "repository": here}]}},
        {"number": 132, "repository": there, "closedByPullRequestsReferences": {"nodes": [{"number": 1, "state": "OPEN", "repository": here}]}},
        {"number": None, "repository": here}, "not a node",
    ]
    asked = []
    monkeypatch.setattr(gh, "graphql", lambda query, **variables: asked.append(variables) or {
        "repository": {"pullRequest": {"closingIssuesReferences": {"nodes": issues}}}})
    # This PR (7) is left out; so is a merged one, an issue no other PR closes, and anything in another repository.
    assert gh.same_issue_pulls(7) == {132: ["#165", "#253"]}
    assert asked == [{"owner": "Acme", "name": "Widget", "number": 7}]


def test_the_queue_leaves_out_an_issue_a_pr_closes_in_another_repository(monkeypatch):
    gh = GitHub("t", "Acme/Widget")
    here, there = {"nameWithOwner": "acme/widget"}, {"nameWithOwner": "acme/other"}
    closes = {"nodes": [{"number": 12, "repository": there}, {"number": 13, "repository": here}, None]}
    asked = []

    def graphql(query, **variables):
        asked.append(query)
        if "pullRequests(" in query:
            return {"repository": {"pullRequests": {"nodes": [{"number": 7, "closingIssuesReferences": closes}]}}}
        return {"repository": {"pullRequest": {"closingIssuesReferences": closes}}}

    monkeypatch.setattr(gh, "graphql", graphql)
    [pull] = gh.open_pulls_with_comments(100)
    assert pull["linked_issues"] == [13]  # there, #12 is another issue than #12 here
    assert "closingIssuesReferences(first:10){nodes{number stateReason closedAt repository{nameWithOwner}}}" in asked[0]
    assert gh.linked_issues(7) == ["acme/other#12", 13]  # triage asks whether the PR links an issue, wherever it is, and names it
    assert "closingIssuesReferences(first:10){nodes{number repository{nameWithOwner}}}" in asked[1]


def test_an_issue_the_token_cant_read_costs_neither_the_queue_nor_the_pr(monkeypatch):
    gh = GitHub("t", "acme/widget")
    path = ["repository", "pullRequests", "nodes", 0, "closingIssuesReferences", "nodes", 0]
    unread = {"nodes": [None]}
    answer = {"data": {"repository": {"pullRequests": {"nodes": [{"number": 7, "closingIssuesReferences": unread}]},
                                      "pullRequest": {"closingIssuesReferences": unread}}},
              "errors": [{"message": "Resource not accessible", "path": path}]}
    monkeypatch.setattr(gh, "request", lambda *args, **kwargs: answer)
    assert [(p["number"], p["linked_issues"]) for p in gh.open_pulls_with_comments(100)] == [(7, [])]
    answer["errors"].append({"message": "Something else", "path": path[:3]})
    with pytest.raises(GitHubError):
        gh.open_pulls_with_comments(100)
    del answer["errors"]
    with pytest.raises(GitHubError):  # [] would say it links no issue, and `close_without_issue` closes a PR for that
        gh.linked_issues(7)


def test_reviews_the_token_cant_read_cost_the_queue_only_their_phrase(monkeypatch):
    gh = GitHub("t", "acme/widget")
    node = {"number": 7, "headRefOid": "a" * 40, "mergeable": "MERGEABLE", "reviewThreads": None, "latestOpinionatedReviews": {"nodes": [None]}}
    path = ["repository", "pullRequests", "nodes", 0]
    answer = {"data": {"repository": {"pullRequests": {"nodes": [node]}}},
              "errors": [{"message": "Resource not accessible", "path": [*path, "reviewThreads"]},
                         {"message": "Resource not accessible", "path": [*path, "latestOpinionatedReviews", "nodes", 0]}]}
    monkeypatch.setattr(gh, "request", lambda *args, **kwargs: answer)
    [pull] = gh.open_pulls_with_comments(100)
    assert (pull["reviews"], pull["open_threads"], pull["mergeable"]) == (None, None, "MERGEABLE")


def rollup(contexts, suites=(), *, more=(False, False)):
    """GraphQL's `statusCheckRollup` of a commit."""
    return {"contexts": {"pageInfo": {"hasNextPage": more[0]}, "nodes": list(contexts)},
            "commit": {"checkSuites": {"pageInfo": {"hasNextPage": more[1]}, "nodes": list(suites)}}}


PASSED = {"databaseId": 1, "name": "tests", "conclusion": "SUCCESS", "startedAt": "2026-01-01T10:00:00Z",
          "detailsUrl": "https://github.com/acme/widget/actions/runs/5/job/6", "checkSuite": {"databaseId": 5, "app": {"slug": "github-actions"}}}


@pytest.mark.parametrize("passed, checks", [
    (True, rollup([PASSED])),
    (True, rollup([PASSED], [{"databaseId": 9, "conclusion": None, "createdAt": "2026-01-01T09:00:00Z", "workflowRun": None}])),  # an App with nothing to say
    # A workflow that waits for approval has no check run, and without `actions: read` its run can't be read.
    (False, rollup([PASSED], [{"databaseId": 9, "conclusion": "ACTION_REQUIRED", "createdAt": "2026-01-01T09:00:00Z", "workflowRun": None}])),
    (False, rollup([PASSED], more=(True, False))), (False, rollup([PASSED], more=(False, True))),  # over 100
    (False, rollup([PASSED, None])), (False, rollup([PASSED], [None])),
    (False, {**rollup([PASSED]), "commit": None}), (False, {**rollup([PASSED]), "contexts": None}), (False, None),
])
def test_ci_that_cant_be_read_in_full_hasnt_passed_and_doesnt_cost_the_queue(monkeypatch, passed, checks):
    gh = GitHub("t", "acme/widget")
    node = {"number": 7, "headRefOid": "a" * 40, "statusCheckRollup": checks}
    path = ["repository", "pullRequests", "nodes", 0, "statusCheckRollup", "contexts", "nodes", 1]
    answer = {"data": {"repository": {"pullRequests": {"nodes": [node]}}}, "errors": [{"message": "Resource not accessible", "path": path}]}
    monkeypatch.setattr(gh, "request", lambda *args, **kwargs: answer)
    [pull] = gh.open_pulls_with_comments(100)
    assert pull["head"] == "a" * 40 and ci_passed(pull["checks"], ignore=set()) is passed


def test_a_server_that_lacks_a_field_doesnt_empty_the_queue(monkeypatch):
    gh = GitHub("t", "acme/widget")
    path = ["query", "repository", "pullRequests", "nodes", "statusCheckRollup", "commit", "checkSuites", "nodes", "workflowRun", "event"]
    answer = {"errors": [{"message": "Field 'event' doesn't exist on type 'WorkflowRun'", "path": path}]}  # as GitHub words it, with no "data"
    monkeypatch.setattr(gh, "request", lambda *args, **kwargs: answer)
    with pytest.raises(GitHubError, match="doesn't exist"):  # [] would say that no PR is open
        gh.open_pulls_with_comments(100)


def test_a_pr_isnt_done_when_an_issue_it_closes_cant_be_read(monkeypatch):
    gh = GitHub("t", "acme/widget")
    done = {"number": 3, "stateReason": "COMPLETED", "closedAt": "2026-02-01T00:00:00Z", "repository": {"nameWithOwner": "acme/widget"}}
    nodes = [{"number": n, "createdAt": "2026-01-01T00:00:00Z", "closingIssuesReferences": {"nodes": closes}}
             for n, closes in ((7, [done]), (8, [done, None]), (9, []))]
    monkeypatch.setattr(gh, "graphql", lambda query, **variables: {"repository": {"pullRequests": {"nodes": nodes}}})
    assert [(p["number"], p["done"]) for p in gh.open_pulls_with_comments(100)] == [(7, True), (8, False), (9, False)]


@pytest.mark.parametrize("base, role, writes", [
    ("admin", "admin", True), ("write", "maintain", True), ("write", "write", True), ("read", "triage", False), ("read", "read", False), ("none", "none", False),
    ("write", "release-manager", True),  # a custom role that inherits Write or Maintain
    ("read", "issue-helper", False), ("read", "maintain", False),  # one that inherits Read, whatever it's called
])
def test_write_access_follows_the_base_role_github_reports(monkeypatch, base, role, writes):
    # "Get repository permissions for a user": `permission` is admin, write, read or none; `role_name` is the assigned role's own name.
    gh = GitHub("t", "acme/widget")
    monkeypatch.setattr(gh, "request", lambda method, url, **kw: {"permission": base, "role_name": role, "user": {"login": "mona", "role_name": role}})
    assert (gh.permission("mona") in WRITE) == writes


@pytest.mark.parametrize("status, body", [(404, b'{"message": "Not Found"}'), (200, b"{}"), (200, b'{"permission": null, "role_name": "admin"}')])
def test_no_permission_in_githubs_answer_is_no_access(monkeypatch, status, body):
    gh = GitHub("t", "acme/widget")
    response = requests.Response()
    response.status_code, response._content = status, body
    monkeypatch.setattr(gh, "_send", lambda *args, **kwargs: response)
    assert gh.permission("ghost") == "none"


def test_a_label_with_a_slash_stays_one_path_segment(monkeypatch):
    gh = GitHub("t", "acme/widget")
    urls = []
    monkeypatch.setattr(gh, "request", lambda method, url, **kw: urls.append(url))
    gh.remove_label(7, "triage/needs work")
    gh.ensure_label("triage/ready", "ffffff", "")
    assert urls[0].endswith("/issues/7/labels/triage%2Fneeds%20work")
    assert urls[1].endswith("/labels/triage%2Fready")


def test_review_threads_carry_rest_style_logins(monkeypatch):
    gh = GitHub("t", "acme/widget")
    page = {"repository": {"pullRequest": {"reviewThreads": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"id": "T1", "isResolved": False, "path": "a.py", "comments": {"nodes": [
            {"databaseId": 5, "body": "**High · bug:** x\n\n<!-- stratum:finding 0123456789ab model:x -->", "author": {"login": "github-actions", "__typename": "Bot"}},
        ]}}],
    }}}}
    monkeypatch.setattr(gh, "graphql", lambda query, **variables: page)
    [thread] = gh.review_threads(4)
    assert thread["comments"][0]["author"] == "github-actions[bot]"

    from stratum_open.github.publish import thread_fingerprint

    assert thread_fingerprint(thread, "github-actions[bot]") == "0123456789ab"


def test_file_text_leaves_out_a_file_over_max_bytes_without_downloading_it(monkeypatch):
    import base64

    gh = GitHub("t", "acme/widget")
    small = {"type": "file", "size": 6, "encoding": "base64", "content": base64.b64encode(b"x = 1\n").decode()}
    # GitHub sends a file over 1 MB with no content, only its size and where to download it.
    big = {"type": "file", "size": 2_000_000, "encoding": "none", "content": "", "download_url": "https://raw.example/big.py"}
    monkeypatch.setattr(gh, "request", lambda method, url, **kw: big if url.endswith("big.py") else small)
    downloads = []
    monkeypatch.setattr(gh.session, "get", lambda url, **kw: downloads.append(url))
    assert gh.file_text("app/big.py", "a" * 40, max_bytes=1_000_000) is None
    assert downloads == []
    assert gh.file_text("app/small.py", "a" * 40, max_bytes=1_000_000) == "x = 1\n"
    assert gh.file_text("app/small.py", "a" * 40, max_bytes=5) is None
    assert gh.file_text("app/small.py", "a" * 40) == "x = 1\n"


def test_a_too_big_diff_keeps_a_move_as_a_move(monkeypatch):
    from stratum_open.diff import parse_diff
    from stratum_open.github.api import GitHubError

    gh = GitHub("t", "acme/widget")

    def refuse(*args, **kwargs):
        raise GitHubError(406, "diff too large")

    monkeypatch.setattr(gh, "request", refuse)
    monkeypatch.setattr(gh, "paginate", lambda path, **params: iter([
        {"filename": ".github/workflows/ci.yml", "previous_filename": "docs/ci.yml", "status": "renamed", "changes": 0},
        {"filename": "app/logo.png", "previous_filename": "logo.png", "status": "renamed", "changes": 2},  # edited, no patch
    ]))
    move, edited = parse_diff(gh.pull_diff(7))
    assert (move.status, move.old_path, move.path, move.binary) == ("renamed", "docs/ci.yml", ".github/workflows/ci.yml", False)
    assert edited.binary


@pytest.mark.parametrize("status", ["added", "removed", "modified", "renamed"])
def test_a_too_big_diff_keeps_a_name_that_holds_a_newline(monkeypatch, status):
    from stratum_open.diff import parse_diff

    name = ".github/workflows/a\n+++ b/docs/x.yml"
    gh = GitHub("t", "acme/widget")

    def refuse(*args, **kwargs):
        raise GitHubError(406, "diff too large")

    monkeypatch.setattr(gh, "request", refuse)
    monkeypatch.setattr(gh, "paginate", lambda path, **params: iter([
        {"filename": name, "previous_filename": name, "status": status, "changes": 2, "patch": "@@ -1 +1 @@\n-a\n+b"},
        {"filename": name, "previous_filename": name, "status": status, "changes": 0},
    ]))
    assert [file.path for file in parse_diff(gh.pull_diff(7))] == [name, name]


def test_ci_is_read_as_it_stood_at_a_time(monkeypatch):
    gh = GitHub("t", "acme/widget")
    closed = "2026-03-02T10:00:00Z"
    asked = []
    found = {"check-runs": [], "statuses": [], "runs": []}

    def paginate(path, **params):
        asked.append((path.rsplit("/", 1)[1], params))
        return iter(found[path.rsplit("/", 1)[1]])

    def run(name, started, completed, conclusion, suite=1):
        return {"name": name, "check_suite": {"id": suite}, "status": "completed", "conclusion": conclusion,
                "started_at": f"2026-03-02T{started}:00Z", "completed_at": f"2026-03-02T{completed}:00Z"}

    def ci():
        return gh.ci_state_at("a" * 40, closed, ignore={"Stratum"})

    monkeypatch.setattr(gh, "paginate", paginate)
    assert ci() == CI.NONE  # no CI by then
    found["check-runs"] = [run("test", "09:00", "09:05", "failure"), run("test", "09:10", "09:15", "success")]
    assert ci() == CI.PASSED  # run again before the PR closed: the second run is the one that stood
    assert asked[-3] == ("check-runs", {"filter": "all"})  # GitHub's default hides the earlier runs
    found["check-runs"].append(run("test", "11:00", "11:05", "failure"))
    assert ci() == CI.PASSED  # run again after it closed: not what was known then
    found["check-runs"].append(run("test", "09:00", "09:05", "failure", suite=2))
    assert ci() == CI.FAILED  # another workflow's job of the same name is its own check
    found["check-runs"] = [run("test", "09:00", "09:05", "success"), run("docs", "09:50", "10:20", "failure")]
    assert ci() == CI.PENDING  # still running when the PR closed, however it ended
    found["check-runs"] = [run("test", "09:00", "09:05", "success"), run("Stratum", "09:00", "09:05", "failure")]
    assert ci() == CI.PASSED  # Stratum's own check isn't CI
    found["statuses"] = [  # newest first, as GitHub lists them
        {"context": "docs", "state": "error", "created_at": "2026-03-02T10:30:00Z"},
        {"context": "docs", "state": "success", "created_at": "2026-03-02T09:30:00Z"},
        {"context": "docs", "state": "pending", "created_at": "2026-03-02T09:00:00Z"},
    ]
    assert ci() == CI.PASSED  # each context's last status by then
    found["statuses"][1]["state"] = "failure"
    assert ci() == CI.FAILED


def workflow_run(name, conclusion, created="09:00", *, workflow=None, run_id=1, event="pull_request", attempt=1, started=None):
    return {"id": run_id, "workflow_id": workflow or name, "name": name, "event": event, "status": "completed", "conclusion": conclusion,
            "run_attempt": attempt, "created_at": f"2026-03-02T{created}:00Z", "run_started_at": f"2026-03-02T{started or created}:00Z"}


def check_run(name, conclusion="success", status="completed", started="09:00", completed="09:01"):
    return {"name": name, "check_suite": {"id": 1}, "status": status, "conclusion": conclusion,
            "started_at": f"2026-03-02T{started}:00Z", "completed_at": f"2026-03-02T{completed}:00Z"}


def ci_reader(monkeypatch, found, attempts=None):
    """A client whose reads answer from `found` (check runs, workflow runs and statuses, by the path's last part) and
    `attempts` ((run id, attempt) -> that attempt). `logged` holds its log lines."""
    logged = []
    gh = GitHub("t", "acme/widget", log=logged.append)
    asked = []

    def paginate(path, **params):
        asked.append((path.rsplit("/", 1)[1], params))
        value = found[path.rsplit("/", 1)[1]]
        if isinstance(value, Exception):
            raise value
        return iter([v for v in value if params.get("event") in (None, v.get("event"))])

    def get(path, **params):
        asked.append((path, params))
        if "/attempts/" in path:
            run_id, attempt = path.split("/actions/runs/")[1].split("/attempts/")
            return (attempts or {})[int(run_id), int(attempt)]
        return {"state": "pending", "statuses": found["statuses"]}  # what GitHub says when there are none, as here

    monkeypatch.setattr(gh, "paginate", paginate)
    monkeypatch.setattr(gh, "get", get)
    return gh, asked, logged


def test_ci_held_for_a_maintainers_approval_is_its_own_state(monkeypatch):
    # A first-time contributor's fork PR (#162): `tests` waits for approval and made no check runs; the CLA check ran.
    found = {"check-runs": [check_run("cla"), check_run("Stratum")], "statuses": [], "runs": [workflow_run("tests", "action_required")]}
    gh, asked, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.HELD
    # Stratum's own workflow runs on pull_request_target, which GitHub never holds: the event leaves it out.
    assert ("runs", {"head_sha": "a" * 40, "event": "pull_request"}) in asked
    found["check-runs"].append(check_run("lint", "failure"))
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.FAILED  # a check that ran and failed still counts first
    found["check-runs"].pop()
    found["check-runs"].append(check_run("lint", None, "in_progress"))
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.HELD  # held for approval beats still running
    found["check-runs"] = []
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.HELD  # nothing else ran at all: held, not "no CI"


def test_a_failed_check_needs_no_workflow_runs(monkeypatch):
    # A failure is known from the checks: the workflow runs aren't read, so a 5xx there can't lose it.
    found = {"check-runs": [check_run("lint", "failure")], "statuses": [], "runs": GitHubError(502, "Bad gateway")}
    gh, asked, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore=set()) == CI.FAILED
    assert gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore=set()) == CI.FAILED
    assert not [path for path, _ in asked if path == "runs" or "/actions/" in path]


def test_a_run_that_a_newer_one_cancelled_isnt_a_failure(monkeypatch):
    # Opened, then labelled, with `cancel-in-progress`: two runs of one workflow on the commit, each its own check suite.
    first = check_run("tests", "cancelled", started="09:00", completed="09:01")
    found = {"check-runs": [], "statuses": [], "runs": []}
    gh, _, _ = ci_reader(monkeypatch, found)

    def ci(*runs, at="2026-03-02T10:00:00Z"):
        found["check-runs"] = [{**run, "check_suite": {"id": n}} for n, run in enumerate(runs)]
        now, then = gh.ci_state("a" * 40, ignore=set()), gh.ci_state_at("a" * 40, at, ignore=set())
        assert now == then
        return now

    second = check_run("tests", started="09:01", completed="09:06")
    assert ci(first, second) == ci(second, first) == CI.PASSED
    assert ci(first, {**second, "started_at": first["started_at"]}) == CI.PASSED  # both began in the same second
    assert ci(first, {**second, "conclusion": "failure"}) == CI.FAILED
    assert ci(first, {**second, "status": "in_progress", "conclusion": None}) == CI.PENDING
    assert ci(first, {**second, "status": "queued", "conclusion": None, "started_at": None}) == CI.PENDING
    # A label that starts the workflow again can cancel the first run and skip every job: nothing failed.
    assert ci(first, {**second, "conclusion": "skipped"}) == CI.NONE
    # With no later run of the same job, a cancelled one still counts.
    assert ci(first) == ci(first, check_run("lint", started="09:01")) == CI.FAILED
    assert ci(check_run("tests", started="08:00", completed="08:05"), first) == CI.FAILED
    assert ci(first, {**first, "started_at": "2026-03-02T09:02:00Z", "completed_at": "2026-03-02T09:03:00Z"}) == CI.FAILED


def test_another_workflows_job_of_the_same_name_doesnt_replace_a_cancelled_one(monkeypatch):
    # ci.yml's `build` was stopped part-way; docs.yml has a `build` too, and it passed.
    stopped = {**check_run("build", "cancelled", started="09:00", completed="09:30"), "check_suite": {"id": 1}}
    docs = {**check_run("build", started="09:00", completed="09:02"), "check_suite": {"id": 2}}
    again = {**check_run("build", started="09:30", completed="09:40"), "check_suite": {"id": 3}}
    ran = [{**workflow_run(name, "success", run_id=suite), "check_suite_id": suite} for suite, name in ((1, "ci"), (2, "docs"), (3, "ci"))]
    found = {"check-runs": [], "statuses": [], "runs": ran}
    gh, asked, _ = ci_reader(monkeypatch, found)

    def ci(*runs):
        found["check-runs"] = list(runs)
        now, then = gh.ci_state("a" * 40, ignore=set()), gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore=set())
        assert now == then
        return now

    assert ci(stopped, docs) == ci(stopped, {**docs, "started_at": "2026-03-02T09:01:00Z"}) == CI.FAILED
    assert ci(stopped, docs, again) == ci(stopped, again) == CI.PASSED  # its own workflow did run again
    del asked[:]
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED
    assert [path for path, _ in asked].count("runs") == 1  # the list that's read for a held workflow anyway
    # Where a run's workflow isn't known, as on `push` or without `actions: read`, the name decides.
    for runs in (ran[:1], ran[1:2], [], GitHubError(403, "Resource not accessible by integration")):
        found["runs"] = runs
        assert ci(stopped, docs) == CI.PASSED


def test_a_failed_run_stops_counting_once_its_workflow_ran_the_job_again(monkeypatch):
    # The PR was closed and reopened: ci.yml ran again on the same commit, in a check suite of its own.
    failed = {**check_run("tests", "failure", started="09:00", completed="09:05"), "check_suite": {"id": 1}}
    again = {**check_run("tests", started="09:30", completed="09:35"), "check_suite": {"id": 2}}
    ran = [{**workflow_run(name, "success", run_id=suite), "check_suite_id": suite} for suite, name in ((1, "ci"), (2, "ci"), (3, "docs"))]
    found = {"check-runs": [], "statuses": [], "runs": ran}
    gh, asked, _ = ci_reader(monkeypatch, found)

    def ci(*runs):
        found["check-runs"] = list(runs)
        now, then = gh.ci_state("a" * 40, ignore=set()), gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore=set())
        assert now == then
        return now

    assert ci(failed, again) == ci(again, failed) == ci({**failed, "conclusion": "timed_out"}, again) == CI.PASSED
    assert ci(failed, {**again, "status": "in_progress", "conclusion": None}) == CI.PENDING
    # It still counts when the newer run skipped the job, is another workflow's, or is of the same suite, and for a job that didn't run again.
    assert ci(failed, {**again, "conclusion": "skipped"}) == ci(failed, {**again, "check_suite": {"id": 3}}) == CI.FAILED
    assert ci({**failed, "name": "lint"}, again) == CI.FAILED
    found["check-runs"] = [failed, {**again, "check_suite": {"id": 1}}]
    assert gh.ci_state("a" * 40, ignore=set()) == CI.FAILED
    del asked[:]
    assert ci({**again, "conclusion": "failure"}, {**failed, "conclusion": "success"}) == ci(failed, {**again, "conclusion": "failure"}) == CI.FAILED
    assert "runs" not in [path for path, _ in asked]  # the last run failed: no request for that
    for runs in (ran[:1], ran[1:2], [], GitHubError(403, "Resource not accessible by integration")):  # not known to be the same workflow
        found["runs"] = runs
        assert ci(failed, again) == CI.FAILED


def test_a_failed_run_on_another_event_stops_counting_too(monkeypatch):
    # A check of the PR's title failed; the title was edited, and the workflow's next run passed on the same commit.
    failed = {**check_run("title", "failure", started="09:00", completed="09:01"), "check_suite": {"id": 1}}
    again = {**check_run("title", started="09:30", completed="09:31"), "check_suite": {"id": 2}}
    found = {"check-runs": [failed, again], "statuses": [], "runs": []}
    gh, asked, _ = ci_reader(monkeypatch, found)

    def ci(*runs):
        found["runs"] = [{**workflow_run(name, "success", run_id=suite, event=event), "check_suite_id": suite}
                         for suite, (name, event) in enumerate(runs, 1)]
        now, then = gh.ci_state("a" * 40, ignore=set()), gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore=set())
        assert now == then
        return now

    target, push = ("lint", "pull_request_target"), ("lint", "push")
    assert ci(target, target) == ci(push, push) == CI.PASSED
    # Another workflow's run replaces nothing, nor does the same one's on another event.
    for other in (("docs", "pull_request_target"), ("lint", "pull_request"), push):
        assert ci(target, other) == ci(other, target) == CI.FAILED
    del asked[:]
    assert ci(("lint", "pull_request"), ("lint", "pull_request")) == CI.PASSED
    assert [params["event"] for path, params in asked if path == "runs"] == ["pull_request"] * 2  # nothing left to explain: no second list
    # The second list doesn't bring back a cancelled push run that the pull_request one replaced.
    found["check-runs"] += [{**failed, "name": "tests", "conclusion": "cancelled", "check_suite": {"id": 3}}, {**again, "name": "tests", "check_suite": {"id": 4}}]
    assert ci(target, target, ("ci", "push"), ("ci", "pull_request")) == CI.PASSED


def test_ci_whose_every_job_was_skipped_isnt_a_pass(monkeypatch):
    # Jobs whose `if:` is false, such as tests that need secrets on a fork's PR: nothing ran.
    skipped = [check_run("tests", "skipped"), check_run("e2e", "skipped")]
    found = {"check-runs": skipped, "statuses": [], "runs": []}
    gh, _, _ = ci_reader(monkeypatch, found)

    def at_close():
        return gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore={"Stratum"})

    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == at_close() == CI.NONE
    found["check-runs"] = [*skipped, check_run("Stratum")]
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == at_close() == CI.NONE
    found["check-runs"] = [*skipped, check_run("lint")]
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == at_close() == CI.PASSED
    found["check-runs"] = [*skipped, check_run("lint", None, "in_progress")]
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == at_close() == CI.PENDING
    found["check-runs"], found["statuses"] = skipped, [{"context": "docs", "state": "success", "created_at": "2026-03-02T09:00:00Z"}]
    assert at_close() == CI.PASSED  # a status did pass


def test_ci_isnt_a_pass_when_github_gave_up_on_a_check(monkeypatch):
    # GitHub marks a check that hasn't ended after 14 days as stale.
    found = {"check-runs": [check_run("lint"), check_run("integration", "stale")], "statuses": [], "runs": []}
    gh, _, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.PENDING
    assert gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore={"Stratum"}) == CI.PENDING


def test_a_held_workflow_named_like_stratums_check_is_still_held(monkeypatch):
    # The project's tests in a workflow called "Stratum", or beside the Stratum job: the check's name doesn't hide them.
    found = {"check-runs": [check_run("cla")], "statuses": [], "runs": [workflow_run("Stratum", "action_required")]}
    gh, _, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore={"Stratum", "stratum"}) == CI.HELD
    assert gh.ci_state_at("a" * 40, "2026-03-02T10:00:00Z", ignore={"Stratum", "stratum"}) == CI.HELD


def test_a_workflow_that_ran_is_read_from_its_checks_as_before(monkeypatch):
    found = {"check-runs": [check_run("cla"), check_run("tests")], "statuses": [],
             "runs": [workflow_run("tests", "success"), workflow_run("CLA", "success")]}
    gh, _, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED
    # Approved: GitHub runs the held run again in place, as its second attempt.
    found["runs"] = [workflow_run("tests", "success", "09:00", attempt=2, started="09:30")]
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED


def test_a_token_that_cant_list_workflow_runs_still_gets_the_checks_and_says_so(monkeypatch):
    # Without `actions: read` on a private repo, GitHub refuses the list; the checks still decide, as before.
    found = {"check-runs": [check_run("tests")], "statuses": [], "runs": GitHubError(403, "Resource not accessible by integration")}
    gh, _, logged = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED
    assert logged == ["Couldn't list the workflow runs (GitHub answered 403), so CI waiting for a maintainer's approval "
                      "can't be told from CI that passed. The workflow's token needs `actions: read`."]
    for refused in (GitHubError(403, "API rate limit exceeded", rate_limited=True), GitHubError(500, "boom")):
        found["runs"] = refused
        with pytest.raises(GitHubError):
            gh.ci_state("a" * 40, ignore=set())


def test_a_rate_limit_is_told_from_a_token_without_the_right(monkeypatch):
    import requests

    monkeypatch.setattr("stratum_open.github.api.time.sleep", lambda seconds: None)

    def answer(status, headers):
        response = requests.Response()
        response.status_code, response._content = status, b'{"message": "no"}'
        response.headers.update(headers)
        return response

    for headers, limited in (({"X-RateLimit-Remaining": "0"}, True), ({"Retry-After": "1"}, True), ({}, False)):
        session = requests.Session()
        monkeypatch.setattr(session, "request", lambda method, url, **kwargs: answer(403, headers))
        gh = GitHub("t", "acme/widget", session=session)
        for read in (lambda: gh.get("/repos/acme/widget"), lambda: list(gh.paginate("/repos/acme/widget/actions/runs"))):
            with pytest.raises(GitHubError) as error:
                read()
            assert (error.value.status, error.value.rate_limited) == (403, limited)


def test_ci_held_when_the_pr_closed_is_held_in_a_replay(monkeypatch):
    closed = "2026-03-02T10:00:00Z"
    found = {"check-runs": [check_run("cla")], "statuses": [], "runs": [workflow_run("tests", "action_required", "09:00")]}
    gh, _, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state_at("a" * 40, closed, ignore={"Stratum"}) == CI.HELD  # never approved
    found["runs"] = [workflow_run("tests", "action_required", "11:00")]
    assert gh.ci_state_at("a" * 40, closed, ignore={"Stratum"}) == CI.PASSED  # a run made after the PR closed wasn't there then


def test_a_run_approved_after_the_pr_closed_was_held_when_it_closed(monkeypatch):
    # #162's run: approved hours later, it kept its id and created_at and became attempt 2, which passed.
    closed = "2026-03-02T10:00:00Z"
    tests = workflow_run("tests", "success", "09:00", run_id=44, attempt=2, started="12:00")
    found = {"check-runs": [check_run("cla"), check_run("tests", started="12:00", completed="12:05")], "statuses": [], "runs": [tests]}
    attempts = {(44, 1): {**workflow_run("tests", "action_required", "09:00", run_id=44)}}
    gh, asked, _ = ci_reader(monkeypatch, found, attempts)
    assert gh.ci_state_at("a" * 40, closed, ignore={"Stratum"}) == CI.HELD
    assert [path for path, _ in asked if "/attempts/" in path] == ["/repos/acme/widget/actions/runs/44/attempts/1"]
    assert gh.ci_state("a" * 40, ignore={"Stratum"}) == CI.PASSED  # today it has run
    assert gh.ci_state_at("a" * 40, "2026-03-02T13:00:00Z", ignore={"Stratum"}) == CI.PASSED  # approved before that close
    # Approved before the PR closed, then run again after it: the attempt that stood then is the approved one.
    found["runs"] = [{**tests, "run_attempt": 3, "run_started_at": "2026-03-02T11:00:00Z"}]
    attempts[44, 2] = {**tests, "conclusion": "success", "run_started_at": "2026-03-02T09:30:00Z"}
    found["check-runs"] = [check_run("cla"), check_run("tests", started="09:30", completed="09:35")]
    assert gh.ci_state_at("a" * 40, closed, ignore={"Stratum"}) == CI.PASSED


def ended_run(name, created, ended, run_id):
    """A run that failed without a job, as GitHub leaves one that nobody approved."""
    return {**workflow_run(name, "failure", run_id=run_id), "created_at": created, "run_started_at": created, "updated_at": ended}


def job(name, run_id, **times):
    """The check run of a workflow run's own job, which links to that run."""
    return {**check_run(name, **times), "html_url": f"https://github.com/acme/widget/actions/runs/{run_id}/job/9"}


def test_ci_nobody_approved_was_held_when_the_pr_closed(monkeypatch):
    # laurent22/joplin#17148: GitHub ended the held runs, as failed, 1 to 3 seconds after the PR closed.
    closed = "2026-03-02T10:00:00Z"
    tests = ended_run("tests", "2026-03-02T09:58:00Z", "2026-03-02T10:00:01Z", 44)
    # Checks made through the API go in any suite of the commit, here the held run's (kestra-io/kestra's run 43208772144).
    posted = {**check_run("Stratum"), "html_url": "https://github.com/acme/widget/runs/8"}
    found = {"check-runs": [job("cla", 43), posted], "statuses": [], "runs": [tests]}
    gh, asked, _ = ci_reader(monkeypatch, found)

    def at_close():
        return gh.ci_state_at("a" * 40, closed, ignore={"Stratum"})

    assert at_close() == CI.HELD and len(asked) == 3
    found["check-runs"].append(job("test", 44, started="09:59", completed="10:01"))
    assert at_close() == CI.PENDING  # it was running when the PR closed: not held
    found["check-runs"][-1] = job("test", 44, started="10:01", completed="10:02")
    assert at_close() == CI.PASSED  # its job was still queued: not held either
    found["check-runs"].pop()
    found["runs"] = [ended_run("tests", "2026-03-02T09:00:00Z", "2026-03-02T09:00:00Z", 44)]
    assert at_close() == CI.PASSED  # a broken workflow file fails at once and has no job either


def test_ci_nobody_approved_in_30_days_still_hasnt_run(monkeypatch):
    # psf/requests at 1667efd1: the PR stayed open, and GitHub ended the held runs, as failed, 30 days after they were made.
    tests = ended_run("tests", "2026-01-02T18:58:45Z", "2026-02-01T19:02:19Z", 44)
    found = {"check-runs": [job("cla", 43)], "statuses": [], "runs": [tests]}
    gh, asked, _ = ci_reader(monkeypatch, found)
    assert gh.ci_state("a" * 40, ignore=set()) == CI.HELD and len(asked) == 3  # a review today
    for closed in ("2026-01-10T00:00:00Z", "2026-03-10T00:00:00Z"):  # closed before the 30 days were over, and after
        found["check-runs"] = [{**job("cla", 43), "started_at": "2026-01-02T18:59:00Z", "completed_at": "2026-01-02T18:59:10Z"}]
        assert gh.ci_state_at("a" * 40, closed, ignore=set()) == CI.HELD
    # spring-projects/spring-boot#52370: it can end them within the hour, days before the PR closes.
    found["runs"] = [ended_run("tests", "2026-01-02T07:46:26Z", "2026-01-02T08:08:49Z", 44)]
    assert gh.ci_state("a" * 40, ignore=set()) == gh.ci_state_at("a" * 40, "2026-01-05T15:36:54Z", ignore=set()) == CI.HELD
    found["runs"] = [tests]
    # GitHub moves `updated_at` of a run months later, so how long one lasted says nothing once it had a job.
    found["check-runs"] = [job("test", 44), job("cla", 43)]
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED
    found["check-runs"] = [job("cla", 43)]
    # Nor of one whose workflow file was broken (conda/conda#16402): with no name to read, GitHub calls it by its path.
    path = ".github/workflows/tests.yml"
    found["runs"] = [{**ended_run(path, "2026-01-02T18:58:45Z", "2026-06-02T09:00:00Z", 44), "path": path}]
    assert gh.ci_state("a" * 40, ignore=set()) == gh.ci_state_at("a" * 40, "2026-03-10T00:00:00Z", ignore=set()) == CI.PASSED
    found["runs"][0]["updated_at"] = "2026-02-01T19:02:19Z"
    assert gh.ci_state("a" * 40, ignore=set()) == CI.HELD  # a workflow that has no name, held for 30 days
    found["runs"] = [ended_run("tests", "2026-01-02T18:58:45Z", "2026-01-02T18:59:36Z", 44)]
    assert gh.ci_state("a" * 40, ignore=set()) == CI.PASSED  # GitHub couldn't start it: no approval was missing


def test_a_flood_of_findings_takes_few_requests_and_is_counted_in_full():
    sent = {}

    class Checks:
        def check_run(self, head_sha, name, conclusion, title, summary, text, annotations):
            sent.update(title=title, annotations=annotations)

    findings = [Finding("Worst", "d", "critical", path="a.py", line_start=1)] + [Finding("t", "d", path="a.py", line_start=n) for n in range(2, 5001)]
    publish.publish_check(Checks(), "a" * 40, findings, "", conclusion="failure")
    assert len(sent["annotations"]) == 500 and sent["annotations"][0]["title"] == "Worst (AI-generated)"
    assert sent["title"] == "1 critical, 4999 medium"


def test_open_pulls_with_comments_skips_drafts_before_the_cap(monkeypatch):
    gh = GitHub("t", "acme/widget")
    pages = [
        {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [
            {"number": 5, "isDraft": True, "comments": {"pageInfo": {"hasNextPage": True, "endCursor": "x"}, "nodes": []}},
            {"number": 4, "isDraft": False, "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
        ]},
        {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [
            {"number": 3, "isDraft": True, "comments": {"pageInfo": {"hasNextPage": True, "endCursor": "y"}, "nodes": []}},
            {"number": 2, "isDraft": False, "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
            {"number": 1, "isDraft": False, "comments": {"pageInfo": {"hasNextPage": False}, "nodes": []}},
        ]},
    ]
    asked_first, comment_queries = [], []

    def graphql(query, **variables):
        if "pullRequests(" in query:
            asked_first.append(variables["first"])
            idx = 0 if variables["cursor"] is None else 1
            return {"repository": {"pullRequests": pages[idx]}}
        comment_queries.append(variables["number"])
        return {"repository": {"pullRequest": {"comments": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}

    monkeypatch.setattr(gh, "graphql", graphql)
    pulls = gh.open_pulls_with_comments(2)
    assert [p["number"] for p in pulls] == [4, 2]
    assert asked_first == [2, 2]  # stays at full page size after seeing a draft instead of shrinking to 1
    assert comment_queries == []  # neither draft #5 nor #3 triggered extra comment pagination


def test_open_pulls_with_comments_stops_on_an_empty_page(monkeypatch):
    gh = GitHub("t", "acme/widget")
    calls = 0

    def graphql(query, **variables):
        nonlocal calls
        calls += 1
        return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": []}}}

    monkeypatch.setattr(gh, "graphql", graphql)
    assert gh.open_pulls_with_comments(100) == []
    assert calls == 1
