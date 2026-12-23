# Are triage's labels right? The protocol

This is item B2 of the [roadmap](https://github.com/stratum-org/stratum-open/issues/50). Stratum puts one of four labels on a PR, and nobody has measured how often they're right. This page settles what "right" means, which PRs are used, which numbers are reported and which result would count against a label. It was written on 23 December 2026, before any PR on the list was replayed.

- [prs.json](prs.json): the 1,169 pinned PRs, from 18 projects.
- [projects.csv](projects.csv): the 237 projects looked at, why each was left out, and what each rule cost.
- [triage_labels.py](../../triage_labels.py): picks the list, collects the labels, draws the PRs to read by hand and writes the summary.

**What was seen before this was settled.** To write the rules below, the titles, outcomes and last comments of a few hundred listed and unlisted PRs were read. No label of theirs was. The collector was tried on 5 PRs of `psf/requests` and `cli/cli`, which aren't on the list. A coding agent wrote the rules and this page, so a maintainer should read both before the run starts. After it starts, nothing here changes. What turns out to be wrong goes in `notes.md`.

## What `replay` judges

The collector calls the code behind `stratum-open replay`, with the default policy and no model. For each PR that is:

| Input | As of | What that lets in |
| --- | --- | --- |
| The diff, and the files read in full | The last commit | Everything the author fixed after a review. A merged PR is judged as merged, not as first pushed |
| CI | The moment it was closed | The same, and see the next section |
| Description | Today | Later edits, such as an issue linked when a maintainer asked for it |
| Draft or not | Today | Little: drafts are left out |
| Labels, the author's track record, the model's findings | Not used | Nothing. A live review can use all three |

So on many PRs `replay` answers "what would the label have been on the day it was closed", while a maintainer wants to know about the day it was opened. That can flatter the labels: review makes a PR look better, and reviewed PRs get merged.

To see how much, each PR is marked `unchanged` when nothing was pushed and the description wasn't edited later than an hour after it was opened. 597 PRs of the 1,169 are. For those, what `replay` reads is what Stratum would have read at the start, except CI. Every number is given for all PRs and for these. A commit made before the PR was opened and pushed later isn't noticed.

### CI that waited for approval: fix this before the run

GitHub holds the workflows of a first-time contributor's fork until a maintainer approves them. Stratum then says `needs a maintainer`. But a run nobody approves for 30 days expires, and GitHub marks it as failed. `replay` looks for `action_required`, so it no longer sees that the run was held at the time.

An example off the list: commit `1667efd1c4` of `psf/requests` had five workflows waiting from 2 November to 2 December. Asked today for its CI on 10 November, `ci_state_at` answers `passed`, because Read the Docs had reported a success and nothing else had run.

All PRs on the list were opened before October, so every hold on them has expired. The ones never approved are most likely PRs that were declined. With nothing else against them they would count as `ready` and wrong, where Stratum would have said `needs a maintainer`. **The run should wait until `replay` reads these as held.** A run that failed on its first attempt 30 days after it was created, with no check runs, is one. If it's made before that, `ready` looks worse than it is, and a verdict against it doesn't count. `low effort` isn't touched: triage asks for its signs before it asks whether CI is held.

## What each label promises, and what counts as right

| Label | What it promises a maintainer | Right | Wrong |
| --- | --- | --- | --- |
| `ready` | Start here: nothing in sight stops you from reviewing it | Merged | Declined |
| `low effort` | Leave it for last: it shows no sign of care | Declined | Merged |
| `needs work` | The author has something to fix first | Declined | Merged as it was judged |
| `needs a maintainer` | Someone with write access has to look at a certain thing | Can't tell | Can't tell |

"Declined" means that someone other than its author closed it without merging it. Neither outcome is a verdict on the label by itself:

- **Declined isn't bad.** A good PR is declined because the project doesn't want the feature, or because nobody has time. `ready` never promised that it would be merged. So a `ready` PR that was declined counts as wrong here, but the number to look at is how much more often `ready` PRs are merged than all PRs, not the share itself.
- **Merged isn't good as first pushed.** That's what the `unchanged` PRs are for.
- **`needs work` on a merged PR** can be a PR that was merged with a failing check. It's reported, without a verdict.
- **`needs a maintainer`** says what to look at, not how it ends. Only how common it is and how often those PRs were merged are reported.

When the outcome says nothing about the PR, it counts as "can't tell" and the PR is left out. The next section lists when that is.

## Which PRs are left out

The script takes the first rule that fits. The cost is over the 5,408 closed PRs read in the 18 chosen projects.

| Rule | How it's recognised | PRs |
| --- | --- | --- |
| No author | The account is gone | 2 |
| A bot's | GitHub says the author is a bot, or the name says so (`-bot`, `renovate`, ...) | 494 |
| A draft | Still a draft when it was closed | 152 |
| Another base branch | Not into the default branch. This leaves out most stacked PRs and backports | 369 |
| A backport | "backport", "cherry-pick" or a version in brackets, in the title or the branch | 4 |
| A revert | The title starts with "revert" or "reland", or the branch with `revert-` | 14 |
| A release | A title or a branch such as "release 1.4.0", "bump version" | 5 |
| Merged by its author | `mergedBy` is the author. Nobody else judged it, as far as GitHub shows | 1,318 |
| Merged by a bot for a maintainer | A merge queue merged it, and the author has write access | 0 |
| Closed by its author | The last close event is the author's | 336 |
| Closed by nobody known | The event names nobody | 2 |
| Landed by hand | A commit closed it, a label says "merged", or a comment of someone else says "merged in" with a commit | 2 |
| Superseded | A PR closed it, another PR's text says it replaces this one, or one of the last five comments says "duplicate of", "already fixed in", "in favour of" and the like | 109 |
| Closed by a bot or as stale | A bot closed it, or the comment says it's stale | 84 |

That leaves 2,517 of the 5,408: 1,940 merged and 577 declined.

The rules on comments are patterns, so they miss some and take too many:

- **What they miss.** In 60 declined PRs drawn from the list, 7 had in fact been replaced by another change (6% to 22%). They stay on the list as declined.
- **What they take wrongly.** Of 95 PRs left out as superseded, landed or stale, about 5 were plain refusals.

Both make every label look a little more random than it is, `ready` and `low effort` alike.

PRs that are still open aren't used: 479 opened in the same months in these projects, most of them in Bitcoin and Jellyfin. A PR nobody ever answers is missing from this benchmark.

## Projects

**The rule.** For each of ten languages (Python, JavaScript, TypeScript, Go, Rust, Java, C++, C#, PHP, Ruby) there are two sizes: 20,000 stars and more, and 4,000 to 8,000. For each of these 20, GitHub's 100 most starred projects with a push since 1 December 2026 are put in an order by a fixed seed, and the first that passes is taken, out of 25 at most. If none does, a second project of the other size is taken. A project passes when:

- it was never used to write or tune Stratum;
- its name doesn't say it's a list, a course or a template;
- among its newest 400 closed PRs opened from 1 April to 30 September 2026, the rules above leave at least 30 merged and 15 declined ones, and 10 merged ones by people without write access;
- at most 5% of its declined PRs were in fact merged by hand, so "merged" means merged;
- at least half of the PRs drawn change code.

To save requests, a project is given up after its newest 100 PRs if twice their rate wouldn't reach those numbers.

**What it gave.** C++, C# and Java had no project of the smaller size that passes, and have two large ones. PHP and Ruby have one project each, since none of the others tried passed.

| Project | Language, stars | PRs read | Merged / declined after the rules | On the list |
| --- | --- | --- | --- | --- |
| hacksider/Deep-Live-Cam | Python, 101k | 113 | 33 / 48 | 53 |
| xerrors/Yuxi | Python, 8k | 255 | 101 / 33 | 75 |
| mrdoob/three.js | JavaScript, 122k | 400 | 137 / 44 | 75 |
| uswds/uswds | JavaScript, 7k | 224 | 67 / 20 | 65 |
| laurent22/joplin | TypeScript, 58k | 400 | 156 / 50 | 69 |
| MrLesk/Backlog.md | TypeScript, 8k | 303 | 42 / 18 | 40 |
| binwiederhier/ntfy | Go, 36k | 140 | 35 / 16 | 39 |
| chenyme/grok2api | Go, 8k | 359 | 173 / 30 | 75 |
| dani-garcia/vaultwarden | Rust, 73k | 176 | 106 / 27 | 72 |
| agentgateway/agentgateway | Rust, 7k | 400 | 134 / 24 | 69 |
| alibaba/nacos | Java, 34k | 400 | 112 / 16 | 61 |
| kestra-io/kestra | Java, 31k | 400 | 83 / 19 | 64 |
| bitcoin/bitcoin | C++, 93k | 400 | 264 / 37 | 75 |
| fmtlib/fmt | C++, 26k | 148 | 71 / 32 | 70 |
| QuantConnect/Lean | C#, 23k | 371 | 116 / 74 | 75 |
| jellyfin/jellyfin | C#, 61k | 400 | 182 / 31 | 75 |
| coollabsio/coolify | PHP, 69k | 400 | 39 / 43 | 57 |
| lobsters/lobsters | Ruby, 5k | 119 | 89 / 15 | 60 |

**Projects used before.** The script leaves out 135: those of the lists in `benchmark/`, those of the PRs named in `agent_prs.yml`, and those whose PRs or templates were read while triage, the queue and `replay` were written (`TUNED_ON` in the script). Seven came up and were passed over. One on the list was seen before in another way: Nacos was one of the projects whose code the [Go shell check](../2026-12-22-go-shell/notes.md) was tried on. That check is off by default and its PRs weren't read.

**What the rule favours.** Taking only projects that decline 15 PRs or more, by someone else's hand, leaves out the many where the maintainers mostly merge their own work: 201 of the 237 fell to "too few". The 18 are busy projects with strangers' PRs, which is where triage is meant to help. They aren't an average of GitHub.

## Which PRs of a project

From each project, by the same seed:

- 15 merged PRs of first-time contributors,
- 30 other merged PRs,
- 30 declined PRs,

or all there are. A **first-time contributor** had no PR merged in the project when this one was opened, and has no write access as far as can be seen: GitHub doesn't call them owner, member or collaborator, and they never merged or closed someone else's PR among those read.

This draws declined PRs and first-time contributors more often than they occur. The numbers undo it: a PR counts for as many as it was drawn from (`weight` in prs.json). Then each project's weights are made to sum to 1, so that a project with 260 PRs says no more than one with 60. After that, 74% of an average project's PRs are merged.

2,000 PRs would have needed about 13,400 requests, close to four hours at 3,500 an hour. 1,169 need 7,808.

## What is reported

`triage_labels.py score` writes all of it to `summary.md`:

1. **Label against outcome**: the four labels by merged and declined, as drawn and as shares once the draw is undone.
2. **`ready`**: the share that was merged. **`low effort`** and **`needs work`**: the share that was declined.
3. Each of these **against two baselines**:
   - *Every PR gets the label.* If 74% of all PRs are merged, `ready` has to do better than 74%.
   - *Size alone.* In each project as many PRs as have the label, the smallest for `ready` and the largest for `low effort`. For `ready` also: every PR whose CI passed.
4. **`low effort` on merged PRs of first-time contributors**, beside the same for other outsiders and for people with write access.
5. All of it again for the PRs that are still as they were opened, and the counts for each project.

**Intervals.** PRs of one project are alike: the same maintainers, the same template, the same CI. So the 95% intervals are drawn over projects, not PRs: 10,000 times, 18 projects are drawn with replacement, each with all its PRs. A difference takes both shares from the same draw. With so few projects the plain percentiles are too narrow, and they're widened as a t interval is ("expanded percentile", Hesterberg 2015). On made-up projects like these, the interval held the true value 93% to 96% of the time.

## What would count against a label

Decided now. `score` applies it and prints the verdict.

**Too few to say**, if fewer than 30 PRs or 10 projects have the label.

**`ready` isn't to be trusted** if any of these holds:

1. It isn't shown to be merged more often than all PRs: the interval of the difference reaches 0 or below.
2. Size alone is right as often: the estimate of the difference is 0 or below.
3. On the PRs still as they were opened, it's merged no more often than all of those.

**`low effort` isn't to be trusted** if any of the same three holds, for declined PRs, or if:

4. Most of the PRs it's on were merged.
5. It may be on 10% or more of the merged PRs of first-time contributors: the interval's upper end is 10% or above. This one matters most, since it's the harm the label can do. With 264 such PRs, a label that hits 3% of them passes nearly always, one that hits 5% passes about 7 times in 10, and one that hits 10% passes 1 time in 20.

If a label fails, [docs/triage.md](../../../docs/triage.md) says so with the numbers, and:

- for `ready`, B3 has to give it a default for `ready_min_evidence` that passes on new PRs;
- for `low effort`, the proposal is `label_low_effort: false` by default until B4 has signals that pass.

The PRs that show a rule is bad can't also show that its replacement is good. A changed rule is measured on a new list: another `SEED`, with these 18 projects added to `TUNED_ON`.

## The PRs read by hand

An outcome can't say whether a PR was ready, only how it ended. So 120 PRs are read by a person.

- **Drawn** by `triage_labels.py sample`, once all labels are collected and before anyone runs `score`: 40 `ready`, 40 `low effort`, 20 `needs work` and 20 `needs a maintainer`, at most 4 of each from one project, by the seed and then shuffled. If a label has fewer, all of them.
- **Blind.** `read.csv` holds only the project and the number. The pages to read (`benchmark/.cache/triage-read.md`, not committed) show the title, description, size, CI and a link to the diff, but neither the label nor the outcome. The reader doesn't open the PR itself, where the outcome shows.
- **By whom.** A maintainer of Stratum Open reads all 120. A second person reads the first 40 in a copy of the file, and `notes.md` says how often the two agree. A coding agent may read them too, but then `notes.md` names it, and its marks aren't the ones scored.
- **The questions**, each answered `yes`, `no` or `can't tell`:
  - `start_review`: with an hour for this project, would you start reviewing this PR now, as it is? `no` means you'd send it back or leave it for last.
  - `checked`: does anything show that its author ran or tested the change?
- **Afterwards**, with the outcome in view, `why_closed` is filled in for the `ready` PRs that were declined: `visible` (the reason could be seen in the PR), `not wanted`, `no capacity`, `superseded` or `other`. Only `visible` ones are triage's mistakes. The summary counts them.

The marks are reported beside the outcomes and don't change the verdict. If the two disagree, for instance when the reader would start on most `ready` PRs that were declined, the summary's notes say that first.

## Running it

```sh
pip install -e '.[bandit]'
python benchmark/triage_labels.py run --out benchmark/results/2026-12-23-triage-labels --reserve 1500
```

- **Requests: 7,808**, and some more for PRs with over 100 check runs, moved files or workflows run again: say 8,500. That is 6 for every PR (the PR, its diff, check runs, statuses, workflow runs, commits) and one for each file that is read in full, 794 by the PRs' lists of files. On the 5 trial PRs the count was exact. With 1,500 of the 5,000 an hour left alone, it takes two and a half hours, most of it waiting.
- **It only reads**, and waits for the next hour when fewer than `--reserve` requests are left, or when GitHub asks it to slow down.
- **Stopped, it goes on** where it was when started again: one file per PR in `raw/`, and what's there isn't asked for twice. It ends with code 2 while some PRs couldn't be read.
- **One version.** It refuses to go on with another version of `stratum_open/` or Bandit than it began with, or without Bandit, which the Action installs.
- **It doesn't say what it finds**: it prints how far it is, never a label. Please don't open `raw/` before the hand-read marks are in.
- A PR that has a new commit or another outcome since it was pinned, or is gone, gets no label, and the summary counts it. The files leave out the authors' names.

Then `sample`, the reading, and `score`.

## What this can't show

- **A live review.** With a model, a track record and the PR's labels, Stratum can say something else. A project's own policy can too: only the defaults are measured.
- **The label a PR got first**, for the 572 PRs that changed later.
- **Whether the label helps.** A right label may still save nobody time. That needs maintainers who use it.
- **Why a PR was declined.** Joplin closes most strangers' PRs "due to limited review capacity", Jellyfin those that break its rules on AI, and Kestra those whose author didn't ask first. No label can see that, so `ready` can't reach 100%. The table by project and `why_closed` show how much of the error this is.
- **Other projects**: small ones, private ones, ones off GitHub, and ones that rarely decline a PR.
- **Small differences.** 18 projects give intervals some 10 to 20 points wide.
