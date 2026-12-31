<h1 align="center">Stratum Open</h1>

<p align="center">
  PR review and triage for open-source maintainers, on GitHub's free runner.<br>
  No API key, no account, and nothing is sent to Stratum.
</p>

<p align="center">
  <a href="https://github.com/stratum-org/stratum-open/actions/workflows/tests.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/stratum-org/stratum-open/tests.yml?branch=main&label=ci"></a>
  <a href="https://pypi.org/project/stratum-open/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/stratum-open?label=pypi"></a>
  <img alt="Status: early" src="https://img.shields.io/badge/status-early-orange">
  <a href="https://github.com/stratum-org/stratum-open/blob/main/LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-blue">
</p>

![Two inline comments from Stratum Open's checks on a pull request: couponkit-pro isn't on PyPI, and line 6 has what looks like an API key](https://raw.githubusercontent.com/stratum-org/stratum-open/main/docs/images/review.png)

<sub>Two of the checks' comments on [a demo PR](https://github.com/stratum-org/stratum-demo/pull/2/files).</sub>

Maintainers now get pull requests faster than they can read them, many of them generated. Stratum Open reads each PR first and sorts the queue, so you can choose where to start. It runs on an open model on hardware you control, GitHub's own runner included, and your rules live in a file in your own repo.

**[Read the docs](https://stratum-open.readthedocs.io/en/latest/)**

## What it does on each PR

- **Checks that need no model** catch leaked secrets, risky workflow changes, and packages that don't exist: a typo, or a name an AI invented that someone could register. With Ruff's rules turned on, they caught 98 of 99 planted risks. There were no false alarms on 184 merged Python PRs. [Every check](https://stratum-open.readthedocs.io/en/latest/checks.html)
- **A review by a model** says what the PR does and comments on the lines it thinks are wrong, with a fix you can commit. It misses bugs and is sometimes wrong, so [its numbers are published](#models).
- **One triage label**, `ready`, `needs work`, `low effort` or `needs a maintainer`, with the reasons, and a queue of every open PR. Off until you turn it on. [How labels are picked](https://stratum-open.readthedocs.io/en/latest/triage.html)
- **Notes from your git history**: files that keep breaking, and code only one person knows. [Project history](https://stratum-open.readthedocs.io/en/latest/project-history.html)

No code from a PR is ever run, unless you opt in to [the two checks that build it](https://stratum-open.readthedocs.io/en/latest/build-checks.html). [Security](https://stratum-open.readthedocs.io/en/latest/security.html) explains how that works.

## Try it on your repo

See the label each of your last 50 closed PRs would have got, beside whether you merged it. It needs no model and posts nothing. With [uv](https://docs.astral.sh/uv/) and a GitHub token (`gh auth login`, or `GITHUB_TOKEN`):

```sh
uvx stratum-open replay owner/repo
```

[Try it on your repo](https://stratum-open.readthedocs.io/en/latest/try-it.html) has the options, and a way to run it with nothing on your machine.

## Quick start: the GitHub Action

1. Copy [examples/stratum.yml](https://github.com/stratum-org/stratum-open/blob/main/examples/stratum.yml) to `.github/workflows/stratum.yml`.
2. **On a public repo, allow its trigger.** GitHub blocks `pull_request_target` there by default, and then the workflow fails on every PR. [Here's how](https://stratum-open.readthedocs.io/en/latest/github-action.html#on-a-public-repo-allow-its-trigger).
3. Optional: add your rules in `.stratum/policy.yml`. [Every key](https://stratum-open.readthedocs.io/en/latest/policy.html)

It runs `gpt-oss:20b` on GitHub's runner, so there's no server to keep. The runner has no GPU, so a review takes minutes. [Set up the GitHub Action](https://stratum-open.readthedocs.io/en/latest/github-action.html) covers your own server, a hosted model, and checks alone.

You can also run it [from the command line](https://stratum-open.readthedocs.io/en/latest/cli.html), [from a coding agent](https://stratum-open.readthedocs.io/en/latest/coding-agents.html), as [a GitHub App](https://stratum-open.readthedocs.io/en/latest/github-app.html), or on [GitLab](https://stratum-open.readthedocs.io/en/latest/gitlab.html).

## Models

These fit GitHub's free runner. The numbers come from 39 real PRs, each with one bug planted, all from Python projects. Other languages haven't been measured.

| `ollama-model` | Policy setting | Bugs found | Wrong comments per clean PR | Time per PR |
| --- | --- | --- | --- | --- |
| `gpt-oss:20b` (the example's) | `review.reasoning: low`, `review.verify: strict`, `review.logic_pass: true` and `review.context_lines: 10` | 27 of 39 | about 0.4 | about 11.5 min |
| `gpt-oss:20b`, faster | `review.reasoning: low` and `review.verify: strict` | 16 of 39 (12 to 18 over four runs) | about 0.2 | about 3.5 min |
| `hf.co/Zyphra/ZAYA1.5-8B-Diffusion-GGUF:Q4_K_M` | `review.reasoning: off` | 3 of 39 | about 1.3 | about 0.7 min |
| `qwen2.5-coder:7b` | | 1 of 39 | about 0.4 | about 2.5 min |

Stratum sets these for each model by itself, unless your policy file does. For the faster `gpt-oss:20b` review, [turn the last two off](https://stratum-open.readthedocs.io/en/latest/models.html#a-faster-review).

On 20 cases kept back until the settings were chosen, the example's found 14 of 20 and the faster ones 5 of 20. Every figure, with its 95% interval, is on the [results page](https://github.com/stratum-org/stratum-open/blob/main/benchmark/RESULTS.md). [Models](https://stratum-open.readthedocs.io/en/latest/models.html) says how to read them.

## Documentation

| | |
| --- | --- |
| **Start** | [Try it](https://stratum-open.readthedocs.io/en/latest/try-it.html) · [Set up the Action](https://stratum-open.readthedocs.io/en/latest/github-action.html) · [Read a review](https://stratum-open.readthedocs.io/en/latest/reading-a-review.html) · [Troubleshooting](https://stratum-open.readthedocs.io/en/latest/troubleshooting.html) · [How it compares](https://stratum-open.readthedocs.io/en/latest/compare.html) |
| **How it works** | [A review, step by step](https://stratum-open.readthedocs.io/en/latest/how-it-works.html) · [Security](https://stratum-open.readthedocs.io/en/latest/security.html) · [Checks](https://stratum-open.readthedocs.io/en/latest/checks.html) · [Triage](https://stratum-open.readthedocs.io/en/latest/triage.html) · [PRs written by coding agents](https://stratum-open.readthedocs.io/en/latest/triage.html#prs-written-by-coding-agents) · [Project history](https://stratum-open.readthedocs.io/en/latest/project-history.html) |
| **Make it yours** | [Tune it](https://stratum-open.readthedocs.io/en/latest/tuning.html) · [Your instruction files as review rules](https://stratum-open.readthedocs.io/en/latest/tuning.html#use-the-rules-you-ve-already-written) · [Models](https://stratum-open.readthedocs.io/en/latest/models.html) · [Commands](https://stratum-open.readthedocs.io/en/latest/commands.html) · [actionlint on the runner](https://stratum-open.readthedocs.io/en/latest/checks.html#actionlint) · [go vet and Clippy](https://stratum-open.readthedocs.io/en/latest/build-checks.html) · [Findings in code scanning](https://stratum-open.readthedocs.io/en/latest/code-scanning.html) |
| **Other ways to run it** | [Command line and pre-commit](https://stratum-open.readthedocs.io/en/latest/cli.html) · [Coding agents](https://stratum-open.readthedocs.io/en/latest/coding-agents.html) · [GitHub App](https://stratum-open.readthedocs.io/en/latest/github-app.html) · [GitLab](https://stratum-open.readthedocs.io/en/latest/gitlab.html) |
| **Look up** | [Policy file](https://stratum-open.readthedocs.io/en/latest/policy.html) · [Inputs and variables](https://stratum-open.readthedocs.io/en/latest/configuration.html) · [What's stored and sent](https://stratum-open.readthedocs.io/en/latest/data.html) · [Upgrading](https://stratum-open.readthedocs.io/en/latest/upgrading.html) |

The docs describe `main`. Features that aren't in the 0.4.1 release are marked there.

## Status

Early. It works end to end on GitHub. Expect rough edges, and please open issues.

Hosted Stratum runs the same engine as a service. [How the two fit together](https://stratum-open.readthedocs.io/en/latest/stratum-and-stratum-open.html)

## License

[GNU AGPL-3.0](https://github.com/stratum-org/stratum-open/blob/main/LICENSE). [What that means for you](https://stratum-open.readthedocs.io/en/latest/license.html). Contributions are under the [CLA](https://github.com/stratum-org/stratum-open/blob/main/CLA.md), which a bot asks you to sign on your first PR. See [CONTRIBUTING.md](https://github.com/stratum-org/stratum-open/blob/main/CONTRIBUTING.md) and the [Code of Conduct](https://github.com/stratum-org/stratum-open/blob/main/CODE_OF_CONDUCT.md).

Copyright © 2026 Anshul Patil.
