# Stratum Open

Stratum Open reviews pull requests and sorts the queue for open-source maintainers. It runs on GitHub's own runner or your machine, with an open model you choose or no model at all. There's no account, no API key and no telemetry.

On each PR it does three separate things:

1. **Checks.** Fixed rules look for leaked secrets, dangerous workflow changes, packages that don't exist and similar risks. They need no model and give the same answer every time.
2. **A review by a model.** It reads the diff, says what the PR does, and comments on lines it thinks are wrong. It misses bugs and is sometimes wrong, and [its measured numbers](models.md) say how often.
3. **Triage.** One label per PR, such as `ready` or `needs work`, with the reasons written out.

## Where to start

| You want to | Read |
| --- | --- |
| See what it would say about your repo, without installing anything | [Try it on your repo](try-it.md) |
| Add it to a GitHub repo | [Set up the GitHub Action](github-action.md) |
| Know whether it's safe to run on PRs from strangers | [Security](security.md) |
| Understand a review you've been given | [Read a review](reading-a-review.md) |
| Get fewer comments, or better ones | [Tune it](tuning.md) |
| Check your own changes before you open a PR | [Command line](cli.md) or [Coding agents](coding-agents.md) |
| Look up a setting | [Policy file](policy.md) |
| Fix something that isn't working | [Troubleshooting](troubleshooting.md) |

:::{note}
These pages describe the `main` branch. The latest release is **0.4.2**. A feature that came after it is marked *(after 0.4.2)*. 0.4.2 adds [reviews of closed PRs](cli.md#try-it-on-a-pr-thats-already-closed) to [what was new in 0.4.0](upgrading.md#whats-new-in-040).
:::

```{toctree}
:hidden:
:caption: Start here

try-it
github-action
reading-a-review
troubleshooting
```

```{toctree}
:hidden:
:caption: How it works

how-it-works
security
checks
triage
project-history
```

```{toctree}
:hidden:
:caption: Make it yours

tuning
models
commands
build-checks
code-scanning
```

```{toctree}
:hidden:
:caption: Other ways to run it

cli
coding-agents
github-app
gitlab
```

```{toctree}
:hidden:
:caption: Reference

policy
configuration
data
```

```{toctree}
:hidden:
:caption: Supplementary

glossary
limits
upgrading
embedding
testing
stratum-and-stratum-open
gitea-forgejo
```
