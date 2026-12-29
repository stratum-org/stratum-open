"""Stratum on a live GitLab: projects and merge requests with made-up
content, reviewed by the job of examples/gitlab-ci.yml, which a real GitLab
Runner starts. `.github/workflows/gitlab-live.yml` starts that GitLab and
runs this. It isn't collected by pytest.

It needs GITLAB_URL, GITLAB_TOKEN (an administrator's, with the api and sudo
scopes), a runner for every project whose jobs reach this machine at
MODEL_HOST, and STRATUM_REF, the branch of stratum-open the job installs. The
model is `tests/e2e/fake_model.py`, so it finds the same every time.

Each check prints a line. The exit code is 1 when one failed.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "e2e"))

from fake_model import FakeModelServer, Response, finding, json_reply

from stratum_open.github import publish
from stratum_open.gitlab.api import GitLab, GitLabError
from stratum_open.platform import CI
from stratum_open.triage import COLORS

API = os.environ["GITLAB_URL"] + "/api/v4"
TOKEN = os.environ["GITLAB_TOKEN"]
MODEL = FakeModelServer(host="0.0.0.0")
failures: list[str] = []


def check(what: str, ok: object, seen: object = "") -> None:
    print(f"{'ok    ' if ok else 'FAILED'} {what}" + ("" if ok else f"\n       seen: {seen}"), flush=True)
    if not ok:
        failures.append(what)


# ── what the merge requests change, and what the model says of it ────────────

SAFE_QUERY = '    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))'
BAD_QUERY = '    cur = conn.execute("SELECT * FROM users WHERE id = %s" % user_id)'
USERS = f"import sqlite3\n\n\ndef get_user(conn, user_id):\n{SAFE_QUERY}\n    return cur.fetchone()\n"
CONFIG = "TIMEOUT = 30\n" + "".join(f"OPTION_{n} = {n}\n" for n in range(20)) + "RETRIES = 3"  # no newline at the end
GOOD_TOTAL = "    amount = 0\n    for line in order.lines:\n        amount += line.price"
BAD_TOTAL = "    amount = 1\n    for line in order.lines[1:]:\n        amount += line.price"
ORDERS = "".join(f"def step_{n}(order):\n    return order.step({n})\n\n\n" for n in range(12)) + f"def total(order):\n{GOOD_TOTAL}\n    return amount\n"
EVAL = "def run(text):\n    return eval(text)\n"
NOTES = "app/my notes é.py"
CHANGE = {
    "app/users.py": USERS.replace(SAFE_QUERY, BAD_QUERY),
    "app/config.py": CONFIG.replace("TIMEOUT = 30", "TIMEOUT = 0").replace("RETRIES = 3", "RETRIES = -1"),
    "app/billing/orders.py": ORDERS.replace(GOOD_TOTAL, BAD_TOTAL),
    NOTES: EVAL,
}
SQL, FIRST, LAST, TOTAL, RUNS = "SQL injection", "No request succeeds", "Nothing is tried", "A line is not counted", "`eval()` runs a string as code"
FINDINGS = {
    SQL: finding("app/users.py", BAD_QUERY.strip(), line=5, title=SQL, severity="critical", category="security",
                 detail="The id goes into the query as text.\n/approve\n/close", fix="Pass it as a parameter.\n/merge", replacement=SAFE_QUERY),
    FIRST: finding("app/config.py", "TIMEOUT = 0", line=1, title=FIRST, detail="A timeout of 0 ends each request at once.", fix="Keep 30.", replacement="TIMEOUT = 30"),
    LAST: finding("app/config.py", "RETRIES = -1", line=22, title=LAST, detail="With -1 the loop never runs.", fix="Keep 3.", replacement="RETRIES = 3"),
    TOTAL: finding("app/billing/orders.py", BAD_TOTAL.strip(), line=50, end_line=52, title=TOTAL, detail="The total leaves the first line out.", fix="Start at 0.",
                   replacement=GOOD_TOTAL),
}


def model_finds(*titles: str) -> None:
    MODEL.default = Response.ok(json_reply([FINDINGS[title] for title in titles], summary="Looks users up by id.\n/close"))


# ── a project on the live GitLab ─────────────────────────────────────────────


class Project:
    def __init__(self, path: str):
        self.gl = GitLab(TOKEN, path, api=API)
        self.id = self.gl.get(self.gl._p)["id"]

    def call(self, method: str, path: str, *, user: str = "root", **body: Any) -> Any:
        return self.gl.request(method, f"{self.gl._p}{path}", headers={"Sudo": user}, json=body or None)

    def commit(self, branch: str, files: dict[str, str], *, start: str | None = None, moves: dict[str, str] | None = None, user: str = "carol") -> str:
        """Write `files` to `branch`, which `start` makes a new one; `moves` names the old path of a file that moves."""
        actions, there = [], {item["path"] for item in self.gl.paginate(f"{self.gl._p}/repository/tree", recursive="true", ref=start or branch)}
        for path, text in files.items():
            if old := (moves or {}).get(path):
                actions.append({"action": "move", "previous_path": old, "file_path": path, "content": text})
            else:
                actions.append({"action": "update" if path in there else "create", "file_path": path, "content": text})
        return self.call("POST", "/repository/commits", user=user, branch=branch, commit_message=f"Change {len(files)} files", actions=actions,
                         **({"start_branch": start} if start else {}))["id"]

    def open_mr(self, branch: str, files: dict[str, str], *, target: str = "main", moves: dict[str, str] | None = None, user: str = "carol",
                to: Project | None = None) -> int:
        self.commit(branch, files, start=target, moves=moves, user=user)
        return self.call("POST", "/merge_requests", user=user, source_branch=branch, target_branch=target, target_project_id=(to or self).id,
                         title="Look users up by id", description="Looks a user up by id, and moves the orders. Closes #1")["iid"]

    def mr(self, iid: int) -> dict:
        return self.gl.get(self.gl._mr(iid))

    def reviewed(self, iid: int, *, after: int = 0) -> tuple[dict, str]:
        """Wait for Stratum's job in a pipeline on the MR's head that's newer than `after`: the pipeline, and what the job printed."""
        for _ in range(200):
            time.sleep(3)
            head = self.mr(iid)["sha"]
            for pipeline in self.gl.get(f"{self.gl._mr(iid)}/pipelines"):
                if pipeline["id"] <= after or pipeline["sha"] != head:
                    continue
                project = f"/projects/{pipeline['project_id']}"
                job = next(j for j in self.gl.get(f"{project}/pipelines/{pipeline['id']}/jobs") if j["name"] == "stratum")
                if job["status"] in ("success", "failed"):
                    log = self.gl._send("GET", f"{project}/jobs/{job['id']}/trace").text
                    return {**pipeline, "job": job}, log.partition("$ stratum-open gitlab")[2].partition("section_end")[0] or log
        raise SystemExit(f"{self.gl.repo}!{iid} wasn't reviewed in 10 minutes")

    def summaries(self, iid: int) -> list[dict]:
        return [note for note in self.gl.issue_comments(iid) if publish.SUMMARY_MARKER in note["body"]]

    def threads(self, iid: int) -> dict[str, dict]:
        """Stratum's diff threads: the first note of each, as GitLab gives it, by the finding's title."""
        found: dict[str, dict] = {}
        for discussion in self.gl.paginate(f"{self.gl._mr(iid)}/discussions"):
            note = discussion["notes"][0]
            title = next((title for title in (*FINDINGS, RUNS) if title in note["body"]), "")
            if note["type"] == "DiffNote" and title:
                if title in found:
                    check(f"!{iid} has one thread for {title}", False, note["body"])
                found[title] = {**note, "discussion": discussion["id"]}
        return found

    def status(self, pipeline: dict) -> list[str]:
        """Stratum's commit status in that pipeline."""
        every = self.gl.paginate(f"{self.gl._p}/repository/commits/{pipeline['sha']}/statuses", ref=pipeline["ref"])
        return [s["status"] for s in every if s["name"] == "Stratum" and s["pipeline_id"] == pipeline["id"]]


def ci_file(**variables: str) -> str:
    """The example's job, changed as docs/gitlab.md says for a model server of one's own, with Stratum from the branch under
    test. `unit` is there for the MR to have a CI."""
    data = yaml.safe_load((ROOT / "examples" / "gitlab-ci.yml").read_text(encoding="utf-8"))
    job = data["stratum"]
    for name in ("STRATUM_OLLAMA_MODEL", "STRATUM_OLLAMA_ROOT", "STRATUM_MODEL_ENDPOINT", "STRATUM_MODEL_NAME"):
        del job["variables"][name]
    job["script"] = [line for line in job["script"] if "start-ollama.sh" not in line]
    job["variables"] |= {"STRATUM_OPEN_REF": os.environ["STRATUM_REF"], **variables}
    data["unit"] = {"stage": "build", "image": job["image"], "rules": job["rules"], "variables": {"GIT_STRATEGY": "none"}, "script": ["true"]}
    return yaml.safe_dump(data)


def create_project(admin: GitLab, name: str, group: int, files: dict[str, str]) -> Project:
    made = admin.request("POST", "/projects", json={"name": name, "namespace_id": group, "visibility": "private", "initialize_with_readme": True})
    project = Project(made["path_with_namespace"])
    project.commit("main", files, user="root")
    return project


def add_token(project: Project, variable: str, *, level: int = 30, scope: str = "api") -> None:
    """A project access token, in a masked CI/CD variable."""
    expires = (date.today() + timedelta(days=2)).isoformat()
    token = project.call("POST", "/access_tokens", name="stratum", scopes=[scope], access_level=level, expires_at=expires)["token"]
    project.call("POST", "/variables", key=variable, value=token, masked=True)


# ── the checks ───────────────────────────────────────────────────────────────


def one_mr_from_start_to_finish(project: Project) -> None:
    gl, branch = project.gl, "feature/7-user-lookup"
    model_finds(SQL, FIRST, LAST, TOTAL)
    iid = project.open_mr(branch, CHANGE, moves={"app/billing/orders.py": "app/orders.py"})
    pipeline, log = project.reviewed(iid)
    check("the MR is reviewed, with nothing refused", f"MR !{iid}: published" in log and "couldn't" not in log, log)
    mr, threads, [summary] = project.mr(iid), project.threads(iid), project.summaries(iid)
    where = {title: (note["position"]["new_path"], note["position"]["new_line"]) for title, note in threads.items()}
    check("each thread is on its line: the file's first and last, in a renamed file, in one with a space in its name", where == {
        SQL: ("app/users.py", 5), FIRST: ("app/config.py", 1), LAST: ("app/config.py", 22), TOTAL: ("app/billing/orders.py", 52), RUNS: (NOTES, 2)}, where)
    check("quick actions in the model's text aren't run", mr["state"] == "opened" and gl.get(f"{gl._mr(iid)}/approvals")["approved_by"] == [], mr["state"])
    check("a critical finding fails the commit status, in the job's pipeline", project.status(pipeline) == ["failed"], project.status(pipeline))
    label = gl.get(f"{gl._p}/labels/{quote('triage: needs work', safe='')}")
    check("the triage label is on the MR, in its colour", mr["labels"] == ["triage: needs work"] and label["color"] == f"#{COLORS['needs_work']}", (mr["labels"], label))
    check("the MR's CI and issue are read", gl.ci_state(mr["sha"], ignore={"stratum", "Stratum"}) == CI.PASSED
          and "CI passes. Linked to #1." in summary["body"], summary["body"][:1500])

    project.call("POST", f"/jobs/{pipeline['job']['id']}/retry")
    again, log = project.reviewed(iid)
    check("the job run again on the same commit posts nothing twice", again["job"]["id"] != pipeline["job"]["id"] and len(project.threads(iid)) == 5
          and [note["id"] for note in project.summaries(iid)] == [summary["id"]])
    check("... and is refused nothing", set(project.status(pipeline)) == {"failed"} and "couldn't" not in log, log)

    gl.request("PUT", f"{gl._mr(iid)}/discussions/{threads[LAST]['discussion']}", headers={"Sudo": "dave"}, json={"resolved": True})
    model_finds(SQL, LAST, TOTAL)
    head = project.commit(branch, {"app/config.py": CONFIG.replace("RETRIES = 3", "RETRIES = -1")})
    pipeline, log = project.reviewed(iid, after=pipeline["id"])
    threads = project.threads(iid)
    check("a push that fixes one finding closes its thread", threads[FIRST]["resolved"] and publish.RESOLVED_MARKER in threads[FIRST]["body"], threads[FIRST])
    check("... leaves the others, and the one a person resolved", len(threads) == 5 and not threads[SQL]["resolved"] and threads[LAST]["resolved_by"]["username"] == "dave"
          and publish.RESOLVED_MARKER not in threads[LAST]["body"], threads[LAST])
    [after] = project.summaries(iid)
    check("... and edits the summary it has", after["id"] == summary["id"] and publish.State.decode(after["body"]).head == head)

    ids = [threads[title]["suggestions"][0]["id"] for title in (SQL, TOTAL)]
    gl.request("PUT", "/suggestions/batch_apply", headers={"Sudo": "carol"}, json={"ids": ids})
    check("the suggestions, applied, give the code they should", gl.file_text("app/users.py", branch) == USERS and gl.file_text("app/billing/orders.py", branch) == ORDERS)
    model_finds()
    project.commit(branch, {NOTES: "def run(text):\n    return text\n", "app/config.py": CONFIG})
    pipeline, log = project.reviewed(iid, after=pipeline["id"])
    check("with nothing left, the status passes and the label changes", project.status(pipeline) == ["success"] and project.mr(iid)["labels"] == ["triage: ready"],
          (project.status(pipeline), project.mr(iid)["labels"], log))
    check("... and every thread is resolved", all(note["resolved"] for note in project.threads(iid).values()))


def branches_with_a_slash(project: Project) -> None:
    model_finds(SQL)
    change = {"app/users.py": CHANGE["app/users.py"]}
    iid = project.open_mr("fix/login/deep", change, target="release/1.0")
    pipeline, log = project.reviewed(iid)
    check("an MR from fix/login/deep into release/1.0 is reviewed", list(project.threads(iid)) == [SQL] and project.status(pipeline) == ["failed"], log)
    iid = project.open_mr("fix/login/again", change)
    project.reviewed(iid)
    [summary] = project.summaries(iid)
    check("another open MR for the same issue is named", "**Same issue:** !1, open when this was reviewed, closes #1 too." in summary["body"], summary["body"][:1500])


def large_mrs(project: Project) -> None:
    model_finds()
    small = {f"many/f{n:04}.py": f"VALUE = {n}\n" for n in range(1100)}
    large = "".join(f"ROW_{n} = {n}\n" for n in range(40_000))
    iid = project.open_mr("feature/large", {**dict(list(small.items())[:120]), "large.py": large, "zz/run.py": EVAL})
    _, log = project.reviewed(iid)
    [summary] = project.summaries(iid)
    check("an MR of 122 files is read to the last",
          list(project.threads(iid)) == [RUNS] and "The checks ran on 121 of the 122 files changed." in summary["body"], (log, summary["body"][:3000]))
    check("... and the file GitLab sends no diff for is named", "GitLab sent no diff for `large.py`" in summary["body"], summary["body"][:3000])

    model_finds(TOTAL)
    last, orders = "zz/run é.py", "app/billing/orders.py"
    iid = project.open_mr("feature/huge", {**small, orders: CHANGE[orders], last: EVAL}, moves={orders: "app/orders.py"})
    pipeline, log = project.reviewed(iid)
    [summary] = project.summaries(iid)
    listed = len(list(project.gl.paginate(f"{project.gl._mr(iid)}/diffs")))
    check("an MR of 1,102 files, of which GitLab lists 1,000, is read to the last",
          listed == 1000 and "The checks ran on all 1102 files changed." in summary["body"], (listed, log, summary["body"][:3000]))
    where = {title: (note["position"]["new_path"], note["position"]["new_line"]) for title, note in project.threads(iid).items()}
    check("... and a renamed file and one GitLab doesn't list take a thread too", where == {TOTAL: (orders, 52), RUNS: (last, 2)}, (where, summary["body"][:3000]))
    project.commit("feature/huge", {last: "def run(text):\n    return text\n"})
    _, log = project.reviewed(iid, after=pipeline["id"])
    [summary], threads = project.summaries(iid), project.threads(iid)
    check("... and a push to it reads what changed, and closes that thread alone", "Reviewed only the 1 file changed since" in summary["body"]
          and threads[RUNS]["resolved"] and not threads[TOTAL]["resolved"], (log, summary["body"][:3000]))

    model_finds()
    iid = project.open_mr("feature/long", {**{f"many/f{n:04}.py": "".join(f"VALUE_{k} = {k}\n" for k in range(2000)) for n in range(40)}, last: EVAL})
    _, log = project.reviewed(iid)
    [summary], count = project.summaries(iid), project.mr(iid)["changes_count"]
    check("an MR of 80,002 lines, more than GitLab lists, is read to the last", count.endswith("+") and "The checks ran on all 41 files changed." in summary["body"]
          and list(project.threads(iid)) == [RUNS], (count, log, summary["body"][:3000]))


def forks(project: Project) -> None:
    """erin only reads the project (Reporter); carol can push to it (Developer)."""
    model_finds(SQL)
    for user in ("erin", "carol"):
        fork = Project(project.call("POST", "/fork", user=user)["path_with_namespace"])
        while fork.gl.get(fork.gl._p)["import_status"] != "finished":
            time.sleep(2)
        iid = fork.open_mr("patch", {"app/users.py": CHANGE["app/users.py"]}, user=user, to=project)
        pipeline, log = project.reviewed(iid)
        if user == "erin":
            check("a fork's MR runs in the fork, says it has no token, and posts nothing", pipeline["project_id"] == fork.id
                  and "A fork's pipeline can't see STRATUM_GITLAB_TOKEN" in log and not project.summaries(iid) and not project.threads(iid), (pipeline, log))
            project.call("POST", f"/merge_requests/{iid}/pipelines")
            pipeline, log = project.reviewed(iid, after=pipeline["id"])
        check("... run in the project by a maintainer, it's reviewed" if user == "erin" else "the MR of a fork whose owner can push to the project runs there, and is reviewed",
              pipeline["project_id"] == project.id and list(project.threads(iid)) == [SQL] and project.status(pipeline) == ["failed"] and "couldn't" not in log, (pipeline, log))


def other_tokens(project: Project) -> None:
    """No STRATUM_GITLAB_TOKEN here: the CI file of each MR's branch names the token. The model is off."""
    add_token(project, "READ_API_TOKEN", scope="read_api")
    add_token(project, "REPORTER_TOKEN", level=20)
    add_token(project, "DEVELOPER_TOKEN")
    mrs = {}
    for name in ("", "CI_JOB_TOKEN", "READ_API_TOKEN", "REPORTER_TOKEN", "DEVELOPER_TOKEN"):
        ci = ci_file(STRATUM_MODEL_ENDPOINT="off", **({"STRATUM_GITLAB_TOKEN": f"${name}"} if name else {}))
        mrs[name] = project.open_mr(f"token/{name or 'none'}", {".gitlab-ci.yml": ci, "app/run.py": EVAL})
    runs = {name: project.reviewed(iid) for name, iid in mrs.items()}
    for name, says in (("", "Stratum needs STRATUM_GITLAB_TOKEN"), ("CI_JOB_TOKEN", "STRATUM_GITLAB_TOKEN holds CI_JOB_TOKEN"), ("READ_API_TOKEN", "the api scope")):
        pipeline, log = runs[name]
        check(f"with {name or 'no token'} the job fails, says why, and posts nothing",
              pipeline["job"]["status"] == "failed" and says in log and not project.summaries(mrs[name]) and not project.threads(mrs[name]), log)
    iid, (pipeline, log) = mrs["REPORTER_TOKEN"], runs["REPORTER_TOKEN"]
    check("with a Reporter's token the summary and the thread are posted", len(project.summaries(iid)) == len(project.threads(iid)) == 1, log)
    check("... and the log says what the commit status and the label need", log.count("the token needs the Developer role") == 2
          and not project.status(pipeline) and not project.mr(iid)["labels"], log)
    project.commit("token/REPORTER_TOKEN", {"app/run.py": "def run(text):\n    return text\n"})
    _, log = project.reviewed(iid, after=pipeline["id"])
    check("... and its own thread is resolved once fixed", project.threads(iid)[RUNS]["resolved"], log)
    check("review.conclusion: score fails the status of an MR with no critical finding", project.status(runs["DEVELOPER_TOKEN"][0]) == ["failed"], runs["DEVELOPER_TOKEN"])


def main() -> int:
    admin = GitLab(TOKEN, "", api=API)
    print(f"GitLab {admin.get('/version')['version']}, Stratum from {os.environ['STRATUM_REF']}")
    acme = admin.request("POST", "/groups", json={"name": "acme", "path": "acme", "visibility": "private"})["id"]
    platform = admin.request("POST", "/groups", json={"name": "platform", "path": "platform", "parent_id": acme, "visibility": "private"})["id"]
    for name, level in (("carol", 30), ("dave", 30), ("erin", 20)):
        user = admin.request("POST", "/users", json={"username": name, "name": name.title(), "email": f"{name}@example.com",
                                                       "force_random_password": True, "skip_confirmation": True})
        admin.request("POST", f"/groups/{acme}/members", json={"user_id": user["id"], "access_level": level})
    with MODEL:
        policy = f"review:\n  endpoint: http://{os.environ['MODEL_HOST']}:{MODEL.port}/v1\n  model_name: fake-7b\ntriage:\n  enabled: true\n"
        widget = create_project(admin, "widget", platform, {".gitlab-ci.yml": ci_file(), ".stratum/policy.yml": policy,
                                                            "app/users.py": USERS, "app/config.py": CONFIG, "app/orders.py": ORDERS})
        add_token(widget, "STRATUM_GITLAB_TOKEN")
        widget.call("POST", "/repository/branches", branch="release/1.0", ref="main")
        widget.call("POST", "/issues", title="Users can't be looked up")
        tokens = create_project(admin, "tokens", platform, {".stratum/policy.yml": "review:\n  conclusion: score\n  fail_at: 1\n  warn_at: 1\ntriage:\n  enabled: true\n"})
        for step, project in ((one_mr_from_start_to_finish, widget), (branches_with_a_slash, widget), (large_mrs, widget), (forks, widget), (other_tokens, tokens)):
            try:
                step(project)
            except (GitLabError, LookupError, ValueError) as exc:  # the other steps can still be checked
                check(f"{step.__name__} went through", False, repr(exc))
    print(f"\n{len(failures)} failed" + "".join(f"\n- {what}" for what in failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
