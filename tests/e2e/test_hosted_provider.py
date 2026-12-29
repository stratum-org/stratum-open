"""`review.provider`, from each place Stratum runs: the Action, the App, GitLab
CI, the command line and the MCP server. The provider's address is swapped for
the fake model server's, so what it would be sent, and with what, is what the
fake was. Each place says who hosts the model, and without a key asks it nothing."""

from __future__ import annotations

import json
import subprocess

import pytest

from stratum_open import action, cli
from stratum_open.app import Server
from stratum_open.github.commands import handle
from stratum_open.gitlab import ci
from stratum_open.mcp_server import Tools
from stratum_open.policy import PROVIDERS
from stratum_open.runner import review_pull
from stratum_open.storage import SQLiteStorage

from conftest import DIFF, SQL_LINE, head_of
from fake_gitlab import FakeGitLabServer
from fake_model import Response, finding, json_reply

POLICY = "review:\n  model: hosted\n  provider: openrouter\n  model_name: qwen/qwen3-coder\n"
KEY = "k3y-" + "for-the-fake-provider"
HOSTED = "`qwen/qwen3-coder`, hosted by OpenRouter"
NO_KEY = "there's no key for OpenRouter, so it wasn't asked; set STRATUM_MODEL_API_KEY (`model-api-key` in the Action)"
CALLS = ["/v1/models", "/v1/chat/completions"]  # and no /api/version, which is a question for Ollama


@pytest.fixture
def provider(fake_openai_model, monkeypatch):
    monkeypatch.setitem(PROVIDERS, "openrouter", ("OpenRouter", fake_openai_model.url))
    for name in ("STRATUM_MODEL_ENDPOINT", "STRATUM_MODEL_NAME", "STRATUM_MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return fake_openai_model


@pytest.fixture
def pr(fake_github):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.files[(".stratum/policy.yml", "main")] = POLICY
    fake_github.permissions["dave"] = "write"
    return fake_github


def run_action(pr, tmp_path, start=action.main, **env) -> str:
    """The Action on the PR; the summary it posted."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"action": "opened", "repository": {"full_name": pr.repo, "default_branch": "main"},
                                 "pull_request": {"number": 7, "draft": False, "head": {"sha": head_of(7)}}}))
    assert start({"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_EVENT_PATH": str(event), "GITHUB_REPOSITORY": pr.repo,
                  "GITHUB_API_URL": pr.url, "STRATUM_GITHUB_TOKEN": pr.token, "STRATUM_BOT_LOGIN": pr.bot, **env}) == 0
    [summary] = pr.summary_comments(7)
    return summary["body"]


def asked(provider) -> list[str]:
    return [call["path"] for call in provider.calls]


def used_the_provider(provider) -> bool:
    [chat] = provider.chat_calls
    return asked(provider) == CALLS and chat["headers"]["Authorization"] == f"Bearer {KEY}" and chat["body"]["model"] == "qwen/qwen3-coder"


def test_the_action_asks_the_provider_and_names_it(pr, provider, tmp_path):
    summary = run_action(pr, tmp_path, STRATUM_MODEL_API_KEY=KEY + "\n")  # a secret is easily saved with its line break
    assert used_the_provider(provider)
    assert f"Model: {HOSTED}, chosen by this project's maintainers." in summary
    assert "on a model the maintainers chose." in summary and "Couldn't do everything" not in summary


def test_a_model_that_thinks_until_its_cut_off_still_gives_a_review(pr, provider, tmp_path):
    provider.queue(Response.ok("", finish_reason="length", output_tokens=10240), Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    summary = run_action(pr, tmp_path, STRATUM_MODEL_API_KEY=KEY)
    assert [call["body"].get("reasoning_effort") for call in provider.chat_calls] == [None, "none"]
    assert "Unknown id" in pr.posted_text() and "Couldn't do everything" not in summary


def test_the_early_summary_names_the_provider_before_its_asked(pr, provider, tmp_path):
    pr.files[(".stratum/policy.yml", "main")] = POLICY + "  early_checks: true\n"
    summary = run_action(pr, tmp_path, action.early, STRATUM_MODEL_API_KEY=KEY)
    assert asked(provider) == [] and "still running" in summary
    assert f"Model: {HOSTED}, chosen by this project's maintainers." in summary and "on a model the maintainers chose." in summary


@pytest.mark.parametrize("profile", ["small", "large"])
def test_without_a_key_the_action_sends_nothing_and_says_what_to_set(pr, provider, tmp_path, profile):
    pr.files[(".stratum/policy.yml", "main")] = POLICY + f"  profile: {profile}\n"
    summary = run_action(pr, tmp_path, STRATUM_MODEL_API_KEY="")
    assert asked(provider) == []
    assert f"so this review has only the checks: {NO_KEY}" in summary
    assert "SQL built from strings" in summary  # the checks' finding
    assert "couldn't reach" not in summary and "sent the model" not in summary and "calls failed" not in summary


def test_the_actions_own_endpoint_wins_and_the_provider_isnt_named(pr, provider, tmp_path):
    PROVIDERS["openrouter"] = ("OpenRouter", "http://localhost:9/v1")  # nothing listens there; the fixture puts the real one back
    summary = run_action(pr, tmp_path, STRATUM_MODEL_ENDPOINT=provider.url, STRATUM_MODEL_NAME="gpt-oss:20b")
    assert provider.chat_calls and "Authorization" not in provider.chat_calls[0]["headers"]
    assert "Model: `gpt-oss:20b`, chosen by this project's maintainers." in summary
    assert "OpenRouter" not in summary and "on a model the maintainers run." in summary


@pytest.mark.parametrize("policy, env", [(POLICY + "  endpoint: off\n", {}), (POLICY, {"STRATUM_MODEL_ENDPOINT": "off"})])
def test_off_wins_over_the_provider(pr, provider, tmp_path, policy, env):
    pr.files[(".stratum/policy.yml", "main")] = policy
    summary = run_action(pr, tmp_path, STRATUM_MODEL_API_KEY=KEY, **env)
    assert asked(provider) == []
    assert "Model: off, as this project's maintainers chose" in summary and "Policy problem" not in summary


@pytest.mark.parametrize("status, said", [
    (401, "OpenRouter answered 401: it doesn't accept the key; check STRATUM_MODEL_API_KEY"),
    (402, "OpenRouter answered 402: the account has no credit left, or a problem with its billing: "),
    (403, "OpenRouter answered 403: it doesn't allow this for the key, its account or what was sent: "),
])
def test_a_refusal_about_the_key_or_the_account_reads_as_one(pr, provider, tmp_path, capsys, status, said):
    provider.default = Response.status(status, {"error": {"message": f"No. Key: {KEY}, or k3y-****************ider."}})
    summary = run_action(pr, tmp_path, STRATUM_MODEL_API_KEY=KEY)
    assert said in summary and "SQL built from strings" in summary
    out = capsys.readouterr()
    for text in (pr.posted_text(), out.out, out.err):
        assert KEY not in text and "****" not in text and "ider." not in text


@pytest.mark.parametrize("operator_names_it", [False, True])
def test_the_app_asks_the_provider_and_names_it_in_its_replies_too(pr, provider, tmp_path, monkeypatch, operator_names_it):
    class Auth:
        api = pr.url

        def token(self, installation_id):
            return pr.token

        def bot_login(self):
            return pr.bot

    monkeypatch.setattr(Server, "checkout", lambda *args: None)
    env = {"STRATUM_MODEL_API_KEY": KEY}
    if operator_names_it:  # as docs/github-app.md says to, for every repo the App is on
        pr.files.pop((".stratum/policy.yml", "main"))
        env |= {"STRATUM_MODEL_ENDPOINT": provider.url, "STRATUM_MODEL_NAME": "qwen/qwen3-coder"}
    app = Server(Auth(), "s3cret", SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"), env=env, workers=0, log=lambda line: None)
    ctx = app.context(1, pr.repo, "main")
    review_pull(ctx, 7)
    assert operator_names_it or used_the_provider(provider)
    [summary] = pr.summary_comments(7)
    assert f"Model: {HOSTED}, chosen by this project's maintainers." in summary["body"] and "on a model the maintainers chose." in summary["body"]

    finding = ctx.gh.review_comments(7)[0]
    for command, said in (("/stratum ask is it safe?", f"AI-generated by {HOSTED}, from this PR and its review."), ("/stratum explain", f"AI-generated by {HOSTED}.")):
        provider.queue(Response.ok("It isn't."))
        assert handle(ctx, "pull_request_review_comment", {
            "action": "created", "pull_request": {"number": 7}, "repository": {"default_branch": "main"},
            "comment": {"id": 9001, "in_reply_to_id": finding["id"], "body": command, "user": {"login": "dave", "type": "User"}}})
        assert said in pr.posted_text()


@pytest.mark.parametrize("key", [KEY, ""])
def test_gitlab_ci_asks_the_provider_and_names_it(provider, key):
    with FakeGitLabServer() as gl:
        gl.add_mr(7, diff=DIFF)
        gl.set_policy(POLICY)
        assert ci.main({
            "CI_MERGE_REQUEST_IID": "7", "CI_MERGE_REQUEST_PROJECT_ID": str(gl.project_id), "CI_PROJECT_ID": str(gl.project_id),
            "CI_MERGE_REQUEST_SOURCE_PROJECT_ID": str(gl.project_id), "CI_MERGE_REQUEST_PROJECT_PATH": gl.path, "CI_API_V4_URL": gl.url,
            "CI_JOB_NAME": "stratum", "STRATUM_GITLAB_TOKEN": gl.token, "STRATUM_MODEL_API_KEY": key}) == 0
        [summary] = gl.summary_notes(7)
    assert f"Model: {HOSTED}, chosen by this project's maintainers." in summary["body"]
    assert used_the_provider(provider) if key else asked(provider) == [] and NO_KEY in summary["body"]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A branch that adds a query built from strings, in a repo whose policy names the provider."""
    repo = tmp_path / "repo"
    (repo / ".stratum").mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=a", "-c", "user.email=a@example.com", "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    (repo / ".stratum" / "policy.yml").write_text(POLICY)
    git("add", ".")
    git("commit", "-q", "-m", "Add a policy")
    git("checkout", "-q", "-b", "feature")
    (repo / "users.py").write_text('def get(conn, name):\n    return conn.execute(f"SELECT * FROM users WHERE name = \'{name}\'")\n')
    git("add", ".")
    git("commit", "-q", "-m", "Add get()")
    monkeypatch.chdir(repo)


@pytest.mark.parametrize("key", [KEY, ""])
def test_the_command_line_asks_the_provider_and_names_it(checkout, provider, monkeypatch, capsys, key):
    monkeypatch.setenv("STRATUM_MODEL_API_KEY", key)
    provider.default = Response.ok(json_reply(summary="Adds a lookup."))
    assert cli.main(["review", "--local", "main"]) == 0
    out, err = capsys.readouterr()
    assert f"Model: {HOSTED}." in err.splitlines() and "SQL built from strings" in out
    if key:
        assert used_the_provider(provider) and "What this changes: Adds a lookup." in out
    else:
        assert asked(provider) == [] and f"The model didn't answer: {NO_KEY}" in err.splitlines()


@pytest.mark.parametrize("key", [KEY, ""])
def test_the_mcp_server_asks_the_provider_and_names_it(checkout, provider, monkeypatch, key):
    monkeypatch.setenv("STRATUM_MODEL_API_KEY", key)
    review = Tools().review_local("main")
    assert f"Model: {HOSTED}." in review["notes"] and [f["rule"] for f in review["findings"]] == ["code/sql"]
    assert review["model"]["answered"] is bool(key)
    assert used_the_provider(provider) if key else asked(provider) == [] and f"No model answered ({NO_KEY}), so this has only the checks." in review["notes"]
