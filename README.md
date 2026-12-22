<h1 align="center">Stratum Open</h1>

<p align="center">
  PR review and triage for open-source maintainers, on GitHub's free runner.<br>
  No API key, no account, and nothing is sent to Stratum.
</p>

<p align="center">
  <a href="https://github.com/stratum-org/stratum-open/actions/workflows/tests.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/stratum-org/stratum-open/tests.yml?branch=main&label=ci"></a>
  <a href="https://pypi.org/project/stratum-open/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/stratum-open?label=pypi"></a>
  <img alt="Status: early" src="https://img.shields.io/badge/status-early-orange">
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-blue">
</p>

![Two inline comments from Stratum Open's checks on a pull request: couponkit-pro isn't on PyPI, and line 6 has what looks like an API key](docs/images/review.png)

<sub>Two of the checks' comments on [a demo PR](https://github.com/stratum-org/stratum-demo/pull/2/files).</sub>

Maintainers now get pull requests faster than they can read them, many of them generated. Stratum Open reads each PR first and sorts the queue, so you spend your review time on the ones worth it. It runs on an open model on hardware you control, GitHub's own runner included, and your rules live in a file in your own repo.

**[Read the docs](docs/index.md)**

## What it does on each PR

- **Checks that need no model** catch leaked secrets, risky workflow changes, and packages that don't exist: a typo, or a name an AI invented that someone could register. Together they caught 98 of 99 planted risks, with no false alarms on 184 merged Python PRs. [Every check](docs/checks.md)
- **A review by a model** says what the PR does and comments on the lines it thinks are wrong, with a fix you can commit. It misses bugs and is sometimes wrong, so [its numbers are published](#models).
- **One triage label**, `ready`, `needs work`, `low effort` or `needs a maintainer`, with the reasons, and a queue of every open PR. Off until you turn it on. [How labels are picked](docs/triage.md)
- **Notes from your git history**: files that keep breaking, and code only one person knows. [Project history](docs/project-history.md)

No code from a PR is ever run, unless you opt in to [the two checks that build it](docs/build-checks.md). [Security](docs/security.md) explains how that works.

## Try it on your repo

See the label each of your last 50 closed PRs would have got, beside whether you merged it. It needs no model and posts nothing. With [uv](https://docs.astral.sh/uv/) and a GitHub token (`gh auth login`, or `GITHUB_TOKEN`):

```sh
uvx stratum-open replay owner/repo
```

[Try it on your repo](docs/try-it.md) has the options, and a way to run it with nothing on your machine.

## Quick start: the GitHub Action

1. Copy [examples/stratum.yml](examples/stratum.yml) to `.github/workflows/stratum.yml`.
2. **On a public repo, allow its trigger.** GitHub blocks `pull_request_target` there by default, and then the workflow fails on every PR. [Here's how](docs/github-action.md#2-on-a-public-repo-allow-its-trigger).
3. Optional: add your rules in `.stratum/policy.yml`. [Every key](docs/policy.md)

It runs `gpt-oss:20b` on GitHub's runner, so there's no server to keep. The runner has no GPU, so a review takes minutes. [Set up the GitHub Action](docs/github-action.md) covers your own server, a hosted model, and checks alone.

You can also run it [from the command line](docs/cli.md), [from a coding agent](docs/coding-agents.md), as [a GitHub App](docs/github-app.md), or on [GitLab](docs/gitlab.md) (experimental).

## Models

These fit GitHub's free runner. The numbers come from 39 real PRs, each with one bug planted:

| `ollama-model` | Policy setting | Bugs found | Wrong comments per clean PR | Time per PR |
| --- | --- | --- | --- | --- |
| `gpt-oss:20b` (the example's) | `review.reasoning: low`, `review.verify: strict`, `review.logic_pass: true` and `review.context_lines: 10` | 27 of 39 | about 0.4 | about 11.5 min |
| `gpt-oss:20b`, faster | `review.reasoning: low` and `review.verify: strict` | 16 of 39 (12 to 18 over four runs) | about 0.2 | about 3.5 min |
| `hf.co/Zyphra/ZAYA1.5-8B-Diffusion-GGUF:Q4_K_M` | `review.reasoning: off` | 3 of 39 | about 1.3 | about 0.7 min |
| `qwen2.5-coder:7b` | | 1 of 39 | about 0.4 | about 2.5 min |

Stratum sets these for each model by itself, with one exception: release 0.3.0 leaves `logic_pass` and `context_lines` off, so there `gpt-oss:20b` is the faster one [until you set them](docs/models.md#on-030-set-two-of-them-yourself).

On 20 cases kept back until the settings were chosen, the example's found 14 of 20 and the faster ones 5 of 20. Every figure, with its 95% interval, is on the [results page](benchmark/RESULTS.md). [Models](docs/models.md) says how to read them.

## Documentation

| | |
| --- | --- |
| **Start** | [Try it](docs/try-it.md) · [Set up the Action](docs/github-action.md) · [Read a review](docs/reading-a-review.md) · [Troubleshooting](docs/troubleshooting.md) |
| **How it works** | [A review, step by step](docs/how-it-works.md) · [Security](docs/security.md) · [Checks](docs/checks.md) · [Triage](docs/triage.md) · [PRs written by coding agents](docs/triage.md#prs-written-by-coding-agents) · [Project history](docs/project-history.md) |
| **Make it yours** | [Tune it](docs/tuning.md) · [Your instruction files as review rules](docs/tuning.md#use-the-rules-youve-already-written) · [Models](docs/models.md) · [Commands](docs/commands.md) · [actionlint on the runner](docs/checks.md#actionlint) · [go vet and Clippy](docs/build-checks.md) · [Findings in code scanning](docs/code-scanning.md) |
| **Other ways to run it** | [Command line and pre-commit](docs/cli.md) · [Coding agents](docs/coding-agents.md) · [GitHub App](docs/github-app.md) · [GitLab](docs/gitlab.md) |
| **Look up** | [Policy file](docs/policy.md) · [Inputs and variables](docs/configuration.md) · [What's stored and sent](DATA.md) · [Upgrading](docs/upgrading.md) |

The docs describe `main`. Features that aren't in the 0.3.0 release are marked there.

## Status

Early. It works end to end on GitHub. Expect rough edges, and please open issues.

Hosted Stratum runs the same engine as a service. [How the two fit together](docs/stratum-and-stratum-open.md)

## License

[GNU AGPL-3.0](LICENSE). Contributions are under the [CLA](CLA.md), which a bot asks you to sign on your first PR. See [CONTRIBUTING.md](CONTRIBUTING.md).

Copyright © 2026 Anshul Patil.
