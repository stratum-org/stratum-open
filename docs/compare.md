# How it compares

Stratum Open isn't the fastest reviewer, and one with a larger model may find more. It's for projects that want their PRs checked and sorted with no account, no key and no limit on reviews.

This page is written by Stratum's own maintainers, so check what matters to you at the source. The other tools' facts come from their own docs, read on 31 December 2026.

| | Stratum Open | [CodeRabbit](https://docs.coderabbit.ai/management/plans) | [PR-Agent](https://github.com/The-PR-Agent/pr-agent) | [Open Code Review](https://github.com/alibaba/open-code-review) | [anti-slop](https://github.com/peakoss/anti-slop) |
| --- | --- | --- | --- | --- | --- |
| **What it does** | Fixed checks, a model's review, and a label and queue for open PRs | A model's review with linters, and a queue for open PRs | A model's review, descriptions and answers | A model's review, with fixed rules around it | 33 rules that spot low-quality PRs. It doesn't review code |
| **Where it runs** | Your Actions runner, server or machine | CodeRabbit's servers. Self-hosting is for 500 seats or more | Your runner, server or machine | Your machine or CI | Your Actions runner |
| **What you need** | Nothing more on GitHub's runner | An account | A model: a key, or your own server | A model, or a coding agent that has one | Nothing more |
| **Public repos** | Free | Free, with 1 to 10 reviews an hour for each developer, depending on the repo's stars | Free, apart from what the model costs | Free, apart from what the model costs | Free |
| **Works with** | GitHub, and [GitLab](gitlab.md) | GitHub, GitLab, Bitbucket and Azure DevOps | GitHub, GitLab, Bitbucket, Azure DevOps and Gitea | Any Git repo. It has guides for GitHub, GitLab and Gerrit CI | GitHub |
| **License** | [AGPL-3.0](license.md) | Commercial | MIT | Apache-2.0 | AGPL-3.0 |

## Which one to choose

- **CodeRabbit** if you want a review with nothing to run, and it's fine that your code goes to a hosted service.
- **PR-Agent** if you already pay for a model, or you're on Bitbucket, Azure DevOps or Gitea.
- **Open Code Review** if you want reviews on your own machine, through the coding agent you already use.
- **anti-slop** if spam is the problem and you want bad PRs closed for you, in seconds.
- **Stratum Open** if you want an open model on hardware you control, checks that work without any model, and the reasons for each label in writing.

You can use more than one. Stratum can [run its checks alone](github-action.md#run-the-checks-alone), without a model, beside another reviewer.

## What Stratum is worse at

- **Speed.** A review by the example's model takes about 11.5 minutes on GitHub's runner, which has no GPU.
- **Finding bugs.** That model found 27 of 39 planted bugs. A larger hosted model [finds more](models.md#a-hosted-model), but then you need a key.
- **Languages.** Those numbers come from Python projects only.
- **Setup on a public repo.** An admin has to [allow the workflow's trigger](github-action.md#2-on-a-public-repo-allow-its-trigger) first.

There's no accuracy row in the table, because we haven't run these tools on the same PRs. [Stratum's own results](https://github.com/stratum-org/stratum-open/blob/main/benchmark/RESULTS.md) are published, misses included.

Is something here wrong or out of date? [Open an issue](https://github.com/stratum-org/stratum-open/issues/new).
