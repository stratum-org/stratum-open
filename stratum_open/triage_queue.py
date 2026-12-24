"""The triage queue: one issue listing every open PR, sorted.

It's rebuilt from each PR's last Stratum summary, so it costs no model calls
and needs no database.
"""

from __future__ import annotations

import re

from stratum_open.github import publish
from stratum_open.runner import Context
from stratum_open.triage import PRFacts, Triage, render_queue, whose_turn

TITLE = "Stratum triage queue"
MAX_PULLS = 100


def update_queue(ctx: Context, *, post: bool = True, poster: str | None = None) -> str:
    """`poster` is the login the queue issue is posted as, when that isn't
    `ctx.bot`, the login whose PR summaries are read (the CLI with a personal
    token reads the Action's summaries and posts as the token's user)."""
    gh = ctx.gh
    rows: list[tuple[PRFacts, Triage | None]] = []
    for pull in gh.open_pulls_with_comments(MAX_PULLS):
        if pull.get("draft"):
            continue
        found = publish.current_state(pull["comments"], ctx.bot)[1].triage
        facts = PRFacts.from_pull(pull, [])
        facts.linked_issues = pull.get("linked_issues")  # None: not known, so it's grouped with nothing
        facts.additions, facts.deletions = found.get("additions", 0), found.get("deletions", 0)
        facts.lines = set(re.findall("[0-9a-f]{8}", str(found.get("lines"))))
        result = None
        if found.get("key"):
            result = Triage(str(found["key"]), _strings(found.get("reasons")), _strings(found.get("evidence")), _number(found.get("score")))
        facts.turn, facts.done = whose_turn(pull, result), bool(pull.get("done"))
        rows.append((facts, result))
    body = render_queue(rows, ctx.policy)
    return _post(ctx, body, poster or ctx.bot) if post else body


def _strings(value) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _post(ctx: Context, body: str, poster: str) -> str:
    """Edit the queue issue in place when there is one, else create it."""
    gh = ctx.gh
    issue = next((i for i in gh.paginate(f"/repos/{gh.repo}/issues", state="open")
                  if i.get("title") == TITLE and "pull_request" not in i
                  and publish._is_bot(i, poster)), None)
    if issue:
        gh.edit_issue(issue["number"], body)
    else:
        gh.create_issue(TITLE, body)
    return body
