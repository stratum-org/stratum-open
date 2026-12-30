# Troubleshooting

Start with the summary comment. **Couldn't do everything** and the folded **What was reviewed** usually say what went wrong. If there's no summary, look at the job's log in the Actions tab.

## The workflow doesn't start

**It fails at once on every PR in a public repo.** GitHub blocks `pull_request_target` on public repos unless you allow it. See [step 2 of the setup](github-action.md#2-on-a-public-repo-allow-its-trigger).

**It doesn't run on a PR that adds the workflow.** `pull_request_target` uses the workflow from your default branch. Merge it first, then open another PR.

**It runs, but there's no review.** The PR may be a draft, which is skipped by default, or match one of your [`skip_` settings](policy.md#which-prs-are-reviewed). The job's log says which. `/stratum review` reviews it anyway.

## My settings do nothing

**The file isn't on the default branch yet.** A change to the policy counts only after it's merged.

**The file has a mistake.** One invalid value makes Stratum use the defaults for everything. The summary then says "the defaults, because `.stratum/policy.yml` couldn't be used". Run `stratum-open policy check` to find it.

**Your release doesn't have that key.** Stratum ignores a key it doesn't know, with a warning in the summary. [Upgrading](upgrading.md) lists the keys that came with the latest release.

## There's no label

- "Labels are off in this project's policy": set `triage.enabled: true`.
- Drafts don't get one.

## The label is out of date

CI finished after Stratum did, or someone edited the description. Set up [`workflow_run`](github-action.md#update-labels-when-ci-finishes) or [`edited`](github-action.md#update-labels-when-the-description-changes), or comment `/stratum review`.

## The check is neutral, and I see no high finding

The review was incomplete: a model call failed or was cut off, a finding could be about any of several files, or a file couldn't be read. The summary says which under "Couldn't do everything".

## A PR waits in the merge queue, or falls out of it

**It waits for Stratum's check until GitHub gives up.** The workflow needs [the `merge_group` trigger](github-action.md#use-githubs-merge-queue), and the App needs the merge group event.

**Stratum's check fails there.** It says why. When it's the PR's own result, fix the finding or [ignore it](commands.md), then add the PR to the queue again.

## The model failed or didn't finish

**Most calls fail.** Stratum couldn't reach the server, or the server doesn't have that model. Check the endpoint and the model's name. For a server on a private network, the runner has to be on that network too.

**"took longer than … to answer."** Stratum reached the server, but the model was still working when the time limit ran out. This is common for a large model on a CPU. Use a smaller model, or see [the faster settings](models.md#a-faster-review).

**Answers are cut off, or aren't what Stratum asked for.** This is common with models that think first, because the thinking uses up the room for the answer. Set `review.reasoning: low` or `off`.

**The key isn't accepted (401), the account has no credit (402), or the call isn't allowed (403).** The hosted model's company refused the call. Check the secret you pass as `model-api-key` (`STRATUM_MODEL_API_KEY` outside the Action), and the account it belongs to. A 403 can also be about what was sent, such as a PR that OpenRouter's moderation flags; the company's own words are in the summary. "There's no key" means the secret is empty or was never passed, and nothing was sent. "It needs a key" means the server wants one and got none. If you run the App and its key is set, also set `STRATUM_MODEL_ENDPOINT` to that server: the App doesn't send its key to a server that only a repo's `review.endpoint` names. Every repo the App is on then uses that server. For one repo and [a listed company](models.md#a-hosted-model), set `review.provider` in the repo's policy instead.

**"Stopped sending … to the model on this commit."** The model gave no usable answer for that file twice, so Stratum stopped trying. Push a commit or comment `/stratum review` to try again.

**The job was stopped at 90 minutes.** That's the example's limit, and a very large PR can reach it. Use [the faster settings](models.md#a-faster-review).

## The model finds nothing useful

If you didn't choose a model, you may be on `qwen2.5-coder:7b`, which found 1 of 39 planted bugs. The summary names the model it used. See [Models](models.md).

## The model's finding is on the wrong file

Models sometimes shorten a path, say from `web/util.py` to `util.py`. When a PR changes both, Stratum looks for the code the finding quotes. If both files show that code, or the model quoted none, the finding goes to the file with exactly the path it named.

## A finding stays after I fixed it

**It's from the model.** It closes when the code it points at changes. If you fixed the problem somewhere else, the finding stays. Hide it with `/stratum ignore`.

**The file's diff can't be read.** GitHub leaves out very large diffs, and git treats a file with even one NUL byte as binary. What was found there stays until the diff can be read. The summary names the file.

**Its check didn't read the file this time.** The check crashed, say, or the code no longer parses or builds, so nothing says it's fixed. "What was reviewed" in the summary lists what was kept for this reason. It closes when its line changes, or once the check reads the file and no longer finds it. A dependency in such a file is still looked up again. The checks for unknown and removed names can't read a file whose changes no longer apply to the default branch, so update the PR's branch. They keep a finding too while another file the PR changes, which defines or uses the name, can't be read. If a check keeps failing, hide the finding with `/stratum ignore`, or turn the check off.

## A command does nothing

See [When nothing happens](commands.md#when-nothing-happens). If it was a reply on a PR from a fork, [use the finding's ID instead](commands.md#on-a-pr-from-a-fork).

## A 👎 changes nothing

With the Action, votes count only with `review.learn_from_history: true`. They also have to come from someone with write access, and they take effect on the next push. [A rule needs 5 votes](tuning.md#teach-it-what-you-reject) before it's hidden.

## Some files weren't read

Several checks read at most 20 files in full per PR, and the model gets at most `review.max_chunks` chunks. The summary names what was left out. Splitting the PR helps, and so does raising `max_chunks` if you can wait.

## Still stuck

[Open an issue](https://github.com/stratum-org/stratum-open/issues) with the text of "What was reviewed" and the job's log. Remove anything private first. For a security problem, [report it privately](security.md#report-a-vulnerability).
