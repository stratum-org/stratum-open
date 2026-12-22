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
| DigitalOcean, Shopify, Databricks, Postman, Sentry, Pulumi, RubyGems (hexadecimal), Slack app token | all |
| Slack webhook | 3,998 |
| Grafana | 3,997 |
| Docker Hub | 3,996 |
| GitLab, Terraform Cloud | 3,995 |
| Linear, Notion, Doppler | 3,994 |
| SendGrid | 3,992 |
| age | 3,991 |
| Hugging Face | 3,990 |
| Vault, 24 characters | 3,939 |

GitLab, Vault, Slack and Doppler give out tokens of more than one form. 4,000 of each of these were made for this run, GitLab's as its source makes them:

| Form | Caught, of 4,000 |
| --- | --- |
| GitLab, 20 characters, any of the eight prefixes that have them | 3,999 |
| GitLab runner, `glrt-t1_` | 3,999 |
| GitLab agent and personal access token in the newer, routable form | 3,997 and 3,996 |
| GitLab agent, 50 characters, as it was | 3,992 |
| GitLab in hexadecimal: the older trigger token, an OAuth secret, the token in a feed's link | all |
| Vault service token, 95 characters (`hvs.CAESI…`) | 3,998 |
| Vault batch token, 160 characters | 3,982 |
| Slack rotating app token (`xoxe.xapp-1-…`) | 3,989 |
| Slack refresh token (`xoxe-1-…`) | 3,987 |
| Slack trigger address of an Enterprise Grid organization (`/triggers/E…`) | all |
| Doppler service account identity token (`dp.said.`) | 3,994 |

Nearly all the misses are tokens that happen to spell a placeholder the check leaves alone, such as `xxx` or `test`. Those of Vault's short form are mostly tokens without a digit (see below). These tokens are made from the same description as the patterns, so they show that the patterns match the shapes, not that the shapes are right. The layout of Vault's long tokens and the length of Slack's rotating ones are the least certain: neither provider gives them.

## False alarms found by hand

The projects below hold few of these first letters, so names that start like a token were also written by hand. Earlier drafts flagged these, and each shape was tightened or dropped:

| Flagged by a draft | What changed |
| --- | --- |
| `bodo-glimt-rosenborg-2025-eliteserien-…`, the slug of a football match's page | GitLab's incoming mail token (`glimt-`) is left out. Glimt is a word and a club, and 25 letters and digits after it can also be an image's name. Such a token opens issues and merge requests by email in its owner's name |
| `gloas-devnet-0-block-production`, `gldt-swap-v2-ledger-canister-id`, a class name in `glft-` | `gloas-` wants its 64 hexadecimal digits. The 20-character tokens want a capital near the start, which 3 in 100,000 don't have |
| `xapp-1-deployment` | Slack's app token wants its last 64 characters. The form gitleaks has, with no lengths, would still flag `xapp-1-2-3-rc1` |
| `hvs.convert_rgb2hsv_normalized_floats(…)`, `hvs.us-east-1-production-cluster.example.com` | Vault's short token is exactly 24 letters and digits, one of them a digit. The long one is 90 characters or more |
| `glc_landcover/tiles/2020/europe/annual/north`, a path | Grafana's `glc_` wants the `eyJ` that its JSON starts with in base64 |

They are now in the planted control or in the tests.

A second reviewer then searched public code on Sourcegraph for each shape but age's, whose search was refused. Two flagged ordinary names:

| Flagged in public code | What changed |
| --- | --- |
| `xoxe-self-hosted-refresh` and the like: 52 of the 127 different values found had no digit after `xoxe-` | Slack's refresh token wants a digit there and 50 characters or more after it |
| `setHomeHasOnboardedApplicationData` and 11 more method names of Apple's HomeKit, each with `hf_` in front (left out here, since GitHub's own scanner takes them for tokens too) | A Hugging Face token wants two capitals together, which random letters nearly always have. One of the 12, `homeHubMixedHubVersionLearnMoreURL`, would still be flagged |

## The merged PRs

The six lists hold 611 PRs, 577 of them different; one, tokio-rs/tokio#8719, is gone from GitHub and is left out of [infra](infra/prs.json). `code/secret` raised nothing on any of them.

That proves little. Those PRs add 35,199 lines, 16,201 of them in tests, and not one has even the first letters of these shapes (`glpat-`, `hf_`, `dapi` and so on).

All but 40 of the PRs were read from their diffs alone (555 GitHub API calls in all), without the files' full text that `planted.py checks` would fetch. For this rule that changes two things only: a file moved out of a template's name is read whole only with its text, and a private key whose header is a hunk's last line needs the line after it.

## The projects' files read whole

So the shapes were also run on every text file of the 43 projects of those lists, at their default branch on 2026-12-22, as if a PR had just added every line ([read-whole.csv](read-whole.csv), [read-whole.json](read-whole.json) with each project's commit): 113,763 files (588 of them links to another file of the same project), 47,985 of them tests, and 19,977,025 lines. Nothing was flagged, by the new shapes or the old. The new shapes' first letters occur there 56 times: `dapi` 24, `glpat-` 17, `xapp-` 13 and a Slack webhook's address twice.

As a harder test, the same patterns read the source of the Go modules and Rust crates installed on that laptop: 265,341 files (86,700 tests) and 126 million lines. They include Trivy, a secret scanner whose tests hold made-up tokens, and GitLab's own API client. This can't be repeated exactly elsewhere, so it isn't in the CSV.

- **The new shapes, as they are now:** nothing.
- **Before that, one finding:** a made-up GitLab job token (`glcbt-`) in a Trivy test. That shape was taken out: a job token stops working when its job ends, so a leaked one is seldom worth a critical finding.
- **Left alone as placeholders:** three `glpat-` test tokens and one Slack webhook in GitLab's client.
- **The shapes from before this change:** 33 findings (GitHub, AWS, `sk-`), 29 of them in Trivy's tests and the other four in the tests of go-github and Go's oauth2.

## Where the shapes come from

Most of the prefixes and lengths are from [gitleaks' rules](https://github.com/gitleaks/gitleaks/blob/master/config/gitleaks.toml) (MIT), read on 2026-12-22. These differ from gitleaks':

- **GitLab:** gitleaks gives each prefix one length: 50 for `glagent-`, 40 hexadecimal digits for `glptt-`, 64 characters for `gloas-` and 20 for the rest. GitLab's source now makes agent and trigger tokens like the rest, and those lengths miss them: `glagent-` has under 50 characters before a dot, and `glptt-` has 20. So 20 or more are enough for every prefix but `gloas-`, with a capital among the first 20, and the older hexadecimal trigger token has a shape of its own. `glrtr-` is in GitLab's documentation and not in gitleaks. An instance can put its own prefix in front (`acme-gldt-…`), so a hyphen may come before.
- **Vault:** the 24-character token is from HashiCorp's documentation. gitleaks has only the long one.
- **Docker Hub:** gitleaks has no rule. The prefixes are from Docker's API reference, the lengths from [betterleaks](https://github.com/betterleaks/betterleaks) (MIT).
- **Doppler:** gitleaks has `dp.pt.` alone. The others are from Doppler's documentation.
- **Hugging Face:** stricter, with two capitals together.
- **Sentry and age:** `sntrya_`, `sntryi_` and `sntrym_` are from Sentry's source, and age's `PQ-` form is from its specification.
- **Slack's app token:** stricter, with the length of the last part from gitleaks' own test tokens, and it may be the rotating form.
- **Grafana's `glc_`:** stricter, with the `eyJ` of gitleaks' own test token.
- **Looser than gitleaks':** Slack's `xoxe-` (a digit and 50 characters or more; gitleaks wants 146), Slack's webhook (40 or more after `services/`; gitleaks wants 43), Sentry's `sntrys_` (gitleaks also looks for two of its fields) and Terraform Cloud's (gitleaks also wants the 14 characters before `.atlasv1.`). For most of the others gitleaks wants a quote, a space or the line's end after the token, and these patterns don't.

What the provider itself says:

| Shape | The provider's own documentation or source |
| --- | --- |
| GitLab | Its documentation lists every prefix used here, without lengths. Its source has the forms above |
| Slack | Shows the webhook's form, `xapp-1-`, `xoxe.xapp-` and `xoxe-1-`. No lengths |
| Hugging Face | Shows `hf_`. No length |
| DigitalOcean | Shows `dop_v1_`, `doo_v1_` and `dor_v1_`. No length |
| Shopify | Gives `shpat_` and `shppa_`. `shpca_`, `shpss_` and the length are gitleaks' alone |
| SendGrid | Its page on API keys names 69 characters, the length the pattern matches. The prefix is gitleaks' alone |
| Docker Hub | Its API reference shows `dckr_pat_` and `dckr_oat_`. No lengths |
| Notion | Announces `ntn_`. No length |
| Sentry | Its source has the prefixes and 32 random bytes in hexadecimal, and its design note has the form of an organization token |
| Grafana | Shows a `glsa_` token of this form, and `glc_` |
| Vault | Gives `hvs.` and `hvb.` and "24 or more" characters, and shows a token of 24. The 90 of the long form are gitleaks' alone |
| Doppler | Gives the patterns themselves |
| Pulumi | Shows `pul-`. No length |
| Terraform Cloud | Shows a token of this form |
| RubyGems | rubygems.org's source has 24 random bytes in hexadecimal |
| age | The specification has the prefix and the Bech32 encoding |
| Databricks, Linear, Postman | Nothing found on the pages read, so these are gitleaks' alone |

Left out:
- **GitLab's `glcbt-`, `glimt-`, `glwt-`, `gljsrt-` and `glhcat-`:** the first two for the reasons above. The others are for a workspace, one job's runner and the health check page, and each opens little.
- **Older or rarer forms:** GitLab's runner registration token (`GR1348941`) and Hugging Face's organization token (`api_org_`), which gitleaks has, and Vault's recovery token (`hvr.`).
- **Twilio's `SK` and 32 hexadecimal digits:** by Twilio's documentation that is the key's identifier. Its secret is a separate value with no prefix.
- **Every rule that needs the provider's name near the value, JWTs and `curl` commands.**

## What this doesn't show

- How many real leaked tokens the shapes catch. No real token was used, and nothing was checked with a provider.
- Tokens from before a provider had its prefix (Notion's `secret_`, Vault's `s.`), GitLab's personal access tokens on a server that changed `glpat-`, and Vault tokens of 25 to 89 characters, if there are any.
- Made-up tokens in tests. One with a real token's shape is flagged, as it is for GitHub's and AWS's. None of the 43 projects has one, but a project that tests a secret scanner will.
