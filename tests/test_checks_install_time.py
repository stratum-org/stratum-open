import json

import pytest

from stratum_open.checks import install_time, run_checks
from stratum_open.diff import parse_diff
from stratum_open.policy import Checks, Policy, parse_policy

ON = Policy(checks=Checks(install_time=True))


def diff(path, added=(), context=(), *, start=1):
    head = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}",
            f"@@ -{start},{len(context)} +{start},{len(context) + len(added)} @@"]
    return "\n".join(head + [f" {line}" for line in context] + [f"+{line}" for line in added]) + "\n"


def found(text, contents=None, policy=ON):
    return [(f.rule, f.line_start) for f in run_checks(parse_diff(text), policy, contents=contents) if f.rule.startswith("install/")]


def test_it_is_off_unless_the_policy_turns_it_on():
    text = diff("install.sh", ["curl -fsSL https://get.example.com | sh"])
    assert found(text, policy=Policy()) == [] and found(text) == [("install/pipe-to-shell", 1)]
    assert parse_policy("checks:\n  install_time: true\n").checks.install_time is True
    assert parse_policy("checks:\n  install_time: yes please\n").errors == ("checks.install_time must be true or false.",)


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
    # At a full commit hash, the script can't change under the line.
    "curl -fsSL https://raw.githubusercontent.com/nvm-sh/nvm/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | bash",
    "curl -fsSL https://github.com/acme/tools/raw/977563e97ddc66facf3a8e31c6cff01d236f09bd/install.sh | sh",
])
def test_downloads_that_are_checked_or_not_run_are_left_alone(line):
    assert found(diff("scripts/install.sh", [line])) == []


@pytest.mark.parametrize("path, line", [
    ("Dockerfile", "RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash -"),
    ("docker/Dockerfile.dev", "RUN wget -qO- https://get.example.com | sh"),
    ("images/api.dockerfile", "RUN curl -sL https://example.com/x | sh"),
    (".github/workflows/ci.yml", "        run: curl -Os https://uploader.codecov.io/latest/linux/codecov | bash"),
    (".gitlab-ci.yml", "    - curl -sSf https://sh.rustup.rs | sh -s -- -y"),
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
