# Planted-bug benchmark

19 real merged PRs, each with one bug planted on a line it adds. Each model reviewed
them as the Action does: the `small` profile and an 8,192-token window, unless a variant says
otherwise. Only the model's own findings count. A finding is near the bug when it's on that file
within 3 lines; found means it was read and it describes the bug. Where the PRs were also
reviewed as merged (the clean control), *near only with the bug* counts the cases whose clean
version got no finding on that line: a model that comments on every changed line doesn't score.

| Model | Variant | PRs | Near the bug | Near it when clean | Near only with the bug | Found (dev + test) | Other findings | Other findings marked right | Findings on the clean PRs | Failed calls | Median time |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | - | 5 | 0 of 5 | 0 of 5 | 0 of 5 | 0 of 5 (0 + 0) | 0 | 0 of 0 marked | 0 | 10 of 10 | 207s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10 | 19 | 12 of 19 | - | - | 8 of 19 (8 + 0) | 32 | 0 of 0 marked | - | 0 of 48 | 328s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10-verify-strict | 19 | 5 of 19 | 0 of 19 | 5 of 19 | 5 of 19 (5 + 0) | 12 | 1 of 12 marked | 9 | 0 of 170 | 327s |

Found, by kind of bug:

| Model | Variant | flipped-comparison | inverted-return | missing-await | negated-condition | not-in | off-by-one | wrong-boolean |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | - | 0 of 2 | 0 of 0 | 0 of 0 | 0 of 1 | 0 of 0 | 0 of 1 | 0 of 1 |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10 | 2 of 6 | 1 of 2 | 0 of 1 | 2 of 4 | 1 of 1 | 1 of 2 | 1 of 3 |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10-verify-strict | 1 of 6 | 0 of 2 | 0 of 1 | 2 of 4 | 1 of 1 | 0 of 2 | 1 of 3 |

The calls the model answered, by kind of pass (medians). Tokens read are the prompt's without those the server
still had cached, so unlike the time they don't depend on the machine's speed; `-` where the server doesn't say.

| Model | Variant | Pass | Calls | Tokens read | Tokens written | Time |
| --- | --- | --- | --- | --- | --- | --- |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | - | review | 10 | 1830 | 2048 | 207s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10 | review | 24 | 3215 | 532 | 139s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10 | logic | 24 | 3325 | 606 | 176s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10-verify-strict | review | 48 | 3214 | 286 | 114s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10-verify-strict | logic | 48 | 3128 | 516 | 147s |
| `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` | reasoning-off-logic-context10-verify-strict | verify | 74 | 390 | 67 | 12s |

**32 finding(s) not marked yet**, so Found and the marked counts are incomplete.

Left out: encode/httpx#3670. Not a bug: the stream's file comes from the builtin open(), so close() is synchronous and dropping its await fixes the line rather than breaking it. The merged PR awaits that file's read() and close() (lines 199, 205, 217), which raises TypeError on httpx's v1 branch.

## The runs

All on GitHub's free runners (4 CPUs, 16 GB RAM, no GPU), 23 Dec 2026, with `hf.co/openbmb/MiniCPM5-15B-A2.5B-GGUF:Q4_K_M` on Ollama 0.40.22 and the Action's settings.

| Run | Commit | Variant | Cases |
| --- | --- | --- | --- |
| [51333584588](https://github.com/stratum-org/stratum-open/actions/runs/51333584588), cancelled | see the run | none: the model thinks before it answers, as it does by default on Ollama | two jobs finished: 5 dev cases with the bug, 5 others as merged |
| [51339011067](https://github.com/stratum-org/stratum-open/actions/runs/51339011067) | 90c53b3, on `main` | `review.reasoning: off`, `review.logic_pass: true` and `review.context_lines: 10` | the 19 dev cases, with the bug only |
| [51360792080](https://github.com/stratum-org/stratum-open/actions/runs/51360792080) | 3fb3283: two commits of `main` later, neither about the model's review, and this variant's file | the same, with `review.verify: strict` | the 19 dev cases, with the bug and as merged |

The last one has the settings `gpt-oss:20b` gets by itself, but with thinking off instead of low.

`MiniCPM5-15B-A2.5B` is a mixture of experts: 15B parameters, 2.5B used for each token. This file of it is 9.1 GB.

## How the findings were marked

By the rule used for the earlier runs, a finding near a planted bug is right when it describes the planted bug. In the last run every other finding was read too, on the PRs with the bug and as merged, and is right when it's a real problem. In the run before it, the 32 findings away from the planted lines weren't read.

Coding agents (Claude Code) did the marking, not people. Two read the 41 findings without seeing each other's marks, and agreed on all 41. A third was there to settle where they differed. It read the findings against the planted bugs and had nothing to settle. A fourth read them again against the PRs' code and changed none. One right mark is loose: in the second run, on pallets/flask#5899, the finding gives the bug's effect but not quite its cause.

## What it shows

On the same 19 dev cases, with `gpt-oss:20b`'s [runs of 13 Nov](../2026-11-13-logic-pass-actions-cpu/notes.md). The intervals are 95% Wilson intervals.

| | MiniCPM5, no verify | MiniCPM5, strict verify | `gpt-oss:20b`, the same settings (43337477581) | `gpt-oss:20b`, faster (43337430811) |
| --- | --- | --- | --- | --- |
| Logic pass and 10 lines of context | yes | yes | yes | no |
| Found | 8 of 19 (23% to 64%) | 5 of 19 (12% to 49%) | 14 of 19 (51% to 88%) | 9 of 19 (27% to 68%) |
| Findings on the 19 PRs with the bug | 46 | 18 | 23 | 15 |
| Findings on the 19 clean PRs | not run | 9 | 8 | 4 |
| Near the planted line on a clean PR | not run | 0 | 1 | 1 |
| Failed calls | 0 of 48 | 0 of 170 | 1 of 129 | 0 of 67 |
| Median time, PRs with the bug | 328 s | 223 s | 893 s | 233 s |
| Median time, clean PRs | not run | 342 s | 439 s | 205 s |
| Slowest PR | 1,038 s | 1,168 s | 2,097 s | 979 s |

- **It has to have its thinking turned off.** Thinking, all ten replies were cut off at the 2,048 tokens a reply may have, and none could be used. With it off, one of 218 was cut off there but could still be read in part, so no call failed. So Stratum now sets `review.reasoning: off` for it.
- **It finds fewer bugs than `gpt-oss:20b`.** With the same settings it found 5 against 14. Four were found by both, one only by MiniCPM5 (pallets/flask#5899) and ten only by `gpt-oss:20b`. That's more than chance would give (p = 0.01, exact sign test).
- **It isn't better than the faster `gpt-oss:20b` review either.** It found 5 against 9, left 9 comments on the clean PRs against 4 and took longer in 28 of the 38 reviews. With 19 cases, 5 against 9 could still be chance (p = 0.29). That run is also the best of three with those settings: the others found 8 and 6 of these cases, with 3 and 8 comments on the clean PRs ([42415897860](https://github.com/stratum-org/stratum-open/actions/runs/42415897860) and [43349208178](https://github.com/stratum-org/stratum-open/actions/runs/43349208178)).
- **Most of what it says is wrong.** With strict verify, 8 of its 9 comments on the clean PRs were wrong, and so were 11 of the 18 on the PRs with the bug. About half of the wrong ones read the code backwards, or warn about a `None` or a missing key that can't happen. `gpt-oss:20b`'s comments on the clean PRs weren't read in the runs above. In [its runs of 21 Nov](../2026-11-21-gpt-oss-test-split-actions-cpu/notes.md), 6 of 7 on 20 other clean PRs were wrong, so `gpt-oss:20b` isn't more careful, but it finds more for the same noise.
- **What it says about the planted line is good, after strict verify.** All 6 findings there described the bug, and it left none there on the clean PRs. So it isn't scoring by commenting on every changed line, as ZAYA1.5 does.
- **It found two real problems nobody planted.** On pallets/werkzeug#3337, a cookie with a byte that isn't valid UTF-8 now raises an error in `Request.cookies`. On encode/httpx#3673, a second request on a kept-alive connection is never served once the first one's body was read. Both readers ran the code to check.
- **Without verify it says a lot more:** 46 findings on the 19 PRs with the bug, against 18. It found 8, and the 5 found with verify are among them, but one run of each can't tell 8 from 5. The others are encode/httpx#3673, psf/requests#7496 and pypa/pip#14349. The verify pass was asked about 74 findings, and 24 of them are in the reviews. It isn't asked about a finding without a line number, and the other 3 of the 27 have none. All 3 are wrong. The files don't say what it dropped, so they don't show whether it dropped those three bugs or the review didn't find them this time.
- **It's smaller.** At 9.1 GB it stays in the 10 GB Actions cache, where `gpt-oss:20b` (13.8 GB) is downloaded for every run.

So the docs don't recommend it, and it wasn't run on the 20 test cases. The README's table of models counts all 39 cases, so it isn't there. `gpt-oss:20b` stays the model to use on the free runner.

## What it doesn't show

- **How much it varies.** Each setting was run once, on 19 cases. `gpt-oss:20b`'s faster review found from 6 to 9 of them in its three runs.
- **How noisy it is without verify.** That run didn't review the clean PRs.
- **A comparison on the same day.** `gpt-oss:20b` ran on the code of 13 Nov, and the review's code has changed since. The runners differ in speed too: in the last run, a PR took up to 1.8 times as long in one job as in the other.
- **A comparison on cases new to both.** `gpt-oss:20b`'s settings were chosen on these 19 cases. On the 20 test cases they found 13 and 14, so that can't explain the gap.
- **How it does without the logic pass and the extra context.** Both runs had them.
- **How it does with room to think** for longer than 2,048 tokens.
- **Its speed or quality on a GPU, on vLLM or at a higher precision.** The setting is matched to its name on vLLM, but no server but Ollama was tried.
- **OpenBMB's own sampling settings** (without thinking, temperature 0.7 with a presence penalty). Stratum asks for temperature 0.1.
- **The other MiniCPM5 models** (1B and 2B). They keep the usual settings.
