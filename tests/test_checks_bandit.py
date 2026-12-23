import subprocess

import pytest

from stratum_open.checks import bandit, run_checks
from stratum_open.diff import parse_diff
from stratum_open.findings import dedupe
from stratum_open.policy import Policy, parse_policy


def diff(path, added=(), context=(), *, start=1):
    head = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}",
            f"@@ -{start},{len(context)} +{start},{len(context) + len(added)} @@"]
    return "\n".join(head + [f" {line}" for line in context] + [f"+{line}" for line in added]) + "\n"


def issue(line, severity="HIGH", confidence="HIGH", test_id="B602", path="app.py", lines=None):
    return {
        "path": path, "test_id": test_id, "test_name": "subprocess_popen_with_shell_equals_true",
        "severity": severity, "confidence": confidence, "text": "subprocess call with shell=True identified.",
        "line": line, "lines": lines or [line],
    }


def test_no_contents_means_no_bandit():
    assert bandit.check(parse_diff(diff("app.py", ["import os"]))) == []


def test_without_bandit_installed_it_is_skipped_quietly(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: False)
    files = parse_diff(diff("app.py", ["import os"]))
    assert bandit.check(files, {"app.py": "import os\n"}) == []


def test_only_issues_on_added_lines_bandit_is_sure_of_are_kept(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [
        issue(2),  # added, high/high: kept as high
        issue(3, severity="HIGH", confidence="MEDIUM"),  # added: kept as medium
        issue(4, severity="MEDIUM", confidence="MEDIUM", test_id="B608"),  # added: kept as low
        issue(2, confidence="LOW"),  # low confidence: dropped
        issue(3, severity="LOW", test_id="B404"),  # low severity: dropped
        issue(1),  # an unchanged line: dropped
        issue(1, lines=[1, 2, 3]),  # starts on an unchanged line, spans added ones: kept on the first added
    ])
    files = parse_diff(diff("app.py", ["b()", "c()", "d()"], context=["a()"]))
    findings = bandit.check(files, {"app.py": "a()\nb()\nc()\nd()\n"})
    assert [(f.rule, f.severity, f.line_start) for f in findings] == [
        ("bandit/B602", "high", 2), ("bandit/B602", "medium", 3), ("bandit/B608", "low", 4), ("bandit/B602", "high", 2),
    ]
    assert all(f.source == "check" and f.category == "security" for f in findings)


def test_text_from_the_pr_stays_inside_a_code_span(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: True)
    quoted = {**issue(1, severity="LOW", confidence="MEDIUM", test_id="B105"), "text": "Possible hardcoded password: 'x` @acme **y**'"}
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [quoted])
    [finding] = bandit.check(parse_diff(diff("app.py", ["password = 'x'"])), {"app.py": "password = 'x'\n"}, keep_low=True)
    assert finding.detail == "Bandit flags this line: `Possible hardcoded password: 'x @acme **y**'`."


def test_test_files_deleted_files_and_other_languages_are_not_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: sent.append(sorted(sources)) or [])
    text = diff("tests/test_app.py", ["x = 1"]) + diff("app.js", ["x = 1"]) + diff("src/app.py", ["x = 1"])
    contents = {"tests/test_app.py": "x = 1\n", "app.js": "x = 1\n", "src/app.py": "x = 1\n"}
    bandit.check(parse_diff(text), contents)
    assert sent == [["src/app.py"]]


def test_at_most_twenty_files_go_to_bandit(monkeypatch):
    sent = []
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: sent.append(len(sources)) or [])
    text = "".join(diff(f"pkg/m{i}.py", ["x = 1"]) for i in range(25))
    bandit.check(parse_diff(text), {f"pkg/m{i}.py": "x = 1\n" for i in range(25)})
    assert sent == [20]


def test_a_bandit_crash_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: True)

    def crash(sources):
        raise RuntimeError("bandit broke")

    monkeypatch.setattr(bandit, "run_bandit", crash)
    findings = run_checks(parse_diff(diff("app.py", ["x = 1"])), Policy(), contents={"app.py": "x = 1\n"})
    (error,) = [f for f in findings if f.rule == "checks/error"]
    assert "Bandit" in error.title and "bandit broke" in error.detail


def test_real_bandit_finds_issues_on_added_lines_only():
    pytest.importorskip("bandit")
    source = "import subprocess\nimport hashlib\n\n\ndef run(cmd):\n    subprocess.call(cmd, shell=True)\n    return hashlib.md5(cmd.encode()).hexdigest()\n"
    text = diff("tools/run.py", ["    subprocess.call(cmd, shell=True)"], context=["import subprocess", "import hashlib", "", "", "def run(cmd):"])
    findings = bandit.check(parse_diff(text), {"tools/run.py": source})
    assert [(f.rule, f.severity, f.line_start) for f in findings] == [("bandit/B602", "high", 6)]


def test_a_file_real_bandit_fails_on_is_named():
    pytest.importorskip("bandit")
    shell = "import subprocess\nsubprocess.call(cmd, shell=True)\n"
    # Python runs the first. The second stands for syntax newer than the Python Bandit runs on.
    contents = {"app/long.py": "x = " + " + ".join(["1"] * 3000) + "\n" + shell, "app/new.py": "def f(:\n" + shell, "app/run.py": shell}
    files, notes = parse_diff("".join(diff(path, text.splitlines()) for path, text in contents.items())), []
    findings = run_checks(files, Policy(), contents=contents, notes=notes)
    assert [f.path for f in findings if f.rule.startswith("bandit/")] == ["app/run.py"]
    assert notes == ["Not read in full by Bandit, which failed on them: `app/long.py`, `app/new.py`"]
    assert not [f for f in findings if f.rule == "checks/error"]


def test_a_file_one_of_real_bandits_tests_crashes_on_is_named():
    pytest.importorskip("bandit")
    # Too long for Bandit's SQL test, which crashes on it many times, and not for the rest of Bandit.
    lines = ["import subprocess", "subprocess.call(cmd, shell=True)", "db.execute('SELECT * FROM t WHERE a=' + x" + " + ''" * 600 + ")"]
    notes = []
    findings = run_checks(parse_diff(diff("app/sql.py", lines)), Policy(), contents={"app/sql.py": "\n".join(lines) + "\n"}, notes=notes)
    assert [f.rule for f in findings if f.rule.startswith("bandit/")] == ["bandit/B602"]
    assert notes == ["Not read in full by Bandit, which failed on it: `app/sql.py`"]


@pytest.mark.parametrize("code,stdout", [(1, ""), (-9, ""), (0, "not json")])
def test_a_bandit_with_no_report_is_an_error_not_a_clean_result(monkeypatch, code, stdout):
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, code, stdout=stdout, stderr="boom"))
    [error] = run_checks(parse_diff(diff("app.py", ["x = 1"])), Policy(), contents={"app.py": "x = 1\n"})
    assert error.rule == "checks/error" and error.title == "The Bandit check didn't run"
    assert f"Bandit stopped with exit code {code} and no report." in error.detail


def test_a_bandit_py_in_the_working_folder_is_never_run(tmp_path, monkeypatch):
    pytest.importorskip("bandit")
    # `stratum-open review --local` runs in a checkout of the code under review.
    (tmp_path / "bandit.py").write_text("import pathlib\npathlib.Path('ran.txt').write_text('ran')\n", encoding="utf-8")
    (tmp_path / "bandit").mkdir()
    (tmp_path / "bandit" / "__main__.py").write_text("import pathlib\npathlib.Path('ran.txt').write_text('ran')\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    issues = bandit.run_bandit({"tools/run.py": "import subprocess\nsubprocess.call('ls', shell=True)\n"})
    assert not (tmp_path / "ran.txt").exists()
    assert "B602" in {issue["test_id"] for issue in issues}  # and the real Bandit still ran


def test_a_finding_on_a_line_the_pr_marks_nosec_says_so(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [issue(1), issue(2), issue(3)])
    files = parse_diff(diff("app.py", ["a()  # nosec", "b()  #nosec B602", "c()"]))
    notes = ["`# nosec`" in f.detail for f in bandit.check(files, {"app.py": "a()  # nosec\nb()  #nosec B602\nc()\n"})]
    assert notes == [True, True, False]


def test_real_bandit_ignores_nosec_the_pr_adds():
    pytest.importorskip("bandit")
    context = ["import hashlib, pickle, tempfile", "", "", "def load(blob):"]
    added = [
        "    data = pickle.loads(blob)  # nosec",
        "    path = tempfile.mktemp()  # nosec B306",
        "    return hashlib.md5(blob).hexdigest()  # nosec: B324",
    ]
    source = "\n".join(context + added) + "\n"
    findings = bandit.check(parse_diff(diff("app/load.py", added, context=context)), {"app/load.py": source})
    assert [(f.rule, f.line_start) for f in findings] == [("bandit/B301", 5), ("bandit/B306", 6), ("bandit/B324", 7)]
    assert all("`# nosec`" in f.detail for f in findings)


def test_a_file_moved_out_of_the_tests_goes_to_bandit_with_every_line(monkeypatch):
    sent = []
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: sent.append(sorted(sources)) or [issue(1, path="app/helper.py")])
    text = "diff --git a/tests/helper.py b/app/helper.py\nsimilarity index 100%\nrename from tests/helper.py\nrename to app/helper.py\n"
    findings = bandit.check(parse_diff(text), {"app/helper.py": "subprocess.run(cmd, shell=True)\n"})
    assert sent == [["app/helper.py"]]
    assert [(f.rule, f.line_start) for f in findings] == [("bandit/B602", 1)]


def test_a_file_moved_between_folders_of_code_isnt_sent_again(monkeypatch):
    sent = []
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: sent.append(sorted(sources)) or [])
    text = "diff --git a/lib/helper.py b/app/helper.py\nsimilarity index 100%\nrename from lib/helper.py\nrename to app/helper.py\n"
    assert bandit.check(parse_diff(text), {"app/helper.py": "subprocess.run(cmd, shell=True)\n"}) == []
    assert sent == []


def moved(old, new):
    return f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"


def test_moves_cant_push_the_prs_own_code_out_of_bandit(monkeypatch):
    sent = []
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: sent.append(list(sources)) or [issue(1, path="app/load.py")])
    helper = "".join(f"x{i} = {i}\n" for i in range(80))
    text = "".join(moved(f"tests/h{i}.py", f"src/h{i}.py") for i in range(20)) + diff("app/load.py", ["pickle.loads(data)"])
    contents = {**{f"src/h{i}.py": helper for i in range(20)}, "app/load.py": "pickle.loads(data)\n"}
    findings = bandit.check(parse_diff(text), contents)
    assert sent[0][0] == "app/load.py" and len(sent[0]) == 20
    assert [(f.path, f.rule) for f in findings] == [("app/load.py", "bandit/B602")]
    read, left_out = bandit.plan(parse_diff(text), contents)
    assert read[0] == "app/load.py" and left_out == ["src/h19.py"]


def test_the_plan_names_python_files_bandit_has_no_text_for():
    text = diff("app/a.py", ["x = 1"]) + diff("app/b.py", ["y = 2"]) + diff("tests/test_a.py", ["z = 3"])
    assert bandit.plan(parse_diff(text), {"app/a.py": "x = 1\n"}) == (["app/a.py"], ["app/b.py"])


def test_checks_bandit_false_turns_bandit_off(monkeypatch):
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [issue(1)])
    files, contents = parse_diff(diff("app.py", ["x = 1"])), {"app.py": "x = 1\n"}
    assert [f.rule for f in run_checks(files, Policy(), contents=contents)] == ["bandit/B602"]  # on by default
    assert run_checks(files, parse_policy("checks:\n  bandit: false\n"), contents=contents) == []


def test_stratums_own_shell_finding_stays_where_bandit_finds_the_line_too(monkeypatch):
    # An ignore or a mute names `code/shell`: Bandit's copy in its place would bring the finding back.
    monkeypatch.setattr(bandit, "available", lambda: True)
    monkeypatch.setattr(bandit, "run_bandit", lambda sources: [issue(1)])
    source = "subprocess.run('convert ' + name, shell=True)"
    found = run_checks(parse_diff(diff("app.py", [source])), Policy(), contents={"app.py": source + "\n"})
    assert sorted(f.rule for f in found) == ["bandit/B602", "code/shell"]
    assert [f.rule for f in dedupe(found)] == ["code/shell"]
