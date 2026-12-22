"""The secret check's token shapes on whole repositories: every text file of the
projects in the merged-PR lists, tests and fixtures too, read as if a PR had
just added every line. Merged PRs seldom add anything shaped like a token, so
this is where a shape that also fits ordinary code would show.

    git clone --depth 1 https://github.com/<owner>/<name>.git ../repos/<owner>__<name>    # for each project
    python benchmark/secret_tokens.py --repos ../repos --out benchmark/results/<name>

Writes read-whole.csv, one row per line with a token the check would report,
for marking (the kind of token, never its text), and read-whole.json, how much
was read. Nothing in the clones is run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from bench import _write  # noqa: E402
from install_time import texts  # noqa: E402
from stratum_open.checks import patterns  # noqa: E402
from stratum_open.checks.common import is_test_path, looks_binary  # noqa: E402

COLUMNS = ["repo", "commit", "path", "line", "kind", "verdict", "note"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repos", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    rows: list[dict] = []
    read = {"files": 0, "test_files": 0, "lines": 0, "repos": {}}
    for repo, commit, name, text in texts(Path(args.repos), lambda path: "secret/token" in patterns.scope(path)):
        read["repos"][repo] = commit
        if looks_binary(text):
            continue
        lines = text.split("\n")
        read["files"] += 1
        read["test_files"] += is_test_path(name)
        read["lines"] += len(lines)
        for number, line in enumerate(lines, start=1):
            if kind := patterns._token_kind(line):
                rows.append({"repo": repo, "commit": commit[:12], "path": name, "line": number, "kind": kind, "verdict": "", "note": ""})
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    _write(out / "read-whole.csv", COLUMNS, rows)
    (out / "read-whole.json").write_text(json.dumps(read, indent=1) + "\n", encoding="utf-8")
    print(f"{len(read['repos'])} projects, {read['files']} files, {read['lines']} lines, {len(rows)} findings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
