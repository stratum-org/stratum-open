# Command line

```sh
pip install stratum-open
```

It needs Python 3.11 or newer.

## Check your own changes

```sh
stratum-open review --local main
```

This compares your branch with `main` and prints what it finds. It reviews what you've **committed**, as a PR would show it. Without a base, it compares with the remote's default branch.

By default it asks a model, at `http://localhost:11434/v1` unless your policy names another. That's where [Ollama](https://ollama.com) listens. To run only the checks:

```sh
stratum-open review --local main --no-model
```

Here's what a finding looks like:

```text
app/users.py:5  HIGH security  SQL built from strings  [code/sql]
    This SQL is put together with string formatting, so a value containing a quote can change what the query does (SQL injection).
    Fix: Use the database driver's placeholders and pass the values separately, for example `cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))`.
```

It uses the policy file as it is on the base branch, so a change to your policy counts only once it's merged there.

### Before each commit

`--staged` checks what's staged, one line per finding:

```console
$ stratum-open review --staged --no-model --fail-on high
requirements.txt:2: high deps/missing `reqeusts` isn't on PyPI
app/users.py:5: high code/sql SQL built from strings
```

To run that on every commit, add the hook to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/stratum-org/stratum-open
    rev: v0.4.1
    hooks:
      - id: stratum-open-checks
        additional_dependencies: [bandit]  # optional
```

- A high or critical finding stops the commit. `git commit --no-verify` skips the hook.
- A new dependency is looked up in its registry, for 3 seconds at most. Offline, the hook says it couldn't check and carries on.
- `pre-commit run --all-files` finds nothing to do, since the hook reads only what's staged.

### Add what other linters found

`--read-sarif` adds another tool's findings to Stratum's. It reads SARIF, a format most linters can write. Run the linter first, from the repo's top folder:

```sh
ruff check --output-format sarif > ruff.sarif
hadolint --format sarif Dockerfile > hadolint.sarif
stratum-open review --local main --read-sarif ruff.sarif --read-sarif hadolint.sarif
```

You get what they found on the lines you add, under the tool's name:

```text
app/load.py:6  MEDIUM maintainability  ruff: `Do not use mutable data structures for parameter defaults`  [sarif/ruff/B006]
```

- A linter's `error` or `warning` is medium and its `note` is low. They count for `--fail-on`, and go in the `--json` and `--sarif` files.
- When Stratum finds the same kind of problem on the same line, you see the more serious of the two, or Stratum's if they're equal. What several linters found on one line is all shown. The same problem on several identical lines of a file is shown once.
- A line for each file says how many findings it had and what was left out, such as those a comment suppressed.
- A file that's missing, empty or broken stops the review and exits 1, so a linter that crashed doesn't pass for a clean run.
- The line numbers have to match, so lint what you've committed (or staged, with `--staged`).
- The model never sees these findings.

With `checks.go_vet` or `checks.clippy` on, write the files outside the repo. Those two don't run while it has files that aren't committed.

## Review a PR

```sh
stratum-open review owner/repo#123
```

This is a dry run: it prints the review. Add `--post` to publish it. It needs a token: `GITHUB_TOKEN`, `GH_TOKEN`, or the GitHub CLI's sign-in.

For notes from the project's history, point `--checkout` at a clone of the repo.

### Try it on a PR that's already closed

*(after 0.4.1)* The same command prints a review of a merged or closed PR, so you can compare it with what your reviewers found. `--post` skips a PR that isn't open.

- **It reads the PR's last commit.** A problem that was fixed before the merge isn't there to find.
- **CI and the project's history count as they are today.**
- **With `--checkout` on a merged PR, check out the commit before the merge first.** Checks that compare the PR with your repo, such as `checks.removed_names`, find nothing once the change is in it.

## Every command

| Command | What it does |
| --- | --- |
| `review` | Review a PR, your branch (`--local`) or what's staged (`--staged`) |
| `replay owner/repo` | [Show the labels](try-it.md) your closed PRs would have got |
| `triage owner/repo` | Print the [queue](triage.md#the-triage-queue) of open PRs. `--post` updates the issue |
| `record <login or email>` | Print a [track record](project-history.md#track-records) from a local clone (`--repo`, and `--ref` for its default branch) |
| `policy check [file]` | Check a policy file. Exits 1 if it can't be used |
| `data export`, `data delete`, `data purge` | See or delete [what the App stored](github-app.md#see-or-delete-whats-stored) |
| `serve` | Run the [GitHub App](github-app.md) (`--host`, `--port`) |
| `mcp` | Serve a [coding agent](coding-agents.md) |
| `gitlab` | Review a merge request from [GitLab CI](gitlab.md). `--dry-run` prints it |
| `action`, `needs-model` | For the GitHub Action. You don't run these yourself |

### Options of `review`

| Option | What it does |
| --- | --- |
| `--local [BASE]` | Review this checkout's commits since BASE. The default is `origin/HEAD` |
| `--staged` | Review what's staged |
| `--no-model` | Run the checks only |
| `--fail-on SEVERITY` | With `--local` or `--staged`: exit 1 on a finding this serious. The default is `critical` |
| `--post` | Publish the review on the PR |
| `--full` | Read the whole PR, not only what changed since the last review |
| `--checkout PATH` | A clone of the PR's repo, for its history |
| `--json FILE` | Also write the findings as JSON |
| `--sarif FILE` | Also write them as [SARIF](code-scanning.md) |
| `--read-sarif FILE` | With `--local` or `--staged`: add [what another linter found](#add-what-other-linters-found). Repeat it for more files |

### Exit codes

| Code | Means |
| --- | --- |
| 0 | Done |
| 1 | Something's wrong with how it was called, or a local review found something at `--fail-on` or worse |
| 2 | GitHub or the network refused. The message says what |
| 130 | Stopped with Ctrl-C |
| 141 | The program it was piped to stopped reading, as `head` does |
