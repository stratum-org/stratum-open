"""The planted-bug benchmark's case files and the harness that plants them
(benchmark/planted.py). No model and no network: PRs are read only where
`planted.py fetch` has already cached them."""

import argparse
import csv
import importlib
import json
import sys
from collections import Counter
from pathlib import Path

import pytest
from fakes import FakeModel

from stratum_open.diff import parse_diff, render, with_context
from stratum_open.github.api import GitHubError

BENCHMARK = Path(__file__).resolve().parent.parent / "benchmark"
sys.path[:0] = [str(BENCHMARK), str(BENCHMARK.parent / "tests" / "e2e")]

import planted  # noqa: E402
from fake_model import FakeModelServer, Response  # noqa: E402

CASE_FILES = sorted(path.name for path in (BENCHMARK / "planted").glob("bugs*.json"))

NEW = """import time


def fetch(session, url):
    attempts = 0
    while True:
        response = session.get(url)
        if response.ok or attempts >= 3:
            return response
        attempts += 1
        time.sleep(attempts)


def close(session):
    session.flush()
    session.close()
    session.closed = True
    return None
"""
DIFF = """diff --git a/app/client.py b/app/client.py
--- a/app/client.py
+++ b/app/client.py
@@ -1,6 +1,12 @@
 import time


 def fetch(session, url):
-    return session.get(url)
+    attempts = 0
+    while True:
+        response = session.get(url)
+        if response.ok or attempts >= 3:
+            return response
+        attempts += 1
+        time.sleep(attempts)

@@ -8,3 +14,5 @@ def close(session):
 def close(session):
+    session.flush()
     session.close()
+    session.closed = True
     return None
"""
ONE_LINE = """diff --git a/m.py b/m.py
--- a/m.py
+++ b/m.py
@@ -1,2 +1,3 @@
 first = 1
+second = 2
 third = 3
"""


def case(line: int, find: str, replace: str | None, path: str = "app/client.py") -> dict:
    return {"repo": "acme/widget", "pr": 7, "path": path, "line": line, "kind": "dropped-statement" if replace is None else "wrong-constant",
            "set": "dev", "find": find, "replace": replace, "why": "The call is retried without end."}


def cases(name: str) -> list[dict]:
    return json.loads((BENCHMARK / "planted" / name).read_text(encoding="utf-8"))


def key(bug: dict) -> tuple[str, int]:
    return bug["repo"], int(bug["pr"])


# ── the case files ───────────────────────────────────────────────────────


@pytest.mark.parametrize("path", sorted((BENCHMARK / "planted" / "variants").glob("*.yml")), ids=lambda path: path.stem)
def test_a_review_variant_sets_the_logic_pass_and_context_itself(path):
    # A model family's settings (profiles.MODEL_SETTINGS) fill in what a variant leaves out, so a variant that left these
    # out would measure something else once a family's default changed: gpt-oss gets both since 21 Nov.
    import yaml

    review = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("review")
    if review is not None:
        assert {"logic_pass", "context_lines"} <= set(review), path.name
        assert not planted.policy_for(8192, path.read_text(encoding="utf-8")).errors


@pytest.mark.parametrize("name", CASE_FILES)
def test_every_case_is_well_formed(name):
    bugs = cases(name)
    assert [(key(bug), planted.case_format(bug)) for bug in bugs if planted.case_format(bug)] == []
    assert [pr for pr, count in Counter(key(bug) for bug in bugs).items() if count > 1] == []


def test_no_pr_is_in_two_case_files_and_the_second_set_reviews_none_of_the_clean_prs():
    """`score` tells a run's case file by its PRs, and a PR the checks were
    measured on as merged shouldn't come back with a bug in it."""
    first, second = {key(bug) for bug in cases("bugs.json")}, {key(bug) for bug in cases("bugs-2.json")}
    assert first & second == set()
    assert second & {key(item) for item in cases("clean.json")} == set()


def test_the_second_set_is_half_dev_and_half_test_for_each_kind():
    counts = Counter((bug["kind"], bug["set"]) for bug in cases("bugs-2.json"))
    kinds = {kind for kind, _ in counts}
    assert kinds == {"swapped-arguments", "wrong-variable", "wrong-constant", "dropped-statement"}
    assert all(counts[(kind, "dev")] == counts[(kind, "test")] for kind in kinds)
    assert kinds.isdisjoint(bug["kind"] for bug in cases("bugs.json"))


def test_a_dropped_statement_case_has_no_replacement_and_no_other_case_drops():
    for name in CASE_FILES:
        for bug in cases(name):
            assert (bug["replace"] is None) == (bug["kind"] == "dropped-statement"), key(bug)


@pytest.mark.parametrize("name", CASE_FILES)
def test_cached_cases_hold_against_their_prs(name):
    """What `planted.py validate` checks, for the cases `planted.py fetch` has
    cached (none on a fresh checkout). The second set also has to be free of
    notes: its `find` is on one added line only."""
    def cached(bug: dict) -> bool:
        stem = f"{bug['repo'].replace('/', '__')}__{bug['pr']}"
        return (planted.CACHE / f"{stem}.json").exists() and (planted.CACHE / f"{stem}__contents.json").exists()

    def load(bug: dict):
        files = parse_diff(planted._fetch(bug["repo"], int(bug["pr"]))[1])
        return files, planted._head_contents(bug["repo"], int(bug["pr"]), files)

    bugs = [bug for bug in cases(name) if cached(bug)]
    if not bugs:
        pytest.skip(f"no PR of {name} is cached: python benchmark/planted.py fetch --bugs benchmark/planted/{name}")
    found = planted.validate(bugs, load)
    assert [(case, problems) for case, problems, _ in found if problems] == []
    if name != "bugs.json":
        assert [(case, notes) for case, _, notes in found if notes] == []


# ── planting ─────────────────────────────────────────────────────────────


def test_a_replaced_line_keeps_every_line_number():
    files = parse_diff(DIFF)
    line = planted.plant(case(8, "        if response.ok or attempts >= 3:", "        if response.ok or attempts >= 30:"), files)
    assert (line.new, line.text) == (8, "        if response.ok or attempts >= 30:")
    assert [number for number, _ in files[0].added()] == [5, 6, 7, 8, 9, 10, 11, 15, 17]


def test_a_dropped_line_leaves_the_diff_the_pr_would_have_without_it():
    bug = case(10, "        attempts += 1", None)
    files = parse_diff(DIFF)
    beside = planted.plant(bug, files)
    assert (beside.new, beside.text) == (10, "        time.sleep(attempts)")  # the line that followed, now in its place
    assert [text for _, text in files[0].added()].count("        attempts += 1") == 0
    assert [number for number, _ in files[0].added()] == [5, 6, 7, 8, 9, 10, 14, 16]  # later lines, and the later hunk, moved up
    assert files[0].hunks[1].new_start == 13

    contents = planted.with_line({"app/client.py": NEW}, bug, None)
    assert contents["app/client.py"] == NEW.replace("        attempts += 1\n", "")
    # The file's text agrees with the diff, or no context would be shown around the hunks.
    assert with_context(files[0], contents["app/client.py"], 2) is not files[0]
    assert planted.shown([render(files[0])], "app/client.py", beside)


def test_the_line_beside_a_gap_can_be_one_the_pr_left_as_it_was():
    files = parse_diff(DIFF)
    beside = planted.plant(case(17, "    session.closed = True", None), files)
    assert (beside.kind, beside.new, beside.text) == (" ", 17, "    return None")
    assert planted.shown([render(files[0])], "app/client.py", beside)
    assert not planted.shown([render(files[0], files[0].hunks[:1])], "app/client.py", beside)  # a prompt clipped before that hunk


def test_a_line_dropped_from_the_end_of_a_hunk_is_shown_by_the_line_above():
    files, _ = planted._added_files({"m.py": "first = 1\nsecond = 2\n"})
    beside = planted.plant(case(2, "second = 2", None, path="m.py"), files)
    assert (beside.new, beside.text) == (1, "first = 1")


def test_a_hunk_must_add_another_line_for_one_to_be_dropped_from_it():
    """Without its only added line a hunk isn't in the PR's diff at all, and a
    reviewer of the diff couldn't know anything was missing."""
    bug = case(2, "second = 2", None, path="m.py")
    with pytest.raises(SystemExit, match="only line its hunk adds"):
        planted.plant(bug, parse_diff(ONE_LINE))
    found, _ = planted.case_problems(bug, parse_diff(ONE_LINE), {"m.py": "first = 1\nsecond = 2\nthird = 3\n"})
    assert "only line its hunk adds" in found[0]


def test_planting_fails_loudly_on_a_stale_case():
    with pytest.raises(SystemExit, match="reads"):
        planted.plant(case(10, "        attempts += 2", None), parse_diff(DIFF))
    with pytest.raises(SystemExit, match="no added line"):
        planted.plant(case(16, "    session.close()", None), parse_diff(DIFF))


def test_the_clean_control_keeps_a_dropped_line():
    bug = case(10, "        attempts += 1", None)
    files = parse_diff(DIFF)
    line = planted.original(bug, files)
    assert (line.new, line.text) == (10, "        attempts += 1")
    assert planted.with_line({"app/client.py": NEW}, bug, line.text) == {"app/client.py": NEW}


# ── validate ─────────────────────────────────────────────────────────────


def problems(text: str, line: int, find: str, replace: str | None) -> tuple[list[str], list[str]]:
    """A case on a new file m.py holding `text`, checked against it."""
    return planted.case_problems(case(line, find, replace, path="m.py"), *planted._added_files({"m.py": text}))


def test_a_sound_case_has_no_problems_and_no_notes():
    assert problems("limit = 10\nprint(limit)\n", 1, "limit = 10", "limit = 100") == ([], [])
    assert planted.case_problems(case(10, "        attempts += 1", None), parse_diff(DIFF), {"app/client.py": NEW}) == ([], [])


def test_a_case_must_be_on_a_line_the_pr_adds_that_reads_find():
    found, _ = planted.case_problems(case(16, "    session.close()", "    session.open()"), parse_diff(DIFF), {"app/client.py": NEW})
    assert "adds no line app/client.py:16" in found[0]
    found, _ = planted.case_problems(case(17, "    session.closed = False", "    session.closed = None"), parse_diff(DIFF), {"app/client.py": NEW})
    assert "not `find`" in found[0]


def test_the_planted_file_must_still_parse():
    found, _ = problems("limit = 10\nprint(limit)\n", 1, "limit = 10", "limit = (10")
    assert "doesn't parse with the bug planted" in found[0]
    found, _ = problems("if ready:\n    start()\nstop()\n", 2, "    start()", None)  # an `if` left with no body
    assert "doesn't parse with the bug planted" in found[0]


def test_only_a_whole_statement_can_be_dropped():
    found, _ = problems("total = add(\n    first,\n    second,\n)\n", 3, "    second,", None)
    assert "isn't a whole statement" in found[0]


def test_the_cache_must_hold_the_file_as_the_pr_left_it():
    files, _ = planted._added_files({"m.py": "limit = 10\n"})
    bug = case(1, "limit = 10", "limit = 100", path="m.py")
    assert "has no text of m.py" in planted.case_problems(bug, files, {})[0][0]
    assert "doesn't read `find`" in planted.case_problems(bug, files, {"m.py": "limit = 11\n"})[0][0]


def test_a_find_or_a_replace_the_diff_holds_elsewhere_is_noted_not_refused():
    found, notes = problems("return_code = 0\nlimit = 10\nlimit = 10\n", 2, "limit = 10", "limit = 100")
    assert found == [] and "on 2 added lines" in notes[0]
    found, notes = problems("limit = 100\nlimit = 10\n", 2, "limit = 10", "limit = 100")
    assert found == [] and "already an added line" in notes[0]
    found, notes = planted.case_problems(case(5, "    attempts = 0", "    return session.get(url)"), parse_diff(DIFF), {"app/client.py": NEW})
    assert found == [] and "a line the PR removes" in notes[0]


def test_validate_checks_the_fields_before_it_reads_any_pr():
    def load(bug):
        raise AssertionError("a malformed case reached its PR")

    good = case(1, "limit = 10", "limit = 100", path="m.py")
    bad = [
        {key: value for key, value in good.items() if key != "why"},
        {**good, "set": "train"},
        {**good, "line": "1"},
        {**good, "replace": good["find"]},
        {**good, "note": "extra"},
        "pallets/flask#1",
    ]
    found = planted.validate(bad, load)
    assert [case for case, _, _ in found] == [f"case {n}" for n in range(1, 7)]
    assert [problems[0] for _, problems, _ in found] == [
        "has no `why`", "`set` is neither dev nor test", "`line` isn't a positive whole number",
        "`replace` is the same as `find`", "has an unknown key `note`", "isn't an object",
    ]
    assert planted.validate({"cases": []}, load) == [("the file", ["isn't a list of cases"], [])]


def test_validate_refuses_a_pr_listed_twice():
    good = case(1, "limit = 10", "limit = 100", path="m.py")
    found = planted.validate([good, dict(good)], lambda bug: planted._added_files({"m.py": "limit = 10\n"}))
    assert found == [("acme/widget#7", ["is in the file twice: a PR holds one planted bug"], [])]


# ── run and score ────────────────────────────────────────────────────────


def rows(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def run_cases(tmp_path, monkeypatch, bugs: list[dict], out: Path, **options) -> None:
    """`planted.py run` on cases of a made-up PR."""
    monkeypatch.setattr(planted, "_fetch", lambda repo, number: ({"title": "Retry a failed fetch", "body": "Retries three times."}, DIFF))
    monkeypatch.setattr(planted, "_head_contents", lambda repo, number, files: {"app/client.py": NEW})
    (tmp_path / "bugs.json").write_text(json.dumps(bugs), encoding="utf-8")
    args = {"bugs": str(tmp_path / "bugs.json"), "model": "fake-7b@http://localhost:1/v1", "out": str(out), "shard": "1/1",
            "context_tokens": 8192, "set": "all", "clean": False, "policy": None, "variant": "", **options}
    assert planted._run(argparse.Namespace(**args)) == 0


def run(tmp_path, monkeypatch, bug: dict, reply: str, *, clean: bool = False) -> tuple[dict, str]:
    """One case, with a fake model."""
    models = []

    class Model(FakeModel):
        def __init__(self, endpoint, name, **kwargs):
            super().__init__(reply, name=name)
            models.append(self)

    monkeypatch.setattr(planted, "Model", Model)
    out = tmp_path / ("clean" if clean else "planted")
    run_cases(tmp_path, monkeypatch, [bug], out, clean=clean)
    return rows(out / "reviews.csv")[0], models[0].prompts[0][1]


def finding(code: str) -> str:
    return json.dumps({"summary": "Retries.", "matches_description": "yes", "findings": [{
        "file": "app/client.py", "code": code, "severity": "high", "category": "bug", "title": "The loop never ends",
        "detail": "attempts is never increased, so a failing call is retried without end.", "fix": "Count the attempts."}]})


def test_run_reviews_a_dropped_line_as_a_pr_that_never_wrote_it(tmp_path, monkeypatch):
    bug = case(10, "        attempts += 1", None)
    review, prompt = run(tmp_path, monkeypatch, bug, finding("        if response.ok or attempts >= 3:"))
    assert "attempts += 1" not in prompt and "    10 +          time.sleep(attempts)" in prompt
    assert (review["shown"], review["findings"], review["near"]) == ("yes", "1", "1")  # two lines above the gap

    review, prompt = run(tmp_path, monkeypatch, bug, finding("    session.closed = True"))
    assert (review["shown"], review["findings"], review["near"]) == ("yes", "1", "0")  # in the other function

    review, prompt = run(tmp_path, monkeypatch, bug, finding("        attempts += 1"), clean=True)
    assert "    10 +          attempts += 1" in prompt
    assert (review["version"], review["shown"], review["near"]) == ("clean", "yes", "1")


def fetch(repo, number):
    if repo == "encode/httpx":
        raise GitHubError(404, "Not Found")
    return {"title": "Retry a failed fetch"}, DIFF


def test_every_command_leaves_out_the_prs_github_no_longer_gives_and_names_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(planted, "_fetch", fetch)
    monkeypatch.setattr(planted, "_head_contents", lambda repo, number, files: {"app/client.py": NEW})
    monkeypatch.setattr(planted, "Model", lambda endpoint, name, **kwargs: FakeModel(finding("no such line"), name=name))
    bug = case(10, "        attempts += 1", None)
    bugs, risks, out = tmp_path / "bugs.json", tmp_path / "risks.yml", tmp_path / "out"
    bugs.write_text(json.dumps([bug, {**bug, "repo": "encode/httpx"}, {**bug, "pr": 8}]), encoding="utf-8")
    risks.write_text("[]", encoding="utf-8")
    for command in (["fetch", "--bugs", bugs], ["validate", "--strict", "--bugs", bugs], ["run", "--bugs", bugs, "--model", "fake-7b", "--out", out],
                    ["checks", "--risks", risks, "--prs", bugs, "--out", out]):
        monkeypatch.setattr(sys, "argv", ["planted.py", *map(str, command)])
        assert planted.main() == 0, command
        assert "Left out: encode/httpx#7. The project has turned its pull requests off" in capsys.readouterr().out, command
    assert [row["case"] for row in rows(out / "reviews.csv")] == ["acme/widget#7", "acme/widget#8"]
    assert [(pr["repo"], pr["pr"]) for pr in json.loads((out / "prs.json").read_text(encoding="utf-8"))] == [("acme/widget", 7), ("acme/widget", 8)]


@pytest.mark.parametrize("script, args", [
    ("bench", ["run", "--prs", "planted/clean.json", "--model", "fake-7b", "--out", "out"]),
    ("dropped_awaits", ["--out", "out"]),
    ("verify_replay", ["--results", ".", "--model", "fake-7b", "--verify", "strict"]),
    ("weakened_tests", ["run", "--risks", "risks.yml", "--lists", "clean", "--out", "out"]),
    ("whole_files", ["--out", "out"]),
])
def test_the_scripts_beside_it_leave_them_out_too(tmp_path, monkeypatch, capsys, script, args):
    module, read = importlib.import_module(script), []
    bug = case(10, "        attempts += 1", None)
    prs = [bug, {**bug, "repo": "encode/httpx"}, {**bug, "pr": 8}]
    (tmp_path / "planted").mkdir()
    for name in ("clean.json", "bugs.json"):
        (tmp_path / "planted" / name).write_text(json.dumps(prs), encoding="utf-8")
    (tmp_path / "risks.yml").write_text("[]", encoding="utf-8")
    (tmp_path / "findings.csv").write_text("case,model,verdict,line,path,title,detail\n" + "".join(
        f"{pr['repo']}#{pr['pr']},fake-7b,right,10,app/client.py,Stuck,No end.\n" for pr in prs), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "HERE", tmp_path, raising=False)
    monkeypatch.setattr(module, "Model", lambda endpoint, name, **kwargs: FakeModel("{}", name=name), raising=False)
    monkeypatch.setattr(planted, "BUGS", tmp_path / "planted" / "bugs.json")
    monkeypatch.setattr(planted, "_head_contents", lambda repo, number, files: {})
    monkeypatch.setattr(module, "_fetch", lambda repo, number: read.append((repo, number)) or fetch(repo, number))
    monkeypatch.setattr(sys, "argv", [f"{script}.py", *args])
    assert module.main() == 0
    assert "Left out: encode/httpx#7. The project has turned its pull requests off" in capsys.readouterr().out
    assert read == [("acme/widget", 7), ("acme/widget", 8)]


def test_run_records_each_model_call_and_score_sums_them_up_by_pass(tmp_path, monkeypatch):
    found = finding("        if response.ok or attempts >= 3:")
    policy = tmp_path / "policy.yml"
    policy.write_text("review:\n  logic_pass: true\n  verify: strict\n", encoding="utf-8")
    raw = tmp_path / "results" / "raw"
    with FakeModelServer() as fake:
        for cached in (0, 600):  # the second case's prompts start as the first's did
            fake.queue(Response.ok(found, prompt_tokens=2600, cached_tokens=cached, output_tokens=300),
                       Response.ok(finding("no such line"), prompt_tokens=2800, cached_tokens=40, output_tokens=200),
                       Response.ok('{"real": "yes"}', prompt_tokens=640, cached_tokens=cached, output_tokens=20))
        fake.queue(Response.status(400))
        bugs = [{**case(10, "        attempts += 1", None), "pr": number} for number in (7, 8, 9)]
        run_cases(tmp_path, monkeypatch, bugs, raw / "1", model=f"fake-7b@{fake.url}", policy=str(policy), variant="logic")
    calls = rows(raw / "1" / "calls.csv")
    numbers = ("pass", "ok", "prompt_tokens", "read_tokens", "output_tokens", "read_seconds", "write_seconds")
    assert [tuple(call[key] for key in numbers) for call in calls] == [
        ("review", "yes", "2600", "2600", "300", "130.0", "30.0"),
        ("logic", "yes", "2800", "2760", "200", "138.0", "20.0"),
        ("verify", "yes", "640", "640", "20", "32.0", "2.0"),
        ("review", "yes", "2600", "2000", "300", "100.0", "30.0"),
        ("logic", "yes", "2800", "2760", "200", "138.0", "20.0"),
        ("verify", "yes", "640", "40", "20", "2.0", "2.0"),
        ("review", "", "", "", "", "", ""),  # refused: a row, and no part in the medians
    ]
    assert {(call["model"], call["variant"], call["version"]) for call in calls} == {("fake-7b", "logic", "planted")}
    assert [call["case"] for call in calls] == ["acme/widget#7"] * 3 + ["acme/widget#8"] * 3 + ["acme/widget#9"]

    # A folder from before calls.csv, and PR-Agent's, whose calls.csv is its own, are scored as they were.
    for name in ("old", "pr-agent"):
        (raw / name).mkdir()
        for file in ("reviews.csv", "findings.csv"):
            (raw / name / file).write_bytes((raw / "1" / file).read_bytes().replace(b",logic,", f",{name},".encode()))
    (raw / "pr-agent" / "calls.csv").write_text("case,version,tool,seconds,ok,prompt_tokens,output_tokens,done,shown,error\n"
                                                "acme/widget#7,planted,review,123.7,yes,2858,292,stop,yes,\n", encoding="utf-8")
    summary = planted._model_summary(tmp_path / "results")
    assert [line for line in summary.split("\n") if line.startswith("| `fake-7b` |") and line.endswith("s |") and " of " not in line] == [
        "| `fake-7b` | logic | review | 2 | 2300 | 300 | 0s |",
        "| `fake-7b` | logic | logic | 2 | 2760 | 200 | 0s |",
        "| `fake-7b` | logic | verify | 2 | 340 | 20 | 0s |",
    ]
    (raw / "1" / "calls.csv").unlink()
    old = planted._model_summary(tmp_path / "results")
    assert "Tokens read" in summary and "Tokens read" not in old
    assert set(old.split("\n")) < set(summary.split("\n"))  # nothing else in it changes


def test_the_large_profiles_calls_are_recorded_and_a_server_that_doesnt_say_what_it_cached_gets_a_dash(tmp_path, monkeypatch):
    policy = tmp_path / "policy.yml"
    policy.write_text("review:\n  profile: large\n", encoding="utf-8")
    with FakeModelServer(ollama=False) as fake:
        run_cases(tmp_path, monkeypatch, [case(10, "        attempts += 1", None)], tmp_path / "raw", model=f"fake-7b@{fake.url}", policy=str(policy))
        assert len(rows(tmp_path / "raw" / "calls.csv")) == len(fake.chat_calls)
    summary = planted._model_summary(tmp_path)
    for kind, calls in (("review", 1), ("lens", 3), ("synthesis", 1)):
        assert f"| `fake-7b` | - | {kind} | {calls} | - | 80 | 0s |" in summary


def test_score_leaves_out_the_invalid_cases_of_the_case_file_a_run_used(tmp_path, monkeypatch):
    def bug(repo: str, **more) -> dict:
        return {**case(1, "a = 1", "a = 2"), "repo": repo, **more}

    def review(bug: dict) -> dict:
        return {"case": f"{bug['repo']}#{bug['pr']}", "set": "dev", "kind": bug["kind"], "path": bug["path"], "line": 1, "model": "fake:7b",
                "variant": "", "version": "planted", "seconds": 1.0, "shown": "yes", "calls": 1, "failed_calls": 0, "findings": 0, "near": 0, "error": ""}

    first = [bug("acme/one"), bug("acme/two", invalid="Not a bug: the first set's.")]
    second = [bug("acme/three"), bug("acme/four", invalid="Not a bug: the second set's.")]
    folder = tmp_path / "planted"
    folder.mkdir()
    (folder / "bugs.json").write_text(json.dumps(first), encoding="utf-8")
    (folder / "bugs-2.json").write_text(json.dumps(second), encoding="utf-8")
    monkeypatch.setattr(planted, "BUGS", folder / "bugs.json")
    for name, ran in (("first", first), ("second", second)):
        out = tmp_path / name / "raw"
        out.mkdir(parents=True)
        planted._write(out / "reviews.csv", planted.REVIEW_COLUMNS, [review(b) for b in ran])
        planted._write(out / "findings.csv", planted.FINDING_COLUMNS, [])
    first_summary, second_summary = planted._model_summary(tmp_path / "first"), planted._model_summary(tmp_path / "second")
    assert "1 real merged PRs" in first_summary and "Left out: acme/two#7. Not a bug: the first set's." in first_summary
    assert "acme/four" not in first_summary  # the other file's cases don't touch this run's summary
    assert "1 real merged PRs" in second_summary and "Left out: acme/four#7. Not a bug: the second set's." in second_summary
    assert "acme/two" not in second_summary


def test_score_normalises_verdict_case_and_whitespace(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir(parents=True)
    planted._write(
        raw / "reviews.csv",
        planted.REVIEW_COLUMNS,
        [{"case": "acme/one#7", "set": "dev", "kind": "bug", "path": "a.py", "line": 1, "model": "fake:7b",
          "variant": "", "version": "planted", "seconds": 1.0, "shown": "yes", "calls": 1, "failed_calls": 0, "findings": 1, "near": 1, "error": ""}],
    )
    planted._write(
        raw / "findings.csv",
        planted.FINDING_COLUMNS,
        [{"case": "acme/one#7", "model": "fake:7b", "variant": "", "version": "planted", "severity": "high",
          "category": "bug", "path": "a.py", "line": 1, "near": "yes", "title": "t", "detail": "d", "verdict": "Right ", "note": ""}],
    )
    assert planted.model_scores(tmp_path)["rows"][0]["found"] == 1



def test_keep_marks_handles_rows_without_mark_columns(tmp_path):
    path = tmp_path / "checks.csv"
    planted._write(path, ["case", "verdict", "note"], [
        {"case": "acme/widget#7", "verdict": "right", "note": "keep this"},
    ])
    rows = [{"case": "acme/widget#7"}]

    planted._keep_marks(path, rows, ("case",), ("verdict", "note"))

    assert rows == [{"case": "acme/widget#7", "verdict": "right", "note": "keep this"}]


def test_keep_marks_skips_older_csv_without_key_columns(tmp_path):
    path = tmp_path / "checks.csv"
    path.write_text("verdict,note\\nright,keep this\\n", encoding="utf-8")
    rows = [{"case": "acme/widget#7"}]

    planted._keep_marks(path, rows, ("case",), ("verdict", "note"))

    assert rows == [{"case": "acme/widget#7"}]


def test_keep_marks_skips_current_rows_without_key_columns(tmp_path):
    path = tmp_path / "checks.csv"
    planted._write(path, ["case", "verdict", "note"], [
        {"case": "acme/widget#7", "verdict": "right", "note": "keep this"},
    ])
    rows = [{"verdict": ""}]

    planted._keep_marks(path, rows, ("case",), ("verdict", "note"))

    assert rows == [{"verdict": ""}]


def test_checks_keep_manual_marks_on_rerun(tmp_path, monkeypatch):
    diff = "diff --git a/run.py b/run.py\n--- a/run.py\n+++ b/run.py\n@@ -1 +1,2 @@\n import subprocess\n+subprocess.run(cmd, shell=True)\n"
    monkeypatch.setattr(planted, "_fetch", lambda *_: ({"title": "Run it"}, diff))
    monkeypatch.setattr(planted, "_head_contents", lambda *_: {})
    risks, prs, out = tmp_path / "risks.yml", tmp_path / "prs.json", tmp_path / "run"
    risks.write_text("[]", encoding="utf-8")
    prs.write_text('[{"repo": "acme/widget", "pr": 7}]', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["planted.py", "checks", "--risks", str(risks), "--prs", str(prs), "--out", str(out)])
    assert planted.main() == 0
    table = out / "checks.csv"
    rows = planted._read(table)
    rows[0].update(verdict="right", note="cmd is a setting")
    planted._write(table, planted.CHECK_COLUMNS, rows)
    assert planted.main() == 0
    assert planted._read(table) == rows
