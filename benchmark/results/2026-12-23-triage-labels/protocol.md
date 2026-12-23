# Are triage's labels right? The protocol

This is item B2 of the [roadmap](https://github.com/stratum-org/stratum-open/issues/50). Stratum puts one of four labels on a PR, and nobody has measured how often they're right. This page settles what "right" means, which PRs are used, which numbers are reported and which result would count against a label. It was written on 23 December 2026 and corrected on 24 December, before any PR on the list was replayed.

- [prs.json](prs.json): the 1,243 pinned PRs, from 19 projects.
- [projects.csv](projects.csv): the 242 projects looked at, why each was left out, and what each rule cost.
- [triage_labels.py](../../triage_labels.py): picks the list, collects the labels, draws the PRs to read and writes the summary.
- [reading.md](reading.md): the instructions for the two agents that read the sample.

**Who decided this.** One coding agent wrote the rules and this page, and another looked for what is wrong with them and corrected it. **No maintainer approved them, the thresholds included.** After the run starts, nothing here changes. What turns out to be wrong goes in `notes.md`.

**What was seen before it was settled.** The titles, outcomes and last comments of a few hundred listed and unlisted PRs were read. No label of theirs was. The collector was tried on 5 PRs of `psf/requests` and `cli/cli`, which aren't on the list.

## What `replay` judges

The collector calls the code behind `stratum-open replay`, with the default policy and no model. For each PR that is:

| Input | As of | What that lets in |
| --- | --- | --- |
| The diff, and the files read in full | The last commit | Everything the author fixed after a review. A merged PR is judged as merged, not as first pushed |
| CI | The moment it was closed | The same, and see the next section |
| Title and description | Today | Edits made before it was closed, such as an issue linked when a maintainer asked for it. PRs whose description was edited after that are left out. A title changed after it isn't noticed |
| Draft or not | Today | Little: drafts are left out |
| Labels, the author's track record, the model's findings | Not used | Nothing. A live review can use all three |

So on many PRs `replay` answers "what would the label have been on the day it was closed", while a maintainer wants to know about the day it was opened. That can flatter the labels: review makes a PR look better, and reviewed PRs get merged.

To see how much, each PR is marked `unchanged` when nothing was pushed and the description wasn't edited later than an hour after it was opened. 613 PRs of the 1,243 are. For those, what `replay` reads is what Stratum would have read at the start, except CI. Every number is given for all PRs and for these. A commit made before the PR was opened and pushed later isn't noticed.

### CI that waited for approval: the run needs a fix first

GitHub holds the workflows of a first-time contributor's fork until a maintainer approves them. Stratum then says `needs a maintainer`. But a run nobody approves for 30 days expires, and GitHub marks it as failed. When this was written, `replay` looked only for `action_required`, so it no longer saw that such a run was held at the time.

An example off the list: commit `1667efd1c4` of `psf/requests` had five workflows waiting from 2 November to 2 December. Asked on 23 December for its CI on 10 November, `ci_state_at` answered `passed`, because Read the Docs had reported a success and nothing else had run.

All PRs on the list were opened before October, so every hold on them has expired. The ones never approved are most likely PRs that were declined. With nothing else against them they would count as `ready` and wrong, where Stratum would have said `needs a maintainer`.

**The fix is made in `stratum_open/github/api.py` in a change of its own. The commit the collection runs on must include it**, and `raw/run.json` says which commit that was. Before the run starts, `ci_state_at` has to answer `held` for the example above. Numbers from a commit without the fix don't count.

## What each label promises, and what counts as right

| Label | What it promises a maintainer | Right | Wrong |
| --- | --- | --- | --- |
| `ready` | Start here: nothing in sight stops you from reviewing it | Merged | Declined |
| `low effort` | Leave it for last: it shows no sign of care | Declined | Merged |
| `needs work` | The author has something to fix first | Declined | Merged as it was judged |
| `needs a maintainer` | Someone with write access has to look at a certain thing | Can't tell | Can't tell |

"Declined" means that someone other than its author closed it without merging it, and that it wasn't left out by the rules below. Neither outcome is a verdict on the label by itself:

- **Declined isn't bad.** A good PR is declined because the project doesn't want the feature, or because nobody has time. `ready` never promised that it would be merged. So a `ready` PR that was declined counts as wrong here, but the number to look at is how much more often `ready` PRs are merged than all PRs of the same projects, not the share itself.
- **Merged isn't good as first pushed.** That's what the `unchanged` PRs are for.
- **Many projects merge only what passes CI.** So a failing check makes `needs work` right and `ready` better, whatever triage adds. That's why `ready` is also compared with CI alone. The verdict doesn't depend on that comparison, but if CI alone does as well, `notes.md` says so first.
- **`needs work` on a merged PR** can be a PR that was merged with a failing check. It's reported, without a verdict.
- **`needs a maintainer`** says what to look at, not how it ends. Only how common it is and how often those PRs were merged are reported.

When the outcome says nothing about the PR, it counts as "can't tell" and the PR is left out. The next section lists when that is.

## Which PRs are left out

The script takes the first rule that fits. The cost is over the 5,994 closed PRs read in the 19 chosen projects.

| Rule | How it's recognised | PRs |
| --- | --- | --- |
| No author | The account is gone | 2 |
| A bot's | GitHub says the author is a bot, or the name says so (`-bot`, `renovate`, ...) | 447 |
| A draft | Still a draft when it was closed | 182 |
| Another base branch | Not into the default branch. This leaves out most stacked PRs and backports | 544 |
| A backport | "backport", "cherry-pick" and the like, in the title or the branch | 6 |
| A revert | The title starts with "revert" or "reland", or the branch with `revert-` | 15 |
| A release | A title or a branch such as "release 1.4.0", "bump version" | 6 |
| Merged by its author | `mergedBy` is the author | 1,377 |
| Merged by a bot for a maintainer | A merge queue merged it, and the author has write access | 0 |
| Closed by its author | The last close event is the author's | 389 |
| Closed by nobody known | The event names nobody | 2 |
| Edited after it was closed | The description was changed after the PR was closed, and `replay` would read the new one | 65 |
| Landed by hand | A commit closed it, a label says "merged", or a comment of someone else says "merged in" with a commit | 3 |
| Superseded | A PR closed it, another PR's text says it replaces this one, or one of the last five comments says "duplicate of", "already fixed in", "in favour of", "fixed differently" and the like | 150 |
| Closed by a bot or as stale | A bot closed it, or the comment says it's stale | 60 |

That leaves 2,746 of the 5,994: 2,182 merged and 564 declined.

**What a sceptic should know about these rules:**

- **"Merged by its author" isn't "seen by nobody".** Of 60 such PRs drawn at random, someone else had approved 15. They're left out all the same: their authors have write access, and don't wait in the queue that triage sorts.
- **"Edited after it was closed" stops a leak.** One declined PR's description was 836 characters long when it was closed and is "kj" now. That reads as an empty description, one of the signs of `low effort`, and nobody could see it at the time.
- **"Closed by a bot" takes out the PRs a project's own gate refused**: 30 by Coolify's quality check, 16 by Joplin's check of titles, 4 by Bitcoin's spam filter. Nobody judged them, and many were opened again. Counting them as declined could make `low effort` look better and `ready` worse; how much isn't known.
- **"Closed by its author" takes out some refusals**: of 5 read, one was closed after a maintainer had spoken against it.
- **"Declined" still holds PRs that were really replaced by another change.** The rules on comments are patterns. In 60 declined PRs drawn from the list, 7 had been replaced (12%, 6% to 22%). In the other direction, 3 of 40 left out as superseded were plain refusals. Both make every label look a little more random than it is, `ready` and `low effort` alike.
- **"Declined" and "merged" do mean that.** In the commits of the 19 default branches since April, about 8 of the 465 declined PRs look as if the same change was made under the same title or issue, and 6 of the merged ones were reverted later. They stay on the list as they are.

PRs that are still open aren't used: 596 opened in the same months in these projects, most of them in Bitcoin, Jellyfin and rclone. A PR nobody ever answers is missing from this benchmark.

## Projects

**The rule.** For each of ten languages (Python, JavaScript, TypeScript, Go, Rust, Java, C++, C#, PHP, Ruby) there are two sizes: 20,000 stars and more, and 4,000 to 8,000. For each of these 20, GitHub's 100 most starred projects with a push since 1 December 2026 are put in an order by a fixed seed, and the first that passes is taken, out of 25 at most. If none does, a second project of the other size is taken. A project passes when:

- it was never used to write or tune Stratum;
- its name doesn't say it's a list, a course or a template;
- among its newest 400 closed PRs opened from 1 April to 30 September 2026, the rules above leave at least 30 merged and 15 declined ones, and 10 merged ones by people without write access;
- at most 5% of its declined PRs were in fact merged by hand, so "merged" means merged;
- at least half of the PRs drawn change code.

To save requests, a project is given up after its newest 100 PRs if twice their rate wouldn't reach those numbers.

**What it gave.** C++, C#, Java and PHP had no project of the smaller size that passes, and have two large ones. Ruby has one project, since none of the others tried passed.

| Project | Language, stars | PRs read | Merged / declined after the rules | On the list |
| --- | --- | --- | --- | --- |
| hacksider/Deep-Live-Cam | Python, 101k | 113 | 32 / 45 | 53 |
| xerrors/Yuxi | Python, 8k | 255 | 99 / 30 | 75 |
| mrdoob/three.js | JavaScript, 122k | 400 | 133 / 42 | 75 |
| uswds/uswds | JavaScript, 7k | 224 | 66 / 20 | 65 |
| laurent22/joplin | TypeScript, 58k | 400 | 153 / 49 | 69 |
| MrLesk/Backlog.md | TypeScript, 8k | 303 | 42 / 18 | 40 |
| rclone/rclone | Go, 62k | 326 | 234 / 16 | 61 |
| chenyme/grok2api | Go, 8k | 359 | 172 / 26 | 71 |
| dani-garcia/vaultwarden | Rust, 73k | 176 | 108 / 27 | 72 |
| agentgateway/agentgateway | Rust, 7k | 400 | 132 / 23 | 68 |
| alibaba/nacos | Java, 34k | 400 | 111 / 16 | 61 |
| kestra-io/kestra | Java, 31k | 400 | 81 / 17 | 62 |
| bitcoin/bitcoin | C++, 93k | 400 | 260 / 36 | 75 |
| fmtlib/fmt | C++, 26k | 148 | 70 / 23 | 62 |
| QuantConnect/Lean | C#, 23k | 371 | 116 / 74 | 75 |
| jellyfin/jellyfin | C#, 61k | 400 | 182 / 31 | 75 |
| coollabsio/coolify | PHP, 69k | 400 | 38 / 32 | 57 |
| livewire/livewire | PHP, 24k | 400 | 64 / 24 | 67 |
| lobsters/lobsters | Ruby, 5k | 119 | 89 / 15 | 60 |

**Projects used before.** The script leaves out 135: those of the lists in `benchmark/`, those of the PRs named in `agent_prs.yml`, and those whose PRs or templates were read while triage, the queue and `replay` were written (`TUNED_ON` in the script). Twelve came up and were passed over. One on the list was seen before in another way: Nacos was one of the projects whose code the [Go shell check](../2026-12-22-go-shell/notes.md) was tried on. That check is off by default and its PRs weren't read.

**What the rule favours.** Taking only projects that decline 15 PRs or more, by someone else's hand, leaves out the many where the maintainers mostly merge their own work: 199 of the 242 fell to "too few". The 19 are busy projects with strangers' PRs, which is where triage is meant to help. They aren't an average of GitHub.

## Which PRs of a project

From each project, by the same seed:

- 15 merged PRs of first-time contributors,
- 30 other merged PRs,
- 30 declined PRs,

or all there are. A **first-time contributor** had no PR merged in the project when this one was opened, and has no write access as far as can be seen: GitHub doesn't call them owner, member or collaborator, and they never merged or closed someone else's PR among those read.

This draws declined PRs and first-time contributors more often than they occur. The numbers undo it: a PR counts for as many as it was drawn from (`weight` in prs.json). Then each project's weights are made to sum to 1, so that a project with 260 PRs says no more than one with 60. After that, 77% of an average project's PRs are merged.

2,000 PRs would have needed about 13,400 requests, close to four hours at 3,500 an hour. 1,243 need 8,246.

## What is reported

`triage_labels.py score` writes all of it to `summary.md`:

1. **Label against outcome**: the four labels by merged and declined, as drawn and as shares once the draw is undone.
2. **`ready`**: the share that was merged. **`low effort`** and **`needs work`**: the share that was declined.
3. Each of these **against two baselines**, both in the same projects as the label and in the same proportion:
   - *Every PR gets the label.* If 77% of all PRs are merged, `ready` has to do better than 77%. And if `ready` is mostly on PRs of projects that merge 90%, it has to do better than that: a label that is only more common where more is merged says nothing about a PR.
   - *Size alone.* In each project as many PRs as have the label, the smallest for `ready` and the largest for `low effort`. For `ready` also: every PR whose CI passed, in the projects that have any.
4. **`low effort` on merged PRs of first-time contributors**, beside the same for other outsiders and for people with write access.
5. All of it again for the PRs that are still as they were opened, and the counts for each project.

**Intervals.** PRs of one project are alike: the same maintainers, the same template, the same CI. So the 95% intervals are drawn over projects, not PRs: 10,000 times, 19 projects are drawn with replacement, each with all its PRs. A difference takes both shares from the same draw. With so few projects the plain percentiles are too narrow, and they're widened as a t interval is ("expanded percentile", Hesterberg 2015). On 480 made-up lists like this one, whose answer is known, the intervals held the true value 92% to 96% of the time. A label drawn at random within each project was shown to beat the base rate in 1% to 5% of them.

## What would count against a label

Decided now, by a coding agent. No maintainer approved these thresholds. `score` applies them and prints the verdict.

**Too few to say**, if fewer than 30 PRs or 10 projects have the label.

**`ready` isn't to be trusted** if any of these holds:

1. It isn't shown to be merged more often than all PRs of the same projects: the interval of the difference reaches 0 or below.
2. Size alone is right as often: the estimate of the difference is 0 or below.
3. On the PRs still as they were opened, it's merged no more often than all of those.

**`low effort` isn't to be trusted** if any of the same three holds, for declined PRs, or if:

4. Most of the PRs it's on were merged.
5. It may be on 10% or more of the merged PRs of first-time contributors: the interval's upper end is 10% or above. This one matters most, since it's the harm the label can do. With 277 such PRs, a label that hits 3% of them passes nearly always, one that hits 5% passes 2 times in 3, and one that hits 10% passes 1 time in 20.

If a label fails, [docs/triage.md](../../../docs/triage.md) says so with the numbers, and:

- for `ready`, B3 has to give it a default for `ready_min_evidence` that passes on new PRs;
- for `low effort`, the proposal is `label_low_effort: false` by default until B4 has signals that pass.

The PRs that show a rule is bad can't also show that its replacement is good. A changed rule is measured on a new list: another `SEED`, with these 19 projects added to `TUNED_ON`.

## The PRs that two agents read

An outcome can't say whether a PR was ready, only how it ended. A maintainer should read a sample to say that, and none is available. **So two separate coding agents read it. No person does.** What they say is weaker evidence: they may share the blind spots of the agents that wrote triage's rules, and two agents can agree and both be wrong. A maintainer's reading would be worth more. The summary says so beside the numbers, and so must every other page that quotes them.

- **Drawn** by `triage_labels.py sample`, once all labels are collected: 40 `ready`, 40 `low effort`, 20 `needs work` and 20 `needs a maintainer`, at most 4 of each from one project, by the seed and then shuffled. If a label has fewer, all of them. The list has more declined PRs than there are, so the shares are of the PRs read, not of all PRs with the label.
- **Blind.** Each agent gets a folder of its own, outside the repository: the instructions ([reading.md](reading.md), word for word), an empty `marks.csv` and a page for each PR with its title, project, size, CI, description and the first 40,000 characters of its diff. No page has the PR's number, its label or its outcome, and the agents aren't told that there are labels. They read nothing but their folder, and aren't told of each other.
- **The questions**, each answered `yes`, `no` or `can't tell`:
  - `start_review`: with an hour for this project, would you start reviewing this PR now, as it is? `no` means you'd send it back or leave it for last.
  - `checked`: does anything show that its author ran or tested the change?
- **What's reported**: both agents' answers for each label, side by side and never averaged, how often they agree, and how often they would by chance. `notes.md` names their models and versions.
- **Afterwards**, a third agent that sees the outcome fills in `why_closed` in `read.csv` for the `ready` PRs that were declined: `visible` (the reason could be seen in the PR), `not wanted`, `no capacity`, `superseded` or `other`. Only `visible` ones are triage's mistakes.

The marks are reported beside the outcomes and don't change the verdict. If the two disagree, for instance when both agents would start on most `ready` PRs that were declined, `notes.md` says that first.

What this can't rule out: an agent may know a PR from its training, or look one up against the instructions. The first is what `known` in a mark's note is for. For the second, give the agents no network where that's possible.

## Running it

On a commit of this branch that includes the fix [above](#ci-that-waited-for-approval-the-run-needs-a-fix-first):

```sh
pip install -e '.[bandit]'
# Start it again while it ends with code 2: some PRs couldn't be read yet.
python benchmark/triage_labels.py run --out benchmark/results/2026-12-23-triage-labels --reserve 1500
python benchmark/triage_labels.py sample benchmark/results/2026-12-23-triage-labels --to <a new folder outside the repository>
# Two agents read, each its own folder. Then:
cp <folder>/reader-1/marks.csv benchmark/results/2026-12-23-triage-labels/read-1.csv
cp <folder>/reader-2/marks.csv benchmark/results/2026-12-23-triage-labels/read-2.csv
python benchmark/triage_labels.py score benchmark/results/2026-12-23-triage-labels
```

- **Requests: 8,246**, and some more for PRs with over 100 check runs, moved files, workflows run again or, with the fix, workflows that expired: say 9,000. That is 6 for every PR (the PR, its diff, check runs, statuses, workflow runs, commits) and one for each file that is read in full, 788 by the PRs' lists of files. On the 5 trial PRs the count was exact. With 1,500 of the 5,000 an hour left alone, it takes two and a half to three hours, most of it waiting. `sample` takes 240 more.
- **It only reads**, and waits for the next hour when fewer than `--reserve` requests are left, or when GitHub asks it to slow down.
- **Without a connection** it waits 5 minutes, goes on with the next PR, and leaves the one it was at for the next start.
- **Stopped, it goes on** where it was when started again: one file per PR in `raw/`, and what's there isn't asked for twice.
- **A PR read in part gets no label.** Triage goes on without a file it couldn't read, so the collector looks at the answers itself and tries such a PR again. If the same PRs still fail in three runs an hour apart, `--give-up` saves them as unread, and the summary counts them.
- **One version.** It refuses to go on with another version of `stratum_open/` or Bandit than it began with, or without Bandit, which the Action installs.
- **It doesn't say what it finds**: it prints how far it is, never a label. Please don't open `raw/` or run `score` before both agents' marks are in.
- A PR that has a new commit or another outcome since it was pinned, or is gone, gets no label, and the summary counts it. A fork that was deleted changes nothing: GitHub keeps the PR's commits. The files leave out the authors' names.

## What this can't show

- **A live review.** With a model, a track record and the PR's labels, Stratum can say something else. A project's own policy can too: only the defaults are measured.
- **The label a PR got first**, for the 630 PRs that changed later.
- **Whether the label helps.** A right label may still save nobody time. That needs maintainers who use it.
- **What a maintainer would say of these PRs.** Two coding agents read the sample, not people.
- **Why a PR was declined.** Joplin closes most strangers' PRs "due to limited review capacity", Jellyfin those that break its rules on AI, and Kestra those whose author didn't ask first. No label can see that, so `ready` can't reach 100%. The table by project and `why_closed` show how much of the error this is.
- **Other projects**: small ones, private ones, ones off GitHub, and ones that rarely decline a PR.
- **Small differences.** 19 projects give intervals some 10 to 20 points wide.
