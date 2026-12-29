# Small-model benchmark

Can a 7–14B open model running on a maintainer's own hardware review PRs well
enough to help? This folder holds the script that measures it and the results.

## Method

1. Take real merged PRs ([prs.json](prs.json)). Merged PRs passed their
   maintainers' review, so most findings on them should be wrong, and a model
   that flags little on them is doing its job.
2. Review each one with every model under test, with the same prompt, policy
   defaults and context window. Only the model's findings are counted: the
   checks that need no model are the same whatever the model.
3. Maintainers mark each finding in `findings.csv` as `right`, `wrong` or
   `unsure`.
4. `bench.py score` then reports, per model: findings marked right and wrong,
   failed calls, and the median time per PR.

```sh
python benchmark/bench.py run --prs benchmark/prs.json --out benchmark/results/<name> \
    --model qwen2.5-coder:7b@http://localhost:11434/v1 \
    --model qwen2.5-coder:14b@http://localhost:11434/v1
python benchmark/bench.py score benchmark/results/<name>
```

To measure on GitHub's free runners (4 CPUs, no GPU), the machine the Action
reviews on, start the **Benchmark** workflow from the Actions tab. Its results
come back as an artifact.

A hosted model can be compared the same way: pass its OpenAI-compatible
endpoint, with the key in `STRATUM_MODEL_API_KEY`.

## Planted bugs

Marking findings on merged PRs needs a maintainer for every row, so
[planted.py](planted.py) also measures against an answer known in advance.

- **The model's review.** [bugs.json](planted/bugs.json) is 40 real merged PRs from 12 Python projects, each with one bug planted on a line it adds: a
  flipped comparison, a negated condition, `and` for `or`, an inverted return,
  a dropped `await`, an off-by-one. Each case says what the bug breaks. Each
  model reviews them as the Action does (the `small` profile, an 8,192-token
  window). A finding within 3 lines of the bug is near it; each finding is
  then read and marked: whether it describes the bug (`found`), and whether
  each other finding is a real problem, with the reason in its `note`. A run
  reviews 36 of the 40. One was found not to be a bug (see its `invalid`), and
  encode/httpx has turned its pull requests off, so GitHub no longer gives its
  other three. Each command leaves httpx's PRs out and names them. Earlier
  results are out of 39. Start the **Planted-bug benchmark** workflow to run it on
  GitHub's free runners, one job per model and shard.
- **The checks that need no model.** [risks.yml](planted/risks.yml) is 184
  planted risks (secrets, code that runs input, a dropped promise, a weakened test, workflow holes, typosquatted
  and made-up packages, versions with known advisories, coding-agent files,
  hidden Unicode), after real incidents where there was one, an error for
  each rule of the Ruff check, and 57 controls a rule must leave alone.
  [clean.json](planted/clean.json) is 184 merged PRs as they are, where every
  finding is a possible false alarm. A run now reads 177 of them, without
  httpx's seven. `--policy` takes a policy file, for a
  rule that is off by default: the seven known-advisory cases, two of them
  versions listed as malicious, are missed without
  [known-vulnerabilities.yml](planted/variants/known-vulnerabilities.yml),
  and the four Go shell cases without [heuristics.yml](planted/variants/heuristics.yml).
  [whole_files.py](whole_files.py) runs the Ruff check's rules, and the ones
  left out of it, on every line of those PRs' Python files, since on the
  added lines alone they find next to nothing to judge.
  Those PRs are from Python projects. [corpus.py](corpus.py) picks 233 more from
  JavaScript and TypeScript, Go and Rust projects (`clean-js.json`,
  `clean-go.json`, `clean-rust.json`) and from PRs that change workflows or
  dependency manifests (`clean-infra.json`), and sums up a run on them.
  `--policy` takes a policy file, for a rule that is off by default: the two
  dropped-promise cases are missed without
  [floating-promises.yml](planted/variants/floating-promises.yml) and the
  `js` extra.
- **The floating-promise check.** [floating_promises.py](floating_promises.py)
  drops every `await` the PRs in `clean-js.json` add, one at a time, and asks
  whether the check flags the line. It also runs the check on those PRs as
  merged, and on merged code as if every line were new: the files the PRs
  touch, and the 18 repositories pinned in
  [repos-js.json](planted/repos-js.json), six of them kept back until the
  rule was settled. Each finding is then read and marked.

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean.json \
    --out benchmark/results/<name> [--policy benchmark/planted/variants/known-vulnerabilities.yml]
python benchmark/planted.py run --bugs benchmark/planted/bugs.json --out benchmark/results/<name>/raw/7b \
    --model qwen2.5-coder:7b@http://localhost:11434/v1
python benchmark/planted.py score benchmark/results/<name>   # after marking the verdict columns
```

**Weakened tests.** The check for tests a PR weakens is off unless `checks.weakened_tests` is on, and
[weakened_tests.py](weakened_tests.py) measures it alone:
- **Planted.** risks.yml also holds its cases and its controls (a rewritten assertion, a skip a platform decides, a renamed test), which the check must leave alone. Each is the PR's diff, not a set of new files, because the rules read what a PR removes. `planted.py checks` counts them as missed without `--policy benchmark/planted/variants/weakened-tests.yml`.
- **Merged PRs.** Every list above, and two more that [corpus.py](corpus.py) picks from the same JavaScript, Go and Rust projects: `clean-tests.json`, PRs that remove a line from a test file, and `clean-flaky.json`, PRs whose title is about a flaky test or about skipping one.
- **Marking.** Each finding is right or wrong, and a right one is either plainly fine (the PR says it, or it follows from what the PR says it does) or worth pointing out.

```sh
python benchmark/weakened_tests.py run --out benchmark/results/<name>
python benchmark/weakened_tests.py score benchmark/results/<name>   # after marking checks.csv and markers.csv
```

**A check that reads the repository.** The unknown-names check (off by default) needs each project's files, not only
a PR's diff. [unknown_names.py](unknown_names.py) clones the projects of clean.json, and `checks --repos` then reads each
merged PR against its project as it was just before the PR merged. Merged PRs add few imports, so `source` reads every
line of each project as if a PR had just added it, and counts how many names the check could decide. Its 19 planted
cases and 19 controls are in risks.yml, each with the `repo` files its PR imports from.

```sh
python benchmark/unknown_names.py clone --repos ../repos
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean.json \
    --out benchmark/results/<name> --policy benchmark/planted/variants/unknown-names.yml --repos ../repos
python benchmark/unknown_names.py source --repos ../repos --out benchmark/results/<name>
```

**A check that reads what a PR removes.** The removed-names check (off by default) is the unknown-names check the other
way round: a name a PR takes out of a module while another file still imports or uses it. Its 14 planted cases and 19
controls are in risks.yml too, each a change to its `repo` files instead of new ones, and `checks --repos` reads the
merged PRs with it as above. Merged PRs remove few names that anything used, so [removed_names.py](removed_names.py)
`commits` also reads the last 300 commits of each project, each as a PR against its parent: once as merged, where a
finding is a false alarm or a break that got merged, and once for each file that loses a definition with the rest of the
commit left out, where the lines the commit went on to change are the answer.

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean.json \
    --out benchmark/results/<name> --policy benchmark/planted/variants/removed-names.yml --repos ../repos
python benchmark/removed_names.py commits --repos ../repos --out benchmark/results/<name>
```

**Code that runs on install or build.** `checks.install_time` (off by default) flags npm lifecycle scripts, a `setup.py` or
`build.rs` that runs a command or connects out, and a download piped into a shell. Its 16 cases in risks.yml are 11
planted and 5 controls. `--only install` keeps a run to its rules, so the other rules' findings on the same merged PRs,
measured before, don't need marking again. Merged PRs seldom add such code, so the run also read the 43 projects' own
scripts, Dockerfiles, workflows, actions and manifests whole, as if every line were new
([notes](results/2026-12-11-install-time/notes.md)).

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean-shell.json \
    --out benchmark/results/<name>/shell --policy benchmark/planted/variants/install-time.yml --only install
python benchmark/install_time.py clone --repos ../install-repos     # shallow clones, only the files the rules read
python benchmark/install_time.py whole --repos ../install-repos --out benchmark/results/<name>
```

**Providers' tokens.** The secret check knows the tokens of some 25 providers by their shape, and it's on by default, so a
shape that also fits ordinary code would fail someone's PR. `--only code/secret` keeps a run to the 30 planted secrets and
their control. Merged PRs seldom add anything shaped like a token, so [secret_tokens.py](secret_tokens.py) also reads every
text file of the lists' 43 projects, tests and fixtures too, as if every line were new
([notes](results/2026-12-22-provider-tokens/notes.md)). Run both after adding a shape.

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean.json \
    --out benchmark/results/<name>/python --only code/secret
python benchmark/secret_tokens.py --repos ../repos --out benchmark/results/<name>     # shallow clones, as its docstring says
```

**Checks that run another program.** `checks.shellcheck` and `checks.actionlint` (both off by default) keep a short list of
what ShellCheck and actionlint report. [shell_checks.py](shell_checks.py) picks merged PRs that change a shell script or a
workflow (`clean-shell.json`), and writes down every issue the two programs report on a line those PRs add, kept or not.
`whole` then reads the same files as if every line were new. Each row is marked, and what the checks keep was chosen from
the marks. Run it under Linux with both programs on PATH.

```sh
python benchmark/shell_checks.py pick
python benchmark/shell_checks.py run --out benchmark/results/<name>
python benchmark/shell_checks.py whole --out benchmark/results/<name>
python benchmark/shell_checks.py score benchmark/results/<name>   # after marking issues.csv and whole.csv
```

**Checks that build the code.** `checks.go_vet` and `checks.clippy` (both off by default) compile the PR's code, so they
need each PR checked out at its head, with its dependencies, and not only its diff and files, which is all `planted.py
checks` and the corpus fetch. [build_checks.py](build_checks.py) clones each of the 12 Go and Rust projects of
`clean-go.json` and `clean-rust.json` once, checks out each of their 120 PRs at its head (`pull/N/head`), runs both checks
on it as a review would, and writes down every issue go vet, staticcheck and Clippy report on a line the PR adds, kept or
not, with the seconds each build took, what it built (a build that built nothing counts as one that didn't build) and the
disk space it used. staticcheck is asked for every SA check and Clippy for its `suspicious` group too,
so what the checks leave out is measured from the same build. The first PR of each project is built with nothing
cached, as on a fresh runner; the others reuse what the PRs before them downloaded and built. Building a project runs its
code, so start the **Build-check benchmark** workflow: it runs on GitHub's runners, one job per project, and builds inside
a container made from [Dockerfile](Dockerfile), away from the runner and its credentials.

On the 21 Nov run ([2026-11-21-build-checks-actions-cpu](results/2026-11-21-build-checks-actions-cpu/notes.md)), 119 of the PRs
were built (one is gone from GitHub):
- **What the checks reported:** nothing on the 987 lines 60 Go PRs add, or on the 2,839 lines 59 Rust PRs add. So they raised no false alarm there. These are merged PRs, so how many real bugs they catch isn't measured.
- **What the programs reported, kept or not:** one issue in all, staticcheck's SA1019 (a deprecated name) on a Prometheus PR. It's true but harmless, and it's the reason SA1019 is left out.
- **Build time:** a project's first PR, with nothing cached, took 22 to 62 s for Go and 2 to 119 s for Rust. The rest took a median of 1 to 14 s, and none came near the checks' time limits.

So what the checks keep is unchanged: every go vet analyzer but `composites` and `tests`, staticcheck's SA checks but SA1019 and
SA5009, and Clippy's `correctness` group. None of their rules fired, so their noise is measured only as none on these lines, and
what they'd catch only by the tests.

```sh
python benchmark/build_checks.py fetch   # the PRs' diffs, the one step that needs a GitHub token
python benchmark/build_checks.py run --repos ../repos --out benchmark/results/<name>/raw/<project> --repo <owner/name>
python benchmark/build_checks.py score benchmark/results/<name>   # after marking issues.csv
```

**Trying a change.** Each case is in the `dev` or the `test` set (in bugs.json, stratified by kind):
- **Tune on dev only.** Use `--set dev`, and run `test` once at the end, so the result isn't tuned to its cases.
- **Add the clean control.** `--clean` reviews the PRs as merged, without the bug. A method that comments on every changed condition flags the planted line in both, so the summary counts **near only with the bug**: the cases whose clean version got no finding on that line.
- **Name what you change.** `--policy change.yml --variant <name>` merges a policy file over the Action's settings and keeps the name with the results.
- **Compare prompts by the tokens read, not by the time.** Free runners differ in speed. `calls.csv` has a row per model call: its pass (review, logic or verify; also file, lens or synthesis with the `large` profile), the prompt's tokens, how many of them the server had to read (`read_tokens`: the rest were still in its cache), the tokens written, and the seconds each took. The summary gives the medians. Ollama reports what it had cached; for another server `read_tokens` is empty. What is cached depends on the calls before, so give both runs the same cases and shards.

```sh
python benchmark/planted.py run --bugs benchmark/planted/bugs.json --set dev --out benchmark/results/<name>/raw/7b-planted \
    --model qwen2.5-coder:7b@http://localhost:11434/v1 --policy change.yml --variant change
python benchmark/planted.py run --bugs benchmark/planted/bugs.json --set dev --clean --out benchmark/results/<name>/raw/7b-clean \
    --model qwen2.5-coder:7b@http://localhost:11434/v1 --policy change.yml --variant change
```

### A second set, with other kinds of bug

The first set's bugs are all one-line logic flips, and a review tuned on seven kinds of flip can look better than it is. [bugs-2.json](planted/bugs-2.json) is 32 more cases in the same format: eight of each of four kinds, half `dev` and half `test`. A run reviews 29 of them (15 `dev`, 14 `test`), without httpx's three.

- **`swapped-arguments`:** two arguments of a call exchanged, where both are of the same type, like `urljoin(target, url)`.
- **`wrong-variable`:** a neighbouring variable or attribute of a fitting type where the right one should be.
- **`wrong-constant`:** an index, a key, a limit or a mask changed to another plausible one.
- **`dropped-statement`:** a statement the PR wrote, left out. Its `replace` is `null`. The diff is then numbered as if the line was never written, and a finding is near within 3 lines of the gap.

How the cases were chosen:
- **The PRs:** merged PRs from 11 of the first set's 12 projects (requests had too few that fit). Each changes Python outside the tests, adds at most 300 lines and touches at most 10 files. None is in the first set or in clean.json.
- **The bugs:** each is on a line the PR adds and changes what the code does, while the file still parses and every name on the line is defined and of a fitting type. Where there was a choice, the bug goes against a test, a docstring or a comment of the same PR, which is how a careful reviewer would catch it.
- **What a diff can show:** the planted line is never one the PR's diff already holds. A dropped line has the code that needs it right beside it, and another added line in its hunk: a hunk that only held the dropped line wouldn't be in the diff at all.

`validate` checks every case against its PR: the line is one the PR adds and reads `find`, and the file parses with the bug in it. With `--strict` it also refuses what it otherwise only notes, such as a `find` that several added lines match (three cases of the first set).

```sh
python benchmark/planted.py fetch --bugs benchmark/planted/bugs-2.json     # cache the PRs
python benchmark/planted.py validate --bugs benchmark/planted/bugs-2.json --strict
python benchmark/planted.py run --bugs benchmark/planted/bugs-2.json --set dev --out benchmark/results/<name>/raw/7b \
    --model qwen2.5-coder:7b@http://localhost:11434/v1
```

On GitHub's runners, give the **Planted-bug benchmark** workflow the file as its `bugs` input. Results on the second set are reported separately from the first set's, in a run folder of their own, so every "of 39" stays comparable.

## Look-alike names

The look-alike check flags a new dependency one typo away from a name on the hand-kept lists in
[popular.py](../stratum_open/checks/popular.py). [popular_lists.py](popular_lists.py) counts what it makes of real packages:
every package on a registry's list of most-downloaded packages is real, so a flag on one is a false alarm. The figures
below are from 10 December 2026; the script downloads the rankings again, so they move a little with each day's downloads.

Before the generated lists, the check flagged packages among the 10,000 most-downloaded (8,000 on crates.io), as it did
those in #237 until they were added to `KNOWN` one at a time:

| Registry | Popular packages flagged | 95% interval | Examples |
| --- | --- | --- | --- |
| PyPI | 46 of the 9,787 | 0.4% to 0.6% | `ijson`, `markitdown`, `frozendict`, `pyopengl`, `hjson` |
| npm | 14 of the 9,802 | 0.1% to 0.2% | `gaxios`, `commondir`, `colord`, `querystring`, `dargs` |
| crates.io | 16 of the 7,840 | 0.1% to 0.3% | `pastey`, `humansize`, `manyhow`, `halfbrown`, `base62` |

So [scripts/popular_packages.py](../scripts/popular_packages.py) writes those packages to `popular/`, and the check
never flags them (`popular.ESTABLISHED`), except three of PyPI's 46: `attr`, `beautifulsoup` and `websocket` are that
popular because people install them by mistake for the package they look like, so they stay flagged
(`popular.MISTAKEN`). That fixes the other 73 without changing what's caught. #50 first proposed generating the names to
compare *against* as well. Measured on the next ranks down (10,001 to 15,000; 8,001 to 10,000 on crates.io), which no
list exempts, longer lists of targets flag more real packages, and lists by downloads leave out names that typosquats go
for (`electron` and `cross-env` aren't in npm's top 1,000 by downloads):

| Names compared against | PyPI | npm | crates.io | Of the 6 planted typosquats, caught |
| --- | --- | --- | --- | --- |
| The hand-kept lists (as now) | 18 of the 5,000 (0.2% to 0.6%) | 8 of the 5,000 (0.1% to 0.3%) | 1 of the 2,000 (0.0% to 0.3%) | 5 |
| Those and the top 500 | 29 of the 5,000 (0.4% to 0.8%) | 11 of the 5,000 (0.1% to 0.4%) | 5 of the 2,000 (0.1% to 0.6%) | 5 |
| Those and the top 1,500 | 65 of the 5,000 (1.0% to 1.7%) | 31 of the 5,000 (0.4% to 0.9%) | 18 of the 2,000 (0.6% to 1.4%) | 6 |
| The top 1,000 alone | 50 of the 5,000 (0.8% to 1.3%) | 13 of the 5,000 (0.2% to 0.4%) | 11 of the 2,000 (0.3% to 1.0%) | 3 |
| The top 2,000 alone | 82 of the 5,000 (1.3% to 2.0%) | 35 of the 5,000 (0.5% to 1.0%) | 26 of the 2,000 (0.9% to 1.9%) | 5 |

The targets stay hand-kept. The one planted typosquat still missed is `dep-jellyfish`: `jellyfish` is 1,248th on PyPI,
so only the longest lists catch it, at three times the false alarms.

An exempt list trusts download counts: a typosquat whose downloads were pushed into the top 10,000 would go unflagged
as a look-alike, and by then it can be too old to be flagged as a brand-new package (`deps/young`, 30 days by default).
So the names that matter are listed for a person to check. Of the 28,000, only those that look like a name compared
against change what's flagged. The script writes them to
[popular/lookalikes.txt](../stratum_open/checks/popular/lookalikes.txt) as well (73 of them) and prints the new ones, and
a test fails when that file and the lists differ.

```sh
python scripts/popular_packages.py     # before a release: rewrites stratum_open/checks/popular/
python benchmark/popular_lists.py      # the tables above
```

## Triage's labels

[triage_labels.py](triage_labels.py) asks how often the labels `ready` and
`low effort` are right. It replays closed PRs of projects Stratum was never
tuned on, as `stratum-open replay` does, and compares each label with what
became of the PR. The list, what counts as right and which result would count
against a label were settled before any of them was replayed: see
[the protocol](results/2026-12-23-triage-labels/protocol.md). Coding agents wrote
it, and two others read a sample of the PRs. No maintainer approved it or read
that sample.

On 1,097 PRs of 16 projects, `ready` PRs were merged 89% of the time (95% interval
85% to 93%) against 81% for all (76% to 86%), but so were 89% (84% to 94%) of those
whose CI passed. `low effort` was on 14 PRs, too few to say
([results](results/2026-12-23-triage-labels/summary.md)).

```sh
python benchmark/triage_labels.py run --out benchmark/results/2026-12-23-triage-labels     # start it again to go on
python benchmark/triage_labels.py sample benchmark/results/2026-12-23-triage-labels --to <a new folder outside the repository>     # the PRs two agents read
python benchmark/triage_labels.py score benchmark/results/2026-12-23-triage-labels
```

## Other reviewers

[others/](others/README.md) runs another open-source reviewer, PR-Agent,
through the same planted bugs with the same local model on the same runner,
and writes the same files, so `planted.py score` puts both in one table. Its
README says how PR-Agent is set up and what the comparison doesn't show.

## Results

Each run is a folder in [results/](results/), holding its `summary.md`, every
finding and every call. The machine each run used is noted in its summary.

[RESULTS.md](RESULTS.md) puts every run's numbers on one page, each with its
sample size, a 95% interval and how much of it has been marked. It's generated:
after adding or marking a run, run `python benchmark/results_page.py`.

| Run | Machine | Models |
| --- | --- | --- |
| [2026-11-02-actions-cpu](results/2026-11-02-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `qwen2.5-coder:7b`, `qwen2.5-coder:14b` |
| [2026-11-07-checks](results/2026-11-07-checks/summary.md) | Any (no model) | The checks: 43 of 44 planted risks caught, no false alarms on 184 merged PRs |
| [2026-11-13-unknown-names](results/2026-11-13-unknown-names/summary.md) | Any (no model) | `checks.unknown_names` on: 17 of 19 planted names caught (the 2 misses are out of its reach), 19 of 19 controls left alone, nothing on the lines 184 merged PRs add; on every line of the 17 projects, 4 findings, all 4 right |
| [2026-11-13-removed-names](results/2026-11-13-removed-names/summary.md) | Any (no model) | `checks.removed_names` on: 12 of 14 planted removals caught (the 2 misses are out of its reach), 19 of 19 controls left alone, nothing on 184 merged PRs or on 5,100 commits as merged; one file of a commit at a time, 144 of the 320 removed definitions the commit also took out of another file, and every one of the 307 lines it named changed by that commit |
| [2026-11-07-planted-actions-cpu](results/2026-11-07-planted-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | Planted bugs found: `qwen2.5-coder` 1.5B 0, 3B 0, 7B 1, 14B 10, of 39 |
| [2026-11-07-planted-hosted](results/2026-11-07-planted-hosted/summary.md) | OpenRouter (reference) | Planted bugs found: `qwen-2.5-coder-32b` 12, `qwen3-coder` 15, of 39, with the same prompt |
| [2026-11-07-verify-actions-cpu](results/2026-11-07-verify-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `review.verify` against the current method, 7B and 14B, with the clean control |
| [2026-11-08-moe-actions-cpu](results/2026-11-08-moe-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | Mixtures of experts: `gpt-oss:20b` finds 12 of 39 with `review.reasoning: low`, `deepseek-coder-v2:16b` 4 |
| [2026-11-08-gpt-oss-actions-cpu](results/2026-11-08-gpt-oss-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `gpt-oss:20b` with `reasoning: low` and each `verify`: 16 of 39 found with strict verify, 7 comments on 39 clean PRs |
| [2026-11-08-cache-fit-actions-cpu](results/2026-11-08-cache-fit-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | Models that fit the Actions cache, on the 19 dev cases: `qwen3:14b` 4, `phi4:14b` 3, `gemma3:12b` 1, against 7 for `qwen2.5-coder:14b` |
| [2026-11-13-osv](results/2026-11-13-osv/summary.md) | Any (no model) | `dependencies.known_vulnerabilities` on: 6 of 6 pins with known advisories caught, 3 of 3 controls left alone. No pinned version in the 184 merged PRs; in 47 more that change a manifest, 3 of 18 pins flagged, all 3 right |
| [2026-11-13-ruff](results/2026-11-13-ruff/summary.md) | Any (no model) | The Ruff check (`checks.ruff`, off by default): 55 of 55 planted errors caught and no finding on the lines 184 merged PRs add; 53 of its 55 rules fire nowhere in those files, so their false alarms aren't measured |
| [2026-11-13-checks-beyond-python](results/2026-11-13-checks-beyond-python/summary.md) | Any (no model) | The checks on 233 merged PRs from JavaScript and TypeScript, Go and Rust projects: 87 findings, none plainly wrong, 2 unsure. The rules for code had almost nothing to read there |
| [2026-11-13-floating-promises](results/2026-11-13-floating-promises/summary.md) | Any (no model) | `checks.floating_promises` on JavaScript and TypeScript: 42 of 126 dropped awaits caught, nothing on 60 merged PRs. On 1.56 million lines of six other projects read as new, 28 findings, 6 of them real mistakes and 16 false alarms |
| [2026-11-13-pr-agent-actions-cpu](results/2026-11-13-pr-agent-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | PR-Agent 0.50.0 on the 19 dev cases with the same `gpt-oss:20b`: 10 found against 6 for stratum-open in the same run, and 20 findings on the 19 clean PRs against 8 ([notes](results/2026-11-13-pr-agent-actions-cpu/notes.md)) |
| [2026-11-13-logic-pass-actions-cpu](results/2026-11-13-logic-pass-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `gpt-oss:20b` with `review.logic_pass` and `review.context_lines: 10`: 27 of 39 found against 18 without them, 15 comments on 39 clean PRs against 8, about three times as long per PR ([notes](results/2026-11-13-logic-pass-actions-cpu/notes.md)) |
| [2026-11-14-qwen3-coder-moe-actions-cpu](results/2026-11-14-qwen3-coder-moe-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `Qwen3-Coder-30B-A3B` at 2 and 3 bits on the 19 dev cases: 1 and 0 found with `review.verify: strict` against 8 and 9 for `gpt-oss:20b`; 9 without verify, but with 42 comments on 19 clean PRs ([notes](results/2026-11-14-qwen3-coder-moe-actions-cpu/notes.md)) |
| [2026-11-14-shell-checks](results/2026-11-14-shell-checks/summary.md) | Any (no model) | `checks.shellcheck` and `checks.actionlint` (off by default): nothing on the lines 65 and 129 merged PRs add to scripts and workflows. On those files read as new, 1 false alarm from ShellCheck in 23,997 lines; 21 findings from actionlint in 24,353, 9 right but harmless and 11 false alarms, each something GitHub added after actionlint 1.7.12 |
| [2026-11-21-build-checks-actions-cpu](results/2026-11-21-build-checks-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU, in a container | `checks.go_vet` and `checks.clippy` (off by default) on 119 PRs built at their head: nothing on the 987 lines 60 Go PRs add or on the 2,839 lines 59 Rust PRs add. Of everything the programs reported, kept or not, one issue: SA1019 on a deprecated name, true but harmless. A first build with nothing cached took 22 to 62 s for Go and 2 to 119 s for Rust ([notes](results/2026-11-21-build-checks-actions-cpu/notes.md)) |
| [2026-11-21-gpt-oss-test-split-actions-cpu](results/2026-11-21-gpt-oss-test-split-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `gpt-oss:20b` with `review.logic_pass` and `review.context_lines: 10` on the 20 cases kept back from tuning, run again on the code of 21 Nov: 14 of 20 found, against 5 of 20 for the default; 7 comments on 20 clean PRs, 6 of them wrong, against 3. They're now the default for `gpt-oss` ([notes](results/2026-11-21-gpt-oss-test-split-actions-cpu/notes.md)) |
| [2026-12-21-zaya-actions-cpu](results/2026-12-21-zaya-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `ZAYA1.5-8B-Diffusion`: 3 of 39 found with `review.reasoning: off`, 50 comments on 39 clean PRs. With its default thinking every call ran out of room ([notes](results/2026-12-21-zaya-actions-cpu/notes.md)) |
| [2026-12-22-provider-tokens](results/2026-12-22-provider-tokens/notes.md) | Any (no model) | The secret check with 19 more providers' token shapes: 30 of 30 planted secrets caught (10 of them without the new shapes), its control left alone, no false alarms on the lines the merged PRs of six lists add, and none on every line of their 43 projects |
| [2026-12-22-go-shell](results/2026-12-22-go-shell/notes.md) | Any (no model) | The shell check on Go (`checks.heuristics`, off by default): 3 of 4 planted Go commands caught, its control left alone, nothing on 180 merged PRs. On every line of the 43 projects, 1 finding, true but unwanted. In one hit each from the 47 public projects read with the rule finished, 17 are real and 30 unwanted, so it isn't on by default. Rust, Java and switched-off TLS checks were measured too and left out |
| [2026-12-23-minicpm5-actions-cpu](results/2026-12-23-minicpm5-actions-cpu/summary.md) | GitHub runner, 4 CPUs, no GPU | `MiniCPM5-15B-A2.5B` on the dev cases, with `review.reasoning: off` and `gpt-oss:20b`'s other settings: 5 of 19 found against 14 for `gpt-oss:20b`, and 9 comments on 19 clean PRs, 8 of them wrong; 8 of 19 found without verify. With its default thinking every call ran out of room ([notes](results/2026-12-23-minicpm5-actions-cpu/notes.md)) |
| [2026-12-29-planted-hosted](results/2026-12-29-planted-hosted/summary.md) | Anthropic's API and OpenRouter | Claude Haiku 5.5: 35 of 36 found with a hosted model's default settings for $0.011 a PR, 31 of 36 with `review.profile: small` for $0.0014, and 77 against 17 comments on 36 clean PRs. With `review.reasoning: off`, Haiku finds 24 of 36 and Nemotron 3 Ultra 21 of 36 ([notes](results/2026-12-29-planted-hosted/notes.md)) |

Three folders hold nothing a scorer counts, so RESULTS.md lists them at the end. [2026-12-23-triage-labels](results/2026-12-23-triage-labels/summary.md)
compares triage's labels with what became of 1,097 PRs: `ready` ones were merged more often than the rest, but no more often than PRs whose CI passed ([above](#triages-labels)). [2026-11-13-quiet](results/2026-11-13-quiet/summary.md) tries the patterns `review.quiet` uses
on the findings the runs above left and people marked. They leave out 41 of the 215 marked wrong and none of the 220 marked right
([notes](results/2026-11-13-quiet/notes.md)). [2026-12-21-checks-only-actions-cpu](results/2026-12-21-checks-only-actions-cpu/summary.md)
times a review with the model off on GitHub's free runner: a median of 20 seconds for the whole job and 4 for the review itself, on 19 open PRs.
