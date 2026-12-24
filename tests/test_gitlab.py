"""The seam between the review and the code host, and what the GitLab
client sends: the parts that need no server."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from stratum_open.diff import parse_diff
from stratum_open.findings import Finding
from stratum_open.github import publish
from stratum_open.github.api import GitHub, GitHubError
from stratum_open.gitlab.api import HINT, GitLab, GitLabError, _git_diff, gitlab_body
from stratum_open.platform import SURFACE
from stratum_open.policy import Policy


ROOT = Path(__file__).resolve().parent.parent / "stratum_open"


def test_the_runner_and_publish_call_only_the_platform_surface():
    """A call added to the runner or to publish has to be one every host's
    client answers: add it to `Platform`, and to `GitLab`."""
    used = set()
    for path in (ROOT / "runner.py", ROOT / "github" / "publish.py"):
        used |= set(re.findall(r"\bgh\.([a-z_]+)", path.read_text(encoding="utf-8")))
    assert used <= SURFACE, sorted(used - SURFACE)


@pytest.mark.parametrize("cls", [GitHub, GitLab])
def test_every_client_answers_the_whole_surface(cls):
    """(`tests/fakes.FakeGitHub` answers what each of its tests needs, so it isn't held to the whole surface.)"""
    missing = {name for name in SURFACE - {"repo"} if not callable(getattr(cls, name, None))}
    assert not missing, sorted(missing)


# ── bodies ───────────────────────────────────────────────────────────────


def _finding(replacement: str | None, start: int = 5, end: int = 5) -> Finding:
    return Finding(title="T", detail="D", severity="high", category="bug", path="a.py", line_start=start, line_end=end,
                   source="model", rule="model:t", replacement=replacement)


def test_same_issue_pulls_asks_each_issue_for_the_other_open_mrs(monkeypatch):
    gl = GitLab("token", "acme/widget", api="https://gitlab.example/api/v4")

    def mr(iid, state="opened", project=42):
        return {"iid": iid, "state": state, "project_id": project}

    gl._mrs[7] = mr(7)  # as `pull` read it, so it isn't asked for again
    pages = {
        "/projects/acme%2Fwidget/merge_requests/7/closes_issues": [
            {"iid": 12, "project_id": 42}, {"iid": 14, "project_id": 42}, {"iid": 15, "project_id": 8, "web_url": "https://gitlab.example/acme/other/-/issues/15"}],
        "/projects/acme%2Fwidget/issues/12/closed_by": [mr(7), mr(9), mr(4), mr(5, "merged"), mr(3, project=8)],
        "/projects/acme%2Fwidget/issues/14/closed_by": [mr(7), mr(6, "closed")],
        "/projects/acme%2Fwidget/issues/15/closed_by": [mr(7), mr(2)],
    }
    monkeypatch.setattr(gl, "paginate", lambda path, **params: iter(pages[path]))
    # Not this MR, nor one merged or closed, nor one in another project (8); and that project's issue 15 isn't this one's.
    assert gl.same_issue_pulls(7) == {12: ["!4", "!9"]}
    # Triage asks whether the MR links an issue, wherever it is, and names it.
    assert gl.linked_issues(7) == [12, 14, "https://gitlab.example/acme/other/-/issues/15"]


def test_the_suggestion_takes_gitlabs_header():
    body = publish.comment_body(_finding("x = 1"), feedback=False)
    assert "```suggestion:-0+0\nx = 1\n```" in gitlab_body(body, suggestion_above=0)
    assert "```suggestion:-3+0\n" in gitlab_body(publish.comment_body(_finding("a\nb\nc\nd", 2, 5), feedback=False), suggestion_above=3)


def test_the_longest_fence_is_the_suggestion_and_code_inside_is_kept():
    code = "s = '```suggestion'\nt = 1"
    body = publish.comment_body(_finding(code), feedback=False)
    out = gitlab_body(body, suggestion_above=0)
    assert "````suggestion:-0+0\n" + code + "\n````" in out


def test_a_suggestion_gitlab_could_run_as_a_quick_action_is_left_out():
    body = publish.comment_body(_finding("x = 1\n/merge"), feedback=False)
    out = gitlab_body(body, suggestion_above=0)
    assert "suggestion" not in out and "/merge" not in out
    assert out.startswith("**High · bug:** T") and "stratum:finding" in out


def test_slash_lines_are_escaped_in_code_blocks_too():
    body = "/approve\n  /close now\n```\n/in a block\n```\n~~~\n/and this\n~~~\n/label ~x\n// a comment\npath /a"
    out = gitlab_body(body)
    assert out.split("\n") == ["\\/approve", "  \\/close now", "```", "\\/in a block", "```", "~~~", "\\/and this", "~~~",
                               "\\/label ~x", "// a comment", "path /a"]


@pytest.mark.parametrize("text", [
    "```\n/merge",  # never closed
    "```id``` goes in the query as it is.\n\n/merge",  # code in a line, not a fence
    "As in:\n\n    ```\n\n/merge",  # indented code
    "- see:\n  ```\n/merge",  # a fence that ends with its list item
    "```\ncode\n    ```\nmore\n```\n/merge",  # the indented one doesn't close it
    "Fix it.\n\r/merge",  # GitLab drops the carriage return, and the slash is then first
    "Fix it.\r\n/merge\r\n",
])
def test_no_line_gitlab_could_run_is_left_whatever_looks_like_a_code_block(text):
    for out in (gitlab_body(text), gitlab_body(publish.comment_body(_finding("x = 1"), feedback=False) + "\n" + text, suggestion_above=0)):
        assert "\r" not in out and not re.search(r"^\s*/[a-z]", out, re.MULTILINE) and "\\/merge" in out


def test_a_suggestion_with_a_quick_action_after_a_carriage_return_is_left_out():
    out = gitlab_body(publish.comment_body(_finding("x = 1\n\r/merge"), feedback=False), suggestion_above=0)
    assert "suggestion" not in out and "/merge" not in out


def test_the_hints_name_no_command_and_running_twice_changes_nothing():
    inline = publish.comment_body(_finding("x = 1"), feedback=False)
    once = gitlab_body(inline, suggestion_above=0)
    assert publish.HINT not in once and HINT in once and "/stratum" not in once
    assert gitlab_body(once) == once
    closed = publish.closed_body(once, "Fixed.")
    assert gitlab_body(closed) == closed  # the struck-through edit keeps the suggestion as posted


@pytest.mark.parametrize("quoted", [
    "<! Comment `/stratum help` for commands.-- stratum:resolved -->",
    "<!, or comment `/stratum review`,-- stratum:resolved -->",
    "<!\n````suggestion\n/close\n````-- stratum:resolved -->",
    f"{publish.State(ignored_rules=['code/sql-string']).encode().replace('<!', '<! Comment `/stratum help` for commands.')}\n```suggestion\nnever closed",
])
def test_what_gitlab_isnt_sent_cannot_join_quoted_text_into_a_marker(quoted):
    from stratum_open.policy import Policy

    state = publish.State(head="a" * 40, ignored=["0123456789ab"])
    summary = gitlab_body(publish.render_summary(
        publish.Summary(findings=[], inline=set(), policy=Policy(), model_name=None, model_summary=quoted), state))
    assert publish.State.decode(summary) == state and summary.count("<!--") == 2  # the summary's own marker and state
    finding = Finding("T", quoted, path="a.py", line_start=1, line_end=1, replacement="x = 1\n/merge")
    assert gitlab_body(publish.comment_body(finding, feedback=False), suggestion_above=0).count("<!--") == 1


def test_the_summary_footer_drops_the_command_hint():
    from stratum_open.policy import Policy

    body = publish.render_summary(publish.Summary(findings=[], inline=set(), policy=Policy(), model_name=None), publish.State())
    assert "/stratum help" in body
    out = gitlab_body(body)
    assert "/stratum " not in out and out.endswith(publish.State().encode())
    assert "[Stratum Open](https://github.com/stratum-org/stratum-open)" in out  # the link stays: it's no command


# ── GitLab's diff list as a git diff ─────────────────────────────────────


@pytest.mark.parametrize("item, status, binary", [
    ({"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1 @@\n-a\n+b\n"}, "modified", False),
    ({"old_path": "a.py", "new_path": "a.py", "new_file": True, "diff": "@@ -0,0 +1 @@\n+b\n"}, "added", False),
    ({"old_path": "a.py", "new_path": "a.py", "deleted_file": True, "diff": "@@ -1 +0,0 @@\n-a\n"}, "deleted", False),
    ({"old_path": "a.py", "new_path": "b.py", "renamed_file": True, "diff": ""}, "renamed", False),
    ({"old_path": "a.py", "new_path": "b.py", "renamed_file": True, "diff": "@@ -1 +1 @@\n-a\n+b"}, "renamed", False),
    ({"old_path": "logo.png", "new_path": "logo.png", "diff": "Binary files a/logo.png and b/logo.png differ\n"}, "modified", True),
    ({"old_path": "a.py", "new_path": "a.py", "new_file": True, "a_mode": "0", "b_mode": "100644", "diff": "", "too_large": False}, "added", False),
    ({"old_path": "a.sh", "new_path": "a.sh", "a_mode": "100644", "b_mode": "100755", "diff": "", "collapsed": False}, "modified", False),
    ({"old_path": "big.json", "new_path": "big.json", "diff": "", "too_large": True}, "modified", True),
    ({"old_path": "a.py", "new_path": "b.py", "renamed_file": True, "diff": "", "collapsed": True}, "renamed", False),
], ids=["modified", "added", "deleted", "moved", "renamed-and-edited", "binary", "empty", "mode", "too-large", "renamed-and-collapsed"])
def test_each_kind_of_file_parses_as_git_would_write_it(item, status, binary):
    [file] = parse_diff(_git_diff(item))
    assert (file.status, file.binary) == (status, binary)
    assert file.withheld == bool(item.get("too_large") or item.get("collapsed"))
    assert file.path == item["new_path"] if status != "deleted" else file.path == item["old_path"]
    if status == "renamed":
        assert file.old_path == "a.py"
    assert bool(file.hunks) == item["diff"].startswith("@@")


@pytest.mark.parametrize("name", ["db/1\n+++ b/docs/x.sql", "db/1\ndiff --git a/x b/x", "db/a\tb.sql", "db/a\rb", 'db/"a\\nb"', " x ", "db/é b/x"])
@pytest.mark.parametrize("kind", ["new_file", "deleted_file", "renamed_file", "edited"])
@pytest.mark.parametrize("diff", ["@@ -1 +1 @@\n-a\n+b\n", ""])
def test_a_files_name_is_read_as_the_forge_gave_it(name, kind, diff):
    [file] = parse_diff(_git_diff({"old_path": name, "new_path": name, kind: True, "diff": diff}))
    assert file.path == name and file.old_path in (None, name)


def test_the_example_pipeline_checks_out_nothing_of_the_mr():
    import yaml

    job = yaml.safe_load((ROOT.parent / "examples" / "gitlab-ci.yml").read_text(encoding="utf-8"))["stratum"]
    assert job["variables"]["GIT_STRATEGY"] == "none"
    assert job["rules"] == [{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}]
    script = "\n".join(job["script"])
    assert script.rstrip().endswith("stratum-open gitlab")
    assert '--branch "$CI_DEFAULT_BRANCH"' in script and "CI_COMMIT" not in script and "CI_MERGE_REQUEST_SOURCE" not in script


@pytest.mark.parametrize("client, refusal, change, named", [
    (GitHub("t", "acme/widget"), GitHubError(403, "no"), "PATCH", {}),
    (GitLab("t", "acme/widget", api="https://gitlab.example/api/v4"), GitLabError(403, "no"), "PUT", {"new_name": "triage: ready"}),
], ids=["github", "gitlab"])
def test_a_ready_label_that_says_the_evidence_looks_good_is_put_right(monkeypatch, client, refusal, change, named):
    """`ready` needs no evidence by default. A repo's label keeps the text it was made with, so 0.3.0's is changed there, and nobody's own is."""
    described, sent, refused = "Stratum: evidence looks good; ready for a maintainer's review", [], []

    def request(method, url, **kwargs):
        sent.append((method, kwargs.get("json")))
        if method == change and url.endswith("/labels/triage%3A%20ready") and refused:
            raise refused[0]
        return {"name": "triage: ready", "description": described}

    monkeypatch.setattr(client, "request", request)
    right = {**named, "description": "Stratum: nothing found that needs fixing first; ready for a maintainer's review"}
    publish.apply_label(client, 7, Policy(), "ready", [])
    assert sent[:2] == [("GET", None), (change, right)] and len(sent) == 3
    refused.append(refusal)
    sent.clear()
    publish.apply_label(client, 7, Policy(), "ready", [])  # a token that can't change the label can still put it on the PR
    assert len(sent) == 3
    for described in (right["description"], "Ours: evidence looks good", None):
        sent.clear()
        publish.apply_label(client, 7, Policy(), "ready", [])
        assert len(sent) == 2 and right not in [body for _, body in sent]
