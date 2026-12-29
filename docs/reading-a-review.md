# Read a review

A review has up to four parts: a summary comment, comments on lines, a check run, and a label if you turned labels on.

![Two inline comments from Stratum Open's checks on a pull request: couponkit-pro isn't on PyPI, and line 6 has what looks like an API key](images/review.png)

## Who said it: a check or the model

This matters more than the severity. The small print under each comment says which one it was. In the summary, the parts the model wrote are marked "AI-generated". (0.3.0 says "From the model." under a comment, and marks nothing in the summary.)

- **"From a check (`code/sql`)."** A fixed rule matched. It gives the same answer every time, and [Checks](checks.md) says what each rule looks for. It can still be harmless in your case, since a rule sees the pattern and not your intent.
- **"AI-generated, from the model."** A language model read the diff and thinks this is wrong. Treat it as a comment from a reviewer who's new to your project: often useful, sometimes mistaken.

## The summary comment

This is the summary for a PR that adds a user search. Stratum wrote everything here except the model's own words, which are made up for the example.

> ### Stratum review
>
> **What this PR does (AI-generated):** Adds user search by name and a backup helper.
> **Matches its description (AI-generated):** Partly. The description doesn't mention the backup helper.
>
> **Triage:** `triage: needs work`
> - 2 serious findings to fix: Command run through a shell; SQL built from strings.
> - In its favour: CI passes. Linked to #3.
>
> **Findings:** 2 high, 1 medium. 3 on the changed lines below.

Below that, some reviews have more:

- **Check first** and **Walkthrough**: where to start, and what changed, with [`review.walkthrough`](policy.md#extra-passes-by-the-model). They have no mark when the model's answer didn't come and Stratum worked them out from the findings and the files.
- **From the project's history:** what your git history says about the changed files, such as a file that keeps needing fixes. See [Project history](project-history.md).
- **Couldn't do everything:** what this review missed, such as a model call that failed. Read this before you trust a quiet review.
- **What was reviewed** (folded): how many files the model read, which model it was, and which rules applied. Problems with your policy file show up here too.

To keep the model's findings but not its summary, set [`review.ai_summary: false`](policy.md#leave-out-the-models-summary).

There's one summary per PR. Each push edits it instead of adding another.

## Severity

| Severity | From a check, it means | Example |
| --- | --- | --- |
| Critical | Stop and look now | A secret in the code |
| High | Likely a real problem | SQL built from strings |
| Medium | Worth a look | A workflow that gets a write permission |
| Low | For your information | A new dependency |

The model picks its own severities, so they're less consistent. Its findings below `review.min_severity` (`medium` by default) aren't shown. The checks' findings always are.

## The check run

| Result | When |
| --- | --- |
| Failed | There's a critical finding |
| Neutral | There's a high finding, **or the review is incomplete** |
| Passed | Neither |

An incomplete review is one where a model call failed or was cut off, where a finding could be about any of several files, or where a file couldn't be read. So a neutral check with no high finding means "I didn't see everything", and the summary says what's missing.

### Judge by score instead

`review.conclusion: score` uses a 0–100 risk score. The worst finding sets the start, and each further finding adds 2:

| Worst finding | Score starts at |
| --- | --- |
| None | 5 |
| Low | 20 |
| Medium | 45 |
| High | 70 |
| Critical | 88 |

With the default limits (`fail_at: 70`, `warn_at: 50`), this is **stricter** than judging by severity: one high finding already fails the check. Raise `fail_at` if you don't want that.

## What happens on the next push

Stratum reviews only the files that changed since its last review, plus any it couldn't read then. What it already found is kept:

```mermaid
stateDiagram-v2
    [*] --> Open: found
    Open --> Open: a push that leaves the code alone
    Open --> Closed: the code it's about changes
    Open --> Closed: the check no longer finds it
    Open --> Hidden: /stratum ignore
    Closed --> [*]
    Hidden --> [*]
```

A model finding stays open **until its code changes**, even if the model doesn't mention it the second time. Models don't repeat themselves reliably, so silence isn't proof of a fix.

When a finding closes, Stratum resolves its thread and writes the reason in it.

The model reads the whole PR again when a maintainer comments `/stratum review`. It does so at the next review after the base branch changes, too. After someone edits the title or description, the next review reads the whole PR, or only the changed files if a push started it. The edit itself never starts the model, but it [can update the label](triage.md#when-someone-edits-the-description).

## Answer a finding

Reply to the comment, or use the PR's comment box:

- `/stratum explain` for more detail;
- `/stratum ignore` to hide it on this PR;
- `/stratum ask why is this unsafe here?` to ask your own question.

[Commands](commands.md) says who can use each one, and what to do on a PR from a fork, where replies don't work with the Action.
