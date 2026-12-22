## The runs

All on GitHub's free runners (4 CPUs, 16 GB RAM, no GPU), 21 Dec 2026 with `hf.co/Zyphra/ZAYA1.5-8B-Diffusion-GGUF:Q4_K_M` on Ollama 0.40.22 and the Action's settings (#283).

| Run | Commit | Variant | Cases |
| --- | --- | --- | --- |
| [50906982921](https://github.com/stratum-org/stratum-open/actions/runs/50906982921) | 631fe7a, on `main` | none: the model thinks before it answers, as it does by default on Ollama | the 19 dev cases, with the bug only |
| [50906977364](https://github.com/stratum-org/stratum-open/actions/runs/50906977364) | 631fe7a, on `main` | `review.reasoning: off` | all 39, with the bug and as merged |
| [50918061630](https://github.com/stratum-org/stratum-open/actions/runs/50918061630) | 4b17fb3, eight commits of `main` later, with this variant's file | the same, with `review.logic_pass: true` and `review.context_lines: 10` | the 19 dev cases, with the bug and as merged |

`ZAYA1.5-8B-Diffusion` is a mixture of experts: 8.8B parameters, 1.3B used for each token. Its diffusion decoding needs a GPU server. Ollama decodes one token at a time, so that's what was measured.

## How the findings were marked

Only the findings near a planted bug were marked, by the rule used for the earlier runs: right when the finding describes the planted bug. Coding agents (Claude Code) did the marking, not people: three of them read all 19 without seeing each other's marks, and agreed on 18. They split on pallets/click#3884, which a fourth reading against the PR's diff put down as wrong. The other findings weren't read.

## What it shows

On the same 19 dev cases:

| | Thinking (its default on Ollama) | `reasoning: off` | `reasoning: off`, logic pass, 10 lines of context |
| --- | --- | --- | --- |
| Found | 0 | 2 | 3 |
| Failed calls | 21 of 21 | 0 of 42 | 0 of 96 |
| Findings on the 19 clean PRs | not run | 27 | 36 |
| Median time per PR | 123 s | 43 s | 134 s |

- **It has to have its thinking turned off.** Thinking, it used all 2,048 tokens a reply may have and never got to an answer. A second look at two of the cases ([50917957781](https://github.com/stratum-org/stratum-open/actions/runs/50917957781)) gave it 6,000 tokens, and it used those up too. So Stratum now sets `review.reasoning: off` for it.
- **It finds little:** 3 of all 39 (Textualize/textual#6464, pallets/werkzeug#3293 and psf/black#5637), against 27 for `gpt-oss:20b` with the example's settings and 1 for `qwen2.5-coder:7b`.
- **It comments whether or not there's a bug.** It was near the planted line on 14 PRs with the bug and on 14 without it, and it left a comment on 35 of the 39 clean PRs, 50 in all. `gpt-oss:20b` left 15.
- **The logic pass and more context don't clearly help it.** They found 3 of the 19 dev cases (Textualize/textual#6464, encode/httpx#3673 and pallets/flask#5899) against 2 without, which is too close to call, took three times as long and left a third more comments on the clean PRs. Eight commits separate the two runs, and some changed how repeated findings are folded into one. So Stratum doesn't turn them on for it.
- **It's fast and small.** A median of 43 s a PR, the slowest 244 s, and at 5.6 GB it fits in the 10 GB Actions cache.

## What it doesn't show

- **Its speed or quality on a GPU,** with diffusion decoding, at full precision, or with room to think for longer than 6,000 tokens.
- **Its default on vLLM,** where the model decides whether to think. On Ollama it always does unless told not to.
- **Zyphra's own sampling settings** (temperature 0.6, top-p 0.95). Stratum asks for temperature 0.1.
- **How much it varies.** An earlier run on the 19 dev cases with `reasoning: off` ([50893762415](https://github.com/stratum-org/stratum-open/actions/runs/50893762415)) left three findings near a planted bug, and none of them describes it.
