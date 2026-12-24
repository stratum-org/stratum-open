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
