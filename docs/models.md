# Models

Any server that speaks the OpenAI chat API works. This page helps you pick a model and set it up.

## On GitHub's free runner

The free runner has 4 CPUs, 16 GB of memory and no GPU. These are the models measured on it. The project took 39 real PRs, planted one bug in each, and counted how many each model found:

| Model | Settings | Bugs found | Wrong comments per clean PR | Time per PR | Download |
| --- | --- | --- | --- | --- | --- |
| `gpt-oss:20b` | [its default](#settings-some-models-get-by-themselves) | 27 of 39 | about 0.4 | about 11.5 min | 13.8 GB, every run |
| `gpt-oss:20b` | [faster](#a-faster-review) | 16 of 39 | about 0.2 | about 3.5 min | 13.8 GB, every run |
| ZAYA1.5 8B *(after 0.3.0)* | its default | 3 of 39 | about 1.3 | about 0.7 min | 5.6 GB, cached |
| `qwen2.5-coder:7b` | its default | 1 of 39 | about 0.4 | about 2.5 min | 4.7 GB, cached |

**Use `gpt-oss:20b`.** The small ones are faster, but they find almost nothing. If you can't use it, the checks alone are a better deal than a 7B model.

### How to read these numbers

- **They're small samples.** With 39 cases, 27 found means the true rate is likely between 54% and 81%.
- **Runs differ.** The same review can catch different bugs the next time. Over four runs, the faster setting found 12 to 18.
- **The settings were chosen on some of these cases.** On 20 cases kept back until then, the default settings found 14 of 20 and the faster ones 5 of 20.
- **Planted bugs aren't your bugs.** Each is one small mistake in a real PR. Problems with a design don't show up in this test.

[The results page](../benchmark/RESULTS.md) has every run.

`gpt-oss:20b` is too big for the 10 GB Actions cache, so it's downloaded every time. It also needs room on the disk, so the Action removes some SDKs that come with the runner.

## Settings some models get by themselves

A few models work badly with the usual settings, so Stratum changes them, unless your policy file sets them. The summary says when it did.

| Model | Setting | Why |
| --- | --- | --- |
| `gpt-oss` | `reasoning: low` | Otherwise it spends its whole answer on thinking, and most replies are empty |
| `gpt-oss` | `verify: strict` | Halves the wrong comments and loses no real catches |
| `gpt-oss` *(after 0.3.0)* | `logic_pass: true`, `context_lines: 10` | Together they find about half as many bugs again |
| ZAYA1.5 *(after 0.3.0)* | `reasoning: off` | The same as for `gpt-oss` |
| MiniCPM5-15B *(after 0.3.0)* | `reasoning: off` | The same as for `gpt-oss` |

### On 0.3.0, set two of them yourself

Release 0.3.0 has the last two `gpt-oss` settings but doesn't turn them on. To get the review that found 27 of 39, add this:

```yaml
review:
  logic_pass: true
  context_lines: 10
```

## A faster review

After 0.3.0, turn the same two off to go back to about 3.5 minutes a PR:

```yaml
review:
  logic_pass: false
  context_lines: 0
```

The slower setting can take most of an hour on a large PR; the slowest one measured took 43 minutes. The example workflow stops a job after 90, and a job stopped there posts no model review.

## Your own server

A machine with a GPU is much faster. For Ollama:

```yaml
review:
  endpoint: http://your-server:11434/v1
  model_name: gpt-oss:20b
```

Then remove `ollama-model` from the workflow, or it wins over your endpoint. The runner has to be able to reach the server, so for a machine on a private network, use a self-hosted runner on that network. Read [GitHub's warning about self-hosted runners on public repos](https://docs.github.com/actions/reference/security/secure-use#hardening-for-self-hosted-runners) first.

vLLM and llama-server work the same way, on their own ports. For ZAYA1.5 on vLLM, start it with the command for your GPU from [its model card](https://huggingface.co/Zyphra/ZAYA1.5-8B-Diffusion). That setup hasn't been measured. For a model that thinks first, such as Qwen3, `review.reasoning: off` turns the thinking off *(on these two servers, after 0.3.0)*.

## A hosted model

Name the company and its model *(after 0.3.0)*:

```yaml
review:
  model: hosted
  provider: openrouter
  model_name: qwen/qwen3-coder
```

Pass the key from a secret, never in the policy file:

```yaml
      - uses: stratum-org/stratum-open@v0.3.0
        with:
          model-api-key: ${{ secrets.MODEL_API_KEY }}
```

Then remove `ollama-model` from the workflow, or it wins over the provider. Outside the Action, put the key in `STRATUM_MODEL_API_KEY`.

**The PR's code goes to that company**, so check its terms. The summary names it: "`qwen/qwen3-coder`, hosted by OpenRouter". Without a key, Stratum sends it nothing, runs the checks, and says what to set.

| `review.provider` | Company | Where the code goes | Its docs |
| --- | --- | --- | --- |
| `openai` | OpenAI | `api.openai.com` | [Chat API](https://developers.openai.com/api/reference/resources/chat) |
| `anthropic` | Anthropic | `api.anthropic.com` | [OpenAI compatibility](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk) |
| `gemini` | Google | `generativelanguage.googleapis.com` | [OpenAI compatibility](https://aistudio.google.com/docs/openai) |
| `mistral` | Mistral | `api.mistral.ai` | [Chat API](https://docs.mistral.ai/api/endpoint/chat) |
| `openrouter` | OpenRouter, which passes it on to the company that runs the model | `openrouter.ai` | [API overview](https://openrouter.ai/docs/api-reference/overview) |
| `groq` | Groq | `api.groq.com` | [OpenAI compatibility](https://console.groq.com/docs/openai) |
| `deepseek` | DeepSeek | `api.deepseek.com` | [API docs](https://api-docs.deepseek.com/) |
| `together` | Together AI | `api.together.ai` | [OpenAI compatibility](https://docs.together.ai/docs/openai-api-compatibility) |

These come from each company's docs. Three things to know:

- Most hosted models think before they answer, and you pay for what they think. Stratum leaves them room for it *(after 0.3.0)*. If the model or your account can't have that many tokens, there's only room for the answer. When a model uses up the extra room and is cut off, Stratum asks it again with thinking turned off, and leaves it off for the rest of the review. You pay for both calls. To turn thinking off from the start, set `review.reasoning: off`; `low` asks for less of it, but Anthropic's own API ignores that. Some models can't turn it off, such as `gpt-oss` and the newest Claude models. They still think, and their answers can still be cut off.
- Anthropic describes its OpenAI-compatible API as a way to test and compare models, not as a long-term solution. Use a key that belongs to one workspace: a key for the whole organization needs a header Stratum doesn't send.
- Not every API says how much its models can read at once. If yours has a smaller limit than [the profile's](#small-and-large-models), set `review.context_tokens`.

For any other company, and on 0.3.0, give the address of its OpenAI-compatible API instead of `provider`. After 0.3.0, the summary then names its host, such as `api.example.com`:

```yaml
review:
  model: hosted
  endpoint: https://api.example.com/v1
  model_name: the-model-name
```

### How two hosted models did

They reviewed the PRs with planted bugs from the top of this page, 36 of them, since three can't be fetched any more:

| Model | Settings | Bugs found | Wrong comments per clean PR | Time per PR | Cost per PR |
| --- | --- | --- | --- | --- | --- |
| Claude Haiku 5.5 | its default | 35 of 36 | about 1.7 | about 32 s | about $0.011 |
| Claude Haiku 5.5 | `profile: small` | 31 of 36 | about 0.25 | about 9 s | about $0.0014 |
| Claude Haiku 5.5 | `profile: small`, `reasoning: off` | 24 of 36 | not measured | about 4 s | about $0.0008 |
| Nemotron 3 Ultra | `profile: small`, `reasoning: off` | 21 of 36 | not measured | about 2 s | about $0.0015 |

On the same 36, `gpt-oss:20b` finds 26 with its default settings.

- **For fewer comments, set `review.profile: small`.** With it, 6 of Haiku's 43 comments on the PRs with a bug were wrong. With its default, 55 of 116 were.
- **Leave thinking on for Haiku.** Without it, a review costs a little less, but finds fewer bugs, and half the comments were wrong.
- **The costs** are at the companies' prices of 29 December 2026. A large PR costs more.
- **Each setting was run once,** and Haiku may have seen these public projects while it was trained. [The notes](../benchmark/results/2026-12-29-planted-hosted/notes.md) say how it was measured and what it doesn't show.

## Small and large models

Big models can do more, so Stratum asks more of them. `review.profile: auto` picks a profile from the model's size:

| | `small`, up to about 20B | `large`, above that |
| --- | --- | --- |
| Diff | New and old lines together | New and old code apart |
| `context_tokens` | 16,384 (8,192 on the runner's CPU) | 32,768 |
| `context_lines` | 0 | 10 |
| Files reviewed one at a time | None | The 15 most important |
| Of those, reviewed again for security, performance and logic | None | 5 |
| Walkthrough of the PR | No | Yes |
| `checks.heuristics`, `checks.bandit_low` | Off | On |
| Model calls | 1–3 chunks, [plus extras](how-it-works.md#how-many-model-calls-that-makes) | Up to about 29, 4 at a time |

**Check the cost before you use `large` with a paid API.** `review.file_reviews: 0` keeps the profile without most of the calls.

If the size isn't known, it goes by the context window, then by whether the model runs locally. Anything you set in the policy file stays as you set it.

`review.mode` changes what the large profile's extra passes look for: `general`, `security`, `performance` or `maintainability`.
