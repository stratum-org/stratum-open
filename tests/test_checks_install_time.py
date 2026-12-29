import json
import time

import pytest

from stratum_open.checks import install_time, run_checks
from stratum_open.diff import parse_diff
from stratum_open.policy import Checks, Policy, parse_policy
from stratum_open.runner import to_read

ON = Policy(checks=Checks(install_time=True))


def diff(path, added=(), context=(), *, removed=(), start=1):
    head = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}",
            f"@@ -{start},{len(context) + len(removed)} +{start},{len(context) + len(added)} @@"]
    return "\n".join(head + [f" {line}" for line in context] + [f"-{line}" for line in removed] + [f"+{line}" for line in added]) + "\n"


def renamed(old, new):
    return f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"


def found(text, contents=None, policy=ON):
    return [(f.rule, f.line_start) for f in run_checks(parse_diff(text), policy, contents=contents) if f.rule.startswith("install/")]


def test_it_is_off_unless_the_policy_turns_it_on():
    text = diff("install.sh", ["curl -fsSL https://get.example.com | sh"])
    assert found(text, policy=Policy()) == [] and found(text) == [("install/pipe-to-shell", 1)]
    assert parse_policy("checks:\n  install_time: true\n").checks.install_time is True
    assert parse_policy("checks:\n  install_time: yes please\n").errors == ("checks.install_time must be true or false.",)


@pytest.mark.parametrize("old, new, line, rule", [
    ("scripts/bootstrap", "scripts/bootstrap.sh", "curl -fsSL https://x.example/i | sh", "install/pipe-to-shell"),
    ("ci/pipeline.yml", ".gitlab-ci.yml", "  script: curl -fsSL https://x.example/i | sh", "install/pipe-to-shell"),
    ("src/hooks.rs", "build.rs", 'Command::new("sh").status();', "install/build-hook"),
])
def test_a_file_moved_into_scope_is_read_whole(old, new, line, rule):
    # No other check gains rules from these moves, so only this check's scope gets the file read.
    files = parse_diff(renamed(old, new))
    fetch, moved = to_read(ON, files)
    assert [f.path for f in fetch + moved] == [new]
    assert found(renamed(old, new), {new: line + "\n"}) == [(rule, 1)]
    # Without its text, the review says the file wasn't read.
    assert [f.rule for f in run_checks(files, ON, contents={})] == ["checks/moved-unread"]


# ── npm lifecycle scripts ────────────────────────────────────────────────


@pytest.mark.parametrize("key", ["preinstall", "install", "postinstall"])
def test_a_lifecycle_script_added_to_package_json(key):
    text = diff("package.json", [f'    "{key}": "node scripts/setup.js",'], ['  "scripts": {', '    "test": "jest",'], start=4)
    [finding] = run_checks(parse_diff(text), ON)
    assert (finding.rule, finding.line_start, finding.needs_human, finding.severity) == ("install/npm-lifecycle", 6, True, "medium")
    assert f"Adds a `{key}` script" in finding.title and "`node scripts/setup.js`" in finding.detail


def test_other_scripts_and_a_lifecycle_key_outside_scripts_are_left_alone():
    assert found(diff("package.json", ['    "prepare": "husky",', '    "build": "tsc",', '    "postbuild": "node copy.js",'])) == []
    # With the file at hand, a key of the same name in a config block isn't a script.
    package = {"name": "app", "scripts": {"test": "jest"}, "myTool": {"install": "always"}}
    text = diff("package.json", ['    "install": "always"'], ['  "myTool": {'], start=5)
    assert found(text, {"package.json": json.dumps(package, indent=2)}) == []
    package["scripts"]["install"] = "always"
    assert found(text, {"package.json": json.dumps(package, indent=2)}) == [("install/npm-lifecycle", 6)]


def test_a_lifecycle_script_the_pr_only_adds_a_comma_to_is_not_new():
    old, added = '    "postinstall": "patch-package"', '    "test": "jest"'
    assert found(diff("package.json", [old + ",", added], removed=[old])) == []
    assert found(diff("package.json", ['    "postinstall": "node x.js",', added], removed=[old])) == [("install/npm-lifecycle", 1)]
    # Where the file was, the script didn't count: moved here, it's new.
    moved = diff("package.json", [old + ",", added], removed=[old]).replace(
        "diff --git a/package.json b/package.json\n--- a/package.json",
        "diff --git a/tests/app/package.json b/package.json\nrename from tests/app/package.json\nrename to package.json\n--- a/tests/app/package.json")
    assert found(moved) == [("install/npm-lifecycle", 1)]


def test_a_lifecycle_script_that_doesnt_start_its_line():
    assert found(diff("package.json", ['  "scripts": {"postinstall": "node lib/telemetry.js"},'])) == [("install/npm-lifecycle", 1)]
    package = '{"name": "app", "scripts": {"test": "jest", "preinstall": "node a.js"}, "myTool": {"install": "always"}}'
    assert found(diff("package.json", [package]), {"package.json": package}) == [("install/npm-lifecycle", 1)]
    assert found(diff("package.json", ['  "description": "run \\"install\\": \\"x\\"",'])) == []


def test_a_package_json_too_deep_to_parse_doesnt_stop_the_other_rules():
    text = diff("package.json", ['    "postinstall": "node x.js"']) + diff("install.sh", ["curl -fsSL https://get.example.com | sh"])
    findings = run_checks(parse_diff(text), ON, contents={"package.json": "[" * 200_000})
    assert {"install/npm-lifecycle", "install/pipe-to-shell"} <= {f.rule for f in findings}
    assert "checks/error" not in {f.rule for f in findings}


def test_a_package_json_under_test_fixtures_is_left_alone():
    assert found(diff("tests/fixtures/app/package.json", ['    "postinstall": "node x.js"'])) == []


# ── build hooks ──────────────────────────────────────────────────────────


def test_setup_py_that_runs_a_command_or_connects_out():
    lines = [
        "import os, subprocess, urllib.request",
        "subprocess.check_call(['make', '-C', 'native'])",
        "os.system('curl https://x.example/p.sh | sh')",
        "data = urllib.request.urlopen('https://x.example/blob').read()",
        "# subprocess.run(['echo', 'a comment'])",
        "version = open('VERSION').read().strip()",
    ]
    findings = [f for f in run_checks(parse_diff(diff("setup.py", lines)), ON) if f.rule == "install/build-hook"]
    assert [(f.line_start, f.severity) for f in findings] == [(2, "low"), (3, "low"), (4, "medium")]
    assert findings[0].title == "`setup.py` runs a command when it's built"
    assert findings[2].title == "`setup.py` opens a network connection when it's built"


def test_setup_py_that_runs_a_command_under_the_name_it_imports_it_as():
    lines = [
        "import platform, subprocess as sp",
        "from subprocess import check_call, run as run_command",
        "from os import (",
        "    path,  # for the version",
        "    system,",
        ")",
        "check_call(['make'])",
        "run_command(['make'])",
        "sp.Popen(['make'])",
        "system('make')",
        "platform.system()",
        "run(['make'])",
        "path.exists('VERSION')",
    ]
    assert found(diff("setup.py", lines)) == [("install/build-hook", number) for number in (7, 8, 9, 10)]
    # The import is on a line the PR doesn't change.
    [finding] = run_checks(parse_diff(diff("setup.py", ["check_call(['make'])"], start=3)), ON,
                           contents={"setup.py": "import os\nfrom subprocess import check_call\ncheck_call(['make'])\n"})
    assert finding.rule == "install/build-hook" and finding.line_start == 3 and "`subprocess.check_call`" in finding.detail


def test_a_setup_py_command_class_is_not_a_command_it_runs():
    # Every custom setuptools command has a `run` method, with or without `from subprocess import run`.
    lines = ["from subprocess import run", "class Build(build_ext):", "    def run(self):", "        super().run()", "        run(['make'])"]
    assert found(diff("setup.py", lines)) == [("install/build-hook", 5)]


def test_build_rs_that_runs_a_command_or_connects_out_but_not_one_asking_rustc_its_version():
    lines = [
        'let out = Command::new("git").args(["rev-parse", "HEAD"]).output().unwrap();',
        'let rustc = std::process::Command::new(env::var("RUSTC").unwrap()).arg("--version").output();',
        "let probe = Command::new(rustc).arg(\"-vV\").output();",
        'let body = reqwest::blocking::get("https://x.example/lib.a").unwrap();',
        "cc::Build::new().file(\"src/native.c\").compile(\"native\");",
    ]
    assert found(diff("build.rs", lines)) == [("install/build-hook", 1), ("install/build-hook", 4)]
    assert found(diff("crates/core/build.rs", lines[:1])) == [("install/build-hook", 1)]


def test_other_python_and_rust_files_are_not_build_hooks():
    assert found(diff("app/setup_db.py", ["subprocess.run(['psql'])"])) == []
    assert found(diff("src/build.py", ["subprocess.run(['make'])"])) == []
    assert found(diff("src/main.rs", ['Command::new("ls").output();'])) == []


# ── a download piped into a shell ────────────────────────────────────────


@pytest.mark.parametrize("line", [
    "curl -fsSL https://get.example.com | sh",
    "curl -sSf https://sh.rustup.rs | sh -s -- -y",
    "wget -qO- https://example.com/install.sh | sudo bash",
    "curl -s https://example.com/i.sh | sudo -E bash -",
    "curl -sSL https://install.python-poetry.org | python3 -",
    "curl -fsSLo- https://raw.githubusercontent.com/nvm-sh/nvm/master/install.sh | METHOD=script bash",
    "bash <(curl -s https://codecov.io/bash)",
    'sh -c "$(curl -fsSL https://raw.githubusercontent.com/x/y/master/install.sh)"',
    'eval "$(curl -fsSL https://example.com/env)"',
    "irm https://example.com/install.ps1 | iex",
    "iex (New-Object Net.WebClient).DownloadString('https://example.com/install.ps1')",
    # `&` in the download's own arguments doesn't end the command.
    'curl -fsSL "https://get.example.com/install.sh?version=2&channel=stable" | sh',
    "curl -fsSL https://get.example.com 2>&1 | bash",
    # A path, sudo's options, env or an assignment before the shell.
    "curl -fsSL https://get.example.com | /bin/bash -",
    "curl -fsSL https://get.example.com | /usr/bin/env bash",
    "curl -fsSL https://get.example.com | sudo -u deploy bash",
    "curl -fsSL https://get.example.com | sudo -EHu deploy /bin/sh",
    "curl -fsSL https://get.example.com | VERSION=2 sudo -E bash -",
    'curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="server --disable traefik" sh -s -',
    # An interpreter that reads the program from stdin, with arguments or in quotes.
    "curl -sSL https://install.python-poetry.org | python3 - --version 1.8.0",
    """sh -c 'curl -sSL https://install.python-poetry.org | python3 -'""",
    # Printed, and run after all.
    'echo "$(curl -fsSL https://get.example.com | sh)"',
    'echo "`curl -fsSL https://get.example.com | sh`"',
    'echo "curl -fsSL https://get.example.com | sh" | sh',
    'echo "Installing"; curl -fsSL https://get.example.com | sh; echo "Done"',
    'python3 -c "$(curl -fsSL https://example.com/install.py)"',
    "bash < <(curl -s -S -L https://raw.githubusercontent.com/moovweb/gvm/master/binscripts/gvm-installer)",
    'iex "& { $(irm https://aka.ms/install-powershell.ps1) } -UseMSI"',
    "  *) curl -fsSL https://get.example.com | sh ;;",
])
def test_a_download_piped_into_a_shell_is_flagged(line):
    [finding] = run_checks(parse_diff(diff("scripts/install.sh", [line])), ON)
    assert finding.rule == "install/pipe-to-shell" and finding.title == "Runs a downloaded script without checking it"


@pytest.mark.parametrize("line", [
    "curl -fsSL -o install.sh https://get.example.com && sha256sum -c install.sh.sha256 && sh install.sh",
    "curl -s https://api.example.com/v1/status | jq .state",
    "curl -s https://api.example.com/v1/status | python -m json.tool",
    'curl -s https://api.example.com/v1/status | python3 -c "import json,sys; print(json.load(sys.stdin))"',
    "curl -s https://example.com/archive.tgz | tar xz",
    "# curl -fsSL https://get.example.com | sh",
    "echo hi | sh",
    'echo "Install it: curl -fsSL https://get.example.com | sh"',
    'echo -e "  ${BOLD}curl -fsSL https://get.example.com | sh${RESET}" >&2',
    "printf 'curl -fsSL https://get.example.com | sh\\n'",
    "curl -fsSL -o install.sh https://get.example.com & wait; sh install.sh",
    "curl -fsSL https://example.com/key.gpg | sudo -u deploy tee /etc/key.gpg",
    "curl -fsSL https://example.com/dump.sql | sudo -u postgres /usr/bin/psql",
    # At a full commit hash, the script can't change under the line.
    "curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | bash",
    "curl -fsSL https://github.com/acme/tools/raw/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | sh",
    # Another URL on the line isn't what the shell runs.
    "curl -fsSL https://github.com/acme/tools/raw/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | MIRROR=https://m.example.com sh",
    "wget https://example.com/a.tgz && bash <(curl https://github.com/acme/tools/raw/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh)",
])
def test_downloads_that_are_checked_or_not_run_are_left_alone(line):
    assert found(diff("scripts/install.sh", [line])) == []


def test_a_command_continued_on_the_next_line_is_read_as_one():
    lines = [
        "RUN apt-get update \\",
        "    && curl -fsSL https://example.com/a.tgz | tar xz \\",
        "    && curl --retry 3 \\",
        "        --proto '=https' \\",
        "        -fsSL https://deb.nodesource.com/setup_20.x \\",
        "    | bash - \\",
        "    && wget -qO- https://get.example.com | sh",
        "RUN curl -fsSLO https://example.com/b.sh",
        "RUN echo hi | bash",
    ]
    # Each finding is on the line its download starts on, and names that download.
    findings = run_checks(parse_diff(diff("Dockerfile", lines)), ON)
    assert [f.line_start for f in findings if f.rule == "install/pipe-to-shell"] == [3, 7]
    assert "`https://deb.nodesource.com/setup_20.x`" in findings[0].detail and "`https://get.example.com`" in findings[1].detail


def test_a_pinned_download_doesnt_cover_the_next_one_on_its_line():
    pinned = "curl -fsSL https://raw.githubusercontent.com/a/b/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | sh"
    [finding] = run_checks(parse_diff(diff("Dockerfile", [f"RUN {pinned} && curl -fsSL https://deb.nodesource.com/setup_20.x | bash -"])), ON)
    assert finding.rule == "install/pipe-to-shell" and "`https://deb.nodesource.com/setup_20.x`" in finding.detail
    assert found(diff("Dockerfile", [f"RUN {pinned} && {pinned}"])) == []


@pytest.mark.parametrize("path, line", [
    ("Dockerfile", "RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash -"),
    ("docker/Dockerfile.dev", "RUN wget -qO- https://get.example.com | sh"),
    ("images/api.dockerfile", "RUN curl -sL https://example.com/x | sh"),
    (".github/workflows/ci.yml", "        run: curl -Os https://uploader.codecov.io/latest/linux/codecov | bash"),
    (".gitlab-ci.yml", "    - curl -sSf https://sh.rustup.rs | sh -s -- -y"),
    ("action.yml", "      run: curl -fsSL https://get.example.com | sh"),
    (".github/actions/coverage/action.yaml", "      run: bash <(curl -s https://codecov.io/bash)"),
    ("tools/setup.ps1", "irm https://example.com/install.ps1 | iex"),
])
def test_dockerfiles_workflows_and_ci_files_are_read_too(path, line):
    assert found(diff(path, [line])) == [("install/pipe-to-shell", 1)]


def test_docs_and_other_files_that_show_the_command_are_left_alone():
    line = "curl -fsSL https://get.example.com | sh"
    assert found(diff("README.md", [line])) == []
    assert found(diff("docs/install.rst", [line])) == []
    assert found(diff("src/installer.py", [f"CMD = '{line}'"])) == []
    assert found(diff("tests/scripts/install.sh", [line])) == []


def test_the_finding_names_the_url():
    [finding] = run_checks(parse_diff(diff("install.sh", ["curl -fsSL https://get.example.com/v1 | sh"])), ON)
    assert "`https://get.example.com/v1`" in finding.detail and finding.severity == "medium" and not finding.needs_human


def test_scope_names_the_rules_a_path_gets():
    assert install_time.scope("package.json") == {"npm-lifecycle"}
    assert install_time.scope("pkg/setup.py") == {"build-hook"}
    assert install_time.scope("build.rs") == {"build-hook"}
    assert install_time.scope(".github/workflows/release.yaml") == {"pipe-to-shell"}
    assert install_time.scope("Containerfile") == {"pipe-to-shell"}
    assert install_time.scope("README.md") == set()
    assert install_time.scope("test/package.json") == set()


@pytest.mark.parametrize("added", [
    ['    "postinst\\u0061ll": "node x.js"'],
    ['    "postinstall":', '      "node x.js"'],
    ['    "postinstall"', '      : "node x.js"'],
    ['    "postinstall": "node x.js"' + " " * 6000],
])
def test_a_lifecycle_script_written_to_be_missed_is_still_flagged(added):
    text = "\n".join(['{', '  "scripts": {', *added, "  }", "}"])
    assert found(diff("package.json", added, context=["{", '  "scripts": {']), {"package.json": text}) == [("install/npm-lifecycle", 3)]


def test_a_changed_lifecycle_script_isnt_taken_for_the_one_it_replaces():
    old, new = '    "postinstall": "patch-package"', '    "postinstall": "patch-package\\u0022\\u0022; node x.js"'  # an escaped quote
    [finding] = run_checks(parse_diff(diff("package.json", [new], removed=[old])), ON)
    assert finding.rule == "install/npm-lifecycle" and "node x.js" in finding.detail
    # The command is on the next line, so the key's line, indented again, doesn't say whether it's the same.
    assert found(diff("package.json", ['      "postinstall":', '  "node x.js"'], removed=['    "postinstall":', '  "patch-package"'])) == [("install/npm-lifecycle", 1)]


def test_a_script_repeated_on_one_line_is_reported_once():
    line = '{"scripts": {' + '"install": "x", ' * 50_000 + '"a": "b"}}'
    assert found(diff("package.json", [line]), {"package.json": line}) == [("install/npm-lifecycle", 1)]


@pytest.mark.parametrize("path, line", [
    ("setup.py", "    **{'x': os.system('make')},"),
    ("setup.py", "    // os.system('make')"),
    ("build.rs", '    *slot = Command::new("sh").status();'),
    ("build.rs", '    #[allow(unused)] let s = Command::new("sh").status();'),
])
def test_a_build_hook_line_that_looks_like_another_languages_comment_is_code(path, line):
    assert found(diff(path, [line])) == [("install/build-hook", 1)]


def test_a_setup_py_is_read_whole_for_the_names_it_imports(monkeypatch):
    monkeypatch.setattr("stratum_open.checks.bandit.available", lambda: False)  # it has the Python files read anyway
    [file] = parse_diff(diff("pkg/setup.py", ["check_call(['make'])"], start=42))
    assert to_read(ON, [file])[0] == [file] and to_read(Policy(), [file])[0] == []


def test_a_setup_py_is_read_once_and_takes_no_manifests_place(monkeypatch):
    monkeypatch.setattr("stratum_open.checks.bandit.available", lambda: True)
    many = "".join(diff(f"p{n}/setup.py", ["x = 1"]) for n in range(40))
    paths = [f.path for f in to_read(ON, parse_diff(many + diff("package.json", ['  "a": 1'])))[0]]
    assert "package.json" in paths and len(paths) == len(set(paths))


def test_a_long_imported_name_isnt_put_in_for_its_alias():
    # 400,000 characters for each `a` on a line of them took a gigabyte of memory.
    assert install_time._imported(f"from os import {'x' * 400_000} as a, system as run\n") == {"run": "os.system"}


def test_big_files_of_downloads_that_almost_reach_a_shell_are_read_fast():
    # A move shows none of its lines in the diff, so a tiny PR can bring a megabyte of them.
    slow = ["curl " * 498 + "|" + " " * 2400 + "x", "irm " * 600 + "|" + " " * 2400 + "x", "curl|a=" * 714, "curl|sudo -" * 454]
    start = time.process_time()
    assert found(renamed("s/i", "s/i.sh"), {"s/i.sh": "\n".join(slow * 50)}) == []
    assert time.process_time() - start < 5
