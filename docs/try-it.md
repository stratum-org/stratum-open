# Try it on your repo

`replay` goes through your last closed PRs and shows the label Stratum would have given each one, beside whether you merged it. It runs the checks and the triage, not the model, and it posts nothing. It's the quickest way to find out whether the labels match your own judgment.

## From your machine

With [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/) there's nothing to install first:

```sh
uvx stratum-open replay owner/repo
```

```sh
pipx run stratum-open replay owner/repo
```

It needs a GitHub token to read with. It uses `GITHUB_TOKEN` or `GH_TOKEN` if one is set, and otherwise the GitHub CLI's sign-in (`gh auth login`). A PR takes about 6 API requests, so the default 50 PRs use about 300 of the 5,000 an hour a personal token normally gets.

| Option | What it does |
| --- | --- |
| `--last 100` | How many closed PRs to read, newest first. The default is 50. |
| `--state merged` | Only merged PRs. `closed` is those closed without merging, `all` is the default. |
| `--format markdown` | A report to paste into an issue or a discussion. |
| `--format html --out replay.html` | One page to open in a browser. |
| `--json` | The data, for a script. |

![The HTML report of a replay: a table of the labels against merged and closed PRs, then each PR with its label and the reasons for it](images/replay.png)

## From GitHub, with nothing on your machine

Copy [examples/try-stratum.yml](../examples/try-stratum.yml) to `.github/workflows/` in your repo, then run **Try Stratum** from the Actions tab. The token it uses can only read. The report goes to the run's summary page, which anyone who can see the repo can open. On a private repo, that page holds your PR titles.

## What to look for

Start with the PRs where the label and the outcome disagree:

- **`ready`, but you closed it.** Either Stratum can't see your reason (you didn't want the feature, say), or your bar is higher than its default. [`triage.ready_min_evidence`](triage.md#ask-more-of-ready) raises it.
- **`needs work`, but you merged it.** The reasons next to the PR say what it objected to. If one of them is a check you don't care about, you can [turn it off or hide it](tuning.md).

## What a replay can't tell you

Some things can't be rebuilt after the fact, so a replay leaves them out rather than guess, and the report says so:

- the model's review, and so whether the change matched its description. [`stratum-open review`](cli.md#try-it-on-a-pr-thats-already-closed) prints it for one PR at a time *(after 0.4.1)*;
- what a package registry said that day about a new dependency;
- the author's [track record](project-history.md#track-records);
- the checks that need a copy of your repo, such as module boundaries;
- the CI of a PR opened more than 120 days ago, when GitHub lists none for it. The project may have had no CI, or GitHub may have dropped the runs: after about four months if nobody approved them, after about 400 days if they ran. The report then says that the CI isn't known, and doesn't count it against the PR. If another check's result is still there, the report shows that one alone and can't tell that a run is missing.

A live review has all of these, so its labels can differ from the replay's.
