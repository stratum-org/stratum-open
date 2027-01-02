"""`review.early_checks`: the checks' findings go up before the model has
run, and the full review then completes them in place. The end state must be
the one a review posts with the switch off."""

import copy
import itertools
import json

import pytest
from fakes import FakeGitHub, FakeModel
from test_findings_kept import SHELL, divisions, new_file, unsent
from test_runner import CLEAN, DIFF, DOWN, DOWN_REPLY, FIXED, NO, YES, model_answer, two_files

from stratum_open import action
from stratum_open.findings import slug
from stratum_open.github import commands, publish
from stratum_open.github.api import GitHubError
from stratum_open.policy import parse_policy
from stratum_open.runner import Context, post_early, review_pull, stop_early
from stratum_open.storage import SQLiteStorage

BOT = "stratum[bot]"
HEAD = "a" * 40
EARLY = "review:\n  early_checks: true\n"
CRITICAL = {"file": "app/a.py", "title": "It wipes everything", "severity": "critical", "category": "bug", "detail": "All of it."}
_ids = itertools.count(50_000)


class GitHub(FakeGitHub):
    """FakeGitHub with check runs that can be started and completed later,
    and review comments that can be deleted."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.deleted: list[int] = []

    def check_run(self, head_sha, name, conclusion, title, summary, text, annotations, run_id=None):
        record = {"head": head_sha, "name": name, "status": "completed", "conclusion": conclusion, "title": title,
                  "summary": summary, "annotations": annotations}
        for run in self.checks:
            if run_id and run["id"] == run_id:
                run.update(record)
                return run
        self.checks.append({"id": next(_ids), **record})
        return self.checks[-1]

    def start_check_run(self, head_sha, name, title, summary):
        self.checks.append({"id": next(_ids), "head": head_sha, "name": name, "status": "in_progress", "conclusion": None,
                            "title": title, "summary": summary, "annotations": []})
        return self.checks[-1]

    def check_run_output(self, run_id):
        run = next((r for r in self.checks if r["id"] == run_id), {})
        return {"title": run.get("title"), "summary": run.get("summary")}

    def delete_review_comment(self, comment_id):
        self.deleted.append(comment_id)
        super().delete_review_comment(comment_id)


def context(gh, model, policy_text=EARLY):
    return Context(gh=gh, policy=parse_policy(policy_text), model=model, bot=BOT, log=lambda line: None)


def end_state(gh, number=7):
    """What a reader sees once the review is done: the summary, the comments on
    the lines (with what's become of each), the check runs and the labels."""
    [summary] = [c["body"] for c in gh.issue_comments_[number] if publish.SUMMARY_MARKER in c["body"]]
    threads = sorted((t["path"], t["comments"][0]["body"], t["resolved"], len(t["comments"])) for t in gh.threads)
    lines = sorted((c["path"], c["line"], c["body"]) for c in gh.review_comments_ if not c.get("in_reply_to_id"))
    checks = [{k: v for k, v in run.items() if k != "id"} for run in gh.checks]
    return {"summary": summary, "threads": threads, "lines": lines, "checks": checks, "labels": gh.labels[number]}


def both_ways(answers, *, diff=DIFF, policy_text=EARLY, before=None):
    """The same PR reviewed with the switch off, and with it on (the checks
    first, then the review). `before(gh)` runs on each first, for a PR
    that already had a review. Returns the two GitHubs."""
    off, on = GitHub(diff=diff), GitHub(diff=diff)
    for gh in (off, on):
        if before:
            before(gh)
    review_pull(context(off, FakeModel(*answers), policy_text.replace("early_checks: true", "early_checks: false")), 7)
    early = post_early(context(on, FakeModel(), policy_text), 7)
    assert early.status == "early" and early.early is not None
    review_pull(context(on, FakeModel(*answers), policy_text), 7)
    return off, on


def comments_posted(gh):
    return [c for review in gh.reviews for c in review["comments"]]


# ── what the model said of the PR as a whole ─────────────────────────────


def test_the_early_post_of_a_push_keeps_the_last_verdict_and_doesnt_show_it():
    gh = GitHub(diff=CLEAN)
    review_pull(context(gh, FakeModel(NO)), 7)
    kept = publish.state_text(gh.issue_comments_[7][0]["body"])
    gh.move_head(7, "b" * 40, CLEAN.replace("int(x)", "float(x)"))
    post_early(context(gh, FakeModel()), 7)
    body = gh.issue_comments_[7][0]["body"]
    assert publish.state_text(body) == kept and publish.State.decode(body).matches_description == "no"
    assert "Matches its description" not in body and "What this PR does" not in body
    assert review_pull(context(gh, FakeModel(DOWN_REPLY)), 7).triage.key == "ready"  # nor does the push's own review use it


@pytest.mark.parametrize("no_diff", [0, 20])  # the summary names ten of each kind, here with long paths
def test_a_full_state_leaves_room_for_the_early_post_that_carries_it(tmp_path, no_diff):
    """Of a muted rule's findings, all are kept and none is shown, so the review's own text is short."""
    storage, (diff, found) = SQLiteStorage(str(tmp_path / "s.db")), divisions(180, "It's 0 at first.")
    title = "Division by zero in the total of the weekly report"
    storage.mute("acme/widget", f"model:{slug(title)}", by="mona")
    gh = GitHub(diff=diff)
    ctx = context(gh, FakeModel(model_answer(findings=[{**f, "title": f"{title}, number {n}"} for n, f in enumerate(found[::3])])), EARLY + "  max_inline_comments: 200\n")
    ctx.storage, ctx.feedback = storage, True
    review_pull(ctx, 7)
    kept = publish.state_text(gh.issue_comments_[7][0]["body"])
    assert publish.State.decode(kept).cut and len(publish.State.decode(kept).findings) > 80
    deep = "services/billing/src/main/python/com/example/platform/billing/invoicing/adapters/persistence/"
    gh.move_head(7, "b" * 40, diff + "".join(new_file(f"b/{n}.py", *SHELL) for n in range(200))
                 + "".join(unsent(f"{deep}{form}_{n}.py", form=form) for n in range(no_diff) for form in ("github", "binary")))
    early = post_early(ctx, 7)
    [summary] = gh.issue_comments_[7]
    assert len(early.early.inline) == 200 and summary["body"].startswith(publish.SUMMARY_MARKER) and publish.state_text(summary["body"]) == kept
    assert len(summary["body"]) <= publish.COMMENT_LIMIT


def test_the_early_post_on_a_commit_read_in_part_keeps_its_verdict():
    split = EARLY + "  profile: small\n  context_tokens: 6000\n  max_chunks: 4\n"

    def first(gh):
        review_pull(context(gh, FakeModel(NO, DOWN), split), 7)

    off, on = both_ways([YES], diff=two_files(), policy_text=split, before=first)
    for gh in (off, on):
        body = end_state(gh)["summary"]
        assert "**Matches its description (AI-generated):** No. it converts x, not the output" in body
        assert publish.State.decode(body).triage["key"] == "needs_work"


# ── off by default ───────────────────────────────────────────────────────


def test_early_checks_are_off_by_default():
    assert parse_policy(None).review.early_checks is False
    assert parse_policy(EARLY).review.early_checks is True


# ── the early post ───────────────────────────────────────────────────────


def test_the_early_post_has_the_checks_and_says_the_model_is_running():
    gh = GitHub(diff=DIFF)
    outcome = post_early(context(gh, FakeModel()), 7)
    [comment] = gh.issue_comments_[7]
    body = comment["body"]
    assert body.startswith(publish.SUMMARY_MARKER)
    assert "**Found by the checks:** 1 high. 1 on the changed lines below." in body
    assert f"**The model's review:** {publish.EARLY_PENDING}" in body
    assert "Suggested by the model" not in body and "**Findings:**" not in body and "**Triage:**" not in body
    # Inline: only the checks' findings; the check run: in progress, with no annotations to repeat later.
    [posted] = comments_posted(gh)
    assert "code/sql" in posted["body"] and posted["line"] == 5
    [run] = gh.checks
    assert run["status"] == "in_progress" and run["conclusion"] is None and run["annotations"] == []
    assert run["title"] == "Checks: 1 high. Model: still running." and run["name"] == "Stratum"
    assert publish.Early.decode(body, HEAD) == outcome.early == publish.Early(HEAD, run["id"], "neutral", outcome.early.inline)
    # Nothing is read as a review: the state is an empty one, as if there were no comment.
    assert publish.State.decode(body) == publish.State()


def test_the_early_post_carries_the_last_reviews_state_byte_for_byte():
    gh = GitHub(diff=DIFF)
    review_pull(context(gh, FakeModel(model_answer())), 7)
    before = gh.issue_comments_[7][0]["body"]
    gh.move_head(7, "b" * 40, FIXED)
    gh.compare[(HEAD, "b" * 40)] = ["app/users.py"]
    post_early(context(gh, FakeModel()), 7)
    [comment] = gh.issue_comments_[7]  # the same comment, edited
    assert publish.state_text(comment["body"]) == publish.state_text(before)
    assert len(gh.resolved) == len(gh.edited) == 0  # no thread is closed before the full review


def test_the_early_post_leaves_out_what_was_ignored_on_the_pr():
    gh = GitHub(diff=DIFF)
    post_early(context(gh, FakeModel()), 7)
    [fp] = publish.Early.decode(gh.issue_comments_[7][0]["body"], HEAD).inline
    # A maintainer ignores the check's finding; on the next push it isn't posted early again.
    comment = gh.issue_comments_[7][0]
    comment["body"] = publish.replace_state(comment["body"], publish.State(ignored=[fp]))
    gh.threads, gh.review_comments_, gh.reviews = [], [], []
    gh.move_head(7, "c" * 40)
    post_early(context(gh, FakeModel()), 7)
    assert gh.reviews == []
    assert "**Found by the checks:** nothing." in gh.issue_comments_[7][0]["body"]


def test_a_commit_already_reviewed_in_full_gets_no_early_post():
    gh = GitHub(diff=DIFF)
    review_pull(context(gh, FakeModel(model_answer())), 7)
    body, runs = gh.issue_comments_[7][0]["body"], len(gh.checks)
    outcome = post_early(context(gh, FakeModel()), 7)  # the job run again on the same commit
    assert outcome.status == "skipped" and outcome.early is None
    assert gh.issue_comments_[7][0]["body"] == body and len(gh.checks) == runs


def test_a_commit_reviewed_against_another_base_branch_gets_an_early_post():
    gh = GitHub(diff=CLEAN)
    gh.pulls[7]["base"] = {"ref": "main"}
    review_pull(context(gh, FakeModel(YES)), 7)
    assert post_early(context(gh, FakeModel()), 7).status == "skipped"
    gh.pulls[7]["base"], gh.diff = {"ref": "release"}, DIFF
    assert [f.rule for f in post_early(context(gh, FakeModel()), 7).findings] == ["code/sql"]


def test_a_pr_closed_while_the_checks_run_gets_no_early_post():
    gh = GitHub(diff=DIFF)
    read = gh.pull_diff

    def closed_meanwhile(number):
        gh.pulls[number]["state"] = "closed"
        return read(number)

    gh.pull_diff = closed_meanwhile
    outcome = post_early(context(gh, FakeModel()), 7)
    assert (outcome.status, outcome.note, outcome.early) == ("skipped", "the PR isn't open", None)
    assert gh.issue_comments_[7] == [] and gh.checks == [] and gh.reviews == []


def test_quiet_and_early_checks_together():
    gh = GitHub(diff=DIFF)
    post_early(context(gh, FakeModel(), "review:\n  early_checks: true\n  quiet: true\n"), 7)
    body = gh.issue_comments_[7][0]["body"]
    assert "**Found by the checks:** 1 high." in body and publish.EARLY_PENDING in body
    assert "**Suggested by the model:** nothing." not in body  # it hasn't said anything yet


# ── the full review completes it ─────────────────────────────────────────


def test_the_end_state_is_the_one_without_early_checks():
    off, on = both_ways([model_answer()])
    assert end_state(on) == end_state(off)
    assert publish.EARLY_PENDING not in end_state(on)["summary"] and "stratum:early" not in end_state(on)["summary"]
    [run] = on.checks  # the run started early was completed, not joined by a second one
    assert run["status"] == "completed" and run["conclusion"] == "neutral"


def test_a_check_finding_posted_early_is_not_posted_again():
    off, on = both_ways([model_answer()])
    fingerprints = [c["body"].split("stratum:finding ")[1][:12] for c in comments_posted(on)]
    assert len(fingerprints) == len(set(fingerprints)) == len(comments_posted(off))
    assert len(on.reviews) == 2 and len(on.reviews[0]["comments"]) == 1  # the check's, then the model's
    assert on.deleted == []


def test_on_a_pr_from_a_fork_with_the_action_the_early_comments_name_their_fingerprint_too():
    """The early post and the full review give a comment the same hint (#124),
    so the review keeps the early comment as it is."""
    gh = GitHub(diff=DIFF)
    gh.pulls[7]["head"]["repo"] = {"full_name": "mallory/widget"}

    def as_the_action(model):
        return Context(gh=gh, policy=parse_policy(EARLY), model=model, bot=BOT, log=lambda line: None, fork_replies=False)

    post_early(as_the_action(FakeModel()), 7)
    early = {c["id"]: c["body"] for c in gh.review_comments_}
    assert early and all("Comment `/stratum ignore " in body and publish.HINT not in body for body in early.values())
    review_pull(as_the_action(FakeModel(model_answer())), 7)
    assert {c["id"]: c["body"] for c in gh.review_comments_ if c["id"] in early} == early
    assert not any(comment_id in early for comment_id, _ in gh.edited)
    assert all(publish.HINT not in c["body"] for c in gh.review_comments_)


def test_a_model_finding_that_replaces_a_check_finding_takes_its_place():
    # The model reports the SQL line more severely and in the check's category: the review keeps one finding there, the model's.
    sql = 'cur = conn.execute(f"SELECT * FROM users WHERE id = {user_id}")'
    answer = model_answer(findings=[{"file": "app/users.py", "code": sql, "line": 5, "severity": "critical", "category": "security",
                                     "title": "SQL injection", "detail": "user_id goes into the query unescaped.", "fix": "Pass it as a parameter."}])
    off, on = both_ways([answer])
    assert end_state(on) == end_state(off)
    assert len(on.deleted) == 1 and not any("code/sql" in c["body"] for c in on.review_comments_)


def test_the_inline_limit_chooses_as_it_would_without_the_early_post():
    # One place on the lines: without the early post the model's critical finding gets it, so the check's comment goes.
    policy = "review:\n  early_checks: true\n  max_inline_comments: 1\n"
    answer = model_answer(findings=[{"file": "app/users.py", "code": '    print("unreachable")', "line": 7, "severity": "critical",
                                     "category": "bug", "title": "Dead code", "detail": "This line never runs.", "fix": "Remove it."}])
    off, on = both_ways([answer], policy_text=policy)
    assert end_state(on) == end_state(off)
    assert len(on.review_comments_) == 1 and "Dead code" in on.review_comments_[0]["body"] and len(on.deleted) == 1


def test_an_early_comment_someone_replied_to_is_never_deleted():
    policy = "review:\n  early_checks: true\n  max_inline_comments: 1\n"
    answer = model_answer(findings=[{"file": "app/users.py", "code": '    print("unreachable")', "line": 7, "severity": "critical",
                                     "category": "bug", "title": "Dead code", "detail": "This line never runs.", "fix": "Remove it."}])
    gh = GitHub(diff=DIFF)
    post_early(context(gh, FakeModel(), policy), 7)
    [early] = gh.review_comments_
    gh.reply(7, early["id"], "Good catch, fixing.")
    review_pull(context(gh, FakeModel(answer), policy), 7)
    assert gh.deleted == [] and any(c["id"] == early["id"] for c in gh.review_comments_)


def test_an_early_comment_someone_replied_to_is_closed_once_its_finding_isnt_reported(monkeypatch):
    monkeypatch.setattr(commands, "_pause", lambda seconds: None)
    line, reviewed = SHELL[1], new_file("app/a.py", *SHELL)
    worse = model_answer(findings=[{"file": "app/a.py", "code": line, "severity": "critical", "category": "security", "title": "Command injection", "detail": "Quote it."}])

    class Asked(FakeModel):
        """A model that a maintainer's reply is faster than."""
        def complete(self, *args, **kwargs):
            gh.reply(7, root, reply)
            if reply == "/stratum ignore":
                commands._ignore(context(gh, FakeModel()), 7, "", root, print)
                assert "**Ignored on this PR.**" in gh.threads[0]["comments"][0]["body"]
            return super().complete(*args, **kwargs)

    for reply, answer, reason in (("/stratum ignore", model_answer(findings=[]), "Ignored on this PR."),
                                  ("Is this a problem?", worse, "Covered by another finding on the same lines."),
                                  ("Is this a problem?", model_answer(findings=[]), "")):  # it's still reported
        gh = GitHub(diff=reviewed)
        post_early(context(gh, FakeModel()), 7)
        root = gh.review_comments_[0]["id"]
        review_pull(context(gh, Asked(answer)), 7)
        body = gh.threads[0]["comments"][0]["body"]
        assert gh.deleted == [] and (f"**{reason}**" in body and publish.RESOLVED_MARKER in body if reason else publish.is_open(gh.threads[0], BOT)), reply
        assert len(gh.threads) == 1 + (answer == worse)


def test_the_end_state_matches_on_a_later_push_too():
    def first_review(gh):
        review_pull(context(gh, FakeModel(model_answer()), "review:\n  early_checks: false\n"), 7)
        gh.move_head(7, "b" * 40, FIXED)
        gh.compare[(HEAD, "b" * 40)] = ["app/users.py"]

    off, on = both_ways([model_answer(findings=[])], before=first_review)
    assert end_state(on) == end_state(off)
    assert "Dead code" in {f["title"] for f in publish.State.decode(end_state(on)["summary"]).findings}  # carried over, early post or not


def test_the_end_state_matches_when_a_file_moved_and_nothing_is_posted_twice():
    def first(gh):
        gh.diff = new_file("app/a.py", *SHELL)
        review_pull(context(gh, FakeModel(model_answer(findings=[]))), 7)
        gh.move_head(7, "b" * 40, new_file("app/b.py", *SHELL))
        gh.compare[HEAD, "b" * 40] = ["app/a.py", "app/b.py"]

    off, on = both_ways([model_answer(findings=[])], before=first)
    assert end_state(on) == end_state(off)
    assert len(comments_posted(on)) == 1 and len(on.threads) == 1 and "1 on the changed lines below" in end_state(on)["summary"]


def test_the_end_state_matches_with_quiet_on():
    off, on = both_ways([model_answer()], policy_text="review:\n  early_checks: true\n  quiet: true\n")
    assert end_state(on) == end_state(off)


def test_the_end_state_matches_when_the_model_fails():
    off, on = both_ways([""] * 6)  # empty replies: every call fails, and the review has only the checks
    assert end_state(on) == end_state(off)
    assert "The model didn't answer" in end_state(on)["summary"] or "model calls failed" in end_state(on)["summary"]


# ── when the model never finishes ────────────────────────────────────────


def test_a_review_that_never_comes_leaves_the_early_post_saying_so():
    gh = GitHub(diff=DIFF)
    early = post_early(context(gh, FakeModel()), 7).early
    posted = gh.issue_comments_[7][0]["body"]
    assert stop_early(gh, 7, HEAD, bot=BOT, name="Stratum") is True
    [comment] = gh.issue_comments_[7]
    assert f"**The model's review:** {publish.EARLY_STOPPED}" in comment["body"]
    assert publish.EARLY_PENDING not in comment["body"] and publish.Early.decode(comment["body"], HEAD) is None
    assert publish.state_text(comment["body"]) == publish.state_text(posted)
    assert "**Found by the checks:** 1 high. 1 on the changed lines below." in comment["body"]
    [run] = gh.checks
    assert run["id"] == early.check_run and run["status"] == "completed" and run["conclusion"] == "neutral"
    assert run["title"] == "Checks: 1 high. Model: didn't finish."
    # A later review of the same head (`/stratum review`, a re-run) edits the same comment, as usual.
    review_pull(context(gh, FakeModel(model_answer())), 7)
    [comment] = gh.issue_comments_[7]
    assert publish.EARLY_STOPPED not in comment["body"] and "**What this PR does (AI-generated):**" in comment["body"]


def test_a_critical_check_finding_fails_the_check_when_the_model_never_finishes():
    secret = 'diff --git a/app/config.py b/app/config.py\n--- /dev/null\n+++ b/app/config.py\n@@ -0,0 +1 @@\n+API_TOKEN = "ghp_' + "a1B2c3D4e5F6g7H8i9J0" * 2 + '"\n'
    gh = GitHub(diff=secret)
    assert post_early(context(gh, FakeModel()), 7).early.conclusion == "failure"
    stop_early(gh, 7, HEAD, bot=BOT, name="Stratum")
    assert gh.checks[-1]["conclusion"] == "failure"


@pytest.mark.parametrize("names", [["a<details>", "b"], [f"{n}{' w' * 80}" for n in range(9)]], ids=["details", "too-long"])
def test_the_check_run_has_the_comments_first_lines_whole_whatever_a_name_holds(names):
    """Cut inside a name, its code span would stay open, and the name would be read as Markdown."""
    paths = [f"b/.github/workflows/{name}.yml" for name in names]
    gh = GitHub(diff="".join(f"diff --git {p} {p}\nnew file mode 100644\n--- /dev/null\n+++ {p}\n@@ -0,0 +1 @@\n+on: push\n" for p in paths))
    ctx = context(gh, None)
    for step in (lambda: post_early(ctx, 7), lambda: stop_early(gh, 7, HEAD, bot=BOT, name="Stratum"), lambda: review_pull(ctx, 7)):
        step()
        text = gh.checks[-1]["summary"]
        notice = "\n\nThe summary is truncated. See the PR comment below for the remaining findings."
        if notice in text:
            assert text.endswith(notice)
            text = text.removesuffix(notice)
        assert gh.issue_comments_[7][0]["body"].startswith(text + "\n")
        assert "workflows/b.yml`" in text if len(names) == 2 else 1500 < len(text) <= 2000


def test_truncated_check_run_points_to_the_full_comment():
    long_body = "findings\n" + ("detail\n" * 350)
    short_body = "short summary"

    assert "The summary is truncated." in publish.check_text(long_body)
    assert "The summary is truncated." not in publish.check_text(short_body)


def test_stopping_leaves_a_newer_commits_early_post_alone():
    gh = GitHub(diff=DIFF)
    old = post_early(context(gh, FakeModel()), 7).early
    gh.move_head(7, "b" * 40)
    post_early(context(gh, FakeModel()), 7)  # the next push's job, which cancelled this one
    newer = gh.issue_comments_[7][0]["body"]
    assert stop_early(gh, 7, HEAD, bot=BOT, name="Stratum", run_id=old.check_run, conclusion="neutral") is False
    assert gh.issue_comments_[7][0]["body"] == newer
    old_run = next(r for r in gh.checks if r["id"] == old.check_run)
    assert old_run["status"] == "completed" and old_run["title"] == "Checks: 1 high. Model: didn't finish."
    assert [r["status"] for r in gh.checks if r["head"] == "b" * 40] == ["in_progress"]


# ── the Action's steps ───────────────────────────────────────────────────


def event_env(tmp_path, monkeypatch, gh, payload, **extra):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload))
    monkeypatch.setattr(action, "GitHub", lambda token, repo, api: gh)
    output = tmp_path / "output"
    output.write_text("")
    return {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": "acme/widget",
            "STRATUM_GITHUB_TOKEN": "t", "STRATUM_BOT_LOGIN": BOT, "GITHUB_OUTPUT": str(output), **extra}


def pr_payload(head=HEAD):
    return {"action": "opened", "repository": {"default_branch": "main"}, "pull_request": {"number": 7, "draft": False, "head": {"sha": head}}}


def outputs(env):
    with open(env["GITHUB_OUTPUT"], encoding="utf-8") as handle:
        return dict(line.split("=", 1) for line in handle.read().splitlines() if line)


def test_the_early_step_does_nothing_with_the_switch_off(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF)
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    assert action.early(env) == 0
    assert gh.issue_comments_[7] == [] and gh.reviews == [] and gh.checks == [] and outputs(env) == {}


@pytest.mark.parametrize("model", [None, "a model"])
def test_the_early_step_posts_only_when_a_model_will_review(tmp_path, monkeypatch, model):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel() if model else None)
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    assert action.early(env) == 0
    if model is None:  # checks only: the review step is as quick as this one
        assert gh.issue_comments_[7] == [] and outputs(env) == {}
    else:
        [run] = gh.checks
        assert outputs(env) == {"posted": "true", "check-run": str(run["id"]), "conclusion": "neutral"}


def skipped_payload(event="synchronize", draft=True, login="carol"):
    return {"action": event, "repository": {"default_branch": "main"},
            "pull_request": {"number": 7, "draft": draft, "user": {"login": login, "type": "User"}, "head": {"sha": HEAD}}}


@pytest.mark.parametrize("payload, policy_text, skip", [
    (skipped_payload(), None, True),  # #248: a push to a draft, under the default review.skip_drafts
    (skipped_payload(event="opened"), None, True),  # a PR opened as a draft
    (skipped_payload(event="labeled", draft=False), None, True),  # not in review.events
    (skipped_payload(draft=False, login="renovate-bot"), "review:\n  skip_authors: [renovate-bot]\n", True),
    (skipped_payload(), "review:\n  skip_drafts: false\n", False),  # drafts are reviewed, so the model is needed
    (skipped_payload(draft=False), None, False),  # a push to a ready PR is reviewed
], ids=["draft-push", "opened-as-draft", "labeled", "skip-authors", "drafts-reviewed", "ready-pr"])
def test_the_early_step_says_when_the_review_will_skip_the_pr(tmp_path, monkeypatch, payload, policy_text, skip):
    """#248: the workflow's needs-model reads only the payload, so a PR the
    policy skips would still start Ollama and pull the model. The early step
    reads the policy, and its `skip` output keeps Ollama from starting."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): policy_text} if policy_text else {})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    env = event_env(tmp_path, monkeypatch, gh, payload)
    assert action.early(env) == 0
    assert outputs(env) == ({"skip": "true"} if skip else {})
    assert gh.issue_comments_[7] == [] and gh.checks == []  # early_checks is off: nothing posted either way


@pytest.mark.parametrize("policy_text, endpoint, payload", [
    ("review:\n  endpoint: off\n", "", pr_payload()),
    (EARLY + "  endpoint: off\n", "", pr_payload()),  # off wins over early_checks: nothing to post first
    (None, "off", pr_payload()),  # the Action's `model-endpoint: off`, which wins over `ollama-model`
    ("review:\n  endpoint: off\n", "", skipped_payload()),
    ("review:\n  endpoint: off\n", "", {"action": "created", "repository": {"default_branch": "main"},
                                        "comment": {"id": 1, "body": "/stratum ask why?"}, "issue": {"number": 7, "pull_request": {}}}),
    ("review:\n  endpoint: off\n  warn_at: 90\n  fail_at: 80\n", "", pr_payload()),  # off survives a policy error
], ids=["policy", "policy-with-early-checks", "action-input", "skipped-pr", "comment-command", "policy-with-an-error"])
def test_the_early_step_says_when_the_model_is_off(tmp_path, monkeypatch, policy_text, endpoint, payload):
    """#230's review: with the model off, the example workflow's `ollama-model`
    still restored and started Ollama, a 13.8 GB pull, for a review, or a
    /stratum command, that calls no model. `model=off` keeps those steps
    from running."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): policy_text} if policy_text else {})
    env = event_env(tmp_path, monkeypatch, gh, payload, STRATUM_MODEL_ENDPOINT=endpoint)
    if "comment" in payload:
        env["GITHUB_EVENT_NAME"] = "issue_comment"
    assert action.early(env) == 0
    assert outputs(env) == {"model": "off"}
    assert gh.issue_comments_[7] == [] and gh.reviews == [] and gh.checks == []


def test_a_comment_command_with_the_model_on_gets_no_output(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    payload = {"action": "created", "repository": {"default_branch": "main"},
               "comment": {"id": 1, "body": "/stratum ask why?"}, "issue": {"number": 7, "pull_request": {}}}
    env = {**event_env(tmp_path, monkeypatch, gh, payload, STRATUM_MODEL_ENDPOINT="http://localhost:11434/v1"),
           "GITHUB_EVENT_NAME": "issue_comment"}
    assert action.early(env) == 0
    assert outputs(env) == {} and gh.issue_comments_[7] == [] and gh.checks == []


def test_a_skipped_pr_gets_nothing_early_with_early_checks_on(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    env = event_env(tmp_path, monkeypatch, gh, skipped_payload())
    assert action.early(env) == 0
    assert outputs(env) == {"skip": "true"}
    assert gh.issue_comments_[7] == [] and gh.reviews == [] and gh.checks == []


def test_the_early_step_never_fails_the_job(tmp_path, monkeypatch, capsys):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    monkeypatch.setattr(action, "post_early", lambda ctx, number: 1 / 0)
    assert action.early(event_env(tmp_path, monkeypatch, gh, pr_payload())) == 0
    assert "::warning::Stratum couldn't post the checks first (ZeroDivisionError" in capsys.readouterr().out


def test_the_steps_together_and_the_stopped_step(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel(model_answer()))
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    early = {"STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"], "STRATUM_EARLY_CONCLUSION": outputs(env)["conclusion"]}
    assert action.stopped({**env, **early}) == 0  # Ollama didn't start: the review step never ran
    assert publish.EARLY_STOPPED in gh.issue_comments_[7][0]["body"] and gh.checks[0]["status"] == "completed"


def test_a_failing_review_step_completes_the_early_run_instead_of_adding_one(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    run_id = outputs(env)["check-run"]
    monkeypatch.setattr(action, "review_pull", lambda ctx, number: 1 / 0)
    assert action.main({**env, "STRATUM_EARLY_CHECK_RUN": run_id}) == 1
    [run] = gh.checks
    assert run["status"] == "completed" and run["title"] == "Stratum couldn't finish"


@pytest.mark.parametrize("fails", [False, True])
def test_the_result_of_a_command_stays_when_the_opening_job_stops_after_it(tmp_path, monkeypatch, fails):
    """`/stratum review` runs in a job of its own. The opening job, stopped later, made its failing check run neutral."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel())
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    env |= {"STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"], "STRATUM_EARLY_CONCLUSION": outputs(env)["conclusion"]}
    critical = {**json.loads(model_answer())["findings"][1], "severity": "critical"}
    review_pull(context(gh, FakeModel(model_answer(findings=[critical]))), 7, full=True)
    reviewed = end_state(gh)
    assert [(run["conclusion"], run["title"]) for run in reviewed["checks"]] == [("failure", "1 critical, 1 high")]
    if fails:
        monkeypatch.setattr(action, "review_pull", lambda ctx, number: 1 / 0)
        assert action.main(env) == 1
    assert action.stopped(env) == 0
    assert end_state(gh) == reviewed


def test_a_command_completes_the_early_run_that_was_started_while_it_ran():
    """`/stratum review` typed just before the early post left two check runs, and the opening job, stopped, made one neutral."""
    gh, early = GitHub(diff=DIFF), []

    def linked_issues(number):
        del gh.linked_issues
        early.append(post_early(context(gh, FakeModel()), 7).early)
        return gh.linked_issues(number)

    gh.linked_issues = linked_issues
    critical = {**json.loads(model_answer())["findings"][1], "severity": "critical"}
    review_pull(context(gh, FakeModel(model_answer(findings=[critical]))), 7, full=True)
    stop_early(gh, 7, HEAD, bot=BOT, name="Stratum", run_id=early[0].check_run, conclusion=early[0].conclusion)
    assert [(run["status"], run["conclusion"], run["title"]) for run in gh.checks] == [("completed", "failure", "1 critical, 1 high")]


@pytest.mark.parametrize("step", ["pull", "linked_issues", "review_threads"])
@pytest.mark.parametrize("last, now, redrawn, result", [([], [CRITICAL], "neutral", "failure"), ([CRITICAL], [], "failure", "neutral")])
def test_the_result_of_a_review_is_a_newer_check_run_than_the_redraws(step, last, now, redrawn, result):
    """The first redraw completes the early run, and the next one posts its own. The review completed only the early one, so
    GitHub could go by the redraw's: a neutral one lets a failing PR through. `step`: they come before the review reads the
    summary, before it reads it again, or while it posts its comments."""
    gh = GitHub(diff=new_file("app/a.py", *SHELL))
    review_pull(context(gh, FakeModel(model_answer(findings=last))), 7)
    gh.move_head(7, "b" * 40, new_file("app/a.py", *SHELL, "", "print(name)"))
    gh.compare[HEAD, "b" * 40] = ["app/a.py"]
    gh.issue_comments = lambda number: copy.deepcopy(gh.issue_comments_[number])  # GitHub's answer, which a later edit doesn't reach
    ctx = context(gh, FakeModel(model_answer(findings=now)))
    ctx.early = publish.Early("b" * 40, post_early(ctx, 7).early.check_run)  # as the Action passes it on
    ask = getattr(gh, step)

    def redrawn_twice(number):
        setattr(gh, step, ask)
        for _ in range(2):
            review_pull(context(gh, FakeModel()), 7, retry=False)
        assert [run["conclusion"] for run in gh.checks[1:]] == [redrawn, redrawn]
        return ask(number)

    setattr(gh, step, redrawn_twice)
    review_pull(ctx, 7)
    assert [run["conclusion"] for run in gh.checks[1:]] == [result, redrawn, result]


def test_a_redraw_that_started_before_the_early_post_leaves_no_check_run_waiting():
    """It writes a summary that doesn't name the early run, and posts a run of its own. The review completes both."""
    gh, early = GitHub(diff=CLEAN), []
    review_pull(context(gh, FakeModel(YES)), 7)
    gh.move_head(7, "b" * 40, new_file("app/a.py", *SHELL))
    gh.compare[HEAD, "b" * 40] = ["app/a.py"]
    threads = gh.review_threads

    def then_posted_early(number):
        gh.review_threads = threads
        early.append(post_early(context(gh, FakeModel()), 7).early)
        return threads(number)

    gh.review_threads = then_posted_early
    review_pull(context(gh, FakeModel()), 7, retry=False)
    assert [run["status"] for run in gh.checks[1:]] == ["in_progress", "completed"]
    ctx = context(gh, FakeModel(model_answer(findings=[CRITICAL])))
    ctx.early = publish.Early("b" * 40, early[0].check_run)
    review_pull(ctx, 7)
    assert [(run["status"], run["conclusion"]) for run in gh.checks[1:]] == [
        ("completed", "failure"), ("completed", "neutral"), ("completed", "failure")]


def test_the_newest_check_run_is_posted_when_github_refuses_to_complete_the_early_one():
    gh = GitHub(diff=CLEAN)
    ctx = context(gh, FakeModel(model_answer(findings=[{**CRITICAL, "file": "app/util.py"}])))
    ctx.early = post_early(ctx, 7).early
    for _ in range(2):
        review_pull(context(gh, FakeModel()), 7, retry=False)
    post = gh.check_run

    def refused(*args, run_id=None):
        if run_id:
            raise GitHubError(502, "Bad Gateway")
        return post(*args)

    gh.check_run = refused
    review_pull(ctx, 7)
    assert [run["conclusion"] for run in gh.checks] == ["neutral", "neutral", "failure"]


def test_a_redraw_posts_no_second_check_run_when_the_review_stops_beside_it():
    """The stopped review takes the early run out of the summary too, but posts nothing newer than it."""
    gh = GitHub(diff=CLEAN)
    gh.issue_comments = lambda number: copy.deepcopy(gh.issue_comments_[number])
    early = post_early(context(gh, FakeModel()), 7).early
    threads = gh.review_threads

    def then_stopped(number):
        stop_early(gh, 7, HEAD, bot=BOT, name="Stratum", run_id=early.check_run, conclusion=early.conclusion)
        return threads(number)

    gh.review_threads = then_stopped
    review_pull(context(gh, FakeModel()), 7, retry=False)
    [run] = gh.checks
    assert run["status"] == "completed" and "didn't finish" not in run["title"]


def test_a_review_that_writes_its_summary_again_posts_a_newer_check_run_than_the_redraws():
    """The early run is older than the one of the redraw that replaced the summary, so completing it again wouldn't show."""
    gh = GitHub(diff=CLEAN)
    review_pull(context(gh, FakeModel(YES)), 7)
    [summary] = gh.issue_comments_[7]
    older, edit = summary["body"], gh.edit_comment
    gh.move_head(7, "b" * 40, DIFF)
    ctx = context(gh, FakeModel(model_answer()))
    ctx.early = post_early(ctx, 7).early

    def then_redrawn(comment_id, body):
        gh.edit_comment = edit
        edit(comment_id, older)
        gh.check_run("b" * 40, "Stratum", "success", "No findings", "", "", [])

    gh.edit_comment = then_redrawn
    review_pull(ctx, 7)
    assert [run["title"] for run in gh.checks] == ["No findings", "2 high, 1 medium", "No findings", "2 high, 1 medium"]


@pytest.mark.parametrize("pushed", [False, True])
def test_the_review_completes_the_early_run_when_the_early_comment_was_refused(tmp_path, monkeypatch, pushed):
    """The comment names the check run for the review to complete. Without it the run stayed in progress, beside the review's own.
    It's completed too when a push has the review read a newer commit than the one it's on."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel(model_answer()))
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())

    def refused(number, body):
        raise GitHubError(422, "Validation Failed")

    with monkeypatch.context() as patch:
        patch.setattr(gh, "comment", refused)
        action.early(env)
    assert gh.issue_comments_[7] == [] and [run["status"] for run in gh.checks] == ["in_progress"]
    if pushed:
        gh.move_head(7, "b" * 40)
    assert action.main({**env, "STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"]}) == 0
    assert [(run["head"], run["status"]) for run in gh.checks] == [(HEAD, "completed")] + ([("b" * 40, "completed")] if pushed else [])
    assert ("didn't finish" in gh.checks[0]["title"]) == pushed


def test_a_run_for_an_older_commit_keeps_the_conclusion_of_the_review_it_posted(tmp_path, monkeypatch):
    """A re-run of an older run, or a push just before the early step: both steps read the PR's head, which isn't the event's
    commit, and the check run the review completed was then completed again as one that didn't finish."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    gh.move_head(7, "b" * 40)
    critical = {**json.loads(model_answer())["findings"][0], "severity": "critical"}
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel(model_answer(findings=[critical])))
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    early = {"STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"], "STRATUM_EARLY_CONCLUSION": outputs(env)["conclusion"]}
    assert action.main({**env, **early}) == 0
    [run] = gh.checks
    assert (run["status"], run["conclusion"]) == ("completed", "failure") and "didn't finish" not in run["title"]


def test_a_review_that_starts_over_on_a_push_completes_the_early_run_of_the_old_commit(tmp_path, monkeypatch):
    """`review.events` leaves out pushes, so the running review reads the new commit itself."""
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY + "  events: [opened]\n"})
    gh.pull = lambda number: copy.deepcopy(gh.pulls[number])  # GitHub's answer, which a later push doesn't reach

    class PushedMeanwhile(FakeModel):
        def complete(self, system, user, **kwargs):
            gh.move_head(7, "b" * 40, FIXED)
            return super().complete(system, user, **kwargs)

    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: PushedMeanwhile(model_answer(), model_answer(findings=[])))
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    assert action.main({**env, "STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"]}) == 0
    assert [(run["head"], run["status"]) for run in gh.checks] == [(HEAD, "completed"), ("b" * 40, "completed")]
    [summary] = gh.issue_comments_[7]
    assert publish.State.decode(summary["body"]).reviewed == "b" * 40 and publish.EARLY_STOPPED not in summary["body"]


def test_a_review_that_finds_the_pr_closed_says_the_model_didnt_finish(tmp_path, monkeypatch):
    gh = GitHub(diff=DIFF, files={(".stratum/policy.yml", "main"): EARLY})
    monkeypatch.setattr(action, "model_from_policy", lambda policy, env: FakeModel(model_answer()))
    env = event_env(tmp_path, monkeypatch, gh, pr_payload())
    action.early(env)
    gh.pulls[7]["state"] = "closed"
    assert action.main({**env, "STRATUM_EARLY_CHECK_RUN": outputs(env)["check-run"]}) == 0
    assert publish.EARLY_STOPPED in gh.issue_comments_[7][0]["body"]
    assert [r["status"] for r in gh.checks] == ["completed"]


def test_the_api_completes_the_run_it_started_and_posts_one_when_its_gone(monkeypatch):
    from stratum_open.github.api import GitHub as RealGitHub, GitHubError

    gh = RealGitHub("t", "acme/widget")
    sent = []

    def request(method, url, **kwargs):
        sent.append((method, url.rsplit("/acme/widget", 1)[1], kwargs.get("json")))
        if method == "PATCH" and url.endswith("/check-runs/404"):
            raise GitHubError(404, "Not Found")
        return {"id": 9}

    monkeypatch.setattr(gh, "request", request)
    gh.start_check_run(HEAD, "Stratum", "Checks: nothing. Model: still running.", "text")
    gh.check_run(HEAD, "Stratum", "success", "No findings", "text", "", [], run_id=9)
    gh.check_run(HEAD, "Stratum", "success", "No findings", "text", "", [], run_id=404)
    gh.delete_review_comment(12)
    assert [(method, path) for method, path, _ in sent] == [
        ("POST", "/check-runs"), ("PATCH", "/check-runs/9"), ("PATCH", "/check-runs/404"), ("POST", "/check-runs"), ("DELETE", "/pulls/comments/12")]
    assert sent[0][2]["status"] == "in_progress" and "conclusion" not in sent[0][2]
    assert sent[1][2]["status"] == "completed" and sent[1][2]["conclusion"] == "success" and "name" not in sent[1][2]


def test_the_end_state_matches_with_learning_from_history_on():
    # A check rule maintainers voted down on five earlier PRs: the early post
    # leaves it out too, so it never goes up only to be taken down, and the
    # comments it posts ask for votes as the full review's do.
    from test_learn import first_review, react, stratum_comment  # noqa: F401  (stratum_comment: same ids)

    check = next(c for c in first_review().values() if "a check (`" in c["body"])
    rule = publish._FINDING.search(check["body"]).group(2)
    voters = ("mona", "lisa", "otto", "rob", "sam")

    def before(gh):
        gh.permissions = dict.fromkeys(voters, "write")
        for pr, login in zip((10, 11, 12, 13, 14), voters):
            old = dict(check, id=next(_ids), pull_request_url=f"https://api.github.com/repos/acme/widget/pulls/{pr}", reactions={"-1": 1})
            react(gh, old, (login, "-1"))
            gh.history_review_comments.append(old)

    policy_text = EARLY + "  learn_from_history: true\n"
    off, on = both_ways([model_answer()], policy_text=policy_text, before=before)
    assert end_state(on) == end_state(off)
    assert on.deleted == []  # nothing posted early had to be taken down
    assert not any(rule in c["body"] for c in comments_posted(on))
    assert all("👍 or 👎 tells Stratum" in c["body"] for c in comments_posted(on))
