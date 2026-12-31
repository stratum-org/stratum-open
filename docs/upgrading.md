# Upgrading

## To 0.4.2

From 0.4.0 or 0.4.1, change the version. Only a script or agent that counts on closed PRs being skipped needs another change: `stratum-open review` without `--post` [reviews them now](cli.md#try-it-on-a-pr-thats-already-closed), and `stratum-open gitlab --dry-run` and the MCP tool `triage_pr` answer for them too. From an older version, follow [To 0.4.0](#to-040) too.

## To 0.4.0

Seven things need your attention.

Change the version first, then your policy file. 0.3.0 can't read `review.endpoint: off`, and one value it can't read makes it use the defaults for the whole file.

On a public repo, check that [an Actions policy allows `pull_request_target`](github-action.md#2-on-a-public-repo-allow-its-trigger). GitHub has blocked that event by default since 2 December 2026, whatever version you use. On GitLab, set `STRATUM_OPEN_REF: v0.4.2` in the job.

**The queue updates more often.** If you copied [the example workflow](../examples/stratum.yml), copy these changes from it:

1. `closed` and `converted_to_draft` in the `pull_request_target` types.
2. The `stratum` job's new `if:`, which doesn't start a review for those two.
3. The `queue` job. Keep its name, `Stratum triage queue`: Stratum uses it to leave that job out of a PR's CI.
4. `triage-queue: false` on the review step.

Add the last two together. `triage-queue: false` without the `queue` job stops the daily rebuild.

If you run the App, it now keeps this queue too, which 0.3.0's App didn't. It opens an issue, "Stratum triage queue", in each repo it's on, about a minute after the first review or closed PR. To keep it out of a repo, set `triage.queue: false` in that repo's policy. You can do that before you upgrade: 0.3.0 ignores the key, with a warning.

**New permissions.** On a private repo, the workflow needs `actions: read` and `statuses: read`, and the `queue` job needs those and `checks: read`. If you run the App, give it "Actions: read" and "Commit statuses: read", and accept them where it's installed. Without the first, CI that's waiting for approval counts as passing. Without the second, a review can't read the PR's CI at all, so a PR whose CI fails can be labelled `ready`. A PR isn't listed as [ready to merge](triage.md#ready-to-merge) when Stratum can't read all of its CI.

**The App's model key.** If you run the App, `STRATUM_MODEL_API_KEY` isn't sent to a server that only a repo's `review.endpoint` names. Set `STRATUM_MODEL_ENDPOINT` to that server, or use [`review.provider`](models.md#a-hosted-model) in the repo's policy.

**The App's database.** If you run the App, stop it and copy its database before you upgrade: `/data/stratum.db` in the container, and `/data/stratum.db-wal` if it's there, which holds the newest entries. The new release changes the file's format when it first starts, and 0.3.0 can't open it after that. To go back, delete the `stratum.db` files the new release left before you put the copy back.

**Reviews with `gpt-oss` get slower and better.** They go from about 3.5 to 11.5 minutes. In a copied workflow, also raise the `stratum` job's `timeout-minutes` from 60 to 90: a job stopped at that limit posts no model review. To keep the old behavior, [turn the two settings off](models.md#a-faster-review).

**`review.skip_branches` skips only PRs from your repo's own branches.** PRs from forks are reviewed, whatever their branch is called. To skip a bot that works from a fork, use `review.skip_authors`.

**The output of `replay --json` changes.** `ci` becomes text (`"passed"`, `"failed"`, `"pending"`, `"held"` or `"none"`), or `null` when [it isn't known](try-it.md#what-a-replay-cant-tell-you), and `linked_issues` can hold text such as `"acme/other#5"` as well as numbers.

### What's new in 0.4.0

| Area | New |
| --- | --- |
| Hosted models | `review.provider`, a summary that says who runs the model with `review.model: hosted`, and [room to think](models.md#a-hosted-model) before the answer |
| No model | `review.endpoint: off`, and `off` for the Action's `model-endpoint` |
| `gpt-oss` | Gets `logic_pass: true` and `context_lines: 10` by itself |
| ZAYA1.5 | Works on the runner, with its own setting |
| Your rules | `review.instruction_files` |
| What the model wrote | Marked "AI-generated", and `review.ai_summary: false` [leaves out its summary](policy.md#leave-out-the-models-summary) |
| Checks | `checks.install_time`, `checks.go_vet`, `checks.clippy`, `checks.build_bot_prs`, the rules `deps/malicious` and `heuristic/go-shell`, and `code/secret` on [values without quotes](checks.md#code) in `.env` files and Dockerfiles |
| Bandit | The Action installs it, and `checks.bandit` turns it off |
| Triage | `triage.ready_min_evidence`, `triage.require_sections`, `triage.contributor_note`, `triage.queue`, `triage.overlapping_prs`, `triage.agent_prs`, `triage.labels.agent_written`, `review.agent_prs_logic_pass`, a label that [follows an edited description](triage.md#when-someone-edits-the-description), and a queue that updates after each review, says whose turn it is and lists the PRs that are [ready to merge](triage.md#ready-to-merge) |
| Merge queue | [Stratum's check on queued PRs](github-action.md#use-githubs-merge-queue), with the Action and the App |
| GitLab | MRs [past GitLab's own limits](gitlab.md#what-works-differently-from-github) are read in full, and a token that can't post fails the job |
| Action inputs | `head-checkout`, `triage-queue`, `sarif`, and the separate `queue` action |
| Command line | `mcp`, `review --staged`, `--fail-on`, `--sarif` and `--read-sarif`, `replay --format`, and the pre-commit hook |

## To 0.3.0

**The command is `stratum-open`.** It was `stratum`. Change your scripts and cron jobs. The Action, the policy file and the `STRATUM_*` variables keep their names.

**Comment commands start with `/stratum`.** They were `@stratum`. In a copied workflow, change the job's `if:` from `contains(github.event.comment.body, '@stratum')` to `contains(github.event.comment.body, '/stratum ')`, with the space.

**If you use the engine from Python:** a file that moves to where a check does more is now checked in full. [Use it from Python](embedding.md#files-that-move) says what to pass.
