# Triage's labels against what became of the PRs

1097 closed PRs of 16 projects. What the numbers mean, and what they can't show, is in [protocol.md](protocol.md).

- **`ready`: holds up.**
- **`low effort`: too few to say.** 14 PRs of 5 projects have it.

## Label against outcome

PRs as drawn, and in brackets the share of an average project's PRs once the draw is undone.

| Label | Merged | Declined | Of all PRs |
| --- | --- | --- | --- |
| `needs a maintainer` | 64 (9%) | 140 (8%) | 17% (9% to 28%) |
| `needs work` | 35 (4%) | 41 (2%) | 6% (3% to 9%) |
| `low effort` | 7 (1%) | 7 (0%) | 1% (0% to 2%) |
| `ready` | 600 (68%) | 203 (8%) | 76% (65% to 86%) |

## How often a label is right

| | All PRs | PRs still as they were opened |
| --- | --- | --- |
| PRs | 1097 | 702 |
| All: merged | 81% (76% to 86%) | 76% (70% to 82%) |
| `ready`: merged | 89% (85% to 93%) | 85% (79% to 91%) |
| ... against all PRs of the same projects | +7 points (+3 to +11) | +9 points (+4 to +15) |
| ... against those that don't need a maintainer | +2 points (+0 to +4) | +2 points (+0 to +5) |
| As many PRs, the smallest: merged | 83% (79% to 88%) | 78% (72% to 84%) |
| `ready` against those | +6 points (+1 to +11) | +7 points (+1 to +15) |
| CI passes: merged | 89% (84% to 94%) | 86% (80% to 93%) |
| `ready` against those | -2 points (-4 to +0) | -2 points (-4 to -0) |
| All: declined | 19% (14% to 24%) | 24% (18% to 30%) |
| `low effort`: declined | 23% (0% to 36%) | 23% (0% to 37%) |
| ... against all PRs of the same projects | +10 points (-21 to +26) | +7 points (-35 to +23) |
| As many PRs, the largest: declined | 58% (10% to 100%) | 51% (0% to 100%) |
| `low effort` against those | -35 points (-100 to +23) | -27 points (-100 to +37) |
| `needs work`: declined | 37% (14% to 59%) | 46% (19% to 72%) |
| ... against all PRs of the same projects | +12 points (-14 to +38) | +16 points (-16 to +44) |
| `needs a maintainer`: merged | 53% (28% to 78%) | 51% (25% to 79%) |

## By who opened the PR

| | PRs | `low effort`, of the merged | `ready` that were merged | All that were merged |
| --- | --- | --- | --- | --- |
| First-time contributors | 488 | 1% (0% to 2%) | 79% (70% to 87%) | 66% (55% to 76%) |
| Others from outside | 465 | 1% (0% to 3%) | 90% (86% to 95%) | 86% (78% to 92%) |
| People with write access | 144 | 0% (0% to 0%) | 98% (94% to 100%) | 97% (94% to 99%) |

## By project

| Project | PRs | `needs a maintainer` | `needs work` | `low effort` | `ready` |
| --- | --- | --- | --- | --- | --- |
| FreeCAD/FreeCAD | 69 | 1 of 13 merged | 4 of 4 merged | 1 of 4 merged | 39 of 48 merged |
| Gathin23/cleanyourtv | 75 | 1 of 3 merged | 3 of 9 merged | 0 of 0 merged | 41 of 63 merged |
| KKKKhazix/agent-autoloop | 74 | 0 of 4 merged | 0 of 2 merged | 0 of 0 merged | 45 of 68 merged |
| MHSanaei/3x-ui | 70 | 7 of 11 merged | 1 of 2 merged | 0 of 0 merged | 37 of 57 merged |
| QuantConnect/Lean | 56 | 5 of 29 merged | 7 of 7 merged | 0 of 0 merged | 20 of 20 merged |
| addyosmani/agent-skills | 75 | 8 of 25 merged | 0 of 0 merged | 0 of 0 merged | 37 of 50 merged |
| bitcoin/bitcoin | 75 | 0 of 11 merged | 1 of 2 merged | 0 of 0 merged | 44 of 62 merged |
| cloud-hypervisor/cloud-hypervisor | 60 | 4 of 12 merged | 1 of 2 merged | 0 of 0 merged | 40 of 46 merged |
| dani-garcia/vaultwarden | 60 | 4 of 18 merged | 0 of 1 merged | 1 of 1 merged | 40 of 40 merged |
| evcc-io/evcc | 60 | 1 of 2 merged | 3 of 3 merged | 1 of 1 merged | 40 of 54 merged |
| jenkinsci/jenkins | 69 | 0 of 0 merged | 2 of 16 merged | 0 of 0 merged | 43 of 53 merged |
| mrdoob/three.js | 75 | 0 of 0 merged | 3 of 4 merged | 1 of 1 merged | 41 of 70 merged |
| remotion-dev/remotion | 73 | 4 of 11 merged | 2 of 8 merged | 0 of 0 merged | 39 of 54 merged |
| sharpemu/sharpemu | 61 | 0 of 12 merged | 0 of 0 merged | 0 of 0 merged | 44 of 49 merged |
| simbasjungles/free-my-tv | 70 | 18 of 29 merged | 0 of 2 merged | 3 of 7 merged | 24 of 32 merged |
| xerrors/Yuxi | 75 | 11 of 24 merged | 8 of 14 merged | 0 of 0 merged | 26 of 37 merged |

## Read by two coding agents

91 PRs. **No person read them.** Neither agent was shown a label, an outcome or the other's marks. A maintainer's reading would be worth more. The PRs were drawn by label from a list with more declined ones than there are, so these are shares of the PRs read, not of all PRs with the label.

| Would start reviewing it | PRs | Agent 1 | Agent 2 | Same answer |
| --- | --- | --- | --- | --- |
| `needs_human` | 20 | 16 of 20 (58% to 92%), 0 can't tell | 15 of 20 (53% to 89%), 0 can't tell | 19 |
| `needs_work` | 20 | 10 of 20 (30% to 70%), 0 can't tell | 10 of 20 (30% to 70%), 0 can't tell | 20 |
| `low_effort` | 11 | 6 of 11 (28% to 79%), 0 can't tell | 4 of 11 (15% to 65%), 0 can't tell | 9 |
| `ready` | 40 | 35 of 40 (74% to 95%), 0 can't tell | 34 of 40 (71% to 93%), 0 can't tell | 39 |

The two gave the same answer on 96% of the PRs; by chance it would be 59%.

| Its author checked it | PRs | Agent 1 | Agent 2 | Same answer |
| --- | --- | --- | --- | --- |
| `needs_human` | 20 | 14 of 19 (51% to 88%), 1 can't tell | 14 of 19 (51% to 88%), 1 can't tell | 20 |
| `needs_work` | 20 | 12 of 19 (41% to 81%), 1 can't tell | 12 of 20 (39% to 78%), 0 can't tell | 19 |
| `low_effort` | 11 | 1 of 11 (2% to 38%), 0 can't tell | 1 of 11 (2% to 38%), 0 can't tell | 11 |
| `ready` | 40 | 33 of 40 (68% to 91%), 0 can't tell | 34 of 40 (71% to 93%), 0 can't tell | 39 |

The two gave the same answer on 98% of the PRs; by chance it would be 54%.

Why the `ready` ones that were declined were closed, by a third agent that saw the outcome: 8 not wanted, 3 visible, 3 superseded, 2 other.

## What it shows

Coding agents did all of this: the rules, the run, the reading and this page. No maintainer approved or read any of it.

**A green check does as well as `ready`.** `ready` PRs were merged 89% of the time (85% to 93%), against 81% (76% to 86%) for all PRs. But PRs whose CI passed were merged 89% of the time too (84% to 94%). On the PRs still as they were opened, the green check was even 2 points ahead (0 to 4).

**Both agents would have started on most of the declined `ready` PRs they read:** 13 of 16 (57% to 93%). Of the 24 merged ones it was 21 (69% to 96%). So on the page, most declined ones look as good as the merged ones, to the label and to an agent. A third agent looked up why the 16 were closed: 8 weren't wanted, 3 had been replaced by another change, 3 for something that could be seen in the PR, and 2 under a rule of the project that the PR doesn't show. By the protocol only the 3 (7% to 43%) are triage's mistakes. With the 2 it would be 5 (14% to 56%).

By the rules set beforehand, `ready` holds up, and `low effort` is on too few PRs to say.

## For a maintainer

- **If your project has CI, start with the green PRs.** That does as well as `ready`. Whether the reasons beside the label help wasn't measured.
- **`ready` doesn't mean it will be merged.** About 1 in 10 was declined, and 2 in 10 from first-time contributors.
- **Most of its lead comes from the PRs that need a maintainer**, mostly because their CI waits for approval. 117 of those 144 were declined, but whether to approve it is a maintainer's own decision, so the label tells them little new there. Against the PRs that don't need a maintainer, `ready` leads by 2 points.
- **Don't close a PR because it says `low effort`.** 7 of the 14 were merged.

## How sure each number is

95% intervals, drawn over projects. Shares are of an average project's PRs, with the draw undone.

| | Result | PRs with the label | Projects |
| --- | --- | --- | --- |
| `ready` against all PRs of the same projects | +7 points (+3 to +11) | 803 | 16 |
| ... on PRs still as they were opened | +9 points (+4 to +15) | 487 | 16 |
| ... against as many of the smallest PRs | +6 points (+1 to +11) | 803 | 16 |
| ... against PRs that don't need a maintainer | +2 points (0 to +4) | 803 | 16 |
| ... against PRs whose CI passed | -2 points (-4 to 0) | 803 | 16 |
| ... the same, on PRs still as they were opened | -2 points (-4 to 0) | 462 | 15 |
| `ready` from first-time contributors: merged | 79% (70% to 87%) | 299 | 16 |
| `low effort`: declined | 23% (0% to 36%) | 14 | 5 |
| `low effort` on merged PRs of first-time contributors | 1% (0% to 2%) | 2 of 234 | 16 |
| `needs work`: declined | 37% (14% to 59%) | 76 | 14 |
| `needs a maintainer`: merged | 53% (28% to 78%) | 204 | 14 |

`needs work` and `needs a maintainer` get no verdict, as planned. `needs work` isn't shown to be declined more often than other PRs (+12 points, -14 to +38). Of the 204 that need a maintainer, 144 had CI waiting for approval.

Among the PRs still as they were opened, a project counts for as much as it has of them. With every project counting the same, `ready` leads all PRs by 8 points there (+4 to +14) and is 3 behind a green check (-7 to 0).

## What went wrong, or differs from the protocol

- **The CI of 134 PRs is missing.** evcc, 3x-ui and FreeCAD run CI on PRs, but GitHub lists almost none of their workflow runs for weeks of the period. In November it has 12 for evcc and none for 3x-ui, against over 1,000 each in October. Whether GitHub or the projects removed them isn't known. The protocol didn't foresee it. So `none` in `raw/` means "not known" for these PRs, and 120 of them got `ready`. Scored without them (963 PRs), both verdicts stay: `ready` is merged 90% of the time (86% to 94%), 8 points more than all PRs (+5 to +12), and level with a green check (-1 to +1 points).
- **91 PRs were read, not 120.** Only 14 have `low effort`, and at most 4 of a label come from one project, which leaves 11 of the 40 planned.
- **The three agents are the same model,** Claude Opus 5.6 (`claude-opus-5-6`). So the two readers agreeing on 96% of the PRs says little about whether they're right.
- **The readers' remarks aren't published.** They're blunt, and about the work of people who can be identified. The `note` column of `read-1.csv` and `read-2.csv` is empty for that reason, and the answers are as given. Neither reader noted that it knew a PR. Whether they could reach the network wasn't recorded; the log of their commands shows none that tried.
- **`raw/` leaves one field out.** `replay` also guesses whether a coding agent wrote a PR. This benchmark doesn't use that, and it would be a claim about the work of people who can be identified.
- **The check of held CI was made afterwards.** The protocol wants it before the run, and the logs don't show it. On 24 December the same code answered `held` for the protocol's example, as it should.
- In the readers' tables above, `needs_human` is `needs a maintainer`.

## Looked at afterwards

None of this was decided beforehand, so it can suggest something to test and prove nothing.

**Where a project has no CI**, `raw/` can't show what `ready` adds. All 16 projects have CI. 165 PRs show none, but 134 of those are the missing ones above, and 25 are from one project, most of them closed before CI first ran on a PR there.

**`ready` didn't help everywhere.** In evcc, three.js, 3x-ui and free-my-tv its PRs were merged as often as all PRs, within a point. The first and the third are among the projects whose CI is missing. In Lean, where CI was waiting on 29 of the 56 PRs, it was 43 points ahead. Without Lean the lead is 6 points (+3 to +9).

**The 14 `low effort` PRs:**

| Project | Lines | What it changes | First-time contributor | Outcome |
| --- | --- | --- | --- | --- |
| three.js | +1/-1 | A dead link in a comment | yes | merged |
| vaultwarden | +1/-1 | A typo in the config template | yes | merged |
| FreeCAD | +1/-1 | A wrong type code in a call | no | merged |
| evcc | +2/-2 | A help text, in two languages | no | merged |
| FreeCAD | +2/-2 | Two keyboard shortcuts | yes | declined |
| free-my-tv | +3/-0 | A tile for one more app | yes | declined |
| free-my-tv | +8/-2 | How live TV is opened | no | merged |
| free-my-tv | +11/-3 | When recommendations refresh | no | merged |
| FreeCAD | +27/-9 | Moving an object by hand | yes | declined |
| FreeCAD | +39/-4 | Cleaning up after a cancelled command | yes | declined |
| free-my-tv | +159/-31 | A translation | no | merged |
| free-my-tv | +219/-52 | The project's web page | yes | declined |
| free-my-tv | +936/-18 | A smart home feature | yes | declined |
| free-my-tv | +2332/-126 | Support for another TV | yes | declined |

- All 14 have the same three signs: a description that's empty or a few words, no linked issue, and no test.
- **5 change one or two lines, and 4 of those were merged.** A fix that small has little to explain, and three of the four have nothing to test. If `low effort` left such changes alone, it would have been wrong on 3 PRs here instead of 7.
- All 7 declined ones are by first-time contributors (nothing of theirs was merged there before), and so are 2 of the 7 merged ones.
- They're fewer cases than 14: 9 people opened them, one of them 4 and another 3.

A changed rule needs a new list to be tested on: another `SEED`, with these 16 projects in `TUNED_ON`.

## What it doesn't show

- What the labels say on the day a PR is opened. Each PR was judged as it was when it was closed, with what its author fixed after a review. For the 702 that hadn't changed since they were opened, only CI is of a later day; the table has them apart.
- Whether the labels save a maintainer time, or what a maintainer would say of these PRs.
- What a live review would say, with a model, a track record or a project's own policy.
- Anything about projects that rarely decline a PR, or about PHP and Ruby. `discourse/discourse`, a large Ruby project that might have passed, was left out by mistake: the rule on names found "course" in it. The script no longer does that, and the list stays as it was drawn. [The protocol](protocol.md#what-this-cant-show) has the rest.

## The run

- **Code:** `raw/run.json` names the commit the run was made on, which rebasing and a squash merge drop from the branch. Its `stratum_open/` is that of [dcc509c](https://github.com/stratum-org/stratum-open/commit/dcc509cacd019f1c6ce4237dca0bc0231fabacaf) on `main` (#405), with Bandit 1.9.4.
- **Collection:** 23 December 2026, 22:08 to 23:26 UTC, in one go. 7,459 requests, where 7,395 were expected, and 19 minutes of waiting for the next hour's. All 1,097 PRs got a label, and none had changed since it was pinned.
