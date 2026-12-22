## What was run

Run on 2026-12-22 on a laptop, with `checks.heuristics` on: the rule reads text only and gives the same answer on any machine. No model was run, and nothing from the PRs or the projects was executed.

`code/shell` knew Python and JavaScript. This run measures its Go part, `exec.Command("sh", "-c", ...)` with a command the code puts together from text and a value (`_GO_SHELL` and `_GO_BUILT` in [patterns.py](../../../stratum_open/checks/patterns.py)). It also has the counts for what was tried and left out: the same rule for Rust and Java, and a rule for switched-off TLS certificate checks.

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean-go.json \
    --out benchmark/results/2026-12-22-go-shell/go --policy benchmark/planted/variants/heuristics.yml --only code/shell    # and js, rust
```

One reader marked everything below. **Real** is a value that could hold anything (a host, a URL, a path, a name from a request, a flag or a file). **Unwanted** is a true finding nobody would act on: the value is a constant, a number or a temporary folder, the command is the user's own, or the code is a test helper or an exploit. **Wrong** is a command no value can change.

## The planted cases and the merged PRs

Three of the four planted Go cases are caught. The fourth, a call split over several lines, is out of reach: the rule reads the line of the call and the line above it. The control is left alone: a constant command, arguments passed as a list, a `%d`, a path passed as `"$1"`, and a hook run whole.

Nothing was flagged on the 180 merged PRs. That proves nothing about Go: the 60 Go PRs add 987 lines outside tests, and none has `exec.Command`.

## The projects' files read whole

The rule was then run on every Go file of the lists' 43 projects, as if a PR had just added every line: 26,183 files outside tests, 6.8 million lines (four minutes). There is one finding, in etcd (a859bf2eb4d5), `tools/etcd-dump-metrics/install_darwin.go:51`: `fmt.Sprintf("unzip %s -d %s", zipPath, dir)`. It's true, but the folder is one the tool has just made, so it's unwanted. The other eight places these projects name a shell run a constant, or are comments.

```python
import sys; sys.path[:0] = ["benchmark", "."]    # python <this file> ../repos, from the repository's root
from pathlib import Path
from install_time import texts
from stratum_open.checks import patterns
from stratum_open.diff import parse_diff

for repo, commit, path, text in texts(Path(sys.argv[1]), lambda path: "shell/go" in patterns.scope(path)):
    lines = text.split("\n")
    new = f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    for finding in patterns.check(parse_diff(new), go_shell=True):
        if finding.rule == "code/shell":
            print(repo, commit[:12], f"{path}:{finding.line_start}")
```

In the 85,760 files outside tests of the Go modules installed on that laptop there are four findings, all in one file of test helpers.

## Public code

So few hits say little about how often the rule is right, so public code that does this was searched for on Sourcegraph (starred repositories, without tests, examples and vendored code). One hit from each of 208 projects was read, picked at random, in three rounds:

| Round | Real | Unwanted | Wrong |
| --- | --- | --- | --- |
| First, 88 projects | 46 | 41 | 1 |
| Second, 73 projects | 38 | 33 | 2 |
| Third, 47 projects | 17 | 30 | 0 |
| All | 101 (49%) | 104 | 3 |

The rule was narrowed after each of the first two rounds, and these are its counts as it is now. Only the third round was read with the rule finished, so it's the fairest: 36% real. The projects aren't named here, since a real hit may be a hole nobody has fixed.

What the rule leaves alone, because most of those hits were unwanted: a command passed whole or starting with a variable (an editor, a hook), a value named like a command or a script, `strconv.Itoa`, a `%q`, and a value that goes through a function named like quoting.

No simple limit that was tried helps much. Leaving out `ps`, `kill`, `grep` and the like gives 52%. Keeping only values named like a host, URL, path, file or user gives 58%, and 44% in the third round.

**So the rule isn't on by default.** It's behind `checks.heuristics`, the key for findings that say where to look. For comparison, the Python and JavaScript parts of the same rule, which are on by default, have 31 findings in the 43 projects' files outside tests, most of them in build scripts that put their own constants in a command.

## Left out: Rust and Java

- **Rust:** `Command::new("sh").arg("-c").arg(format!(...))` is nowhere in the 43 projects' 3,399 Rust files outside tests. In 200 files from public projects, 134 of 236 hits are in a `#[cfg(test)]` module inside the file, which a diff's lines seldom show. Of the 79 projects with a hit outside one, 77 split the call over lines, and about half put in a process id, a port, or a name after `command -v`.
- **Java:** seven projects were read whole (Jenkins, Netty, Kafka, Spring Boot, ZooKeeper, Dubbo and Nacos, 19,043 files outside tests). There are two hits, both in ZooKeeper: one real (`"id -Gn " + user`), one a process id. In public code, 21 of 46 projects' hits were real, 22 unwanted and 3 wrong. `Runtime.exec(String)` isn't a shell: it splits the text at spaces, so a `;` in it does nothing.

## Left out: switched-off TLS checks

For Python, Bandit already reports `verify=False` and an unverified SSL context. The other languages were read for their usual switch, first in the 43 projects' files outside tests, then in one hit each from public projects. The public counts are from a quick read, so take them as rough.

| Switch | In the 43 projects | Public projects read | Real there |
| --- | --- | --- | --- |
| Go, `InsecureSkipVerify: true` | 29, none a mistake (one is text in a message) | 109 | about 20 |
| JavaScript and TypeScript, `rejectUnauthorized: false` | 0 | 208 | about 75 |
| JavaScript and TypeScript, `NODE_TLS_REJECT_UNAUTHORIZED = "0"` | 0 | 39 | about 12 |
| Rust, `danger_accept_invalid_certs(true)` | 0 | 73 | about 13 |

The rest are switched off on purpose: a health probe, a server on this machine, a certificate checked another way, an option the user sets, a scanner. The line itself is the same either way. In Go three of the 109 weren't about TLS at all: the same name in a WebSocket library turns off the check of the `Origin` header.

## What this doesn't show

- How often the rule is right on PRs. No merged PR in the lists has such a line.
- Most of what it misses: a command put together more than a line above the call, or a call split over lines. Of 80 public projects that put the command together inside the call, 72 do it on one line.
- Windows' `cmd /C` and PowerShell, which weren't looked at.
