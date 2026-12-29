## The runs

29 Dec 2026 (UTC). Claude Haiku 5.5 (`claude-haiku-5-5`) ran through Anthropic's OpenAI-compatible API, and NVIDIA's Nemotron 3 Ultra (`nvidia/nemotron-3-ultra-550b-a55b`) through OpenRouter, on its free tier.

| Run | Model | Variant | PRs |
| --- | --- | --- | --- |
| [52603034249](https://github.com/stratum-org/stratum-open/actions/runs/52603034249) | Claude Haiku 5.5 | `large`: what a hosted model gets by itself | 36, with the bug |
| [52608969813](https://github.com/stratum-org/stratum-open/actions/runs/52608969813) | Claude Haiku 5.5 | `large` | the same 36, as merged |
| [52607075887](https://github.com/stratum-org/stratum-open/actions/runs/52607075887) | Claude Haiku 5.5 | `small-hosted`: `review.profile: small` | 36, with the bug |
| [52608984108](https://github.com/stratum-org/stratum-open/actions/runs/52608984108) | Claude Haiku 5.5 | `small-hosted` | the same 36, as merged |
| [52609855934](https://github.com/stratum-org/stratum-open/actions/runs/52609855934) | Claude Haiku 5.5 | `small-think-off`: the small profile and `review.reasoning: off` | 36, with the bug |
| [52601182003](https://github.com/stratum-org/stratum-open/actions/runs/52601182003) | Nemotron 3 Ultra | `small-think-off` | 36, with the bug |

- **36 PRs, not 39.** encode/httpx has turned its pull requests off, so GitHub no longer gives its PRs. The runs used a copy of [bugs.json](../../planted/bugs.json) without them. The other results in this folder are out of 39.
- **The code** was `main` of that day with the fix for hosted models that think (#511). Only 52609855934 had all of it. The others had its first part, the extra room for an answer. The rest of it asks a model again when it's cut off, and no answer in these runs was.
- **Before that fix,** Nemotron spent all 2,048 tokens an answer could have on thinking, and sent nothing. In the small profile, 18 of Haiku's 36 answers on the PRs with a bug are longer than that. In the large one, 64 of its 451 are.

## How the findings were marked

By the rule used for the earlier runs: a finding near a planted bug is right when it describes that bug, and any other finding is right when it's a real problem that a maintainer would act on, confirmed in the code.

Coding agents (Claude Code) did the marking, not people. For each run two read every finding without seeing each other's marks, and a third checked them against the code. The two agreed on all but 2 of the 371 findings. **The readers are Claude models and so is Haiku**, so they may share its blind spots or find its wording convincing. The verdicts and the reason for each are in the `findings.csv` files.

## What it shows

On the same 36 PRs, with `gpt-oss:20b`'s runs of [13 Nov](../2026-11-13-logic-pass-actions-cpu/notes.md) on the free runner. The intervals are 95% Wilson intervals.

| | Haiku, `large` | Haiku, `small` | Haiku, `small`, thinking off | Nemotron, `small`, thinking off | `gpt-oss:20b`, its default | `gpt-oss:20b`, faster |
| --- | --- | --- | --- | --- | --- | --- |
| Found | 35 of 36 (86% to 99.5%) | 31 of 36 (71% to 94%) | 24 of 36 (50% to 80%) | 21 of 36 (42% to 73%) | 26 of 36 (56% to 84%) | 17 of 36 (32% to 63%) |
| Findings on the PRs with the bug | 116 | 43 | 57 | 61 | 40 | 26 |
| Of those, wrong | 55 | 6 | 29 | 34 | 1, and 7 not read | 2, and 4 not read |
| Findings on the 36 PRs as merged | 77 | 17 | not run | not run | 10 | 7 |
| Of those, wrong | 61 | 9 | - | - | not read | not read |
| Failed calls, PRs with the bug | 0 of 451 | 0 of 36 | 0 of 36 | 0 of 36 | 1 of 134 | 2 of 69 |
| Median time, PRs with the bug | 32 s | 9 s | 4 s | 2 s | 858 s | 237 s |
| Slowest of those | 50 s | 16 s | 10 s | 10 s | 1,981 s | 979 s |
| Tokens a PR, read and written | 32,525 and 14,986 | 3,709 and 2,108 | 3,708 and 862 | 2,888 and 562 | - | - |
| Cost a PR | $0.011 | $0.0014 | $0.0008 | $0.0015 | free | free |

The costs are the tokens the APIs reported at the companies' prices of that day, a million tokens read and written: $0.10 and $0.50 for Haiku 5.5, $0.30 and $1.20 for Nemotron 3 Ultra. Nemotron's run itself was free.

- **Haiku finds more than `gpt-oss:20b`.** With the large profile it found nine of these bugs that `gpt-oss:20b`'s default settings missed, and missed none that they found (p = 0.004, exact sign test). With the small profile it's 7 against 2, which could still be chance (p = 0.18).
- **The large profile finds the most and says the most.** It costs about eight times as much as the small one, and leaves nine times as many wrong comments on the PRs with a bug and seven times as many on the PRs as merged, for four more bugs. With 36 PRs, those four could be chance (p = 0.13).
- **The small profile is careful.** 37 of its 43 comments on the PRs with a bug were right, and on the PRs as merged it said nothing about 22 of the 36. For a team that minds noise more than a missed bug, `review.profile: small` is the better choice with this model.
- **Thinking is worth it for Haiku.** With it off, it found 8 bugs fewer and one it had missed (p = 0.04), and half of what it said was wrong. It saves $0.0006 a PR.
- **What Haiku rates critical is worth reading first.** With the large profile, all 16 of its critical findings on the PRs with a bug were right, 34 of 39 high ones, and 11 of 61 medium ones. On the PRs as merged, 3 of 12 high ones and 13 of 65 medium ones were.
- **It found real problems that nobody planted.** `jinja2.__version__` gives Werkzeug's version in pallets/jinja#2098, a cookie outside latin-1 raises an error in pallets/werkzeug#3337, and `max_digits=0` still matches zeros in pydantic/pydantic#14244.

## What it doesn't show

- **How much it varies.** Each setting was run once.
- **How it does on code it can't have seen.** These PRs are public. Haiku may have seen the projects, or even the PRs, while it was trained. A planted bug isn't in any of them, but knowing the original code would help to see it.
- **Other kinds of bug.** Each planted bug here is one small logic slip. [The second set](../../README.md#a-second-set-with-other-kinds-of-bug) wasn't run.
- **A comparison on the same code.** `gpt-oss:20b` ran on the code of 13 Nov, with an 8,192-token window.
- **Nemotron at its best.** It was measured only with thinking off.
- **Other Claude models,** or Haiku with `review.verify`.
