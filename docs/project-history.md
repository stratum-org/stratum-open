# Project history

Your git history knows things a diff doesn't show: which files break often, who understands them, and what depends on them. Stratum reads it from the checkout of your default branch and adds what's relevant to the review, under "From the project's history". The model sees the same notes.

This needs the history, so keep `fetch-depth: 0` in the workflow's checkout step.

## Hotspots

> `app/billing.py` is a hotspot: changed 14 times in the last 180 days, 3 of them reverts or hotfixes, and among the more complex files (61 branches and conditions). Reviewed strictly.

A hotspot is a source file where a mistake is both likely and costly. A file is one when either is true:

- it changed at least twice in the window, and it's at least as complex as the typical file that changed;
- at least two of its commits were reverts or hotfixes, however simple the file is.

"Complex" is a rough count of branches and conditions. It ranks files against each other and isn't a grade. Tests and generated files are left out.

Hotspots go to the model first, with a note to review them strictly.

## Files that many others import

> `app/db.py` is imported by 23 files (e.g. `app/users.py`, `app/orders.py`, `app/admin.py`).

Shown when at least three files import the changed one. It follows imports in Python, JavaScript and TypeScript. It doesn't follow path aliases such as `@/lib`, so the real number can be higher.

## Code only one person knows

> Only `alice` has changed `backend/api` in the last 180 days (9 of 10 commits); a maintainer may want them to review this.

Shown when one person made at least 80% of the commits to that folder, out of five or more, and they didn't write this PR. Email addresses are never shown.

## Code owners

If you have a `CODEOWNERS` file, the summary says who owns the changed files. Names are written so that nobody gets a notification.

## Track records

A track record lists someone's merged PRs in this repo and which of them had to be reverted or fixed soon after.

A merged PR counts against its author when, later on the default branch:

- it's **reverted**, or
- within 14 days, a commit mentions its number together with "fix", "fixes" or "follow-up".

Release notes that list PRs don't count.

Records can be unfair, so they're limited on purpose:

- **They change nothing by default.** They count in triage only with `track_record.affects_triage: true`.
- **Everyone can see their own**, with `/stratum record` on any PR.
- **They stay in one repo**, and aren't stored. They're rebuilt from git each time.
- **You can correct them.** Put `Stratum-Record: ignore` on its own line in a commit's message, and that commit counts against nobody. That's useful for a revert that wasn't the author's fault.
- **You can leave someone out**, with `track_record.exclude`.

Even with `affects_triage` on, a record needs three merged PRs or more before it counts, and only the last ten are looked at.

PRs merged by rebase aren't counted, because git doesn't record which PR they came from.

`track_record.window_days` (180 by default) sets how far back all of this page looks.
