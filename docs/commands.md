# Commands

Write a command at the start of a line in a comment on a PR. Stratum reacts with 👀 when it has seen it.

| Command | What it does | Who, by default |
| --- | --- | --- |
| `/stratum review` | Review the whole PR again | Write access |
| `/stratum ignore` | As a reply to one of its comments: hide that finding on this PR | Write access |
| `/stratum ignore <rule>` | Hide a rule on this PR | Write access |
| `/stratum mute <rule>`, `/stratum unmute <rule>` | Hide a rule on every PR, or show it again. [GitHub App](github-app.md) only | Write access |
| `/stratum explain` | As a reply to one of its comments: explain it in more detail | The PR's author, or write access |
| `/stratum ask <question>` | Answer a question about the PR. As a reply, about that comment's code | The same as `explain` |
| `/stratum triage` | Say why the PR got its label | Anyone |
| `/stratum record` | Show *your own* [track record](project-history.md#track-records) here | Anyone |
| `/stratum help` | List the commands, with who may run each in this repo | Anyone |

You can add a reason after what you ignore: `/stratum ignore code/sql these are constants`.

## On a PR from a fork

With the Action, **replies don't work on PRs from forks**. GitHub gives that run a read-only token, and the workflow can't change that.

So on those PRs, each of Stratum's comments shows an ID for its finding, 12 letters and digits long. Use it in a normal comment on the PR:

```text
/stratum ignore 8153d3ae726f
/stratum explain 8153d3ae726f
```

The GitHub App reads replies on every PR.

## Daily limits

Each `explain` and `ask` is a call to your model. One person can make 5 on a PR in 24 hours, and all people together 20. A question can be up to 1,000 characters.

## Change who can run them

```yaml
commands:
  review: author      # let authors ask for another review
  explain: write      # keep the model to maintainers
```

Each can be `anyone`, `author` (the PR's author or write access) or `write`. `ask` follows `explain`, and `unmute` follows `mute`.

Be careful with `review: anyone` on a public repo: each review can keep your model busy for minutes.

## When nothing happens

- The command has to **start the line**, and can't be inside a fenced code block (between ` ``` ` lines) or a quote.
- It's `/stratum`, not `@stratum`. That one is an unrelated GitHub account.
- Comments by bots are ignored.
- On a public repo, the Actions policy must [allow `issue_comment`](github-action.md#2-on-a-public-repo-allow-its-trigger).
