# Upgrading

## What 0.3.0 doesn't have

0.3.0 is the latest release. These are on `main` and will be in the next one:

| Area | After 0.3.0 |
| --- | --- |
| Hosted models | `review.provider`, a summary that says who runs the model with `review.model: hosted`, and [room to think](models.md#a-hosted-model) before the answer |
| No model | `review.endpoint: off`, and `off` for the Action's `model-endpoint` |
| `gpt-oss` | Gets `logic_pass: true` and `context_lines: 10` by itself. [On 0.3.0, set them yourself](models.md#on-030-set-two-of-them-yourself) |
| ZAYA1.5 | Works on the runner, with its own setting |
| Your rules | `review.instruction_files` |
| What the model wrote | Marked "AI-generated", and `review.ai_summary: false` [leaves out its summary](policy.md#leave-out-the-models-summary) |
| Checks | `checks.install_time`, `checks.go_vet`, `checks.clippy`, `checks.build_bot_prs`, the rules `deps/malicious` and `heuristic/go-shell`, and `code/secret` on [values without quotes](checks.md#code) in `.env` files and Dockerfiles |
| Bandit | The Action installs it, and `checks.bandit` turns it off |
| Triage | `triage.ready_min_evidence`, `triage.require_sections`, `triage.contributor_note`, `triage.queue`, `triage.overlapping_prs`, `triage.agent_prs`, `review.agent_prs_logic_pass`, a label that [follows an edited description](triage.md#when-someone-edits-the-description), and a queue that updates after each review, says whose turn it is and lists the PRs that are [ready to merge](triage.md#ready-to-merge) |
| Merge queue | [Stratum's check on queued PRs](github-action.md#use-githubs-merge-queue), with the Action and the App |
| GitLab | MRs [past GitLab's own limits](gitlab.md#what-works-differently-from-github) are read in full, and a token that can't post fails the job |
| Action inputs | `head-checkout`, `triage-queue`, `sarif`, and the separate `queue` action |
| Command line | `mcp`, `review --staged`, `--fail-on`, `--sarif` and `--read-sarif`, `replay --format`, and the pre-commit hook |

To use them now, pin the Action to a commit on `main` instead of the release.

## After 0.3.0

When the next release is out, six things need your attention.

**The queue updates more often.** If you copied [the example workflow](../examples/stratum.yml), copy these changes from it:

1. `closed` and `converted_to_draft` in the `pull_request_target` types.
2. The `stratum` job's new `if:`, which doesn't start a review for those two.
3. The `queue` job. Keep its name, `Stratum triage queue`: Stratum uses it to leave that job out of a PR's CI.
4. `triage-queue: false` on the review step.

Uncomment the last two together. `triage-queue: false` without the `queue` job stops the daily rebuild.

**New permissions.** On a private repo, the workflow needs `actions: read` and `statuses: read`, and the `queue` job needs those and `checks: read`. If you run the App, give it "Actions: read" and "Commit statuses: read", and accept them where it's installed. Without the first, CI that's waiting for approval counts as passing. Without the others, a PR isn't listed as [ready to merge](triage.md#ready-to-merge) when Stratum can't read all of its CI.

**The App's model key.** If you run the App, `STRATUM_MODEL_API_KEY` isn't sent to a server that only a repo's `review.endpoint` names. Set `STRATUM_MODEL_ENDPOINT` to that server, or use [`review.provider`](models.md#a-hosted-model) in the repo's policy.

**The App's database.** If you run the App, stop it and copy its database before you upgrade: `/data/stratum.db` in the container, and `/data/stratum.db-wal` if it's there, which holds the newest entries. The new release changes the file's format when it first starts, and 0.3.0 can't open it after that. To go back, delete the `stratum.db` files the new release left before you put the copy back.

**Reviews with `gpt-oss` get slower and better.** They go from about 3.5 to 11.5 minutes. In a copied workflow, also raise the `stratum` job's `timeout-minutes` from 60 to 90: a job stopped at that limit posts no model review. To keep the old behavior, [turn the two settings off](models.md#a-faster-review).

**The output of `replay --json` changes.** `ci` becomes text (`"passed"`, `"failed"`, `"pending"`, `"held"` or `"none"`), or `null` when [it isn't known](try-it.md#what-a-replay-cant-tell-you), and `linked_issues` can hold text such as `"acme/other#5"` as well as numbers.

## To 0.3.0

**The command is `stratum-open`.** It was `stratum`. Change your scripts and cron jobs. The Action, the policy file and the `STRATUM_*` variables keep their names.

**Comment commands start with `/stratum`.** They were `@stratum`. In a copied workflow, change the job's `if:` from `contains(github.event.comment.body, '@stratum')` to `contains(github.event.comment.body, '/stratum ')`, with the space.

**If you use the engine from Python:** a file that moves to where a check does more is now checked in full. [Use it from Python](embedding.md#files-that-move) says what to pass.
