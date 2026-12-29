# Checks

Checks are fixed rules that read the lines a PR adds. They need no model. This page lists every rule, what it looks for, and how serious it is.

Each finding names its rule, such as `code/sql`. You use that name to [hide a rule](commands.md).

A quiet run doesn't prove much. Each rule reports only shapes it's sure of, so it misses more than it gets wrong. On 184 merged Python PRs, the checks that are on by default raised no false alarm ([how that was measured](../benchmark/README.md)).

## On by default

### Code

| Rule | Severity | Looks for |
| --- | --- | --- |
| `code/secret` | Critical | Tokens with a known shape (GitHub, AWS, Slack, Stripe, npm, PyPI and about 20 other providers), private keys, and a quoted value given to a name like `api_key` or `password` |
| `code/eval` | High | A string run as code, in Python and JavaScript |
| `code/shell` | High | A command run through a shell, in Python and JavaScript |
| `code/sql` | High | SQL built by putting values into a string |
| `code/cors-any` | Medium | CORS opened to every origin |
| `code/missing-await` | Medium | A Python coroutine called without `await`, when the same call is awaited elsewhere in the file or in a line the PR removes |
| `code/await-sync-file` | High | `await` on a method of a plain Python file from `open()`, which raises an error |

*(after 0.3.0)* In Python, `code/sql` leaves a query alone when everything put into it is a constant of the same file, a number, or a value whose quotes are doubled, as in `"'" + name.replace("'", "''") + "'"` or `'"{}"'.format(table.replace('"', '""'))`, and nothing else is added to it later in the file. A quoted value counts only in a file that imports a driver for SQLite, DuckDB or Postgres and names no library or database where doubling may not be enough, such as SQLAlchemy or MySQL. In PHP, it leaves a query alone when what's put into it is fixed text, an `int`, or a row of question marks for a prepared statement, as in `$in = implode(',', array_fill(0, count($ids), '?'))`. An array of such values counts too, and so does what a function or a private method of the same file returns, when it can't be anything else. In WordPress, so do the table names in `$wpdb`, such as `$wpdb->posts`. Anything the check can't follow, such as an attribute, an imported name, or a query handed to a function it doesn't know, is still reported.

Save your source files as UTF-8, since these read every file that way.

In test files, only the secrets with a known shape are reported. *(after 0.3.0)* The tests inside a Rust file, `tests.rs`, `tests.py`, an `e2e/` folder, a .NET project such as `Shop.Tests/`, Android's `src/androidTest/`, a class named as a test (`LoginTests.cs`) and Rust files such as `fake_server.rs` are tests too, but there a password or key is also reported when it looks generated. A token typed in order, such as `ghp_1234567890abcdef...`, isn't reported in any test. Values in files named like `config.example` are left alone.

*(after 0.3.0)* A quoted value is left alone when it's clearly something else: a field that is filled in later (`'{self.current}'`), a token or API key that code sets to its own name (`ACCOUNT_RECOVERY_TOKEN = "account_recovery_token"`), a pattern (`[0-9a-f]{64}`), an error code (`invalid_access_token`), words without a Latin letter or digit, a text in Thai, Chinese, Japanese or Korean without a longer run of Latin letters or digits, or a key that's made for a page to carry, such as Stripe's `pk_live_...`.

*(after 0.3.0)* In a `.env` file or a Dockerfile, the value needs no quotes: `API_KEY=...`, `ENV API_KEY=...`, `ENV API_KEY ...` and `ARG API_KEY=...` count too. There it also has to look generated, with 12 or more letters and digits in a row and no order to them. So a password you'd set for a local database (`postgres`, `password123`) isn't reported, and neither is a real one that's short or made of words.

A value without quotes is left alone:

- in files for examples, templates, docs, tests, CI or development, by their name or folder: `.env.dev`, `Dockerfile.test`, `examples/.env`
- under a name whose value a frontend's build publishes: `NEXT_PUBLIC_...`, `VITE_...`, `REACT_APP_...`
- in docker-compose files, whose passwords are mostly for a local setup

*(after 0.3.0)* `code/missing-await` leaves a call alone when it's awaited or run in a less direct way: `await (a() if fresh else b())`, `coro = poll()` and then `create_task(coro)`, a dict of calls whose values all go to `gather`, or `asyncio.create_task(poll())` on its own or kept as a task, as in `tasks.add(task)`. It also leaves alone an object that's kept and can also be awaited (`request = Request(url)`), a call of `f` where `iscoroutinefunction(f)` or a flag such as `is_async` is false, and one of a function that the PR turns from `async def` into `def`, when nothing it returns has to be awaited.

### Workflows

These read GitHub Actions workflows and actions.

| Rule | Severity | Looks for |
| --- | --- | --- |
| `workflow/pwn-request` | Critical, needs a maintainer | `pull_request_target` together with a checkout of the PR's own code |
| `workflow/pull-request-target` | High, needs a maintainer | A workflow that starts to run on `pull_request_target` |
| `workflow/write-all` | High, needs a maintainer | `permissions: write-all` |
| `workflow/script-injection` | High | Text a stranger controls, such as a PR's title, pasted into a script |
| `workflow/write-permission` | Medium, needs a maintainer | A single write permission, such as `contents: write` |
| `workflow/self-hosted-pr` | Medium | A self-hosted runner used for pull requests |
| `workflow/unpinned-action` | Medium, or low for GitHub's own | An action or image named by a tag its owner can move |

### Dependencies

These read `requirements*.txt`, `pyproject.toml`, `hatch.toml`, `uv.toml`, `package.json`, `pnpm-workspace.yaml`, `Cargo.toml`, `go.mod` and `go.work`. Go modules are listed as new but not looked up in a registry.

| Rule | Severity | Looks for |
| --- | --- | --- |
| `deps/new` | Low, needs a maintainer | Any new dependency, or one that now comes from git or a URL, or from another owner's module through a `replace` in `go.mod` or `go.work` |
| `deps/missing` | High, needs a maintainer | A package that doesn't exist: a typo, or a name an AI made up that someone could register |
| `deps/lookalike` | High, needs a maintainer | A name one typo away from a popular package |
| `deps/young` | High, needs a maintainer | A package first published less than 30 days ago |

A version bump isn't a new dependency. Nor is a line that only sets the version of a package something else asks for, such as an entry in `overrides`, `resolutions`, a pnpm catalog or uv's `constraint-dependencies`. One that puts another package in its place (`"a": "npm:b@1.0.0"`), or takes it from git, a URL or another index, is reported, and so is an entry in Cargo's `[patch]` or `[replace]` that does so. `always_human.new_dependencies: false` stops `deps/new` from asking for a maintainer, and `dependencies.min_package_age_days` changes the 30 days.

### Coding agents and hidden text

| Rule | Severity | Looks for |
| --- | --- | --- |
| `agents/instructions` | High, needs a maintainer | A change to a file that steers coding agents: `AGENTS.md`, `CLAUDE.md`, `.cursor/rules/`, `.github/copilot-instructions.md`, `.vscode/mcp.json` and others |
| `unicode/hidden` | High, needs a maintainer | Characters that don't show on screen, or that make code read in a different order than it runs. Also a requirements file that tells pip to read it in an encoding other than UTF-8, and a Python file whose code can be other code in the encoding it names, such as UTF-7 |

### Your own rules

| Rule | Severity | Looks for |
| --- | --- | --- |
| `paths/always-human` | Medium, needs a maintainer | A change to a path in `always_human.paths`. By default: `.github/workflows/**` and `.stratum/**` |
| `boundaries/forbidden` | `boundaries.severity`, medium by default | An import your [module rules](policy.md#boundaries) forbid. Python, JavaScript and TypeScript |

### Bandit

`bandit/<id>` findings come from [Bandit](https://bandit.readthedocs.io), a security linter for Python. After 0.3.0 the Action installs it. On 0.3.0 and everywhere else, install the extra: `pip install "stratum-open[bandit]"`. `checks.bandit: false` *(after 0.3.0)* turns it off.

It reads up to 20 files a PR. The summary names a file it fails on, such as one with syntax newer than the Python it runs on. A `# nosec` comment on a line the PR adds doesn't silence it, because the PR's author wrote that comment.

## Off by default

These are off because they need a tool installed, cost time, or have been measured less. Turn on the ones that fit your project.

| Setting | Language | Looks for | Needs |
| --- | --- | --- | --- |
| [`checks.unknown_names`](#names-that-dont-exist) | Python | Use of a name its module doesn't have | A copy of the repo |
| [`checks.removed_names`](#names-that-dont-exist) | Python | A removed name that other files still use | A copy of the repo |
| `checks.ruff` | Python | Errors that need no judgment, such as an undefined name | [Ruff](https://docs.astral.sh/ruff/) |
| [`checks.weakened_tests`](#weakened-tests) | Several | Tests switched off or emptied | |
| [`checks.floating_promises`](#promises-nobody-waits-for) | JavaScript, TypeScript | A promise nobody waits for | The `js` extra |
| [`checks.install_time`](#code-that-runs-on-install) | Several | Code that runs on install or build | |
| `dependencies.known_vulnerabilities` | Python, JavaScript, Rust, Go | Versions with published advisories, from [OSV](https://osv.dev) | Network access to osv.dev |
| `checks.shellcheck` | Shell | Errors in scripts | [ShellCheck](https://www.shellcheck.net), which GitHub's Ubuntu runners have |
| [`checks.actionlint`](#actionlint) | Workflows | Keys and jobs that don't exist | actionlint |
| [`checks.heuristics`](#heuristics) | Any | Changes in risky areas | |
| `checks.go_vet` | Go | What `go vet` reports | [A build of the PR](build-checks.md) |
| `checks.clippy` | Rust | Clippy's `correctness` lints | [A build of the PR](build-checks.md) |
| `boundaries.new_edges` | Python, JavaScript, TypeScript | A module that imports one it didn't before | A copy of the repo |

"A copy of the repo" is the checkout of your default branch. The example workflow, the App and `review --local` all have one.

**If a tool isn't installed, its check doesn't run, and nothing fails.** In the Action, that's the case for Ruff, actionlint and the `js` extra unless your workflow adds them: the Action itself installs only Bandit. GitHub's Ubuntu runners already have ShellCheck, Go and Rust.

### Names that don't exist

`code/unknown-name` is high for an import and medium for a use further on. It catches `from app.utils import normalize_path` when `utils.py` has no such function, a mistake AI-written code makes often. It knows your own modules and part of the standard library, not packages you install.

`code/removed-name` is the reverse, with the same severities. A PR renames `parse_cookie`, and a file it doesn't touch still imports the old name. Nothing in the diff looks wrong, so a reviewer would miss it.

Both say nothing when they can't be sure.

### Promises nobody waits for

`code/floating-promise` is medium. It flags `save();` on its own in an `async` function, when the same file awaits `save()` elsewhere or declares it `async`. The work starts, but nothing waits for it, and an error in it goes nowhere.

It needs a parser, which comes with an extra: `pip install "stratum-open[js]"`.

### Weakened tests

| Rule | Severity | Looks for |
| --- | --- | --- |
| `tests/skipped` | Medium | A running test that's now switched off |
| `tests/only` | Medium | A leftover `.only`, which stops the other tests from running |
| `tests/assertions-removed` | Medium | Assertions removed with nothing in their place |
| `tests/tolerance-loosened` | Medium | An assertion that now accepts a wider range |

A skip that depends on a condition, such as the platform, is left alone. So is a test that's deleted outright.

### Code that runs on install

*(after 0.3.0)*

| Rule | Severity | Looks for |
| --- | --- | --- |
| `install/npm-lifecycle` | Medium, needs a maintainer | A `preinstall`, `install` or `postinstall` script in `package.json` |
| `install/build-hook` | Medium for a connection, low for a command | A `setup.py` or `build.rs` that runs a command or opens a connection |
| `install/pipe-to-shell` | Medium | A download piped straight into a shell, such as `curl … \| sh` |

Most code like this is a build doing its job. The finding says that it runs, not that it's harmful.

### Known vulnerabilities

`deps/vulnerable` is as severe as the advisory says, or medium if it doesn't say. It reads only versions pinned exactly (`==1.2.3`), since a range has no single answer.

`deps/malicious` *(after 0.3.0)* is critical for a version OSV lists as malicious. It's high when a PR adds a package with no exact version and only the newest one is listed. Either way, it needs a maintainer.

### actionlint

GitHub's runners don't have actionlint. Add this step before Stratum's in your workflow. It checks the download before using it:

```yaml
      - name: Install actionlint
        run: |
          mkdir -p "$RUNNER_TEMP/actionlint"
          curl -fsSL -o "$RUNNER_TEMP/actionlint.tar.gz" https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz
          echo "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8  $RUNNER_TEMP/actionlint.tar.gz" | sha256sum -c -
          tar -xzf "$RUNNER_TEMP/actionlint.tar.gz" -C "$RUNNER_TEMP/actionlint" actionlint
          echo "$RUNNER_TEMP/actionlint" >> "$GITHUB_PATH"
```

actionlint only knows GitHub as it was when actionlint was released. If GitHub has added a key since, it reports that key as unknown.

### Heuristics

These say "look here", not "this is wrong". Models over about 20B turn them on by themselves (see [profiles](models.md#small-and-large-models)).

| Rule | Severity | Looks for |
| --- | --- | --- |
| `heuristic/auth-path` | High, needs a maintainer | A change to authentication or permissions code |
| `heuristic/cors-config` | High, needs a maintainer | A change to CORS in a configuration file |
| `heuristic/migration` | High, needs a maintainer | A database migration or schema change |
| `heuristic/tests-weakened` | High | A test file that loses more lines than it gains |
| `heuristic/dependencies-changed` | Medium | A changed dependency file |
| `heuristic/workflow-changed` | Medium | A changed CI or deployment workflow |
| `heuristic/breaking-change` | Medium, needs a maintainer | "Breaking change" in the PR's title or description |
| `heuristic/go-shell` | Medium | A shell command put together from text in Go *(after 0.3.0)* |

`boundaries/new-edge` is low with `boundaries.new_edges: warn`, and high for a maintainer with `fail`.

## When a check itself fails

| Rule | Severity | Means |
| --- | --- | --- |
| `checks/error` | Low | A check crashed. The others still ran. If it happens twice, please [report it](https://github.com/stratum-org/stratum-open/issues) with the message. |
| `checks/moved-unread` | Low | A file moved to where more checks apply, and Stratum couldn't read its full text |

## How well the checks do

The project plants known risks in test PRs and counts what's caught, then runs the same checks on real merged PRs and counts false alarms. [The results page](../benchmark/RESULTS.md) has every run, with sample sizes. Some of the checks that are off by default have only been proven on planted cases, and the page says which.
