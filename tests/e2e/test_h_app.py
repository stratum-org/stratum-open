"""H. The GitHub App: webhook verification and parsing, the job queue, the
database, retention, and startup checks."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from stratum_open.app import AppAuth, Server, from_env
from stratum_open.findings import Finding
from stratum_open.github.feedback import collect_votes
from stratum_open.storage import SQLiteStorage

from conftest import DIFF, SQL_LINE, head_of
from contract import assert_contract, run_stratum
from fake_model import Response, finding, json_reply

HEAD = head_of(7)
SECRET = b"s3cret"


class StubAuth:
    api = "https://api.github.invalid"

    def bot_login(self):
        return "stratum[bot]"


def make_server(tmp_path, monkeypatch, storage=None, **kwargs) -> Server:
    monkeypatch.setattr("threading.Thread.start", lambda self: None)  # no workers
    return Server(StubAuth(), SECRET.decode(), storage or SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"), env={}, log=kwargs.pop("log", lambda line: None), **kwargs)


def call(server, body: bytes, *, event="pull_request", secret=SECRET, path="/webhook", signature=None, length=None, delivery="d-1"):
    sig = signature if signature is not None else "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    environ = {"PATH_INFO": path, "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(body)) if length is None else length,
               "wsgi.input": io.BytesIO(body), "HTTP_X_HUB_SIGNATURE_256": sig, "HTTP_X_GITHUB_EVENT": event, "HTTP_X_GITHUB_DELIVERY": delivery}
    status: list[str] = []
    response = b"".join(server(environ, lambda s, headers: status.append(s)))
    return status[0], json.loads(response)


def pr_event(number=7, action="synchronize", **extra):
    return json.dumps({"action": action, "installation": {"id": 1}, "repository": {"full_name": "acme/widget", "default_branch": "main"},
                       "pull_request": {"number": number, "draft": False, "head": {"sha": HEAD}}, **extra}).encode()


@pytest.mark.parametrize("kwargs, expected", [
    ({"signature": ""}, "401 Unauthorized"), ({"signature": "sha256=deadbeef"}, "401 Unauthorized"), ({"secret": b"wrong"}, "401 Unauthorized"),
    ({"signature": "sha1=abc"}, "401 Unauthorized"), ({}, "202 Accepted"),
    # Not ASCII: the byte E9 as WSGI hands it over, and a lone surrogate, which has no UTF-8 form.
    ({"signature": "sha256=\xe9"}, "401 Unauthorized"), ({"signature": "sha256=\udce9"}, "401 Unauthorized"),
])
def test_webhook_signature(tmp_path, monkeypatch, kwargs, expected):
    server = make_server(tmp_path, monkeypatch)
    assert call(server, pr_event(), **kwargs)[0] == expected
    assert server._queue.qsize() == (1 if expected.startswith("202") else 0)


def test_a_server_with_no_secret_accepts_nothing(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    server.secret = b""
    assert call(server, pr_event(), secret=b"")[0] == "401 Unauthorized"


@pytest.mark.parametrize("body, event, expected", [
    (b"not json", "pull_request", "400 Bad Request"), (b"[1, 2]", "pull_request", "400 Bad Request"), (b'"text"', "pull_request", "400 Bad Request"),
    (b"null", "pull_request", "400 Bad Request"), (b"{}", "pull_request", "202 Accepted"), (b"{}", "star", "202 Accepted"),
    (json.dumps({"action": "opened", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}}).encode(), "pull_request", "202 Accepted"),
    (json.dumps({"action": "opened", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}, "pull_request": None}).encode(), "pull_request", "202 Accepted"),
    (json.dumps({"action": "opened", "installation": "1", "repository": "acme/widget", "pull_request": [7]}).encode(), "pull_request", "202 Accepted"),
    (json.dumps({"action": "created", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}, "issue": {"number": 7, "pull_request": {}},
                 "comment": {"id": 9, "body": None}}).encode(), "issue_comment", "202 Accepted"),
    (json.dumps({"action": "created", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}, "issue": {"number": 7, "pull_request": {}},
                 "comment": None}).encode(), "issue_comment", "202 Accepted"),
    (json.dumps({"action": "deleted", "installation": {"id": 1}, "repositories": [None, {"name": "x"}, {"full_name": "acme/gone"}]}).encode(), "installation", "202 Accepted"),
    (json.dumps({"action": "destroyed", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}}).encode(), "merge_group", "202 Accepted"),
    (json.dumps({"action": "checks_requested", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}}).encode(), "merge_group", "400 Bad Request"),
], ids=["not-json", "list", "string", "null", "empty-object", "unknown-event", "missing-pr", "null-pr", "wrong-types", "null-comment-body", "null-comment", "odd-uninstall", "left-the-merge-queue",
        "no-merge-group"])
def test_malformed_payloads_never_give_a_500(tmp_path, monkeypatch, body, event, expected):
    logs: list[str] = []
    server = make_server(tmp_path, monkeypatch, log=logs.append)
    status, data = call(server, body, event=event)
    assert status == expected, (status, data)
    if status.startswith("202"):
        assert data == {"queued": False}


def test_bad_content_length_and_oversized_bodies(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    assert call(server, pr_event(), length="abc")[0] == "400 Bad Request"
    assert call(server, pr_event(), length="0")[0] == "413 Payload Too Large"
    assert call(server, pr_event(), length=str(30 * 1024 * 1024))[0] == "413 Payload Too Large"


def test_replayed_and_racing_deliveries_queue_one_job(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    for _ in range(3):
        call(server, pr_event(action="opened"), delivery="same")
    call(server, pr_event(action="synchronize"), delivery="later")
    assert server._queue.qsize() == 1 and server._pending[("acme/widget", 7, "review")][1]["action"] == "synchronize"
    comment = json.dumps({"action": "created", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}, "issue": {"number": 7, "pull_request": {}},
                          "comment": {"id": 9, "body": "/stratum triage"}}).encode()
    for n in range(50):  # each with its own delivery id, so it's the queue's per-comment key doing the collapsing
        call(server, comment, event="issue_comment", delivery=f"comment-{n}")
    assert server._queue.qsize() == 2, "fifty copies of one comment are one job"


class BrokenStorage(SQLiteStorage):
    def record_job(self, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")


def test_a_worker_survives_a_job_that_fails_and_a_database_that_fails_too(tmp_path):
    logs: list[str] = []
    storage = BrokenStorage(str(tmp_path / "s.db"))
    server = Server(StubAuth(), SECRET.decode(), storage, str(tmp_path / "repos"), env={}, workers=1, log=logs.append)
    runs: list[str] = []

    def failing_run(event, payload):
        runs.append(event)
        raise RuntimeError("the review blew up with token ghp_" + "S3cretS3cretS3cretS3cretS3cretS3cret")

    server.run = failing_run  # type: ignore[method-assign]
    for n in (1, 2, 3):
        call(server, pr_event(number=n), delivery=str(n))
    deadline = time.monotonic() + 10
    while len(runs) < 3 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(runs) == 3, "the worker thread died after the first failure"
    assert any("couldn't record the failed job either" in line for line in logs)
    assert "ghp_S3cret" not in "\n".join(logs) and "[redacted]" in "\n".join(logs)


def test_retention_purges_findings_after_180_days_and_jobs_after_14(tmp_path):
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    now = datetime(2026, 11, 3, tzinfo=timezone.utc)
    storage.record_review("acme/widget", 7, HEAD, 50, "s", [Finding("t", "d", path="x.py")])
    storage.record_job("acme/widget", 7, "review", "published")
    with storage._tx() as db:
        db.execute("UPDATE reviews SET created_at = ?", ((now - timedelta(days=181)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
        db.execute("UPDATE jobs SET created_at = ?", ((now - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    storage.record_review("acme/widget", 8, HEAD, 50, "s", [Finding("t2", "d", path="y.py")])
    deleted = storage.purge(findings_days=180, jobs_days=14, now=now)
    assert deleted == {"reviews": 1, "findings": 1, "jobs": 1}
    assert storage.latest_findings("acme/widget", 8) and not storage.latest_findings("acme/widget", 7)


def test_the_daily_purge_reaches_every_installation_and_repo_past_one_that_fails(fake_github, tmp_path, monkeypatch):
    """purge_all pages through the installations and each one's repos, and an
    installation or repo that fails is logged and skipped, never the rest."""
    monkeypatch.setattr(Server, "_purge_loop", lambda self: None)  # the test calls purge_all itself
    fake_github.per_page_cap = 2  # GitHub pages 100 at a time; 2 keeps the test small
    fake_github.installations = [{"id": 1}, {"id": 2}, {"id": 3}]  # 3 is on the second page
    repos = ["acme/blocked"] + [f"acme/r{i}" for i in range(4)]  # three pages
    fake_github.installation_repos = [{"full_name": repo, "default_branch": "main"} for repo in repos]
    fake_github.fail("POST", r"/app/installations/1/access_tokens", 403, times=0)  # a suspended installation
    fake_github.fail("POST", r"/app/installations/2/access_tokens", 404, times=0)
    fake_github.fail("GET", r"^/repos/acme/blocked/", 451, body={"message": "Repository access blocked"}, times=0)
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    for repo in repos:
        storage.record_review(repo, 1, HEAD, 10, "s", [Finding("t", "d", path="x.py")])
        storage.record_job(repo, 1, "review", "published")
    old = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with storage._tx() as db:
        db.execute("UPDATE reviews SET created_at = ?", (old,))
        db.execute("UPDATE jobs SET created_at = ?", (old,))
    logs: list[str] = []
    server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), storage, str(tmp_path / "repos"), env={}, workers=0,
                    log=logs.append)

    server.purge_all()

    assert {repo: rows for repo in repos for table, rows in storage.export(repo).items() if rows} == {}
    assert any(line.startswith("purge: installation 1: ") and "403" in line for line in logs)
    assert any(line.startswith("purge: installation 2: ") and "404" in line for line in logs)
    # A repo whose policy can't be read is purged with the default retention.
    assert any(line.startswith("acme/blocked: ") and "451" in line and "180 days" in line for line in logs)


def test_the_daily_purge_moves_the_rows_of_a_renamed_repo_to_its_new_name(fake_github, tmp_path, monkeypatch):
    """GitHub lists a renamed repo by its new name only, and an uninstall names it so too: rows left under the old name
    would outlive both, and a rule muted there would come back."""
    monkeypatch.setattr(Server, "_purge_loop", lambda self: None)  # the test calls purge_all itself
    fake_github.installation_repos = [{"full_name": "acme/New", "default_branch": "main"}]
    fake_github.renamed = {"acme/old": fake_github.installation_repos[0], "acme/moved-away": {"full_name": "other/repo"}}
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    for repo in ("acme/Old", "acme/moved-away", "acme/deleted"):
        storage.record_review(repo, 1, HEAD, 10, "s", [Finding("t", "d", path="x.py")])
    with storage._tx() as db:
        db.execute("UPDATE reviews SET created_at = ?", ((datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    storage.record_review("acme/Old", 2, HEAD, 10, "s", [Finding("t", "d", path="x.py")])
    storage.mute("acme/Old", "code/sql", "mona")
    server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), storage, str(tmp_path / "repos"), env={}, workers=0,
                    log=lambda line: None)
    os.makedirs(server._clone_dir("acme/Old"))

    server.purge_all()

    assert not any(storage.export("acme/old").values()) and not os.path.exists(server._clone_dir("acme/Old"))
    assert [review["pr"] for review in storage.export("acme/new")["reviews"]] == [2]  # PR 1's is past the 180 days
    assert storage.muted_rules("acme/new") == {"code/sql"}
    # The App isn't on these, as far as GitHub says, so nothing says how long to keep them.
    assert storage.latest_findings("acme/moved-away", 1) and storage.latest_findings("acme/deleted", 1)
    uninstall = {"action": "deleted", "installation": {"id": 1}, "repositories": [{"full_name": "acme/New"}]}
    call(server, json.dumps(uninstall).encode(), event="installation")
    assert not any(storage.export("acme/new").values())


def test_a_renamed_repo_that_cant_be_moved_doesnt_keep_the_next_from_moving(fake_github, tmp_path, monkeypatch):
    monkeypatch.setattr(Server, "_purge_loop", lambda self: None)  # the test calls purge_all itself
    fake_github.installation_repos = [{"full_name": "acme/new-a", "default_branch": "main"}, {"full_name": "acme/new-b", "default_branch": "main"}]
    fake_github.renamed = dict(zip(("acme/a", "acme/b"), fake_github.installation_repos))
    storage, logs = SQLiteStorage(str(tmp_path / "s.db")), []
    for repo in fake_github.renamed:
        storage.mute(repo, "code/sql", "mona")
    move = storage.rename_repo

    def locked_for_a(old, new):
        if old == "acme/a":
            raise sqlite3.OperationalError("database is locked")
        move(old, new)

    monkeypatch.setattr(storage, "rename_repo", locked_for_a)
    server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), storage, str(tmp_path / "repos"), env={}, workers=0,
                    log=logs.append)
    server.purge_all()
    assert storage.repos() == ["acme/a", "acme/new-b"]  # the next daily purge tries acme/a again
    assert any(line.startswith("acme/a: ") and "database is locked" in line for line in logs)


def _private_key() -> str:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError:  # pragma: no cover
        pytest.skip("cryptography (the `app` extra) isn't installed")
    return rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()


def test_uninstall_deletes_the_repos_rows_at_once(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    server.storage.record_review("acme/widget", 7, HEAD, 50, "s", [Finding("t", "d", path="x.py")])
    server.storage.record_vote("acme/widget", "model:t", "f" * 12, 1, "mona", -1)
    server.storage.record_review("other/repo", 1, HEAD, 50, "s", [Finding("t", "d", path="x.py")])
    body = json.dumps({"action": "deleted", "installation": {"id": 1}, "repositories": [{"full_name": "acme/widget"}]}).encode()
    assert call(server, body, event="installation")[0] == "202 Accepted"
    assert server.storage.export("acme/widget") == {t: [] for t in ("reviews", "findings", "jobs", "votes", "mutes", "vote_resets")}
    assert server.storage.latest_findings("other/repo", 1)


class GoneAuth(StubAuth):
    """After the uninstall: GitHub gives no token, and lists no installation."""

    def token(self, installation_id):
        raise RuntimeError("404 Client Error: Not Found for url: .../app/installations/1/access_tokens")

    def installations(self):
        return []


def start_worker(server, monkeypatch):
    monkeypatch.undo()  # make_server held the workers back
    threading.Thread(target=server._work, daemon=True).start()


def wait_for(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert condition()


def test_the_jobs_of_one_pr_run_in_the_order_they_came(tmp_path, monkeypatch):
    server, ran = make_server(tmp_path, monkeypatch), []
    server.run = lambda event, payload: ran.append(payload["comment"]["body"])  # type: ignore[method-assign]
    for n, command in enumerate(("/stratum mute code/sql", "/stratum unmute code/sql")):
        body = {"action": "created", "installation": {"id": 1}, "repository": {"full_name": "acme/widget"}, "issue": {"number": 7, "pull_request": {}},
                "comment": {"id": n + 1, "body": command}}
        call(server, json.dumps(body).encode(), event="issue_comment", delivery=str(n))
    server._queue.put(server._queue.get())  # as a worker does with a job whose PR another one is busy with
    start_worker(server, monkeypatch)
    wait_for(lambda: len(ran) == 2)
    assert ran == ["/stratum mute code/sql", "/stratum unmute code/sql"]


def test_a_job_queued_when_the_app_is_uninstalled_leaves_no_row(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    server.auth = GoneAuth()
    uninstall = json.dumps({"action": "deleted", "installation": {"id": 1}, "repositories": [{"full_name": "acme/widget"}]}).encode()
    other = json.dumps({"action": "opened", "installation": {"id": 2}, "repository": {"full_name": "other/repo"}, "pull_request": {"number": 1}}).encode()
    assert call(server, pr_event(), delivery="1")[1] == {"queued": True}
    call(server, uninstall, event="installation", delivery="2")
    assert call(server, other, delivery="3")[1] == {"queued": True}
    start_worker(server, monkeypatch)
    wait_for(lambda: server.storage.export("other/repo")["jobs"])  # one worker: acme/widget's job came first
    assert server.storage.export("acme/widget") == {t: [] for t in ("reviews", "findings", "jobs", "votes", "mutes", "vote_resets")}


def test_a_job_running_when_the_app_is_uninstalled_has_its_rows_deleted_when_it_ends(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    uninstalled, started = threading.Event(), threading.Event()

    def run(event, payload):
        started.set()
        uninstalled.wait(10)
        server.storage.record_review("acme/widget", 7, HEAD, 50, "s", [Finding("t", "d", path="x.py")])
        os.makedirs(server._clone_dir("acme/widget"), exist_ok=True)
        raise RuntimeError("the installation is gone")

    server.run = run  # type: ignore[method-assign]
    call(server, pr_event(), delivery="1")
    start_worker(server, monkeypatch)
    assert started.wait(10)
    call(server, json.dumps({"action": "deleted", "installation": {"id": 1}, "repositories": [{"full_name": "acme/widget"}]}).encode(),
         event="installation", delivery="2")
    uninstalled.set()
    wait_for(lambda: not server._busy)
    assert server.storage.export("acme/widget") == {t: [] for t in ("reviews", "findings", "jobs", "votes", "mutes", "vote_resets")}
    assert not os.path.exists(server._clone_dir("acme/widget"))
    # Installed again: its next job is kept.
    server.run = lambda event, payload: server.storage.record_job("acme/widget", 7, "review", "published")  # type: ignore[method-assign]
    call(server, pr_event(), delivery="3")
    wait_for(lambda: server.storage.export("acme/widget")["jobs"])


def test_the_daily_purge_deletes_old_job_rows_of_repos_no_longer_installed(tmp_path, monkeypatch):
    server = make_server(tmp_path, monkeypatch)
    server.auth = GoneAuth()
    server.storage.record_review("gone/repo", 1, HEAD, 50, "s", [Finding("t", "d", path="x.py")])
    server.storage.record_job("gone/repo", 1, "review", "error", "HTTPError: 404")
    server.storage.record_job("gone/repo", 2, "review", "error", "HTTPError: 404")
    with server.storage._tx() as db:
        db.execute("UPDATE jobs SET created_at = ? WHERE pr = 1", ((datetime.now(timezone.utc) - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    server.purge_all()
    exported = server.storage.export("gone/repo")
    assert [job["pr"] for job in exported["jobs"]] == [2]
    assert exported["reviews"]  # their retention is the repo's own policy, which purge_all can't read here


def test_stratum_data_shows_and_deletes(tmp_path):
    db = str(tmp_path / "s.db")
    storage = SQLiteStorage(db)
    storage.record_review("acme/widget", 7, HEAD, 50, "summary", [Finding("t", "d", path="x.py")])
    storage.record_vote("acme/widget", "model:t", "f" * 12, 1, "mona", -1)
    storage.close()
    shown = run_stratum(["data", "export", "--db", db, "--repo", "acme/widget"], env={})
    assert shown.returncode == 0 and json.loads(shown.stdout)["reviews"][0]["summary"] == "summary"
    deleted = run_stratum(["data", "delete", "--db", db, "--repo", "acme/widget", "--all"], env={})
    assert deleted.returncode == 0 and "Deleted 3 row(s)" in deleted.stdout
    missing = run_stratum(["data", "export", "--db", str(tmp_path / "nope.db"), "--repo", "acme/widget"], env={})
    assert missing.returncode == 1 and "Only the GitHub App stores data" in missing.stderr and "Traceback" not in missing.stderr


def test_votes_from_users_without_write_access_are_ignored(fake_github, make_context, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.permissions.update({"mona": "write", "erin": "read"})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    comment = next(c for c in fake_github.inline_comments(7) if "Unknown id" in c["body"])
    comment["reactions"] = {"+1": 1, "-1": 2}
    fake_github.reactions[comment["id"]] = [{"content": "-1", "user": {"login": "mona"}}, {"content": "-1", "user": {"login": "erin"}},
                                           {"content": "+1", "user": {"login": "ghost"}}, {"content": "heart", "user": {"login": "mona"}}, {"content": "-1", "user": None}]
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 1)}


def _utc(seconds_from_now: int) -> str:
    """A time as GitHub gives it, `seconds_from_now` away."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds_from_now))


def _react(fake_github, comment, reactions):
    """(login, "+1" or "-1", GitHub's created_at or None) for each reaction on the comment."""
    comment["reactions"] = {vote: sum(content == vote for _, content, _ in reactions) for vote in ("+1", "-1")}
    fake_github.reactions[comment["id"]] = [{"content": content, "user": {"login": login}, **({"created_at": at} if at else {})}
                                           for login, content, at in reactions]


def test_an_unmuted_rule_stays_unmuted_when_the_reactions_that_muted_it_are_read_again(fake_github, make_context, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    voters = ["m0", "m1", "m2", "m3", "m4", "m5"]
    fake_github.permissions.update({login: "write" for login in [*voters, "dave", "nell"]})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5),
                                             finding("app/users.py", 'print("unreachable")', title="Dead code", severity="medium")])))
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    unknown, dead = (next(c for c in fake_github.inline_comments(7) if title in c["body"]) for title in ("Unknown id", "Dead code"))
    before = _utc(-3600)

    _react(fake_github, unknown, [(login, "-1", before) for login in voters[:5]])
    _react(fake_github, dead, [("m0", "-1", before)])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 6
    assert storage.muted_rules("acme/widget") == {"model:unknown-id"}

    storage.unmute("acme/widget", "model:unknown-id")  # what `/stratum unmute model:unknown-id` does
    assert storage.muted_rules("acme/widget") == set()
    # The next push reads the same reactions again, and m5's, made before the unmute but not read until now.
    _react(fake_github, unknown, [(login, "-1", before) for login in voters])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.muted_rules("acme/widget") == set()
    assert storage.rule_votes("acme/widget") == {"model:dead-code": (0, 1)}  # another rule's votes still count

    # Votes cast after the unmute count: m0 changed theirs, and dave voted for the first time. nell's
    # reaction comes without a time, so it can't be shown to be after the unmute, and doesn't count.
    after = _utc(60)
    _react(fake_github, unknown, [*[(login, "-1", before) for login in voters[1:]], ("m0", "+1", after), ("dave", "-1", after), ("nell", "-1", None)])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 3
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (1, 1), "model:dead-code": (0, 1)}
    assert storage.muted_rules("acme/widget") == set()


def test_votes_deleted_with_data_delete_stay_deleted_after_the_next_push(fake_github, make_context, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    voters = ["m0", "m1", "m2", "m3", "m4"]
    fake_github.permissions.update({login: "write" for login in [*voters, "dave"]})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    comment = next(c for c in fake_github.inline_comments(7) if "Unknown id" in c["body"])
    before = _utc(-3600)
    _react(fake_github, comment, [(login, "-1", before) for login in voters])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 5
    assert storage.muted_rules("acme/widget") == {"model:unknown-id"}

    assert storage.delete_feedback("acme/widget") == 5  # what `stratum-open data delete --feedback --repo acme/widget` does
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0
    assert storage.rule_votes("acme/widget") == {}
    assert storage.muted_rules("acme/widget") == set()

    after = _utc(60)
    _react(fake_github, comment, [*[(login, "-1", before) for login in voters], ("dave", "-1", after)])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 1)}


def test_votes_deleted_with_everything_else_for_a_repo_stay_deleted_after_the_next_push(fake_github, make_context, fake_model, tmp_path):
    # `data delete --repo R --all` leaves the App installed, so the next push reads the same reactions.
    fake_github.add_pull(7, diff=DIFF)
    voters = ["m0", "m1", "m2", "m3", "m4"]
    fake_github.permissions.update({login: "write" for login in voters})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    db = str(tmp_path / "s.db")
    storage = SQLiteStorage(db)
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    comment = next(c for c in fake_github.inline_comments(7) if "Unknown id" in c["body"])
    _react(fake_github, comment, [(login, "-1", _utc(-3600)) for login in voters])
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 5
    storage.unmute("acme/widget", "model:unknown-id")
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0

    deleted = run_stratum(["data", "delete", "--db", db, "--repo", "acme/widget", "--all"], env={})
    assert deleted.returncode == 0, deleted.stderr
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0
    assert storage.rule_votes("acme/widget") == {}
    assert storage.muted_rules("acme/widget") == set()


def test_a_vote_taken_back_stops_counting(fake_github, make_context, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.permissions.update({"mona": "write", "hubot": "write"})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    comment = next(c for c in fake_github.inline_comments(7) if "Unknown id" in c["body"])

    def react(**by):
        comment["reactions"] = {"+1": sum(v == "+1" for v in by.values()), "-1": sum(v == "-1" for v in by.values())}
        fake_github.reactions[comment["id"]] = [{"content": v, "user": {"login": login}} for login, v in by.items()]

    react(mona="-1", hubot="-1")
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 2
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 2)}
    react(mona="+1")  # hubot took theirs back, mona changed hers
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (1, 0)}

    # GitHub won't say whether mona has write access: her stored vote stays rather than being dropped.
    react(mona="+1", hubot="-1")
    fake_github.fail("GET", r".*/collaborators/mona/permission", 403, body={"message": "Resource not accessible by integration"}, times=0)
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (1, 1)}
    react(mona="-1", hubot="-1")  # ... and follows her reaction when she changes it
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 1
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 2)}

    react()  # every vote taken back: the totals say so, and no reactions are read
    reads = len(fake_github.requests)
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0
    assert storage.rule_votes("acme/widget") == {}
    assert not any("/reactions" in r["path"] for r in fake_github.requests[reads:])


def test_a_voter_whose_access_cannot_be_checked_gets_no_new_vote(fake_github, make_context, fake_model, tmp_path):
    fake_github.add_pull(7, diff=DIFF)
    fake_github.permissions.update({"mona": "write", "hubot": "write"})
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5),
                                             finding("app/users.py", 'print("unreachable")', title="Dead code", severity="medium")])))
    storage = SQLiteStorage(str(tmp_path / "s.db"))
    ctx = make_context(storage=storage, feedback=True)
    from stratum_open.runner import review_pull
    review_pull(ctx, 7)
    unknown, dead = (next(c for c in fake_github.inline_comments(7) if title in c["body"]) for title in ("Unknown id", "Dead code"))

    def react(comment, **by):
        comment["reactions"] = {"+1": sum(v == "+1" for v in by.values()), "-1": sum(v == "-1" for v in by.values())}
        fake_github.reactions[comment["id"]] = [{"content": v, "user": {"login": login}} for login, v in by.items()]

    react(unknown, mona="-1")
    react(dead, mona="-1")
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 2
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 1), "model:dead-code": (0, 1)}

    # Now no one's access can be checked. mona still reacts on one comment and took hers back on the
    # other, where hubot's 👍 means the reactions are read; dave reacts for the first time.
    fake_github.fail("GET", r".*/collaborators/.*/permission", 403, body={"message": "Resource not accessible by integration"}, times=0)
    react(unknown, mona="-1", dave="-1")
    react(dead, hubot="+1")
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 1)}

    # A comment listed without its reaction totals has its reactions read rather than taken as none.
    del unknown["reactions"]
    assert collect_votes(ctx.gh, 7, fake_github.bot, storage) == 0
    assert storage.rule_votes("acme/widget") == {"model:unknown-id": (0, 1)}


@pytest.mark.parametrize("env, says", [
    ({}, "Missing settings: STRATUM_APP_ID, STRATUM_WEBHOOK_SECRET, STRATUM_APP_PRIVATE_KEY"),
    ({"STRATUM_APP_ID": "1", "STRATUM_WEBHOOK_SECRET": "s", "STRATUM_APP_PRIVATE_KEY_FILE": "/nope/key.pem"}, "Couldn't read STRATUM_APP_PRIVATE_KEY_FILE"),
    ({"STRATUM_APP_ID": "1", "STRATUM_WEBHOOK_SECRET": "s", "STRATUM_APP_PRIVATE_KEY": "not a key"}, "doesn't look like a PEM private key"),
    ({"STRATUM_APP_ID": "1", "STRATUM_WEBHOOK_SECRET": "s", "STRATUM_APP_PRIVATE_KEY": "-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----", "STRATUM_WORKERS": "two"}, "STRATUM_WORKERS must be a whole number"),
])
def test_bad_settings_fail_fast_with_a_readable_line(env, says, tmp_path, monkeypatch):
    monkeypatch.setattr("threading.Thread.start", lambda self: None)
    with pytest.raises(SystemExit) as stop:
        from_env({**env, "STRATUM_DB": str(tmp_path / "s.db")})
    assert says in str(stop.value)


def test_unusable_database_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setattr("threading.Thread.start", lambda self: None)
    base = {"STRATUM_APP_ID": "1", "STRATUM_WEBHOOK_SECRET": "s", "STRATUM_APP_PRIVATE_KEY": "-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----"}
    newer = str(tmp_path / "newer.db")
    conn = sqlite3.connect(newer)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(SystemExit) as stop:
        from_env({**base, "STRATUM_DB": newer})
    assert "schema version 99" in str(stop.value)
    with pytest.raises(SystemExit) as stop:
        from_env({**base, "STRATUM_DB": str(tmp_path / "no" / "such" / "dir" / "s.db")})
    assert "Couldn't open the database" in str(stop.value)


def _review_through_the_app(fake_github, fake_model, tmp_path, monkeypatch, logs: list[str]) -> Server:
    """A signed webhook for PR 7, reviewed by a real worker thread on the fake
    GitHub, with the fake model as the server's endpoint; returns once the
    job's row is written."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError:  # pragma: no cover
        pytest.skip("cryptography (the `app` extra) isn't installed")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()
    monkeypatch.setattr(Server, "checkout", lambda self, repo, token, branch, window_days: None)  # no clone of github.com in a test
    server = Server(AppAuth("1", key, api=fake_github.url), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"),
                    env={"STRATUM_MODEL_ENDPOINT": fake_model.url}, workers=1, log=logs.append)
    status, data = call(server, pr_event(action="opened"))
    assert (status, data) == ("202 Accepted", {"queued": True})
    deadline = time.monotonic() + 30
    # The job row is written after review_pull returns, which is after the check run; waiting for it covers every assert after this.
    while not any(job["event"] == "review" for job in server.storage.export("acme/widget")["jobs"]) and time.monotonic() < deadline:
        time.sleep(0.05)
    return server


def test_the_whole_app_flow_over_http_against_the_fakes(fake_github, fake_model, tmp_path, monkeypatch):
    """A signed webhook reaches a real worker thread, which reviews the PR on
    the fake GitHub with the fake model and records the job."""
    fake_github.add_pull(7, diff=DIFF)
    fake_model.queue(Response.ok(json_reply([finding("app/users.py", SQL_LINE, line=5)])))
    logs: list[str] = []
    server = _review_through_the_app(fake_github, fake_model, tmp_path, monkeypatch, logs)
    assert_contract(fake_github, number=7, head=HEAD, logs=logs)
    assert {f["title"] for f in server.storage.latest_findings("acme/widget", 7)} >= {"Unknown id"}
    assert server.storage.export("acme/widget")["jobs"][-1]["outcome"] == "published"
    assert fake_github.requests_to("POST", r"/app/installations/1/access_tokens")


def test_a_review_that_outlasts_its_token_is_posted_with_a_new_one(fake_github, fake_model, tmp_path, monkeypatch):
    """An installation token lasts an hour, and the App reuses it from job to job: the review started with one that runs out
    while the model reads."""
    with monkeypatch.context() as patch:  # no workers or loops: the test runs the job itself
        patch.setattr("threading.Thread.start", lambda self: None)
        server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")),
                        str(tmp_path / "repos"), env={"STRATUM_MODEL_ENDPOINT": fake_model.url}, workers=0, log=lambda line: None)
    monkeypatch.setattr(server, "checkout", lambda *args: None)  # no clone of github.com
    fake_github.add_pull(7, diff=DIFF)
    clock, late, answer = time.time, [0], fake_model._next
    monkeypatch.setattr(time, "time", lambda: clock() + late[0])

    def slow_answer():
        late[0], fake_github.token = 3600, "ghs_the_next_token"  # from here on GitHub refuses the first one
        return answer()

    monkeypatch.setattr(fake_model, "_next", slow_answer)
    server.run("pull_request", json.loads(pr_event(action="opened")))
    assert late == [3600] and server.storage.export("acme/widget")["jobs"][-1]["outcome"] == "published"
    assert_contract(fake_github, number=7, head=HEAD, logs=[])


def test_a_token_github_doesnt_renew_is_used_until_it_runs_out(fake_github, monkeypatch):
    """It's renewed with five minutes left. A 502 or a dropped connection there lost the review, between its comments and its
    summary too, though the token was still good."""
    auth = AppAuth("1", _private_key(), api=fake_github.url)
    first, clock = auth.token(1), time.time
    fake_github.token = "ghs_the_next_token"

    def offline(*args, **kwargs):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(time, "time", lambda: clock() + 56 * 60)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    fake_github.fail("POST", r"/app/installations/1/access_tokens", 502, times=3)  # the client's three tries
    assert auth.token(1) == first
    with monkeypatch.context() as patch:
        patch.setattr(requests.Session, "request", offline)
        assert auth.token(1) == first
        patch.setattr(time, "time", lambda: clock() + 61 * 60)
        with pytest.raises(requests.ConnectionError):  # it has run out by now
            auth.token(1)
    assert auth.token(1) == "ghs_the_next_token"  # each call tries again


def test_one_502_on_what_the_app_asks_as_itself_costs_no_job(fake_github, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    auth = AppAuth("1", _private_key(), api=fake_github.url)
    fake_github.fail("POST", r"/app/installations/1/access_tokens", 502)
    assert auth.token(1) == fake_github.token
    fake_github.fail("GET", "^/app$", 502)
    assert auth.bot_login() == "stratum[bot]"


@pytest.mark.parametrize("operators, sent", [(True, "Bearer the-operators-key"), (False, None)])
def test_the_operators_key_goes_only_to_the_operators_server(fake_github, fake_model, tmp_path, monkeypatch, operators, sent):
    fake_github.set_policy(f"review:\n  endpoint: {fake_model.url}\n")
    monkeypatch.setattr(Server, "checkout", lambda *args: None)
    logs: list[str] = []
    auth = SimpleNamespace(api=fake_github.url, token=lambda installation: fake_github.token, bot_login=lambda: fake_github.bot)
    env = {"STRATUM_MODEL_API_KEY": "the-operators-key", "STRATUM_MODEL_ENDPOINT": fake_model.url if operators else ""}
    server = Server(auth, SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"), env=env, workers=0, log=logs.append)
    assert server.context(1, "acme/widget", "main").model.complete("system", "user").ok
    assert fake_model.calls[-1]["headers"].get("Authorization") == sent
    assert any("set STRATUM_MODEL_ENDPOINT" in line for line in logs) != operators
    fake_model.default = Response.status(401)
    refused = server.context(1, "acme/widget", "main").model.complete("system", "user").error
    assert ("STRATUM_MODEL_ENDPOINT" in refused) != operators  # the PR's summary quotes this, and nobody there sees the log


def test_a_repo_whose_policy_turns_the_model_off_gets_the_checks_from_the_app(fake_github, fake_model, tmp_path, monkeypatch):
    """The server's operator sets an endpoint for every repo; one repo's
    `review.endpoint: off` still keeps its code from the model."""
    fake_github.add_pull(7, diff=DIFF)
    fake_github.set_policy("review:\n  endpoint: off\n")
    logs: list[str] = []
    server = _review_through_the_app(fake_github, fake_model, tmp_path, monkeypatch, logs)
    assert fake_model.calls == []
    assert server.storage.export("acme/widget")["jobs"][-1]["outcome"] == "published"
    [summary] = [c["body"] for c in fake_github.summary_comments(7)]
    assert "Model: off, as this project's maintainers chose (" in summary
    assert "Couldn't do everything" not in summary and "No model is configured" not in summary


@pytest.mark.parametrize("api, server_url", [
    ("https://api.github.com", "https://github.com"),
    ("https://ghe.corp.example/api/v3/", "https://ghe.corp.example"),
    ("https://api.corp.example/api/v3", "https://api.corp.example"),
    ("https://api.corp.ghe.com", "https://corp.ghe.com"),
])
def test_the_clone_and_its_token_go_to_the_server_whose_api_is_used(tmp_path, monkeypatch, api, server_url):
    from stratum_open.app import AppAuth

    ran: list[list[str]] = []
    monkeypatch.setattr(Server, "_purge_loop", lambda self: None)
    monkeypatch.setattr("stratum_open.app._git", ran.append)
    server = Server(AppAuth("1", "key", api=api), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"),
                    env={}, workers=0, log=lambda line: None)
    path = server.checkout("acme/widget", "token", "main", 30)
    os.makedirs(os.path.join(path, ".git"))  # a clone made before: the fetch names the server too, whatever its origin is
    server.checkout("acme/widget", "token", "main", 30)
    with_token = [args for args in ran if any("extraHeader" in arg for arg in args)]
    assert ["clone" in args for args in with_token] == [True, False]
    assert all(f"{server_url}/acme/widget.git" in args for args in with_token)


@pytest.fixture
def cloning(tmp_path, monkeypatch):
    """A server whose clone of acme/widget comes from a local repo, with `git` and `commit` to change that one."""
    origin = tmp_path / "origin"
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Server.checkout clones from the server StubAuth.api names: point that URL at the local repo.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{origin.resolve().as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.invalid/acme/widget.git")

    def git(*args, when=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
        if when:
            env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(name, when):
        (origin / name).write_text("print('hi')\n")
        git("-C", str(origin), "add", name)
        git("-C", str(origin), "commit", "--quiet", "-m", f"Add {name}", when=when)

    git("init", "--quiet", "--initial-branch=main", str(origin))
    commit("first.py", "2025-01-01T12:00:00+00:00")
    logs: list[str] = []
    monkeypatch.setattr(Server, "_purge_loop", lambda self: None)
    server = Server(StubAuth(), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"), env={}, workers=0, log=logs.append)
    return SimpleNamespace(server=server, git=git, commit=commit, logs=logs)


def test_a_default_branch_with_no_commit_in_the_window_is_still_checked_out(cloning):
    """`--shallow-since` selects nothing on a quiet branch and git fails; the
    clone (or the fetch into it) then takes the newest commit alone."""
    server, git, commit, logs = cloning.server, cloning.git, cloning.commit, cloning.logs
    commit("app.py", "2025-01-02T12:00:00+00:00")

    path = server.checkout("acme/widget", "token", "main", 30)
    assert path and sorted(os.listdir(path)) == [".git", "app.py", "first.py"], logs
    assert git("-C", path, "rev-list", "--count", "HEAD") == "1"  # the newest commit only: the clone stays small
    commit("later.py", "2025-02-01T12:00:00+00:00")  # still outside the window: the fetch falls back too
    assert server.checkout("acme/widget", "token", "main", 30) == path, logs
    assert os.path.exists(os.path.join(path, "later.py"))
    assert git("-C", path, "rev-list", "--count", "HEAD") == "1"
    commit("new.py", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"))  # inside the window
    assert server.checkout("acme/widget", "token", "main", 30) == path, logs
    assert git("-C", path, "log", "-1", "--format=%s") == "Add new.py"
    assert not logs


@pytest.mark.parametrize("left", [".git/shallow.lock", ".git/index.lock", ".git/refs/heads/main.lock", "second.py"])  # the last: a file it had already checked out
def test_a_clone_that_was_being_updated_when_the_server_stopped_is_updated_again(cloning, left):
    path = cloning.server.checkout("acme/widget", "token", "main", 30)
    with open(os.path.join(path, left), "w"):
        pass
    cloning.commit("second.py", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"))
    assert cloning.server.checkout("acme/widget", "token", "main", 30) == path, cloning.logs
    assert cloning.git("-C", path, "log", "-1", "--format=%s") == "Add second.py" and not cloning.git("-C", path, "status", "--short")


def test_a_broken_clone_leaves_the_repo_it_is_in_alone(cloning, tmp_path):
    """`stratum-open serve` run inside a repo of the operator's keeps its clones there, in ./repos."""
    path = cloning.server.checkout("acme/widget", "token", "main", 30)
    cloning.git("init", "--quiet", "--initial-branch=main", str(tmp_path))
    cloning.git("-C", str(tmp_path), "commit", "--quiet", "--allow-empty", "-m", "mine")
    os.remove(os.path.join(path, ".git", "HEAD"))
    assert cloning.server.checkout("acme/widget", "token", "main", 30) is None and "reviewing without history" in cloning.logs[-1]
    assert cloning.git("-C", str(tmp_path), "log", "-1", "--format=%s") == "mine"


def test_the_app_keeps_the_triage_queue_issue(fake_github, tmp_path, monkeypatch):
    """A PR closing rebuilds the queue as the App's bot, once the wait is over: the issue is opened, then edited in place."""
    from stratum_open.triage_queue import TITLE

    fake_github.add_pull(7, diff=DIFF, title="Add a thing")
    fake_github.add_pull(8, diff=DIFF, title="Second")
    fake_github.opinions[7] = [{"state": "APPROVED", "login": "erin"}]
    logs: list[str] = []
    with monkeypatch.context() as patch:  # no workers or loops: the test runs each rebuild that's due
        patch.setattr("threading.Thread.start", lambda self: None)
        server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")),
                        str(tmp_path / "repos"), env={}, workers=0, log=logs.append)
    now = [0.0]
    server.clock = lambda: now[0]

    fake_github.pulls[8]["state"] = "closed"
    assert call(server, pr_event(number=8, action="closed"))[1] == {"queued": True}
    assert server.rebuild_due() == [] and fake_github.issues == []  # it waits a minute first
    now[0] = 60
    assert server.rebuild_due() == ["acme/widget"]
    [queue] = fake_github.issues
    assert queue["title"] == TITLE and queue["user"]["login"] == "stratum[bot]"
    assert "#7 Add a thing · approved by a maintainer" in queue["body"] and "#8" not in queue["body"]

    fake_github.pulls[7]["state"] = "closed"
    call(server, pr_event(number=7, action="closed"), delivery="d-2")
    now[0] = 120
    assert server.rebuild_due() == ["acme/widget"]
    assert [i["number"] for i in fake_github.issues] == [queue["number"]] and "#7" not in fake_github.issues[0]["body"]
    assert fake_github.requests_to("PATCH", rf"/issues/{queue['number']}$")

    fake_github.set_policy("triage:\n  queue: false\n")  # turned off since: nothing is posted
    fake_github.add_pull(9, diff=DIFF, title="Third")
    call(server, pr_event(number=9, action="converted_to_draft"), delivery="d-3")
    now[0] = 180
    edits = len(fake_github.requests_to("PATCH", r"/issues/\d+$"))
    assert server.rebuild_due() == ["acme/widget"]
    assert len(fake_github.requests_to("PATCH", r"/issues/\d+$")) == edits and "#9" not in fake_github.issues[0]["body"]
    assert logs == []


def test_the_app_lists_a_pr_it_reviewed_as_ready_to_merge(fake_github, fake_model, tmp_path, monkeypatch):
    """Its check is by its own App, not by GitHub Actions."""
    with monkeypatch.context() as patch:  # no workers or loops: the test runs each job itself
        patch.setattr("threading.Thread.start", lambda self: None)
        server = Server(AppAuth("1", _private_key(), api=fake_github.url), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")),
                        str(tmp_path / "repos"), env={"STRATUM_MODEL_ENDPOINT": fake_model.url}, workers=0, log=lambda line: None)
    monkeypatch.setattr(server, "checkout", lambda *args: None)  # no clone of github.com
    now = [0.0]
    server.clock = lambda: now[0]
    fake_github.add_pull(7, diff=DIFF.replace(SQL_LINE, "cur = 1"))
    server.run("pull_request", json.loads(pr_event(action="opened")))
    fake_github.opinions[7] = [{"state": "APPROVED", "login": "erin"}]
    listed = []
    for ci in ("pending", "success"):
        fake_github.statuses[HEAD] = [{"context": "tests", "state": ci}]
        fake_github.add_pull(8, diff=DIFF)
        fake_github.pulls[8]["state"] = "closed"
        call(server, pr_event(number=8, action="closed"), delivery=f"d-{ci}")
        now[0] += 60
        assert server.rebuild_due() == ["acme/widget"]
        [queue] = fake_github.issues
        listed.append(queue["body"].split("### ")[1].startswith("Ready to merge (1)\n"))
        assert queue["body"].count("- #7 ") == 1
    assert listed == [False, True]


def test_the_app_labels_a_coding_agents_pr(fake_github, fake_model, tmp_path, monkeypatch):
    class Auth:
        api = fake_github.url

        def token(self, installation_id):
            return fake_github.token

        def bot_login(self):
            return fake_github.bot

    with monkeypatch.context() as patch:  # no workers or loops: the test runs the job itself
        patch.setattr("threading.Thread.start", lambda self: None)
        server = Server(Auth(), SECRET.decode(), SQLiteStorage(str(tmp_path / "s.db")), str(tmp_path / "repos"),
                        env={"STRATUM_MODEL_ENDPOINT": fake_model.url}, workers=0, log=lambda line: None)
    monkeypatch.setattr(server, "checkout", lambda *args: None)  # no clone of github.com
    fake_github.add_pull(7, diff=DIFF, author="Copilot")
    fake_github.pr_commits[7] = [{"sha": HEAD, "commit": {"message": "Add the lookup", "author": {
        "name": "copilot-swe-agent[bot]", "email": "198982749+Copilot@users.noreply.github.com"}}}]
    fake_github.set_policy("triage:\n  enabled: true\n  agent_prs:\n    label: true\n")
    fake_model.queue(Response.ok(json_reply([])))
    server.run("pull_request", json.loads(pr_event(action="opened")))
    assert "triage: agent-written" in fake_github.labels_on(7)
    assert "**Likely written by a coding agent:** the author is `Copilot` (GitHub Copilot)" in fake_github.summary_comments(7)[0]["body"]
    assert server.storage.export("acme/widget")["jobs"][-1]["outcome"] == "published"
