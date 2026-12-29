# Set up the GitHub Action

This runs Stratum on every PR, on GitHub's own runner. There's no server to keep.

## 1. Add the workflow

Copy [examples/stratum.yml](../examples/stratum.yml) to `.github/workflows/stratum.yml` on your default branch.

As it comes, it runs the `gpt-oss:20b` model on the runner. If you'd rather start with [no model at all](#run-the-checks-alone), you can.

## 2. On a public repo, allow its trigger

The workflow runs on `pull_request_target`. Since 2 December 2026, [GitHub blocks that event on public repos](https://blog.github.com/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2/) unless an Actions policy allows it. Without one, the workflow fails to start on every PR. A private repo can skip this step.

In **Settings → Actions → Policies**, create a policy ([GitHub's guide](https://docs.github.com/actions/how-tos/administer/control-workflow-execution)):

1. Make it **Active**.
2. Target only `.github/workflows/stratum.yml`, so it doesn't change what your other workflows may do.
3. Turn on **Restrict events** and tick every event the workflow uses: `pull_request_target`, `issue_comment`, `pull_request_review_comment`, `schedule` and `workflow_dispatch`. Add `workflow_run` or `merge_group` if you uncomment it.

The list is what's *allowed*. An event you leave out is blocked, so without `issue_comment`, for example, comment commands stop working.

`pull_request_target` has a bad name for good reasons. [Security](security.md) explains why this use of it is safe, and what would make it unsafe.

## 3. Open a PR

You'll get a summary comment, comments on the lines, and a check run named `Stratum`. [Read a review](reading-a-review.md) explains each part. The summary also says which label the PR would get, but Stratum doesn't add labels until you turn them on.

Expect to wait. The free runner has no GPU, so a typical PR takes minutes, plus a couple more to download the model:

| Version | Settings `gpt-oss` gets by itself | Typical time |
| --- | --- | --- |
| 0.3.0, which the example pins | `reasoning: low`, `verify: strict` | about 3.5 min |
| After 0.3.0 | those, plus `logic_pass: true` and `context_lines: 10` | about 11.5 min |

The slower settings find about half as many bugs again. To get them on 0.3.0, [set the last two yourself](models.md#on-030-set-two-of-them-yourself).

## 4. Turn on what you want

Add `.stratum/policy.yml` to your default branch. This is a good first one:

```yaml
version: 1

review:
  early_checks: true    # post the checks' findings within about a minute, before the model runs
  rules:                # your own review rules, in plain words
    - "Every SQL query is parameterized."

triage:
  enabled: true         # add the labels
```

Check it before you commit it. One invalid value makes Stratum ignore the whole file:

```sh
stratum-open policy check .stratum/policy.yml
```

Stratum reads this file from your default branch only, so a PR can't change the rules it's judged by. [Policy file](policy.md) has every key.

## Choose how the model runs

| Setup | In the workflow | In the policy file | Good for |
| --- | --- | --- | --- |
| Model on the runner | `ollama-model: gpt-oss:20b` | nothing | Starting out. Nothing to host. |
| Your own server | remove `ollama-model` | `review.endpoint` and `review.model_name` | A machine with a GPU: much faster. |
| A hosted model | remove `ollama-model`, pass `model-api-key` from a secret | `review.model: hosted`, `review.provider` *(after 0.3.0)* and `review.model_name` | Projects that already pay for one. The PR's code goes to that provider. |
| No model | nothing | `review.endpoint: off` | Checks and triage only. |

[Models](models.md) compares the ones that fit the free runner, with measured results.

### Run the checks alone

*(after 0.3.0)*

```yaml
review:
  endpoint: off
```

No code goes to a model and the runner doesn't start Ollama, even with `ollama-model` set. A checks-only job took a median of 20 seconds [on 19 open PRs](../benchmark/results/2026-12-21-checks-only-actions-cpu/summary.md), not counting the time to post comments.

To do the same without a policy file, set the Action's `model-endpoint: off`.

If the policy file has a mistake somewhere else, `off` still holds. Stratum falls back to the defaults for everything but that, so a typo never sends code to a model.

### Get the checks' findings first

The checks take seconds and the model takes minutes. With `review.early_checks: true`, the Action posts what the checks found before it starts the model, then turns that same comment into the full review.

If the model never finishes, the summary says so and the check run is completed with what the checks found.

## Block merging on a critical finding

The check run fails on a critical finding, but a failed check only blocks a merge if you say so. In your branch protection rule or ruleset, make the check named `Stratum` required.

Try it for a while first. A model can call something critical that isn't. [What decides the check's result](reading-a-review.md#the-check-run) has the exact rules.

## Use GitHub's merge queue

*(after 0.3.0)* GitHub makes a new commit for each PR in the queue, and waits until every required check has passed on it. If Stratum's check is one of them, uncomment `merge_group` in the workflow:

```yaml
  merge_group:
    types: [checks_requested]
```

If your copy of the example is older than that line, add `github.event_name == 'merge_group' ||` to the `stratum` job's `if:` too.

Stratum then gives the queued commit the PR's own result. It doesn't review anything again, call the model or comment.

| On the PR's newest commit | In the queue |
| --- | --- |
| The check passed, failed or is neutral | The same |
| Stratum's review isn't finished, or GitHub can't be read | Failed. Add the PR to the queue again |
| There's no such check | Neutral, and it says that Stratum has no result |

GitHub takes a PR whose required check fails out of the queue.

A queued commit also holds the PRs ahead of it. The check speaks for one PR only, since each of the others has a check of its own. So keep **Only merge non-failing pull requests** on in the queue's settings. With it off, GitHub can merge a PR whose check failed along with one behind it that passed.

GitHub takes the workflow for this event from the queued commit, not from your default branch. [Security](security.md#the-merge-queue) says what that means.

## Update labels when CI finishes

A PR's label takes CI into account, but Stratum often finishes before CI does. To sort the PR again once CI is done, uncomment `workflow_run` in the workflow and name your CI workflows:

```yaml
  workflow_run:
    workflows: [tests]
    types: [completed]
```

Without it, the label stays as it was until the next push or `/stratum review`.

## Update labels when the description changes

*(after 0.3.0)* A PR's label also depends on its description. To [sort the PR again when someone edits it](triage.md#when-someone-edits-the-description), add `edited` to the workflow's `pull_request_target` types:

```yaml
  pull_request_target:
    types: [opened, synchronize, reopened, ready_for_review, closed, converted_to_draft, edited]
```

If you copied the example before it mentioned `edited`, copy the `stratum` job's `concurrency` group from it too. With the old group, an edit cancels a review that's still running, and nothing starts it again.

It's not on by default because every edit starts a job, even when only the base branch changed. The job doesn't start Ollama or call the model, so it's short, but a private repo pays for at least a minute, and for the `queue` job too if you have it.

## The permissions it asks for

| Permission | Why |
| --- | --- |
| `contents: read` | Check out your default branch, for its history and your policy file |
| `pull-requests: write` | Post the review and its comments |
| `issues: write` | Labels, the summary comment and the queue issue |
| `checks: write` | The check run |
| `actions: read` | Tell CI that passed from CI that's waiting for a maintainer's approval. Needed on a private repo |
| `statuses: read` *(after 0.3.0)* | Read CI that reports commit statuses. Needed on a private repo |

The `queue` job *(after 0.3.0)* asks for less. It can only read, apart from `issues: write` for the queue issue. It reads each PR's CI to say which are [ready to merge](triage.md#ready-to-merge).

## Pin the version

The example pins a release. To choose exactly when a new version reaches you, pin a commit instead: `stratum-org/stratum-open@<full commit SHA>`.
