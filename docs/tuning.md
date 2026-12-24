# Tune it

## Too many comments

Try these in order. The first ones lose you the least.

**1. Turn on quiet mode.** `review.quiet: true` hides the model's comments that don't name a problem, such as "missing docstring" or "potential issue". It shows at most five of the model's findings and folds the rest. The checks' findings aren't touched. A guess about security is kept, since missing one costs more.

**2. Raise the bar for the model.** `review.min_severity: high` shows only what the model calls high or critical.

**3. Stop sending files it's no use on.** Add them to `review.ignore_paths`. Setting this key *replaces* the default list, so start from [the default one](policy.md#what-the-model-reads):

```yaml
review:
  ignore_paths:
    - "**/*.lock"
    - "**/package-lock.json"
    - "**/pnpm-lock.yaml"
    - "**/go.sum"
    - "**/*.min.js"
    - "**/*.min.css"
    - "**/*.map"
    - "**/*.svg"
    - "**/*.snap"
    - "**/vendor/**"
    - "**/node_modules/**"
    - "**/dist/**"
    - ".github/**"
    - "migrations/**"      # yours
```

If your project commits what its build makes, add that folder too. Output in `build/` and `coverage/` is left out of the one-file-at-a-time passes only when the file shows that a tool wrote it, and some compilers leave no sign.

**4. Have the model check itself.** `review.verify` makes one short extra call per finding, asking whether it's real. Use `strict` for models up to about 8B and `lenient` for ones around 14B. `gpt-oss` gets `strict` by itself. The wrong one for your model can throw away good findings too.

**5. Let it learn from you.** [See below](#teach-it-what-you-reject).

## One rule is wrong for your project

| To hide it | Do this |
| --- | --- |
| On one PR | Comment `/stratum ignore code/cors-any` |
| Everywhere, with the GitHub App | Comment `/stratum mute code/cors-any` |
| Everywhere, with the Action | Turn on `review.learn_from_history`, and reject it when it comes up |
| By a setting | Some checks have one: see [Checks](checks.md). `always_human.new_dependencies: false` stops new dependencies from needing a maintainer |

## Teach it what you reject

```yaml
review:
  learn_from_history: true
```

Before each review, Stratum looks at how people with write access reacted to its latest comments in your repo. A 👎 or a `/stratum ignore` counts against a comment, and a 👍 counts for it.

- **A rule is hidden** once it has 5 votes or more and at least 60% are against it. This includes the checks' rules, **whatever their severity**. If you keep voting down `code/secret`, you'll stop seeing secrets.
- **One of the model's findings is hidden** when it's the same kind of problem on the same code as one you voted down.

The summary always says what was hidden and where you rejected it.

Two things to know:

- GitHub doesn't announce reactions, so a 👎 takes effect on the next push.
- Only the latest 100 comments of each kind are read, so on a busy repo an old vote stops counting. `review.learn_lookback` raises that, up to 500.

The [GitHub App](github-app.md) does this without the setting, and stores the votes.

## Too few bugs found

**Use a better model.** Nothing else makes as much difference. [Models](models.md) has the numbers.

**Tell it your rules.** The model doesn't know your project's conventions unless you write them down:

```yaml
review:
  rules:
    - "Every database query goes through app/db.py."
    - "A public function that can fail returns a Result; it never raises."
```

Write rules someone could check by reading a diff. "Write clean code" gives the model nothing to look for.

**Point it at rules you already have.** [See below](#use-the-rules-youve-already-written).

**Give it more to look at.** `review.context_lines: 10` shows the code around each change, and `review.logic_pass: true` adds a second look for logic errors. They work best together. Reviews take about three times as long.

**Turn on more checks.** [Several are off by default](checks.md#off-by-default). For Python, `checks.unknown_names` finds real errors with no model and nothing to install. So does `checks.ruff`, where [Ruff is installed](checks.md#off-by-default).

## Use the rules you've already written

*(after 0.3.0)* If your project has an `AGENTS.md`, `CONTRIBUTING.md` or similar, the model can judge PRs by it:

```yaml
review:
  instruction_files: [AGENTS.md]

always_human:
  paths: [".github/workflows/**", ".stratum/**", AGENTS.md]   # the defaults, and this file
```

The second part matters because a merged edit to that file changes every later review.

- **They're read from your default branch**, never from the PR.
- **They share 4,000 characters**, in the order you list them, and the rest is cut. List up to 5 files, the most important first.
- **They take room from the diff.** With a model on the runner, that's about 30% of it, so more of a big PR can go unread. For a few rules, `review.rules` costs less.
- **An import isn't followed.** If your `CLAUDE.md` only says `@AGENTS.md`, list `AGENTS.md`.
- **`review.verify` doesn't see them**, so it can drop a finding that only breaks one of your rules. The same goes for `review.rules`.

The summary says which files were used, and whether one was cut or missing. How much this improves reviews hasn't been measured.

## Reviews take too long

- Turn off the two settings above, if your model has them. [A faster review](models.md#a-faster-review) shows what you lose.
- Post the checks' findings first with [`review.early_checks`](github-action.md#get-the-checks-findings-first).
- Run the model on a machine with a GPU.

## Don't review some PRs

```yaml
review:
  skip_bots: true                  # Dependabot, Renovate and other bots
  skip_labels: [wip]
  skip_branches: ["release/**"]    # your own branches; forks are still reviewed
  skip_authors: [some-login]
```

Drafts are skipped by default. `/stratum review` works on any of these PRs anyway.

Before you skip bots, consider that a dependency update is exactly where the dependency checks help.
