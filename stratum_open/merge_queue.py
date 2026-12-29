"""GitHub's merge queue: Stratum's check on the commit GitHub makes for a queued PR.

GitHub merges that commit once every required check has passed on it, so the
PR's own result is reported there again. No model, no new review, and nothing
on the PR.
"""

from __future__ import annotations

import re

from stratum_open.github import publish
from stratum_open.github.api import GitHub
from stratum_open.runner import load_context_policy
from stratum_open.util import redact

AGAIN = "add the pull request to the merge queue again."  # GitHub takes one whose check fails out of it


def queued_pull(group: dict) -> int | None:
    """The PR a `merge_group` event is for. Only GitHub names the queue's
    branches, `gh-readonly-queue/<base branch>/pr-<number>-<commit>`; the commit's
    message has the PR's own title and branch in it. The base branch is taken out
    as the event gives it, since its name can look like the rest."""
    base = group["base_ref"].removeprefix("refs/heads/")
    named = re.fullmatch(rf"refs/heads/gh-readonly-queue/{re.escape(base)}/pr-(\d+)-[0-9a-f]+", group["head_ref"])
    return int(named[1]) if named else None


def report_queued(gh: GitHub, payload: dict, default_branch: str) -> str:
    """Give a queued commit the result of its PR's newest commit, and return
    the conclusion.

    A queued commit also holds the PRs ahead of it in the queue. They don't
    count here: each has a commit and a check of its own, and when one fails
    GitHub takes it out and makes the commits behind it again."""
    group, name, run_id = payload["merge_group"], publish.CHECK_NAME, None
    head = group["head_sha"]
    try:
        name = load_context_policy(gh, default_branch).review.check_name
        started = gh.start_check_run(head, name, "Reading the pull request's result", "")
        run_id = started["id"]
        conclusion, title, text = _result(gh, queued_pull(group), name, started["app"]["slug"])
        gh.check_run(head, name, conclusion, title, text, "", [], run_id=run_id)
    except Exception as exc:  # not neutral, which GitHub takes for a pass: the result may be a failure
        gh.check_run(head, name, "failure", "Stratum couldn't report the pull request's result",
                     f"{redact(f'{type(exc).__name__}: {exc}')[:1000]}\n\nTo try once more, {AGAIN}", "", [], run_id=run_id)
        raise
    return conclusion


def _result(gh: GitHub, number: int | None, name: str, app: str) -> tuple[str, str, str]:
    """The conclusion, title and text of the queued commit's check. A review
    that isn't done fails it: waiting could hold up the queue for good, and a
    pass could let a failure through."""
    if number is None:
        return "failure", "No pull request found", "The name of this commit's branch doesn't say which pull request GitHub made it for."
    head = gh.pull(number)["head"]["sha"]
    where = f"#{number}'s newest commit, {head}"
    runs = gh.check_runs(head, name)
    if not runs:  # so the check isn't required, or someone let the PR past it: GitHub queues no other
        return "neutral", f"#{number}: no result", f"Stratum has no result for {where}, so this says nothing about it."
    run = publish.last_result(runs, name, app)
    if run is None or run["conclusion"] not in ("success", "neutral", "failure"):
        return "failure", f"#{number}: not reviewed yet", f"Stratum hasn't finished a review of {where}. When it has, {AGAIN}"
    return run["conclusion"], f"#{number}: {run['output']['title']}", (
        f"The result of [Stratum's check]({run['html_url']}) on {where}. The commit in the merge queue wasn't reviewed itself.")
