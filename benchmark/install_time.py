"""The install-time rules (`checks.install_time`) on whole files: every
script, Dockerfile, workflow, action.yml, package.json, setup.py and build.rs of the
projects in the merged-PR lists, read as if a PR had just added every line.
Merged PRs seldom add such code, so this is where the rules have something
to say.

    python benchmark/install_time.py clone --repos ../install-repos
    python benchmark/install_time.py whole --repos ../install-repos --out benchmark/results/<name>

`clone` makes a shallow clone of each project with only those files checked
out. `whole` writes read-whole.csv, one row per finding with the project's
commit, for marking, and read-whole.json, how much was read. Nothing in the
clones is run.
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from stratum_open.checks import install_time  # noqa: E402
from stratum_open.diff import parse_diff  # noqa: E402

LISTS = ("clean.json", "clean-js.json", "clean-go.json", "clean-rust.json", "clean-shell.json", "clean-infra.json")
# Git's sparse patterns for what the rules read (install_time.scope decides, file by file).
SPARSE = ("package.json", "setup.py", "build.rs", "*.sh", "*.bash", "*.zsh", "*.ksh", "*.ps1",
          "Dockerfile", "Dockerfile.*", "*.dockerfile", "Containerfile", ".gitlab-ci.yml", "/.github/workflows/*", "action.yml", "action.yaml")
COLUMNS = ["repo", "commit", "path", "line", "rule", "title", "text", "verdict", "note"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    clone = sub.add_parser("clone")
    clone.add_argument("--repos", required=True)
    clone.add_argument("--pause", type=float, default=2.0, help="seconds between network calls")
    whole = sub.add_parser("whole")
    whole.add_argument("--repos", required=True)
    whole.add_argument("--out", required=True)
    args = parser.parse_args()
    return _clone(Path(args.repos), args.pause) if args.command == "clone" else _whole(Path(args.repos), Path(args.out))


def _projects() -> list[str]:
    return sorted({pr["repo"] for name in LISTS for pr in json.loads((HERE / "planted" / name).read_text(encoding="utf-8"))})


def _clone(repos: Path, pause: float) -> int:
    repos.mkdir(parents=True, exist_ok=True)
    for repo in _projects():
        folder = repos / repo.replace("/", "__")
        if (folder / ".git").exists():
            continue
        time.sleep(pause)
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout",
                        f"https://github.com/{repo}.git", str(folder)], check=True)
        subprocess.run(["git", "-C", str(folder), "sparse-checkout", "set", "--no-cone", *SPARSE], check=True)
        time.sleep(pause)
        subprocess.run(["git", "-C", str(folder), "-c", "core.longpaths=true", "checkout", "-q"], check=True)
        print(repo, flush=True)
    return 0


def texts(repos: Path, wanted: Callable[[str], object]) -> Iterator[tuple[str, str, str, str]]:
    """The project, its commit, the path and the text of each text file in the clones whose path is `wanted`.
    A project with no clone is an error, so none is left out without a word."""
    for repo in _projects():
        folder = repos / repo.replace("/", "__")
        commit = subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        for path in sorted(p for p in folder.rglob("*") if p.is_file() and ".git" not in p.relative_to(folder).parts):
            name = path.relative_to(folder).as_posix()
            if not wanted(name):
                continue
            try:
                yield repo, commit, name, path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue


def _whole(repos: Path, out: Path) -> int:
    rows: list[dict] = []
    read = {"files": 0, "lines": 0, "by_rule": {"npm-lifecycle": [0, 0], "build-hook": [0, 0], "pipe-to-shell": [0, 0]}, "repos": {}}
    for repo, commit, name, text in texts(repos, install_time.scope):
        read["repos"][repo] = commit
        lines = text.rstrip("\n").split("\n")
        diff = (f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,{len(lines)} @@\n"
                + "".join(f"+{line}\n" for line in lines))
        read["files"] += 1
        read["lines"] += len(lines)
        for rule in install_time.scope(name):
            read["by_rule"][rule][0] += 1
            read["by_rule"][rule][1] += len(lines)
        for finding in install_time.check(parse_diff(diff), {name: text}):
            rows.append({"repo": repo, "commit": commit[:12], "path": name, "line": finding.line_start, "rule": finding.rule,
                         "title": finding.title, "text": lines[finding.line_start - 1].strip()[:300], "verdict": "", "note": ""})
    out.mkdir(parents=True, exist_ok=True)
    with (out / "read-whole.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    (out / "read-whole.json").write_text(json.dumps(read, indent=1) + "\n", encoding="utf-8")
    print(f"{len(read['repos'])} projects, {read['files']} files, {read['lines']} lines, {len(rows)} findings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
