# Triage

Triage gives each PR one label, so you can choose where to start. It's off until you turn it on:

```yaml
triage:
  enabled: true
```

| Label | What it tells you |
| --- | --- |
| `triage: ready` | Nothing found that needs fixing first. Review it. |
| `triage: needs work` | The author has something to fix first. |
| `triage: low effort` | There's little sign the change was checked. |
| `triage: needs a maintainer` | It touches something only a maintainer should decide on. |

**`ready` doesn't mean "merge it".** It means nothing else fits. By default, a PR can be `ready` with no tests and no CI, as long as nothing counts against it. You can [ask for more](#ask-more-of-ready).

The reasons are always in the summary comment, and `/stratum triage` repeats them.

## How the label is picked

Stratum asks these questions in order and stops at the first yes:

```mermaid
flowchart TD
    a("Does a finding need a maintainer?") -- yes --> human["needs a maintainer"]
    a -- no --> b("Is something wrong for the author to fix?")
    b -- yes --> work["needs work"]
    b -- no --> c("Three or more signs of low effort?")
    c -- yes --> low["low effort"]
    c -- no --> d("Is CI waiting for approval?")
    d -- yes --> human2["needs a maintainer"]
    d -- no --> e("Fewer good signs than you ask for?")
    e -- yes --> low2["low effort"]
    e -- no --> ready["ready"]
```

**A finding that needs a maintainer** is one the [checks page](checks.md) marks "needs a maintainer": a workflow change, a new dependency, a protected path. It comes first, so a PR with failing CI *and* a new dependency is `needs a maintainer`.

**Something for the author to fix** is failing CI, a serious finding, a change that isn't what its description says, a missing issue where you [require one](#require-a-linked-issue), or a [section you ask for](#ask-for-sections-in-the-description) that's missing or empty. A serious finding is any critical one, or a high one from a check. A high finding from the model alone doesn't count, since the model is wrong too often to send someone's PR back.

**Signs of low effort.** It takes three. One or two change nothing:

- the description is empty or under 40 characters, not counting a template's comments and checkboxes;
- no linked issue;
- code changed, and no test was added or updated (only taking tests out doesn't count as changing them, and an image or another binary file isn't code);
- if you allow it, a [track record](project-history.md#track-records) where half or more of the author's recent merged PRs were later reverted or fixed.

**Good signs**, listed as "In its favour": CI passes, a linked issue, tests changed, the change matches its description. The last one is the model's word, so it's marked "AI-generated", and it doesn't count with [`review.ai_summary: false`](policy.md#leave-out-the-models-summary).

## How often the labels are right

Measured on 1,097 closed PRs of 16 busy projects that Stratum was never tuned on, with the default policy and no model. Each PR was judged as it was when it was closed, not when it was opened:

- **`ready`:** 89% were merged (95% interval 85% to 93%), against 81% of all PRs there. **But PRs whose CI passed did just as well.** If your project has CI, a green check tells you as much.
- **`low effort`:** too rare to say. 14 PRs had it, and 7 of those were merged, so look at the PR before you close it.
- **`needs work` and `needs a maintainer`:** counted, but not judged.

**A declined PR can look ready.** Two coding agents read 16 `ready` PRs that were declined, without being told so, and both would have started on 13 of them. No person read them, and no maintainer checked any of this.

[The results](../benchmark/results/2026-12-23-triage-labels/summary.md) have every number and what they don't show. To see how the labels do on your own PRs, [run a replay](try-it.md).

## Try it

Choose what a PR looks like. The answers come from Stratum's own triage code, run on every combination when this site was built.

```{triage-explorer}
(This part works on the docs site only.)
```

## Ask more of ready

*(after 0.3.0)* `triage.ready_min_evidence` sets how many good signs `ready` needs, out of four:

```yaml
triage:
  enabled: true
  ready_min_evidence: 2
```

A PR with fewer is `low effort`. What Stratum can't know yet, such as CI that's still running, isn't held against it. A docs-only PR can't get the sign for tests, and without a model or with `review.ai_summary: false` no PR can get the one for its description, so be careful with 3 or 4.

Turning `label_low_effort` off turns this off too.

## Require a linked issue

```yaml
triage:
  enabled: true
  require_linked_issue: true
  close_without_issue: true   # optional: close the PR too, with a comment saying why
```

With `require_linked_issue`, a PR with no linked issue is `needs work`. Closing is separate, and off by default. Stratum never closes a PR that needs a maintainer, and never closes one because GitHub failed to say whether it has an issue.

## Ask for sections in the description

*(after 0.3.0)* If your PR template has sections that every PR should fill in, name them:

```yaml
triage:
  enabled: true
  require_sections: ["AI disclosure", "How was it tested"]
```

A PR whose description lacks one of these headings, or has no answer under it, is `needs work`, and the reason names the section. Stratum sees that something is written there, not whether it's true, and never closes a PR for it.

Name each section as your template does. The heading's level, case, emoji and punctuation don't matter, nor does anything in parentheses: `### 🤖 AI Disclosure (required)` counts, and so does a line such as `**AI disclosure:** none`.

Blank lines, `<!-- comments -->` and boxes nobody ticked aren't an answer. Text indented right under a box is part of that box. So in your template:

- Keep the instructions in comments. As plain text, they'd count as an answer.
- Give "no" a box of its own, such as "No AI was used".
- Make each section a `#` heading, or a label in a list (`- **AI disclosure:**`). After a label outside a list, the next label's text counts as an answer.

Like `require_linked_issue`, this goes for every PR Stratum reviews, yours and a bot's included. `review.skip_bots` and `review.skip_authors` leave some out, but then Stratum doesn't review them at all.

Once the author fills it in, the label [can follow the edit](#when-someone-edits-the-description).

To see how many of your merged PRs this would have sent back, commit the key with `enabled: false` and [run a replay](try-it.md).

## When someone edits the description

*(after 0.3.0)* Stratum sorts the PR again when its title or description is edited, and updates the label and the summary. It asks the model nothing.

- **The GitHub App** does this by itself.
- **The Action** does it once you [add `edited` to the workflow](github-action.md#update-labels-when-the-description-changes).
- **On GitLab**, an edit starts no pipeline, so the label waits for the next one.

Otherwise, the label changes at the next push, or when a maintainer comments `/stratum review`.

Some things still wait for the next review:

- **What the model said of the description.** If it said the code doesn't do what the description says, that stands until it judges the new text or the next push, also through a review in which it doesn't answer. If you've turned the model off since, `/stratum review` drops it too. If it said they match, that no longer counts.
- **Closing a PR** that has no linked issue.
- **An edit by a bot**, and an edit that changes the base branch.

## Say where to get help

*(after 0.3.0)* The reasons say what's wrong. `triage.contributor_note` adds who to ask, or what to read:

```yaml
triage:
  enabled: true
  contributor_note: "Stuck? Ask in [Discussions](https://github.com/acme/widget/discussions)."
```

The summary comment shows it under the reasons when the label is `needs work` or `low effort`:

> **From the maintainers:** Stuck? Ask in [Discussions](https://github.com/acme/widget/discussions).

It's posted as you write it, Markdown included. So an `@name` in it pings that person on every such PR.

## PRs from first-time contributors

GitHub holds their CI until a maintainer approves it. Untested code is never `ready`, so such a PR is `needs a maintainer`, unless it has something to fix or shows little effort.

After you approve the workflows and they finish, the label updates if you [set up `workflow_run`](github-action.md#update-labels-when-ci-finishes). Otherwise comment `/stratum review`.

## The triage queue

Stratum keeps one issue, "Stratum triage queue", that lists every open PR by label. `ready` comes first. Within a label, small PRs with good signs come before large ones without. PRs that close the same issue are listed together near the top, so you can pick one before you review both.

Drafts aren't listed. Rebuilding it calls no model.

- On 0.3.0, the daily run rebuilds it.
- After 0.3.0, it's also rebuilt after each review and when a PR closes, if you add [the `queue` job](upgrading.md#after-030).

`triage.queue: false` *(after 0.3.0)* stops the rebuilds. Close the issue yourself.

### Ready to merge

*(after 0.3.0)* The first section lists the PRs that are ready to merge. The one approved first comes first. A PR is in it when all of these are true:

- **Someone with write access approved the code as it is now,** and no request for changes stands.
- **Its CI passed on the newest commit.** CI that's failing, still running, waiting for approval or can't be read isn't passing.
- **It has no conflict,** and no review thread on that code is open.
- **Stratum reviewed that commit,** its check there didn't fail, and the PR isn't `needs work`. If only its CI made it `needs work` and that passes by now, it's listed.

Stratum doesn't merge these PRs or add them to a merge queue. GitHub can still ask for more, such as a second approval.

**A repo with no CI never has this section,** since nothing says that the newest commit works. The line of an approved PR still says so.

Each PR is listed once, so one that's here isn't under its label too. It can also be named with the PRs for the same issue, or under "May be done already?": look there before you merge it.

An approval doesn't rebuild the queue, and neither does CI that ends, unless you [set up `workflow_run`](github-action.md#update-labels-when-ci-finishes). The section follows at the next rebuild, once a day at the latest with the Action.

If it stays empty, check that your workflow or App has [the permissions to read CI](upgrading.md#after-030).

### Whose turn it is

*(after 0.3.0)* A PR's line also says whose turn it is, when its page makes that clear:

| The line says | When |
| --- | --- |
| `waiting for the author: changes requested` | Someone with write access asked for changes, and since then the author hasn't changed the code or commented on the PR. A reply inside a review thread isn't seen |
| `approved by a maintainer` | Someone with write access approved the code as it is now, no request for changes stands, no review thread on that code is open, and it has no conflict. If it isn't under [Ready to merge](#ready-to-merge), look at its checks first |
| `merge conflict for the author to resolve` | It can't be merged as it is. It may still be waiting for your review too |

Otherwise the line says nothing about it. An approval by a bot, or by someone without write access, doesn't count, and a PR isn't called approved while it's `needs work`, or its CI fails or waits for a maintainer. Failing CI is known only on a PR that Stratum has reviewed, so look at the checks of the others. A review by itself doesn't rebuild the queue, so a line can be behind until the next rebuild.

*(after 0.3.0)* **May be done already?** lists the PRs whose linked issues were all closed as completed after the PR was opened. Often another PR fixed them, but sometimes an issue was closed by mistake, so look before you close the PR. Stratum doesn't close it.

### PRs that change the same lines

*(after 0.3.0)* Two people sometimes fix the same thing without linking an issue. With `triage.overlapping_prs: true`, a PR's line in the queue also says `changes some of the same lines as #12`. It's off by default.

It means that both PRs change or remove the same existing lines, and that these are at least a quarter of the existing lines the smaller PR changes. It doesn't say the PRs do the same thing, so look at both: often they're two fixes for one problem, and sometimes they'll only conflict.

- **Both PRs need a review first**, made with the key on. The queue compares them as they were at their last review, so a PR that's open when you turn the key on counts from its next one.
- **Lines a PR only adds don't count.** Two fixes that each add a line in the same place aren't found.
- **Left out:** two PRs by one author, which are usually a series, PRs to different base branches, files in `review.ignore_paths`, and a PR whose diff changes more than 1,000 existing lines.
- It costs no request and no model call. The summary comment [keeps a hash of each line](data.md).

GitLab has no queue, so the key does nothing there.

## PRs written by coding agents

*(after 0.3.0)*

Coding agents such as Copilot, Devin and Cursor sign the PRs they open, and Stratum can read those signatures. It doesn't guess from the code.

| Sign | Example | Strength |
| --- | --- | --- |
| The author is an agent's account | `devin-ai-integration[bot]` | Strong |
| A commit is by an agent, or names one as co-author | `cursoragent@cursor.com` | Strong |
| The description has an agent's footer | A link to a Codex task | Medium |
| The branch is named the way an agent does it | `copilot/...` | Weak |
| The PR changes files that steer agents | `AGENTS.md` | Weak |

One strong or medium sign makes the PR *likely* written by an agent. Weak signs alone only add a line to the summary.

**This is for sorting, not for keeping agents out.** Anyone can remove every one of these signs, and someone who used an editor's completions leaves none.

Each of these is off by default:

| Key | On a PR likely written by an agent |
| --- | --- |
| `triage.agent_prs.label` | Adds a second label, `triage: agent-written` |
| `triage.agent_prs.needs_maintainer` | Makes it `needs a maintainer` |
| `triage.agent_prs.require_tests` | Makes it `needs work` if it changes code and no test |
| `review.agent_prs_logic_pass` | Has the model look once more for logic errors |

The agents it knows are in [agent_prs.yml](../stratum_open/agent_prs.yml), each with a public example. To add one, open a PR there.
