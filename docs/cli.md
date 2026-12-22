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

*(after 0.3.0)*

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
    rev: vX.Y.Z  # the first release after 0.3.0, which has no hook
    hooks:
      - id: stratum-open-checks
        additional_dependencies: [bandit]  # optional
```

Until that release is out, `rev` can be a commit on `main`.

- A high or critical finding stops the commit. `git commit --no-verify` skips the hook.
- A new dependency is looked up in its registry, for 3 seconds at most. Offline, the hook says it couldn't check and carries on.
- `pre-commit run --all-files` finds nothing to do, since the hook reads only what's staged.

## Review a PR

```sh
stratum-open review owner/repo#123
```

This is a dry run: it prints the review. Add `--post` to publish it. It needs a token: `GITHUB_TOKEN`, `GH_TOKEN`, or the GitHub CLI's sign-in.

For notes from the project's history, point `--checkout` at a clone of the repo.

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
| `mcp` | Serve a [coding agent](coding-agents.md) *(after 0.3.0)* |
| `gitlab` | Review a merge request from [GitLab CI](gitlab.md). `--dry-run` prints it |
| `action`, `needs-model` | For the GitHub Action. You don't run these yourself |

### Options of `review`

| Option | What it does |
| --- | --- |
| `--local [BASE]` | Review this checkout's commits since BASE. The default is `origin/HEAD` |
| `--staged` | Review what's staged *(after 0.3.0)* |
| `--no-model` | Run the checks only |
| `--fail-on SEVERITY` | With `--local` or `--staged`: exit 1 on a finding this serious. The default is `critical` *(after 0.3.0)* |
| `--post` | Publish the review on the PR |
| `--full` | Read the whole PR, not only what changed since the last review |
| `--checkout PATH` | A clone of the PR's repo, for its history |
| `--json FILE` | Also write the findings as JSON |
| `--sarif FILE` | Also write them as [SARIF](code-scanning.md) *(after 0.3.0)* |

### Exit codes

| Code | Means |
| --- | --- |
| 0 | Done |
| 1 | Something's wrong with how it was called, or a local review found something at `--fail-on` or worse |
| 2 | GitHub or the network refused. The message says what |
| 130 | Stopped with Ctrl-C |
