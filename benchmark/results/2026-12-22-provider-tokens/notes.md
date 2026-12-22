## What was run

Run on 2026-12-22 on a laptop, with the default policy: the rules read text only and give the same answer on any machine. No model was run, and nothing from the PRs or the projects was executed.

`code/secret` knew tokens by their shape for eight providers. This run measures the 19 shapes added to them (`_TOKENS` in [patterns.py](../../../stratum_open/checks/patterns.py)), and Slack's, widened to app-level and refresh tokens. The rule is on by default and its findings are critical, so a shape had to raise no false alarm here to stay.

```sh
python benchmark/planted.py checks --risks benchmark/planted/risks.yml --prs benchmark/planted/clean.json \
    --out benchmark/results/2026-12-22-provider-tokens/python --only code/secret    # and js, go, rust, shell, infra
python benchmark/secret_tokens.py --repos ../repos --out benchmark/results/2026-12-22-provider-tokens
```

`--only code/secret` keeps the secret cases and findings. Each group's folder is one run, so it holds the same 31 cases again: 30 planted, all caught, and one control, left alone.

## The planted tokens

Nine of the 30 were there before. Each of the 21 new ones is a random token of one provider's shape, somewhere the check has only the shape to go by: an unquoted line of a `.env`, a `curl` in a script, a test file. On the code before this change 20 of the 21 are missed; the other is Anthropic's, which the `sk-` shape already caught, as it does OpenAI's project keys.

A planted case is one token, so 4,000 random ones of each shape, from the same generator (`_FAKES` in [planted.py](../../planted.py)), were also read:

| Shape | Caught, of 4,000 |
| --- | --- |
| DigitalOcean, Shopify, Databricks, Postman, Sentry, Pulumi, RubyGems (hexadecimal) | all |
| GitLab, Docker Hub, Doppler | 3,998 |
| Slack app token, Linear, Notion | 3,997 |
| Hugging Face, Grafana, Terraform Cloud | 3,996 |
| age | 3,995 |
| SendGrid | 3,993 |
| Slack webhook | 3,991 |
| Vault | 3,924 |

Nearly all the misses are tokens that happen to spell a placeholder the check leaves alone, such as `xxx` or `test`. Vault's are mostly 24-character tokens without a digit in them (see below). These tokens are made from the same description as the patterns, so they show that the patterns match the shapes, not that the shapes are right.

The first draft was changed twice by its own cases:
- The control has a class name that starts with `glft-` and a method call on `hvs`, and both were flagged. Those two shapes now also want a digit near the start, or for GitLab a digit or a capital.
- Wanting a digit alone lost the planted GitLab token, which has none. About one in thirty wouldn't, so a capital counts too.

## The merged PRs

The six lists hold 611 PRs, 577 of them different; one, tokio-rs/tokio#8719, is gone from GitHub and is left out of [infra](infra/prs.json). `code/secret` raised nothing on any of them.

That proves little. Those PRs add 35,199 lines, 16,201 of them in tests, and not one has even the first letters of these shapes (`glpat-`, `hf_`, `dapi` and so on).

All but 40 of the PRs were read from their diffs alone (555 GitHub API calls in all), without the files' full text that `planted.py checks` would fetch. For this rule that changes two things only: a file moved out of a template's name is read whole only with its text, and a private key whose header is a hunk's last line needs the line after it.

## The projects' files read whole

So the shapes were also run on every text file of the 43 projects of those lists, at their default branch on 2026-12-22, as if a PR had just added every line ([read-whole.csv](read-whole.csv), [read-whole.json](read-whole.json) with each project's commit): 113,175 files, 47,967 of them tests, and 19,887,359 lines. Nothing was flagged, by the new shapes or the old. The new shapes' first letters occur there 56 times: `dapi` 24, `glpat-` 17, `xapp-` 13 and a Slack webhook's address twice.

As a harder test, the same patterns read the source of the Go modules and Rust crates installed on that laptop: 265,341 files (86,700 tests) and 126 million lines. They include Trivy, a secret scanner whose tests hold made-up tokens, and GitLab's own API client. This can't be repeated exactly elsewhere, so it isn't in the CSV.

- **The new shapes, as they are now:** nothing.
- **Before that, one finding:** a made-up GitLab job token (`glcbt-`) in a Trivy test. That shape was taken out: a job token stops working when its job ends, so a leaked one is seldom worth a critical finding.
- **Left alone as placeholders:** three `glpat-` test tokens and one Slack webhook in GitLab's client.
- **The shapes from before this change:** 33 findings (GitHub, AWS, `sk-`), 29 of them in Trivy's tests and the other four in the tests of go-github and Go's oauth2.

## Where the shapes come from

The prefixes and lengths are from [gitleaks' rules](https://github.com/gitleaks/gitleaks/blob/master/config/gitleaks.toml) (MIT), read on 2026-12-22. What the provider itself says of them:

| Shape | The provider's own documentation or source |
| --- | --- |
| GitLab | Lists every prefix used here. No lengths |
| Slack | Shows the webhook's form, `xapp-1-` and `xoxe-1-` |
| Hugging Face | Shows `hf_`. No length |
| DigitalOcean | Shows `dop_v1_`, `doo_v1_` and `dor_v1_`. No length |
| Shopify | Gives `shpat_` and `shppa_`. `shpca_`, `shpss_` and the length are gitleaks' alone |
| SendGrid | Its page on API keys names 69 characters, the length the pattern matches. The prefix is gitleaks' alone |
| Docker Hub | Its API reference shows `dckr_pat_` and `dckr_oat_`. gitleaks has no rule for it; the lengths are from [betterleaks](https://github.com/betterleaks/betterleaks) (MIT) |
| Notion | Announces `ntn_`. No length |
| Sentry | Its source has the prefixes and 32 random bytes in hexadecimal, and its design note has the form of an organization token |
| Grafana | Shows a `glsa_` token of this form, and `glc_` |
| Vault | Gives `hvs.` and `hvb.` and "24 or more" characters. gitleaks wants 90, which misses the 24-character token its page shows |
| Doppler | Gives the patterns themselves |
| Pulumi | Shows `pul-`. No length |
| Terraform Cloud | Shows a token of this form |
| RubyGems | rubygems.org's source has 24 random bytes in hexadecimal |
| age | The specification has the prefix and the Bech32 encoding |
| Databricks, Linear, Postman | Nothing found on the pages read, so these are gitleaks' alone |

Left out:
- **Twilio's `SK` and 32 hexadecimal digits:** by Twilio's documentation that is the key's identifier. Its secret is a separate value with no prefix.
- **Every rule that needs the provider's name near the value, JWTs and `curl` commands.**

## What this doesn't show

- How many real leaked tokens the shapes catch. No real token was used, and nothing was checked with a provider.
- Tokens from before a provider had its prefix (Notion's `secret_`, Vault's `s.`), and GitLab tokens on a server that changed the prefix.
- Made-up tokens in tests. One with a real token's shape is flagged, as it is for GitHub's and AWS's. None of the 43 projects has one, but a project that tests a secret scanner will.
