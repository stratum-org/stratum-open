"""One PR, start to finish: read it, check it, review it, sort it, publish.

The Action, the App and the CLI all call `review_pull`; they differ only in
the `Context` they pass (where the token comes from, whether anything is
stored, whether there's a checkout of the default branch to read history
from).
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import subprocess
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import requests

from stratum_open import agent_prs
from stratum_open.checks import unreadable
from stratum_open.checks.common import BINARY_EXTENSIONS, extension
from stratum_open.checks.dependencies import OSV_RULES, REGISTRY_RULES
from stratum_open.checks.tools import Worktree
from stratum_open.diff import FileDiff, parse_diff, sendable
from stratum_open.engine import COVERED, FIXED, EngineResult, analyze, carry, default_conclusion, effective_policy, follow, reported, settle, skipped_by, snippet_of  # noqa: F401  (effective_policy: re-exported)
from stratum_open.findings import Finding, placeable, rank, risk_score
from stratum_open.github import feedback, publish
from stratum_open.github.api import GitHub, GitHubError
from stratum_open.model import NO_KEY, Model
from stratum_open.policy import Policy, endpoint_off, load_policy, matches_any, plain_path
from stratum_open.profiles import PRESETS, model_settings_line
from stratum_open.review import GUIDANCE_CHARS, ReviewResult, _worse
from stratum_open.review_large import LargeReview
from stratum_open.sarif import TOOL as SARIF_TOOL
from stratum_open.storage import NullStorage, Storage
from stratum_open.track_record import AuthorRecord, author_identity, build_records, describe_subprocess_error
from stratum_open.triage import PRFacts, Triage, changed_lines, triage
from stratum_open.util import AI_MARK, count, in_code, redact

MAX_BANDIT_FILES = 20
MAX_CONTEXT_FILES = 20
MAX_SQL_FILES = 20  # Python and PHP files read in full for where the values in their SQL come from
MAX_PROMISE_FILES = 20  # JavaScript and TypeScript files read in full for checks.floating_promises
MAX_SCRIPT_FILES = 20  # shell scripts, and files that may be one, read in full for checks.shellcheck
MAX_MOVED_FILES = 20  # files moved into a check's scope, which the checks read in full
MAX_MOVED_TRIES = 3 * MAX_MOVED_FILES  # reads of such files, the binary ones included: each is an API call
MAX_MOVED_BYTES = 1_000_000  # the contents API's own limit for a file's text
MAX_REVIEW_TEXT_FILES = 20  # files whose text is fetched for review.context_lines
# The JSON size of the unread paths kept in the summary's state (about 60 paths), so they don't crowd the
# findings out of the comment; past it, the next run reads everything since the old head.
MAX_UNREAD_BYTES = 4000
MAX_UNPLACED_BYTES = 2000  # likewise, of the findings left out as on a file name that fits several files
# Reviews of one commit that may send a file and get no usable answer for it: one cut off or not
# the JSON asked for, or a call that timed out or that the server refused (400, 413). Every event
# on a commit (CI finishing, a reopen, a re-run) reviews it again, and each of these tends to
# repeat for the same input, so after these the file waits for a push or for `/stratum review`.
# A server that couldn't be reached, or kept failing (429, 5xx), doesn't count: an outage passes.
MAX_UNUSABLE_TRIES = 2
LOOKUP_RULES = REGISTRY_RULES + OSV_RULES  # checks' findings the state keeps first, as the model's: nothing may answer about them next time


@dataclass
class Context:
    gh: GitHub
    policy: Policy
    model: Model | None
    bot: str  # the login Stratum posts as
    default_branch: str = "main"  # what `policy` and the files `review.instruction_files` names are read from
    storage: Storage = field(default_factory=NullStorage)
    checkout: str | None = None  # a trusted checkout of the default branch, with history
    # A checkout of the PR's head, for the checks that build its code (checks.go_vet, checks.clippy).
    # Building runs the code, so `worktree_for` refuses it for a PR from a fork.
    head_checkout: str | None = None
    history_ref: str = "HEAD"  # the default branch inside `checkout`
    lookup: object | None = None  # registry lookups for the dependency check
    feedback: bool = False  # 👍/👎 counted (the App, which can store them)
    # A reply in an inline thread on a PR from a fork reaches Stratum with a token
    # that can write. Not with the Action: GitHub gives that run a read-only one.
    fork_replies: bool = True
    own_checks: tuple[str, ...] = ()  # check runs of Stratum's own job, which aren't CI
    early: publish.Early | None = None  # the check run the Action's early step started, for when its comment couldn't be posted
    log: Callable[[str], None] = print


# The `name:` of the queue job in examples/stratum.yml and .github/workflows/stratum.yml; keep them in step.
# Its check runs land on PRs' heads, often cancelled by a newer rebuild, and aren't CI.
QUEUE_JOB = "Stratum triage queue"
# The review's job there. A live review leaves its own job out of CI by the name the runner gives it;
# anything else that reads a commit's CI knows only this name.
ACTION_JOB = "stratum"


@dataclass
class Outcome:
    number: int
    status: str  # published | dry-run | skipped | superseded
    findings: list[Finding] = field(default_factory=list)
    triage: Triage | None = None
    review: ReviewResult | None = None
    summary: str = ""
    note: str = ""
    early: publish.Early | None = None  # what `post_early` left for the full review to complete, or what that review completed
    head: str = ""  # the commit the review read, which can be newer than the event's


def load_context_policy(gh: GitHub, default_branch: str) -> Policy:
    """Rules come from the default branch only, never from the PR."""
    return load_policy(lambda path: gh.file_text(path, default_branch))


def read_instructions(policy: Policy, read: Callable[[str], str | None], where: str) -> tuple[str, str]:
    """The text of `review.instruction_files`, for `analyze`'s `guidance`, and
    a line saying what it holds of each. `read(path)` gives a file's text at
    `where`, the default branch: never the PR's head, since these steer the review."""
    from stratum_open.checks.common import looks_binary

    guidance, said = "", []
    for path in policy.review.instruction_files:
        room = GUIDANCE_CHARS - len(guidance) - len(f"From {path}:\n")
        if room <= 0:
            said.append(f"`{path}`, left out (those before it took all the room)")
            continue
        text, at = read(path), path
        for _ in range(5):  # a link may lead to another, or around in a circle
            if not text or "\n" in text or len(text) > 255:
                break
            # It may be a symlink: GitHub's API follows one, while GitLab's and git give the path it holds.
            at = posixpath.normpath(posixpath.join(posixpath.dirname(at), text))
            target = read(at) if plain_path(at) else None
            if target is None and len(text.split()) > 1:
                break  # words, not a path: a file of one line
            text = target
        else:
            text = None
        text = (text or "").strip()
        if not text or looks_binary(text) or len(text) > MAX_MOVED_BYTES:
            said.append(f"`{path}`, not used (it's missing, empty, binary, over 1 MB or a broken link there)")
            continue
        guidance += f"From {path}:\n{text[:room]}\n\n"
        said.append(f"`{path}`" + (f", only its first {room:,} of {len(text):,} characters" if len(text) > room else ""))
    return guidance, f"The project's instruction files, as they are on `{where}`: {'; '.join(said)}."


def skip_reason(pull: dict, action: str | None, policy: Policy) -> str | None:
    """Why a PR event doesn't start a review, per `review.events` and the
    `review.skip_*` settings; None when it should. `action` is None for a
    review that isn't a PR event (CI finishing), which skips the events check.
    `/stratum review` doesn't ask: a maintainer asking outranks these."""
    rules = policy.review
    if action is not None and action not in rules.events:
        return f"Nothing to do for a {action} event."
    if pull.get("draft") and rules.skip_drafts:
        return "Draft PR: Stratum reviews it once it's ready for review, or on `/stratum review`."
    user = pull.get("user") or {}
    login = user.get("login", "")
    if rules.skip_bots and (user.get("type") == "Bot" or login.endswith("[bot]")):
        return f"A PR by a bot ({login}), and review.skip_bots is on."
    if login.lower() in {name.lower() for name in rules.skip_authors}:
        return f"PRs by {login} aren't reviewed (review.skip_authors)."
    # GitHub treats label names as case-insensitive, and a repo can't hold both
    # `wip` and `WIP`, so the policy's spelling shouldn't have to match the PR's.
    wanted = {name.lower() for name in rules.skip_labels}
    labels = sorted(name for name in label_names(pull) if name.lower() in wanted)
    if labels:
        return f"The PR has the label {labels[0]!r} (review.skip_labels)."
    branch = (pull.get("head") or {}).get("ref", "")
    # Only this repository's own branches: whoever opens a PR from a fork names its branch.
    here = ((pull.get("base") or {}).get("repo") or {}).get("full_name") or ""
    if branch and matches_any(branch, rules.skip_branches) and not from_fork(pull, here):
        return f"PRs from {branch} aren't reviewed (review.skip_branches)."
    return None


def label_names(pull: dict) -> list[str]:
    return [label.get("name", "") for label in pull.get("labels") or [] if isinstance(label, dict)]


def from_fork(pull: dict, repo: str) -> bool:
    """Whether a PR's branch is in another repository. A fork that was deleted
    leaves `head.repo` empty, which is still not this one."""
    head = pull.get("head") or {}
    return "repo" in head and ((head["repo"] or {}).get("full_name") or "").lower() != repo.lower()


def worktree_for(ctx: Context, pull: dict) -> Worktree | None:
    """The PR's head on disk for the checks that build its code, when the
    caller has a checkout of it (`ctx.head_checkout`) and the policy turns
    one of them on. Building the code runs it (build scripts, macros, cgo),
    and the job holds a token that can write to this repository, so it's
    refused, with the reason:
    - unless the PR's branch is positively in this repository: a fork, a
      deleted fork, or a pull without that field never is;
    - for a PR a bot opened (Dependabot, Renovate), or one whose author
      isn't plainly a person (GitHub's type `User`), unless
      `checks.build_bot_prs` is on: its code is a dependency's release, which
      CI builds under `pull_request`, with a read-only token and no secrets;
    - when the checkout isn't at the PR's head, since the lines the tools
      report wouldn't be the ones the diff adds.
    Someone who can push a branch here can already run code in its
    workflows, so their PR is built."""
    if not ctx.head_checkout or not (ctx.policy.checks.go_vet or ctx.policy.checks.clippy):
        return None
    head_repo = ((((pull.get("head") or {}).get("repo") or {}).get("full_name")) or "").lower()
    if not head_repo or head_repo != ctx.gh.repo.lower():
        return Worktree(ctx.head_checkout, "the PR comes from a fork, and building its code would run it in a job that holds "
                                           "this repository's token.")
    # A person only on a positive match, as for the fork check: no user, no type, a type other than
    # "User" (Bot, Organization, Mannequin) or a login ending in "[bot]", in any case, is a bot here.
    user = pull.get("user") or {}
    person = user.get("type") == "User" and not (user.get("login") or "").lower().endswith("[bot]")
    if not person and not ctx.policy.checks.build_bot_prs:
        return Worktree(ctx.head_checkout, f"the PR is by a bot ({user.get('login') or 'unknown'}), and building it would run the "
                                           "code of the releases it brings in, in a job that holds this repository's token "
                                           "(`checks.build_bot_prs` allows it).")
    head = (pull.get("head") or {}).get("sha", "")
    try:
        at = subprocess.run(["git", "-C", ctx.head_checkout, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        at = ""
    if not head or at != head:
        return Worktree(ctx.head_checkout, f"the checkout of the PR is at {at[:7] or 'no commit'}, not at its head {head[:7]}, "
                                           "so the lines it would report aren't the ones this review reads.")
    return Worktree(ctx.head_checkout)


def _by_fingerprint(ctx: Context, pull: dict) -> bool:
    """Whether inline comments name their fingerprint, since a reply to them can't be read (see Context.fork_replies)."""
    return not ctx.fork_replies and from_fork(pull, ctx.gh.repo)


def review_pull(ctx: Context, number: int, *, full: bool = False, post: bool = True, retry: bool = True, at: str = "",
                edited: bool = False, again: publish.State | None = None, restore: int = 0, dropped: dict[str, str] | None = None) -> Outcome:
    """`retry=False` makes no model call at all (a redraw, like an ignore):
    what the model hasn't read is left for the next review. `at`: the commit
    the caller checked; when the PR's head is another one by now, nothing is
    read or posted, and the head's own review sorts it. `edited`: someone
    edited the title or description, so the PR is sorted again with no model
    call, and never closed. Only if its last review was of this commit and
    base branch: otherwise that's a review's to do, and it reads the new text.
    `again`: when this run starts over, the state it had. `restore`: that's
    what it wrote and another run replaced, so it's drawn again, for the
    first, second or third time. `dropped`: what it closed then, and why."""
    gh = ctx.gh
    pull = gh.pull(number)
    closed = "" if pull.get("state") == "open" else "the PR isn't open"
    if closed and post:
        return Outcome(number, "skipped", note=closed)
    if closed:
        ctx.log(f"#{number}: {closed}")
    head = pull["head"]["sha"]
    if at and head != at:
        return Outcome(number, "superseded", note="a newer commit arrived", head=head)
    if edited:
        retry, at = False, head
    files = parse_diff(gh.pull_diff(number))
    # What the model judges: the title, the description, and the files it can be sent.
    sent = [f for f in files if sendable(f, ctx.policy.ignored)]
    judged = repr([pull.get("title") or "", pull.get("body") or "", sent])
    said_of = hashlib.sha256(judged.encode()).hexdigest()[:16]
    paths = [f.path for f in files]
    comments = gh.issue_comments(number)
    existing, state = publish.current_state(comments, ctx.bot)
    seen = existing["body"] if existing else ""
    if again and restore:
        state = again
    early = publish.Early.decode(existing["body"], head) if existing else None  # `review.early_checks` posted the checks first
    if early is None and ctx.early is not None and ctx.early.head == head:
        early = ctx.early
    problems: list[str] = []

    # What the model reads this time: everything, or only what changed since
    # the head it last reviewed, plus what it couldn't read there. With no
    # model or `retry=False` it reads nothing, and what changed since that
    # head is what's left unread, so that's worked out on a full review too.
    # Another base branch can bring files into the diff that no push changed,
    # so then it's everything again.
    reads = ctx.model is not None and retry
    base = (pull.get("base") or {}).get("ref") or ""
    if edited and (state.reviewed != head or state.head and state.base != base):  # with no `head`, it's all unread on any base
        return Outcome(number, "skipped", note="Stratum hasn't reviewed this commit on this base branch yet; that review reads the new text", head=head)
    # The Action doesn't start Ollama for an edit or an ignore, so the model can't be asked its size, and a guess could turn checks on or off.
    same_profile = not retry and ctx.policy.review.profile == "auto" and state.profile in PRESETS
    given = ctx
    if same_profile:
        ctx = replace(ctx, policy=replace(ctx.policy, review=replace(ctx.policy.review, profile=state.profile)))
    since: set[str] | None = None  # the files changed since `state.head`; None when that isn't known
    if state.head and (not full or not reads) and state.base in ("", base):
        if state.head == head:
            since = set()
        else:
            compared = gh.compare_files(state.head, head)
            since = set(compared) & set(paths) if compared is not None else None
    changed = None if full else since
    moved = _follow(ctx, state, files, since)
    if again:  # the other run may have read the summary before an ignore and written it after
        state.ignored = list(dict.fromkeys(state.ignored + again.ignored))
        state.ignored_rules = list(dict.fromkeys(state.ignored_rules + again.ignored_rules))
    # `unread` records paths, not passes: a file read again goes through every
    # pass (per-file, lenses, chunked, verify, synthesis), even if one failed.
    # The tries count only on the commit they were made on, and `/stratum
    # review` (a full review) starts them again.
    tries = state.tries_by_path() if state.head == head and not full else {}
    retried: set[str] = set()
    incremental = changed is not None
    if incremental and reads:
        retried = (set(state.unread) & {f.path for f in sent}) - changed - {p for p, n in tries.items() if n >= MAX_UNUSABLE_TRIES}
        changed = changed | retried
        # An edited description, say: what the model said is about the old one, and no file is due that would have
        # it asked again. It reads them all, and is told what it already found, so it doesn't say it twice.
        if state.said_of.rstrip("?" if state.reviewed == head else "") != said_of and not any(f.path in changed for f in sent):
            changed, incremental = set(paths), False

    notes, hotspots, boundary, file_notes = _history(ctx, files, pull)
    record = _record(ctx, pull)
    agent = _agent(ctx, pull, paths, problems)
    # `review.agent_prs_logic_pass`: the logic pass, on this PR only.
    logic = reads and agent is not None and agent.likely and ctx.policy.review.agent_prs_logic_pass and not ctx.policy.review.logic_pass
    review_policy = replace(ctx.policy, review=replace(ctx.policy.review, logic_pass=True)) if logic else ctx.policy
    muted = sorted(ctx.storage.muted_rules(gh.repo)) if ctx.feedback else []
    learned = (feedback.learn(gh, ctx.bot, lookback=ctx.policy.review.learn_lookback, resets=ctx.storage.vote_resets(gh.repo))
               if ctx.policy.review.learn_from_history else None)
    # Whether the profile shows code around each hunk, so the files' text is worth fetching.
    around = ctx.model is not None and effective_policy(ctx.policy, ctx.model)[0].review.context_lines > 0
    contents = _contents(ctx, files, head, around=around, saved=state.findings)
    guidance, instructions = "", ""
    if ctx.policy.review.instruction_files and reads and any(changed is None or f.path in changed for f in sent):
        try:
            guidance, instructions = read_instructions(
                ctx.policy, lambda path: gh.file_text(path, ctx.default_branch, max_bytes=MAX_MOVED_BYTES), ctx.default_branch)
        except GitHubError as exc:
            problems.append(f"Couldn't read the project's instruction files ({exc.status}), so the model reviewed without them.")
    if learned is not None:  # a vote is on the comment, which has the old fingerprint until this review moves it
        learned.fingerprints = {moved.get(fp, fp): prs for fp, prs in learned.fingerprints.items()}
    ignored = set(state.ignored) | set(learned.fingerprints if learned else ())
    ignored_rules = set(state.ignored_rules) | set(muted) | set(learned.rules if learned else ())
    engine = analyze(
        title=pull.get("title") or "", description=pull.get("body") or "", files=files, policy=review_policy, model=ctx.model,
        contents=contents, lookup=ctx.lookup, only_paths=changed if retry else set(), first=retried, worktree=worktree_for(ctx, pull),
        previous=state.findings,
        notes=notes, hotspots=hotspots, guidance=guidance, file_notes=file_notes, **boundary,
        exclude_fingerprints=ignored, exclude_rules=ignored_rules,
        log=(lambda prompt, reply: ctx.storage.record_job(gh.repo, number, "prompt", "logged", prompt_log=f"{prompt}\n\n---\n\n{reply}")),
    )
    policy, findings, result, gone = engine.policy, engine.findings, engine.review, {**(dropped or {}), **engine.gone}
    # Before the check sweep below, which would call an ignored check "fixed".
    hidden: list[Finding] = []  # left out for being like comments maintainers rejected before (review.learn_from_history)
    for finding in engine.excluded:
        if finding.fingerprint in state.ignored or finding.rule in state.ignored_rules:
            gone.setdefault(finding.fingerprint, "Ignored on this PR.")
        elif finding.rule in muted:
            gone.setdefault(finding.fingerprint, "Muted in this repository.")
        elif learned is not None and learned.rejected_on(finding) is not None:
            hidden.append(finding)
            gone.setdefault(finding.fingerprint, f"Hidden: maintainers rejected comments like this one {_on_prs(learned.rejected_on(finding), number)}.")
    raised: dict[str, str] = {}  # a model call raised: the summary gets the one-line error, the log the rest, once per error
    for call in (result.calls if result else []) + (engine.large.calls if engine.large else []):
        if call.get("traceback"):
            raised.setdefault(call.get("error", ""), call["traceback"])
    for error, trace in raised.items():
        ctx.log(redact(f"model review failed: {error}\n{trace}"))
    if result is not None:
        if result.calls and not result.ran:  # no calls: nothing it was given could be sent
            problems.extend(model_problems(sorted({c["error"] for c in result.calls if c.get("error")}), per_file=engine.answered))
        else:
            problems.extend(lost_replies(result.failed_calls, len(result.calls), result.salvaged_calls))
    elif ctx.model is None and not endpoint_off(ctx.policy.review.endpoint):  # off is the maintainers' choice, not a problem: the details say it
        problems.append("No model is configured, so this review has only the checks.")
    if engine.unanswered:
        names = list(dict.fromkeys(engine.unanswered))
        problems.append("Not checked at the package registry or OSV: " + ", ".join(in_code(name) for name in names[:10])
                        + (f" and {len(names) - 10} more" if len(names) > 10 else "") + ". What an earlier review found about them stays.")
    large = engine.large
    # The files sent this time whose answer came back cut off or not the JSON asked for, each
    # with the reviews of this commit that have now had such an answer for it.
    unusable = engine.unread & ((result.unusable if result else set()) | (large.unusable if large else set()))
    counted = {p: tries.get(p, 0) + 1 for p in unusable}
    if large is not None:
        file_calls = [c for c in large.calls if c.get("pass") != "synthesis"]
        if large.failed_calls and not any(str(c.get("error") or "").startswith(NO_KEY) for c in file_calls):  # said above, and no call was made
            # A file the chunked review read in full isn't unread; one it didn't read is read again next time,
            # unless it has used up its tries on this commit.
            missed = large.unread & engine.unread
            again = {p for p in missed if counted.get(p, 0) < MAX_UNUSABLE_TRIES}
            problems.append(f"{large.failed_calls} of {len(file_calls)} per-file model calls failed; "
                            + ("the chunked review still covered those files." if not missed
                               else "the next review reads again the ones the chunked review didn't read in full either." if again
                               else "the chunked review didn't read those files in full either."))
        if large.salvaged_calls:
            verb = "wasn't the JSON asked for or was" if large.salvaged_calls == 1 else "weren't the JSON asked for or were"
            problems.append(f"{large.salvaged_calls} of the per-file replies {verb} cut off; anything found after the cut is missing.")

    # What the model read this time, and what's left for the next review: the
    # files whose call failed or was cut off, and those it was to read again
    # but didn't. A file to read again that the size limit left out is
    # dropped, as on a first read (the files read again are packed first, so
    # only their own size does that). When the model read nothing, what
    # changed joins what was unread. Files that are never sent (binary,
    # deleted, ignored) are never unread.
    packed = result.packed if result else None
    read = set(packed.reviewed + packed.clipped) if packed else set()
    read = (read | set(large.reviewed if large else [])) - engine.unread
    if not reads:
        left = set(state.unread) | (since if since is not None else set(paths))
    else:
        left = engine.unread | (set(state.unread) - read - set(packed.omitted if packed else []))
    by_path = {f.path: f for f in files}
    unread = sorted(p for p in left if p in by_path and sendable(by_path[p], policy.ignored))
    # A finding that fits several files is named until the model has read the first of them again.
    unplaced = result.unplaced if result else {}
    if ctx.model is not None or not retry:
        unplaced = {**{text: p for text, p in state.unplaced.items() if p in unread and p not in unplaced.values()}, **unplaced}
    problems += lost_replies(0, 0, 0, [f"{text} ({AI_MARK})" for text in unplaced])
    # A file past the size limit isn't sent again until it changes, so the summary goes on naming it.
    rest = {p for p, f in by_path.items() if p not in read and p not in left and sendable(f, policy.ignored)}
    omitted = [p for p in dict.fromkeys(state.omitted + (packed.omitted if packed else [])) if p in rest]
    # Nor is one read only in part. `same`: those not sent this time, and unchanged since the last review.
    same = (rest | set(unread)) - set(omitted) - engine.unread - (set(paths) if since is None else since)
    clipped = read_in_part(result, large) + [p for p in state.clipped if p in same]
    omitted_more = min(state.omitted_more, len(rest.difference(omitted, clipped))) if incremental or not reads else 0
    # A file not sent this time keeps its count; one whose call failed some other way, too.
    unread_tries = [counted.get(p, tries.get(p, 0)) for p in unread]
    stopped = [p for p, n in zip(unread, unread_tries) if n >= MAX_UNUSABLE_TRIES] if ctx.model is not None else []
    waiting = len(set(unread) - engine.unread - set(stopped)) if ctx.model is not None else 0
    if waiting:
        problems.append(f"The model hasn't read {_files(waiting)} yet; the next review reads {'it' if waiting == 1 else 'them'}.")
    if stopped:
        named = ", ".join(in_code(p) for p in stopped[:10]) + (f" and {len(stopped) - 10} more" if len(stopped) > 10 else "")
        problems.append(f"Stopped sending {named} to the model on this commit: {MAX_UNUSABLE_TRIES} reviews of it had a call with no "
                        "usable answer (cut off, not the JSON asked for, unclear about which file it meant, timed out, or refused by the model server). "
                        f"Push a commit{publish.RETRY_COMMAND} to try again.")
    no_diff = _no_diff(gh, files, contents or {}, policy, state)
    problems += no_diff
    # A review that left files unread isn't complete, whichever run failed to read them.
    complete = engine.complete and not waiting and not stopped

    # Each on its own: a failed CI lookup mustn't cost the linked issues. A
    # failed one is unknown, never "none": CI stays None (as if pending), and
    # the linked issues None, so the PR isn't called unlinked, or closed for it.
    # The title and description are read again: with the Action, nothing else sorts a PR that's edited during its review.
    facts = PRFacts.from_pull(gh.pull(number), files)
    try:
        facts.ci = gh.ci_state(head, ignore={policy.review.check_name, SARIF_TOOL, QUEUE_JOB, *ctx.own_checks})
    except GitHubError as exc:
        problems.append(f"Couldn't read the CI status ({exc.status_text}).")
    try:
        facts.linked_issues = gh.linked_issues(number)
    except GitHubError as exc:
        facts.linked_issues = None
        problems.append(f"Couldn't read the linked issues ({exc.status_text}), so triage doesn't count them either way.")
    same_issue: dict[int, list[str]] = {}
    if facts.linked_issues:  # other open PRs for the same issue: worth knowing before reviewing this one
        try:
            same_issue = gh.same_issue_pulls(number)
        except GitHubError as exc:
            problems.append(f"Couldn't read which other PRs close the same issues ({exc.status_text}).")
    # Under `require_linked_issue`, a label from a review that couldn't read the linked issues would
    # say the PR meets a rule nobody checked. The PR keeps the label the last review that could read
    # them gave it (none, on a first review), and the queue keeps that review's verdict.
    held = ("this project asks for a linked issue, and this review couldn't read them, so the label stays as it was"
            if policy.triage.require_linked_issue and facts.linked_issues is None else "")

    # Each `/stratum` command runs on its own, so an `ignore` can land while
    # this review was reading the PR: read the summary again before writing
    # it, keep what was ignored meanwhile, and leave those findings out (the
    # score and the check's conclusion then follow the findings that are left).
    score, conclusion, fresh = engine.score, engine.conclusion, state
    if complete != engine.complete:
        conclusion = default_conclusion(findings, complete, policy, score)
    if post:
        latest, fresh = publish.current_state(gh.issue_comments(number), ctx.bot)
        if latest is not None:
            early = early or publish.Early.decode(latest["body"], head)  # posted while this command ran
            if restore:  # what replaced this is older, or another review's: only what that one found is news
                fresh = replace(state, findings=fresh.findings, ignored=fresh.ignored, ignored_rules=fresh.ignored_rules)
            late, news = _meanwhile(fresh, state, moved)
            # A run that asks no model starts over then, once, since that's cheap.
            if not reads and not again and news:
                return review_pull(given, number, full=full, retry=retry, at=at, edited=edited, again=state)
            if late:
                moved.update(_follow(ctx, replace(fresh, findings=late), files, since))
                carried, closed = carry([f for f in late if f.get("fingerprint") not in (dropped or {})], files, set(), set(), engine.unchecked)
                engine.found.extend(carried)
                gone = {**closed, **gone}
                state.findings = state.findings + late
            if state.lost is False:
                state.lost = fresh.lost
            added = [fp for fp in (moved.get(fp, fp) for fp in fresh.ignored) if fp not in state.ignored]
            added_rules = [rule for rule in fresh.ignored_rules if rule not in state.ignored_rules]
            state.ignored, state.ignored_rules = state.ignored + added, state.ignored_rules + added_rules
            if added or added_rules or late:
                ignored.update(added)
                ignored_rules.update(added_rules)
                kept, left_out = settle(engine.found, ignored, ignored_rules, reported(state.findings))
                for finding in left_out:
                    gone.setdefault(finding.fingerprint, "Ignored on this PR.")
                for finding in engine.found:  # with a rule out of the way, one it covered can cover another
                    gone.setdefault(finding.fingerprint, COVERED)
                findings = rank(kept)
                score = max(0, min(100, risk_score(findings)))
                conclusion = default_conclusion(findings, complete, policy, score)
            existing = latest  # edit the summary that's there now, never post a second one
    # What the model says of the PR as a whole. While what it judges is the same, what it said stands, in
    # another run meanwhile (`fresh`) too. A run that reads only some of the files replaces it with something
    # worse, never better (as between the calls of one review); one that reads them all replaces it.
    # After an edit it stands too, until the model gives its verdict on the new text (`stale`), or any edit, and any
    # review the model doesn't answer, would clear a "no". Not a "yes", which was to the old text. With nothing sent to a
    # model any more, `/stratum review` does clear it, or only a push could.
    answered = result is not None and bool(result.matches_description)
    kept = next((s for s in sorted((fresh, state), key=lambda s: s.said_of != said_of) if edited or s.said_of == said_of
                 or not answered and head in (s.head, s.reviewed) and s.base in ("", base) and (not full or result and result.calls)), publish.State())
    edited_since = (facts.title, facts.body) != (pull.get("title") or "", pull.get("body") or "")
    stale = edited_since or not answered and kept.said_of != said_of
    partial = not reads or incremental and any(f.path not in changed for f in sent)
    if partial and state.lost:
        problems.append("An earlier review found more than this comment has room to keep, so some of what the model found is missing here."
                        + ("" if ctx.model is None or getattr(gh, "platform", "") == "GitLab" else " Comment `/stratum review` to have it look again."))
    model_summary = large.summary if large and large.synthesized and "summary" not in large.fallbacks else result.summary if result and result.ran else ""
    model_summary = (kept.model_summary or model_summary) if partial else (model_summary or kept.model_summary)
    matches, mismatch = (result.matches_description, result.mismatch) if result else ("", "")
    if not _worse(matches, kept.matches_description if partial else ""):
        matches, mismatch = kept.matches_description, kept.mismatch
    if stale and matches == "yes":
        matches = ""
    elif stale and matches and policy.review.ai_summary:
        problems.append("The title or description was edited after the model read it, or the diff it's sent has changed, so what it says of the "
                        "description may be out of date. "
                        f"Push a commit{publish.RETRY_COMMAND} to " + ("have it look again." if ctx.model is not None and sent else "drop that, as no model is asked about this PR any more."))
    # With `review.ai_summary` off, it's kept for the next review, which may have that on, but neither counted nor shown.
    verdict = {"matches_description": matches, "mismatch": mismatch} if policy.review.ai_summary else {}
    sorted_pr = triage(
        facts, findings, policy, **verdict,
        record=record, agent=agent,
        # Not when no file can be sent to the model, or its verdict doesn't count: none is coming, then.
        description_unknown=ctx.model is not None and policy.review.ai_summary and not matches and bool(sent),
    )

    coverage = _large_coverage(large) + _coverage(result, incremental, changed - retried if changed is not None else None, state.head, files,
                                                 contents or {}, retried & read, engine.unread, policy=policy, omitted=omitted, omitted_more=omitted_more,
                                                 clipped=clipped, large=large) + engine.check_notes
    if instructions:
        coverage.append(instructions)
    if logic:
        coverage.append("The logic pass is on for this PR, since a coding agent likely wrote it (`review.agent_prs_logic_pass`).")
    if ctx.model is not None:
        coverage.append(f"Profile: `{engine.profile}` ({'as in the last review' if same_profile else engine.profile_why}).")
        if engine.model_settings:
            coverage.append(model_settings_line(ctx.model.name, engine.model_settings))
    if learned is not None:
        if learned.read is not None:
            coverage.append(f"Learned from the repo's last {count(learned.read, 'inline comment')}: what maintainers "
                            "rejected with 👎 or `/stratum ignore` is left out (review.learn_from_history).")
        if hidden:
            coverage.append("Left out for that: " + "; ".join(
                f"{f.title}{f.mark} ({in_code(f.path)}" + (f" line {f.line_start}" if f.line_start else "") + ")" if f.path else f"{f.title}{f.mark}" for f in hidden[:10])
                + (f"; and {len(hidden) - 10} more." if len(hidden) > 10 else "."))
        if learned.problem:
            coverage.append(learned.problem)
    shown: dict[str, Any] = {}
    if policy.review.ai_summary:
        shown = {"model_summary": model_summary, **publish.shown_walkthrough(existing["body"])} if edited else _walkthrough(large, findings, model_summary)
    summary = publish.Summary(
        findings=findings, inline=set(), policy=policy, model_name=ctx.model.name if ctx.model else None, hosted_by=getattr(ctx.model, "hosted_by", ""),
        **verdict, **shown,
        triage=sorted_pr, notes=notes, coverage=coverage, problems=problems,
        muted=sorted(set(muted) | set(learned.rules)) if learned else muted,
        hidden=_hidden_line(hidden, learned, number),
        label_held=held or ("this PR is a draft, so the label stays as it was" if facts.draft else ""),
        agent=agent.line() if agent is not None else "", model_off=ctx.model is None and endpoint_off(ctx.policy.review.endpoint),
        same_issue=same_issue,
    )
    current = {f.fingerprint for f in findings}
    saved = [publish.state_finding(f, snippet_of(f, files)) for f in findings if f.source == "model" or f.rule in LOOKUP_RULES]
    # One left out for another is saved too: the other may be fixed, ignored or muted while this one's code is still
    # there, and nobody is asked again. So is one that's muted, or that the policy doesn't show, since either can be
    # undone. Not one that only says what was ignored in other words. An ignored one is saved for its path, so that it
    # stays ignored when its file moves.
    before, ignored_here = reported(state.findings), [f for f in engine.found if f.fingerprint in ignored]
    covered = {f.fingerprint: f for f in engine.found + engine.excluded if f.fingerprint not in current and (f.fingerprint in ignored or (
        f.source == "model" or f.rule in LOOKUP_RULES) and settle([*ignored_here, f], ignored, state.ignored_rules, before)[0])}
    saved += [{**publish.state_finding(f, snippet_of(f, files)), "covered": True, "reported": fp in before} for fp, f in covered.items()]
    # The other checks' are needed only if the next review isn't sent their file's diff, or their check doesn't read it, so they're the first to go when there's no room.
    others = [f for f in findings if f.source == "check" and f.rule not in LOOKUP_RULES]
    saved += [publish.state_finding(f, snippet_of(f, files)) for f in others[:publish.MAX_STATE_FINDINGS]]
    code = {f.get("fingerprint"): f["snippet"] for f in state.findings if isinstance(f.get("snippet"), str)}
    for data in saved:  # with no diff to take the code from, it's what was saved before
        data["snippet"] = data["snippet"] or code.get(data["fingerprint"], "")
    # The next review reads what changed since this head, plus `unread`, so
    # it reads those again rather than calling a review it never finished
    # complete. A list too long for the summary comment keeps the old head
    # and its `unread` instead, so the next run reads everything since it.
    # (Whatever failed this time was either changed since the old head or
    # already in its `unread`; anything else was read at the old head.)
    keep_head = len(json.dumps(unread)) + len(json.dumps(unread_tries)) > MAX_UNREAD_BYTES
    # The model reads a file that has no diff once it has one, whatever its name. Only as many as fit,
    # those named as not read first: with the old head kept for them, every review would read the whole
    # PR again for as long as they have none.
    unsent = [f.path for f in sorted(files, key=lambda f: not unreadable(f, policy))
              if f.no_diff and not policy.ignored(f.path) and extension(f.path) not in BINARY_EXTENSIONS]
    while unsent and len(json.dumps(unread + unsent)) > MAX_UNREAD_BYTES:
        unsent = unsent[:len(unsent) // 2]
    # The files read in part go first. Those of either kind with no room are counted in `omitted_more`.
    due, named = state.unread if keep_head else unread + unsent, clipped + omitted
    while named and len(json.dumps(due + named)) > MAX_UNREAD_BYTES:
        named = named[:len(named) // 2]
    while len(json.dumps(unplaced)) > MAX_UNPLACED_BYTES:
        unplaced.popitem()
    new_state = publish.State(
        head=state.head if keep_head else head,
        reviewed=head if retry or ctx.model is None else state.reviewed,
        base=state.base if keep_head else base,
        unread=due,
        tries=state.tries if keep_head else unread_tries + [0] * len(unsent),
        clipped=named[:len(clipped)], omitted=named[len(clipped):], omitted_more=omitted_more + len(clipped) + len(omitted) - len(named),
        findings=saved, cut=bool((state.cut or state.lost is not False) and no_diff),
        lost=(partial or keep_head) and state.lost,
        # "", so the next run that can ask the model does: it's off, or all that was due is too big to send.
        said_of="" if edited_since or not (kept.said_of.rstrip("?") == said_of or reads and (not partial or result and result.calls))
        else said_of + "?" * (stale and bool(matches)),
        model_summary=model_summary, matches_description=matches, mismatch=mismatch,
        ignored=state.ignored, ignored_rules=state.ignored_rules, unplaced=unplaced, profile=engine.profile,
        triage={**(state.triage if held else sorted_pr.as_dict()), "additions": facts.additions, "deletions": facts.deletions,
                "lines": changed_lines(files, base, policy) if policy.triage.overlapping_prs else ""},
    )
    if not post:
        return Outcome(number, "dry-run", findings, sorted_pr, result, publish.render_summary(summary, new_state), note=closed, head=head)

    # Don't publish a review of a PR that closed meanwhile, or of a commit that's no longer its head.
    latest_pull = gh.pull(number)
    if latest_pull.get("state") != "open":
        return Outcome(number, "skipped", findings, review=result, note="the PR isn't open", head=head)
    if latest_pull["head"]["sha"] != head:
        if not at and "synchronize" not in ctx.policy.review.events:  # the push starts no review of its own
            return review_pull(ctx, number, full=full, retry=retry)
        return Outcome(number, "superseded", findings, sorted_pr, result, note="a newer commit arrived", head=head)

    # Each publishing step is its own attempt: GitHub refusing one (a token
    # that lost a permission, a 5xx) must not stop the others, and the check
    # run is always posted after the comments so it reports whatever got through.
    threads: list[dict] = []
    posted: list[str] = []
    dropped = dict(gone)  # not what's closed below for having only a comment: a review beside this one may have just posted it
    try:
        threads = publish.drop_doubles(gh, gh.review_threads(number), ctx.bot)
        # The early post's threads are left out, so what's chosen below is what it would be without them.
        posted_early = _early_threads(threads, early, ctx.bot) if early else {}
        # One someone replied to is never deleted, so once its finding isn't reported it's closed as any other is. One whose
        # check didn't read its file this time (a command's job has no checkout for go vet) stays, as any other does.
        posted_early = {fp: t for fp, t in posted_early.items() if fp in current or len(t["comments"]) == 1
                        and t["path"] not in (skipped_by(publish.thread_marker(t, ctx.bot)[1], engine.unchecked) or ())}
        threads = [t for t in threads if not any(t is e for e in posted_early.values())]
        publish.move_threads(gh, threads, moved, bot=ctx.bot, log=ctx.log)
        saved_before = {f.get("fingerprint") for f in state.findings}
        unsent_paths = {path for f in files if f.no_diff for path in (f.path, f.old_path)}
        renamed = {f.old_path: f.path for f in files if f.old_path}
        for thread in threads:  # checks run on every push, so a check's finding that's gone is fixed
            marker = publish.thread_marker(thread, ctx.bot)
            if marker and not marker[1].startswith("model:") and (marker[0] in state.ignored or marker[1] in state.ignored_rules):
                gone.setdefault(marker[0], "Ignored on this PR.")  # whether or not its check ran this time
            if (marker and marker[1] in LOOKUP_RULES and marker[0] not in saved_before
                    and any(f"{in_code(name)} " in thread["comments"][0]["body"] for name in engine.unanswered)):
                continue  # it wasn't there to be repeated (an older release's state, or a full one), so nothing says it's fixed
            unread_by = skipped_by(marker[1], engine.unchecked) if marker else set()
            # Nor does a file with no diff to read, or one its check didn't read.
            if thread["path"] in unsent_paths or renamed.get(thread["path"], thread["path"]) in (unread_by or ()):
                continue
            if marker and not marker[1].startswith("model:") and marker[0] not in current:
                worse = marker[1] == "deps/vulnerable" and any(  # OSV now lists that same version as malicious
                    f.rule == "deps/malicious" and f.path == thread["path"]
                    and f.title.removesuffix("is listed as malicious") in thread["comments"][0]["body"] for f in findings)
                gone.setdefault(marker[0], COVERED if worse else FIXED if unread_by is not None
                                else "Hidden: this project has turned this check off.")
            elif (marker and (retry or marker[0] in ignored) and marker[0] not in saved_before | current and state.lost is False
                    and thread["path"] not in unread):
                # One of the model's that an earlier review couldn't close, or couldn't save: only its comment is left.
                # Or a review beside this one is about to write its summary, so a redraw leaves it to the next review.
                gone.setdefault(marker[0], "Resolved: the review no longer reports this.")
        gone = {fp: why for fp, why in gone.items() if fp not in current}  # one that was covered may be back, the other ignored meanwhile
        publish.update_threads(gh, number, threads, gone, bot=ctx.bot, log=ctx.log)
        # A check's finding on a moved file can be on a line the diff doesn't show: it's listed in the summary.
        inline = placeable(findings, files)
        if policy.review.quiet:  # the model's findings past its few places go in the summary; max_inline_comments still caps the total
            inline = publish.quiet_inline(inline, threads, bot=ctx.bot)
        posted = publish.publish_inline(gh, number, head, inline, threads, bot=ctx.bot,
                                        limit=policy.review.max_inline_comments, feedback=ctx.feedback or policy.review.learn_from_history,
                                        by_fingerprint=_by_fingerprint(ctx, pull), **({"early": posted_early} if posted_early else {}))
    except GitHubError as exc:
        ctx.log(f"couldn't post inline comments: {exc}")
        problems.append(f"Couldn't post inline comments ({getattr(gh, 'platform', 'GitHub')} answered {exc.status_text}), so every finding is listed here instead.")
    on_lines = {publish.thread_fingerprint(t, ctx.bot) for t in threads if publish.is_open(t, ctx.bot)}
    summary.inline = (on_lines | set(posted)) & {f.fingerprint for f in findings}
    # The comments can take longer than an ignore waits before it reads back what it wrote (`_record_ignore`), so
    # what's ignored is read once more. Its finding is still listed here: the next redraw, as a rule its own, takes it out.
    try:
        latest, fresh = publish.current_state(gh.issue_comments(number), ctx.bot)
        newer = fresh.reviewed not in (state.reviewed, head) and gh.pull(number)["head"]["sha"] != head
    except GitHubError as exc:
        ctx.log(f"couldn't read the summary again: {exc}")
        newer = False
    if newer:  # its review has written the summary by now, and the next one closes what was posted here and doesn't hold there
        try:
            if posted:
                publish.drop_doubles(gh, gh.review_threads(number), ctx.bot)
        except GitHubError as exc:
            ctx.log(f"couldn't look for comments posted twice: {exc}")
        return Outcome(number, "superseded", findings, sorted_pr, result, note="a newer commit arrived", head=head)
    existing = latest or existing
    # A review wrote it while this went through the comments. Not when starting over left the state as it was: a damaged one can look new to itself.
    if result is None and state != again and _meanwhile(fresh, state, moved)[1]:
        return review_pull(given, number, full=full, retry=retry, at=at, edited=edited, again=state)
    beside = _meanwhile(fresh, state, moved)[0]  # what another review found, which wrote it since this one's findings were settled
    runs = [early.check_run if early else 0]
    # Once another run has replaced the early post, the ones after it post check runs newer than the early one, and a neutral
    # one of those would hide a failure here. So a review's result is posted as the newest too.
    if retry and runs[0] and latest and early.encode() not in latest["body"]:
        runs.append(0)
    new_state.ignored = list(dict.fromkeys(new_state.ignored + [moved.get(fp, fp) for fp in fresh.ignored]))
    new_state.ignored_rules = list(dict.fromkeys(new_state.ignored_rules + fresh.ignored_rules))
    body = publish.render_summary(summary, new_state)
    written = False
    try:
        publish.upsert_summary(gh, number, existing, body)
        written = True
    except GitHubError as exc:
        ctx.log(f"couldn't post the summary comment: {exc}")
    for run_id in runs:
        try:
            publish.publish_check(gh, head, findings, publish.check_text(body), conclusion=conclusion, name=policy.review.check_name,
                                  quiet_inline=summary.inline if policy.review.quiet else None, run_id=run_id)
        except GitHubError as exc:
            ctx.log(f"couldn't publish the check run: {exc}")

    if policy.triage.enabled and not facts.draft:
        labels = label_names(latest_pull)  # a command or a CI re-sort may have changed them during the review
        if latest and latest["body"] != seen:  # another run wrote its summary meanwhile, and may have set its label since
            try:
                labels = label_names(gh.pull(number))
            except GitHubError as exc:
                ctx.log(f"couldn't read the labels again: {exc}")
        if agent is not None and policy.triage.agent_prs.label:
            try:
                publish.apply_agent_label(gh, number, policy, agent.likely, agent.commits_read, labels)
            except GitHubError as exc:
                ctx.log(f"couldn't apply the coding-agent label: {exc}")
        try:
            if not held:
                publish.apply_label(gh, number, policy, sorted_pr.key, labels)
            # Only on a lookup that worked and found none: a failed one is no reason to close a PR.
            if (policy.triage.close_without_issue and policy.triage.require_linked_issue and facts.unlinked and sorted_pr.key != "needs_human"
                    and not edited):  # whoever is editing may be about to put a link back
                gh.comment(number, "Closing this PR: this project asks for every PR to link an issue (`Fixes #123`), and this one doesn't. "
                                   "Link one and reopen it, or ask a maintainer. Closed by Stratum under the project's `.stratum/policy.yml`.")
                gh.close(number)
        except GitHubError as exc:
            ctx.log(f"couldn't apply the triage label: {exc}")

    try:
        ctx.storage.record_review(gh.repo, number, head, score, summary.model_summary, findings)  # the summary as posted
    except Exception as exc:  # the review is on GitHub already; a broken database loses only the App's copy
        ctx.log(redact(f"couldn't store the review: {type(exc).__name__}: {exc}"))
    # An ignore or a redraw that read the summary right before this review wrote it has put its older one there by now, or
    # does a request later, so this looks twice. The review's is then drawn again, until it stays, as after an edit: what
    # the model said stands, and a newer commit is left to its own review. The redraw's check run is newer than the early
    # one. (With a wrong `bot`, no summary is ever found.)
    try:
        if written and (result or 0 < restore < 3):
            mine = publish.State.decode(body)
            mine.findings += beside
            for _ in range(2):
                comments = gh.issue_comments(number)
                latest, fresh = publish.current_state(comments, ctx.bot)
                if latest is not None and _meanwhile(mine, fresh, {})[1]:
                    # What this review never knew of, it hasn't dropped: another review found it.
                    mine.findings += _meanwhile(fresh, state, moved)[0]
                    review_pull(replace(given, early=None), number, edited=True, again=mine, restore=restore + 1, dropped=dropped)
                    break
        # When this run asked no model, a review may have written its summary since. This run's check run and label can then
        # be newer than the review's, so they're drawn again from its summary.
        elif written and not restore and state != again:
            comments = gh.issue_comments(number)
            latest, fresh = publish.current_state(comments, ctx.bot)
            if latest is not None and _meanwhile(fresh, publish.State.decode(body), {})[1]:
                review_pull(replace(given, early=None), number, retry=retry, at=head, edited=edited, again=state)
        # Another run may have set its label before this one set its own. The one that counts is the last summary's.
        if (written and policy.triage.enabled and not facts.draft and fresh.triage.get("key") != new_state.triage.get("key")
                and (key := publish.current_state(gh.issue_comments(number), ctx.bot)[1].triage.get("key"))):
            publish.apply_label(gh, number, policy, key, label_names(gh.pull(number)))
        publish.retire_summaries(gh, comments, ctx.bot)
        if posted:
            publish.drop_doubles(gh, gh.review_threads(number), ctx.bot)
    except (GitHubError, requests.RequestException) as exc:  # the review itself is posted
        ctx.log(redact(f"couldn't check that the summary stayed: {type(exc).__name__}: {exc}"))
    return Outcome(number, "published", findings, sorted_pr, result, body, note="" if written else "the summary couldn't be posted", early=early, head=head)


def _meanwhile(fresh: publish.State, state: publish.State, moved: dict[str, str]) -> tuple[list[dict], bool]:
    """What another run found that isn't in `state`, or rates otherwise, and
    whether its summary (`fresh`) has anything new at all, since it may also
    have dropped a finding or read what's unread here. What it found stands
    as what the last review found does (`settle` keeps the most severe copy).
    Not what it says of a registry's or OSV's answer, since this run asked
    too. What was ignored isn't news: of many ignores at once, each would
    start over for another."""
    known = {f.get("fingerprint"): f.get("severity") for f in state.findings}
    late = [f for f in fresh.findings if known.get(moved.get(f.get("fingerprint"), f.get("fingerprint"))) != f.get("severity") and f.get("rule") not in LOOKUP_RULES]
    there = {moved.get(f.get("fingerprint"), f.get("fingerprint")) for f in fresh.findings}
    dropped = any(f.get("fingerprint") not in there and f.get("rule") not in {*LOOKUP_RULES, *fresh.ignored_rules} for f in state.findings)
    aside = {"findings": [], "ignored": [], "ignored_rules": [], "triage": {}}
    return late, bool(late) or dropped or replace(fresh, **aside) != replace(state, **aside)


def _follow(ctx: Context, state: publish.State, files: list[FileDiff], since: set[str] | None) -> dict[str, str]:
    """`engine.follow` for the last review's findings, and for what was ignored."""
    def read(path: str) -> list[str]:
        # The findings have the paths of the later of the two: a redraw moves `head` alone, and a review with too much unread `reviewed`
        # alone, which leaves no `head` when it's the first.
        try:
            texts = [ctx.gh.file_text(path, at, max_bytes=MAX_MOVED_BYTES) for at in {state.reviewed, state.head or state.reviewed}]
        except GitHubError:
            return []
        return [text for text in texts if text is not None]

    moved = follow(state.findings, files, since, ctx.policy.ignored, read)
    state.ignored = [moved.get(fp, fp) for fp in state.ignored]
    return moved


def _early_threads(threads: list[dict], early: publish.Early, bot: str) -> dict[str, dict]:
    """The open threads the early post started, by fingerprint. It started
    none where Stratum had an open thread already, so for each of its
    fingerprints the open thread is its own."""
    found = {}
    for thread in threads:
        fp = publish.thread_fingerprint(thread, bot)
        if fp in early.inline and publish.is_open(thread, bot):
            found[fp] = thread
    return found


def post_early(ctx: Context, number: int) -> Outcome:
    """`review.early_checks`: the checks' findings, posted before the model
    has started, so a PR hears from Stratum within a minute. They go inline,
    in a summary that says the model is still running, and in a check run
    left in progress. `review_pull` then completes all three: the summary is
    edited into the full review, an early comment the full review wouldn't
    have posted is deleted, and the check run gets its conclusion, so the
    end state is the one it posts without this step. Nothing of the last
    review's is changed here: its state is carried byte for byte, and no
    thread is closed."""
    gh = ctx.gh
    pull = gh.pull(number)
    if pull.get("state") != "open":
        return Outcome(number, "skipped", note="the PR isn't open")
    head = pull["head"]["sha"]
    files = parse_diff(gh.pull_diff(number))
    existing, state = publish.current_state(gh.issue_comments(number), ctx.bot)
    base = (pull.get("base") or {}).get("ref") or ""
    # A re-run: the summary is this commit's full review already, but for the files with no diff to read.
    if (state.head == head and state.base in ("", base)
            and not any(f.path in state.unread and sendable(f, ctx.policy.ignored) for f in files)):
        return Outcome(number, "skipped", note="this commit has been reviewed")
    muted = sorted(ctx.storage.muted_rules(gh.repo)) if ctx.feedback else []
    moved = _follow(ctx, state, files, None)
    # What the full review will leave out, so nothing goes up here only to be taken down.
    learned = (feedback.learn(gh, ctx.bot, lookback=ctx.policy.review.learn_lookback, resets=ctx.storage.vote_resets(gh.repo))
               if ctx.policy.review.learn_from_history else None)
    contents = _contents(ctx, files, head, saved=state.findings)
    engine = analyze(
        title=pull.get("title") or "", description=pull.get("body") or "", files=files, policy=ctx.policy, model=None,
        contents=contents, lookup=ctx.lookup, **_repo_findings(ctx, files), worktree=worktree_for(ctx, pull),
        previous=[f for f in state.findings if f.get("source") == "check"],
        exclude_fingerprints=set(state.ignored) | set(learned.fingerprints if learned else ()),
        exclude_rules=set(state.ignored_rules) | set(muted) | set(learned.rules if learned else ()),
    )
    policy, findings = engine.policy, engine.findings
    latest_pull = gh.pull(number)
    if latest_pull.get("state") != "open":
        return Outcome(number, "skipped", findings, note="the PR isn't open")
    if latest_pull["head"]["sha"] != head:
        return Outcome(number, "superseded", findings, note="a newer commit arrived")

    threads: list[dict] = []
    posted: list[str] = []
    try:
        threads = gh.review_threads(number)
        # The full review moves the comment a finding has where its file was.
        fresh = [f for f in placeable(findings, files) if f.fingerprint not in moved.values()]
        posted = publish.publish_inline(gh, number, head, fresh, threads, bot=ctx.bot,
                                        limit=policy.review.max_inline_comments, feedback=ctx.feedback or policy.review.learn_from_history,
                                        by_fingerprint=_by_fingerprint(ctx, pull))
    except GitHubError as exc:
        ctx.log(f"couldn't post the checks' inline comments: {exc}")
    on_lines = {publish.thread_fingerprint(t, ctx.bot) for t in threads if publish.is_open(t, ctx.bot)}
    summary = publish.Summary(
        findings=findings, inline=(on_lines | set(posted)) & {f.fingerprint for f in findings}, policy=policy,
        model_name=ctx.model.name if ctx.model else None, hosted_by=getattr(ctx.model, "hosted_by", ""), muted=sorted(set(muted) | set(learned.rules)) if learned else muted,
        coverage=_coverage(None, False, None, "", files, contents or {}, policy=policy) + engine.check_notes, pending=publish.EARLY_PENDING,
        problems=_no_diff(gh, files, contents or {}, policy, state),
    )
    # What the check run says if the model never finishes: a review with only the checks, which isn't complete.
    early = publish.Early(head, 0, default_conclusion(findings, False, policy, engine.score), posted)
    # Read the summary again just before writing it, as `review_pull` does, so an `ignore` that landed meanwhile is kept.
    latest = publish.find_summary(gh.issue_comments(number), ctx.bot) or existing
    raw_state = publish.state_text(latest["body"]) if latest else ""
    text = publish.check_text(publish.render_early(summary, state, raw_state, early))
    try:
        early.check_run = int(gh.start_check_run(head, policy.review.check_name, publish.early_check_title(findings), text)["id"])
    except (GitHubError, KeyError, TypeError, ValueError) as exc:
        ctx.log(f"couldn't start the check run: {exc}")
    body = publish.render_early(summary, state, raw_state, early)
    try:
        publish.upsert_summary(gh, number, latest, body)
    except GitHubError as exc:
        ctx.log(f"couldn't post the summary comment: {exc}")
    return Outcome(number, "early", findings, summary=body, early=early)


def stop_early(gh: GitHub, number: int, head: str, *, bot: str, name: str, run_id: int = 0, conclusion: str = "") -> bool:
    """The model's review of `head` won't come: its step failed, timed out or
    was cancelled, or the PR moved on. The early summary says the review
    didn't finish (unless a newer one has replaced it), and the check run it
    left in progress is completed with what the checks found (unless a later
    run has completed it). `run_id` and `conclusion` are the early step's,
    for when the summary no longer says them. Returns whether the summary
    was changed."""
    latest = publish.find_summary(gh.issue_comments(number), bot)
    early = publish.Early.decode(latest["body"], head) if latest else None
    body = publish.stopped_body(latest["body"]) if latest and early else None
    if body is not None:
        gh.edit_comment(latest["id"], body)
    run_id = (early.check_run if early else 0) or run_id
    conclusion = (early.conclusion if early else "") or conclusion or "neutral"
    if run_id:
        title = (gh.check_run_output(run_id).get("title") or "").replace("Model: still running.", "Model: didn't finish.")
        if title and "finish" not in title:  # a later run, such as a command's, has completed it with its own result
            return body is not None
        if "Model: didn't finish." not in title:
            title = "Checks only: the model's review didn't finish."
        text = publish.check_text(body) if body is not None else "The model's review didn't finish, so this has only the checks."
        gh.check_run(head, name, conclusion, title, text, "", [], run_id=run_id)
    return body is not None


def _contents(ctx: Context, files: list[FileDiff], head: str, *, around: bool = False, saved: Sequence[dict[str, Any]] = ()) -> dict[str, str] | None:
    """The full new text of the files where the checks need context (see
    `to_read`), fetched from GitHub. `saved` is the last review's findings."""

    def read(file: FileDiff, max_bytes: int | None) -> str | None:
        try:
            return ctx.gh.file_text(file.path, head, max_bytes=max_bytes)
        except GitHubError:
            return None

    fetch, moved = to_read(ctx.policy, files, around=around, first={f.get("path") for f in saved if str(f.get("rule")).startswith("deps/")})
    return read_contents(fetch, moved, read) or None


def to_read(policy: Policy, files: list[FileDiff], *, around: bool = False, first: Collection[str | None] = ()) -> tuple[list[FileDiff], list[FileDiff]]:
    """The files whose full new text the checks need, in the order to read
    them, and the files moved to where a check does more than where they
    were, beyond those, to read after them (see `read_contents`).

    The first list: workflows and manifests always (they're small; past the
    limit, workflows go before manifests, those with a finding of the dependency
    check, whose paths are `first`, before other manifests, and new ones last,
    since the diff has all their text), Python
    files for Bandit when it's installed, unless `checks.bandit` is off (and
    for Ruff, when `checks.ruff` is on), and otherwise the Python files whose
    change touches async code, for the missing-await check, and with
    `checks.install_time` on `setup.py`, for the names it imports. Then the
    Python and PHP files that add SQL put together from strings, for where
    its values come from. With
    `checks.floating_promises` on and its parser installed, the JavaScript
    and TypeScript files that add a line starting with a call. With
    `checks.shellcheck` on and ShellCheck on PATH, the shell scripts, and the
    files with no extension that may be one (their first line says). With
    `around` (the profile shows code around each hunk), the biggest changes
    the model will read too.

    The moved files are needed because the diff shows none of their lines as
    added. The ones the checks gain most on come first, so a PR padded with
    moved data files can't push a moved code file out."""
    from stratum_open.checks import bandit, gained, moved_in, promises, ruff, shellcheck
    from stratum_open.checks.awaits import touches_async
    from stratum_open.checks.common import moved_in as moved_into
    from stratum_open.checks.dependencies import manifest_kind
    from stratum_open.checks.patterns import worth_reading as adds_sql

    def wanted(file: FileDiff) -> bool:
        path = file.path
        workflow = path.startswith(".github/workflows/") or path.rsplit("/", 1)[-1] in ("action.yml", "action.yaml")
        return workflow or manifest_kind(path) is not None

    live = [f for f in files if f.status != "deleted" and not f.binary]
    fetch = sorted((f for f in live if wanted(f)), key=lambda f: (f.status == "added", f.path not in first) if manifest_kind(f.path) else ())[:MAX_CONTEXT_FILES]
    # The files Bandit reads first, in bandit.plan's order: what the PR edits, then what it moved here.
    # A PR full of edited tests, or of files moved with edits, mustn't push the code out.
    python = sorted((f for f in live if f.path.endswith(".py")),
                    key=lambda f: (not bandit.scope(f.path), moved_into(f, bandit.scope), -f.additions))
    whole = (policy.checks.bandit and bandit.available()) or (policy.checks.ruff and ruff.available())
    fetch += (python if whole else [f for f in python if touches_async(f) or (policy.checks.install_time and f.path.rsplit("/", 1)[-1] == "setup.py")])[:MAX_BANDIT_FILES]
    taken = {f.path for f in fetch}  # by path: comparing FileDiffs compares their hunks, which is slow on a PR that moves thousands of files
    fetch += [f for f in live if f.path not in taken and adds_sql(f)][:MAX_SQL_FILES]
    if policy.checks.floating_promises and promises.available():
        fetch += [f for f in live if promises.worth_reading(f)][:MAX_PROMISE_FILES]
    if policy.checks.shellcheck and shellcheck.available():
        fetch += [f for f in live if shellcheck.worth_reading(f)][:MAX_SCRIPT_FILES]
    taken = {f.path for f in fetch}
    moved = sorted((f for f in live if f.path not in taken and moved_in(f)), key=lambda f: -gained(f))
    if around:
        taken |= {f.path for f in moved}
        reviewed = sorted((f for f in live if f.path not in taken and not policy.ignored(f.path)),
                          key=lambda f: -(f.additions + f.deletions))
        fetch += reviewed[:MAX_REVIEW_TEXT_FILES]
    return fetch, moved


def read_contents(fetch: list[FileDiff], moved: list[FileDiff], read: Callable[[FileDiff, int | None], str | None]) -> dict[str, str]:
    """The text of each file in `fetch`, then of the files in `moved` until
    MAX_MOVED_FILES of them gave text, or MAX_MOVED_TRIES were tried.
    `read(file, max_bytes)` gives a file's text, or None. A moved file is
    read only up to MAX_MOVED_BYTES (a bigger one is named as unread), and
    when its text turns out to be binary, it's marked binary and left out:
    the diff couldn't tell, since a move with no edits looks the same either
    way. A binary file doesn't count towards MAX_MOVED_FILES, so twenty of
    them can't take every place, but it does count as a try."""
    from stratum_open.checks import moved_in
    from stratum_open.checks.common import looks_binary

    contents: dict[str, str] = {}

    def keep(file: FileDiff) -> bool:
        is_moved = moved_in(file)  # the size cap and the binary test apply however it's fetched
        text = read(file, MAX_MOVED_BYTES if is_moved else None)
        if text is not None and is_moved and not file.hunks and looks_binary(text):
            file.binary = True
        elif text is not None:
            contents[file.path] = text
            return True
        return False

    for file in fetch:
        keep(file)
    kept = 0
    for file in moved[:MAX_MOVED_TRIES]:
        if kept == MAX_MOVED_FILES:
            break
        kept += keep(file)
    return contents


def _history(ctx: Context, files: list[FileDiff], pull: dict) -> tuple[list[str], set[str], dict[str, Any], dict[str, str]]:
    """Notes, hotspot paths, boundary findings and per-file notes from the
    default branch's checkout. Without one (the CLI on a PR URL), boundaries
    still work from the diff alone."""
    notes: list[str] = []
    hot: set[str] = set()
    file_notes: dict[str, str] = {}
    # The default branch knows a renamed file by its old path; the review, by its new one.
    current = [f.path for f in files if f.status != "deleted"]
    changed = current + [f.old_path for f in files if f.old_path]
    new_path = {f.old_path: f.path for f in files if f.old_path} | {path: path for path in current}
    if ctx.checkout:
        from stratum_open.repo import codeowners
        from stratum_open.repo.graph import importers, reach_note, related_note
        from stratum_open.repo.hotspots import hotspot_note, hotspot_paths, hotspots
        from stratum_open.repo.ownership import bus_factor_notes, owners

        def imports() -> None:
            found = importers(ctx.checkout, changed)
            notes.extend(reach_note(found))
            for path, importers_of in found.items():
                note = related_note(importers_of)
                if note and path in new_path:
                    file_notes[new_path[path]] = note

        window = ctx.policy.track_record.window_days
        for name, step in (
            ("imports", imports),
            ("codeowners", lambda: notes.extend(codeowners.owners_note(
                codeowners.parse(codeowners.read(ctx.checkout) or "", gitlab=getattr(ctx.gh, "platform", "") == "GitLab"), current))),
            ("ownership", lambda: notes.extend(bus_factor_notes(
                owners(ctx.checkout, ctx.history_ref, window_days=window, exclude=ctx.policy.track_record.exclude),
                changed, _identities(ctx, (pull.get("user") or {}).get("login", ""))))),
        ):
            try:
                step()
            except Exception as exc:  # history is extra context; a review never fails on it
                ctx.log(f"{name}: {type(exc).__name__}: {exc}")
        try:
            found = [h for h in hotspots(ctx.checkout, ctx.history_ref, window_days=window) if not ctx.policy.ignored(h.path)]
            hot = hotspot_paths(found)
            hot |= {new_path[path] for path in hot if path in new_path}  # a hotspot the PR renames stays one
            notes.extend(hotspot_note(found, [path for path in changed if not ctx.policy.ignored(new_path.get(path, path))]))
        except Exception as exc:
            ctx.log(f"hotspots: {type(exc).__name__}: {exc}")
    return notes, hot, _repo_findings(ctx, files), file_notes


def _repo_findings(ctx: Context, files: list[FileDiff]) -> dict[str, Any]:
    """The checks that read the default branch's checkout, or the diff alone
    without one: module boundaries, unknown names, removed names. As
    `analyze` takes them: `extra_findings`, and `unchecked`."""
    from stratum_open.repo import boundaries, removed_names, unknown_names

    try:
        boundary = boundaries.boundary_findings(files, ctx.policy, ctx.checkout)
    except Exception as exc:
        ctx.log(f"boundaries: {type(exc).__name__}: {exc}")
        boundary = [unknown_names._failed("module boundaries", exc)]
    on, everything = ctx.policy.checks, {f.path for f in files}
    raised = any(f.rule == "checks/error" for f in boundary)
    unchecked: dict[str, set[str] | None] = {
        boundaries.RULE: everything if raised else set() if ctx.policy.boundaries.forbid else None,
        boundaries.NEW_EDGE_RULE: None if ctx.policy.boundaries.new_edges == "off" else everything if raised or not ctx.checkout else set(),
        unknown_names.RULE: set() if on.unknown_names else None,
        removed_names.RULE: set() if on.removed_names else None,
    }
    found = (boundary + unknown_names.unknown_name_findings(files, ctx.policy, ctx.checkout, failed=unchecked[unknown_names.RULE])
             + removed_names.removed_name_findings(files, ctx.policy, ctx.checkout, failed=unchecked[removed_names.RULE]))
    return {"extra_findings": found, "unchecked": unchecked}


def check_pull(ctx: Context, pull: dict, files: list[FileDiff]) -> EngineResult:
    """The checks alone on a PR whose diff the caller has read: no model
    call, nothing kept from an earlier review, nothing posted. They read the
    same files in full as in `review_pull`, at the PR's head."""
    boundary = _history(ctx, files, pull)[2]
    return analyze(
        title=pull.get("title") or "", description=pull.get("body") or "", files=files, policy=ctx.policy, model=None,
        contents=_contents(ctx, files, pull["head"]["sha"]), lookup=ctx.lookup, **boundary, worktree=worktree_for(ctx, pull),
    )


def _agent(ctx: Context, pull: dict, paths: list[str], problems: list[str]) -> agent_prs.AgentResult | None:
    """Whether a coding agent wrote the PR, when the policy asks
    (`triage.agent_prs`, `review.agent_prs_logic_pass`); None when it
    doesn't, and then nothing is read. The commits are one more request."""
    if not agent_prs.wanted(ctx.policy):
        return None
    try:
        commits = ctx.gh.pull_commits(pull["number"])
    except GitHubError as exc:
        problems.append(f"Couldn't read the PR's commits ({exc.status}), so the coding-agent check went without them.")
        commits = None
    return agent_prs.detect(pull, paths, commits)


def _record(ctx: Context, pull: dict) -> AuthorRecord | None:
    """The author's record, only when the policy lets it affect triage."""
    policy = ctx.policy.track_record
    if not (ctx.checkout and policy.enabled and policy.affects_triage):
        return None
    login = (pull.get("user") or {}).get("login", "")
    return record_for(ctx, login)


def _identities(ctx: Context, login: str) -> set[str]:
    """The commit emails GitHub links to a login. The login itself only when
    they can't be read: the noreply emails that name it can be those of
    someone who gave it up, whose record isn't the new owner's."""
    try:
        return ctx.gh.commit_emails(login) if login else set()
    except GitHubError:
        return {login}


def record_for(ctx: Context, login: str) -> AuthorRecord | None:
    """A login's record. Commits carry emails, not logins, so the emails
    GitHub links to the login are matched."""
    policy = ctx.policy.track_record
    if not ctx.checkout or not login or excluded(ctx, login):
        return None
    try:
        records = build_records(ctx.checkout, ctx.history_ref, window_days=policy.window_days, followup_days=policy.followup_days, exclude=policy.exclude)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        # No history (an empty or shallow clone, a missing ref, git not installed, a huge log past its
        # time limit) means no record, never a failed review.
        ctx.log(f"track record: couldn't read the history of {ctx.checkout} at {ctx.history_ref}: {type(exc).__name__} {describe_subprocess_error(exc)}")
        return None
    identities = {author_identity(name) for name in _identities(ctx, login)}
    merged = AuthorRecord(author_identity(login))
    for identity in identities:
        if identity in records:
            merged.merged += records[identity].merged
            merged.strikes += records[identity].strikes
    merged.merged.sort(key=lambda pr: pr.merged_at)
    return merged


def excluded(ctx: Context, login: str) -> bool:
    """Whether the policy keeps this login out of track records."""
    return author_identity(login) in {author_identity(e) for e in ctx.policy.track_record.exclude}


def _no_diff(gh: GitHub, files: list[FileDiff], contents: dict[str, str], policy: Policy, state: publish.State) -> list[str]:
    """`not_read` for the summary. `state`: the last review's, which has the findings that stay."""
    stays = ("Some of what an earlier review found there may be missing, since not all of it could be saved." if state.cut or state.lost is not False
             else "What an earlier review found there stays.")
    return [f"{line} {stays}" for line in not_read(f"{getattr(gh, 'platform', 'GitHub')} sent", files, contents, policy)]


def not_read(who: str, files: list[FileDiff], contents: dict[str, str], policy: Policy) -> list[str]:
    """The problem lines for the changed files with no diff to read
    (`checks.unreadable`): the ones GitHub or GitLab left out, which nothing
    read, or only the checks, in full from `contents`, since they moved to
    where the checks do more; and the ones git calls binary."""
    from stratum_open.checks import moved_in

    neither = ", so neither the checks nor the model read"
    binary = ", as for a binary file (one NUL byte is enough, and UTF-16 text is full of them)" + neither
    lines = []
    for withheld, checked, unread in ((True, False, neither), (True, True, ", so the model didn't read"), (False, False, binary)):
        paths = [f.path for f in files if unreadable(f, policy) and (f.withheld, moved_in(f) and f.path in contents) == (withheld, checked)]
        if paths:
            named = ", ".join(in_code(p) for p in paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
            lines.append(f"{who} no diff for {named}{unread} {'it' if len(paths) == 1 else 'them'}.")
    return lines


def _coverage(result: ReviewResult | None, incremental: bool, changed: set[str] | None, previous_head: str, files: list[FileDiff],
              contents: dict[str, str], read_again: set[str] = frozenset(), unread: set[str] = frozenset(),
              policy: Policy | None = None, omitted: list[str] | None = None, omitted_more: int = 0,
              clipped: list[str] | None = None, large: LargeReview | None = None) -> list[str]:
    """`changed`: the files changed since `previous_head`; `contents`: the
    files' text, for what the checks couldn't read; `read_again`: the ones the
    last review couldn't read that the model read this time; `unread`: the
    ones whose call failed or was cut off this time; `policy`: for the checks
    that run only when it says so; `omitted`: the files past the size limit in
    this review and the ones before it (this one's alone when not given), and
    `omitted_more`: about how many more there are; `clipped`: the files read in
    part; `large`: the per-file calls, which can have read what the chunked
    review didn't."""
    from stratum_open.checks import actionlint, bandit, moved_in, ruff, shellcheck

    lines = []
    if incremental and previous_head:
        new = len(changed or ())
        again = f"the {_files(len(read_again))} the last review couldn't read" if read_again else ""
        if new and again:
            lines.append(f"Reviewed only the {_files(new)} changed since {previous_head[:7]}, and {again}; findings elsewhere were kept.")
        elif again:
            lines.append(f"Read again {again}; findings elsewhere were kept.")
        elif new:
            lines.append(f"Reviewed only the {_files(new)} changed since {previous_head[:7]}; findings elsewhere were kept.")
        else:
            lines.append(f"No files changed since {previous_head[:7]}; the earlier findings were kept and the checks ran again.")
    if result and result.packed:
        packed = result.packed
        if packed.reviewed or packed.clipped:
            calls = len(packed.chunks)
            paths = packed.reviewed + packed.clipped
            sent = f"{_files(len(paths))} in {count(calls, 'call')}"
            read = len(set(paths) - unread)
            if result.ran and read == len(paths):
                lines.append(f"The model read {sent}.")
            elif result.ran:
                lines.append(f"Stratum sent the model {sent}; it read {read or 'none'} of them in full.")
            elif not all(str(c.get("error") or "").startswith(("Stratum hit a bug", NO_KEY)) for c in result.calls):
                # A bug of ours is said in the review's problems; "didn't answer" would dress it up as an outage.
                # So is a missing key, without which nothing was sent.
                missed = len(set(paths) - set(large.reviewed if large else []))
                lines.append(f"Stratum sent the model {sent}, but it didn't answer"
                             + (", so they weren't reviewed." if missed == len(paths) else f", so {missed} of them got no review." if missed else "."))
        omitted = packed.omitted if omitted is None else omitted
    lines += not_sent(clipped or [], omitted or [], omitted_more)
    lines.append(f"The checks ran on {'the' if len(files) == 1 else 'all'} {_files(len(files))} changed.")
    moved = [f.path for f in files if moved_in(f) and f.path in contents]
    unchecked = sum(unreadable(f, policy or Policy()) and f.path not in moved for f in files)
    if unchecked:
        lines[-1] = f"The checks ran on {len(files) - unchecked or 'none'} of the {_files(len(files))} changed."
    if moved:
        lines.append("Checked in full, since they moved to where the checks do more: " + ", ".join(in_code(p) for p in moved[:10]))
    for on, tool, name in ((policy is None or policy.checks.bandit, bandit, "Bandit"),
                           (policy is not None and policy.checks.ruff, ruff, "Ruff"),
                           (policy is not None and policy.checks.shellcheck, shellcheck, "ShellCheck"),
                           (policy is not None and policy.checks.actionlint, actionlint, "actionlint")):
        if on and tool.available():
            _, left_out = tool.plan(files, contents)
            if left_out:
                lines.append(_left_out_line(name, tool, left_out, contents))
    return lines


def read_in_part(review: ReviewResult | None, large: LargeReview | None) -> list[str]:
    """The files too big for one call that no call read whole, of those the
    model read this time. A call that failed read nothing."""
    read = [(f.path, f.clipped) for f in large.files if f.status == "reviewed"] if large else []
    if review and review.packed:  # None after a bug of ours
        chunks = zip(review.packed.chunk_paths, (c for c in review.calls if not c.get("pass")))  # the other passes read the same chunks
        read += [(path, path in review.packed.clipped) for paths, call in chunks if not call.get("error") for path in paths]
    whole = {path for path, clipped in read if not clipped}
    return list(dict.fromkeys(path for path, _ in read if path not in whole))


def not_sent(clipped: list[str], omitted: list[str], more: int = 0) -> list[str]:
    """The lines for the files the size limit kept from the model, in part or
    whole, and for about `more` that there was no room to remember by name."""
    lines = []
    if clipped:
        lines.append("Read in part (too big for one call): " + ", ".join(in_code(p) for p in clipped[:10])
                     + (f" and {len(clipped) - 10} more" if len(clipped) > 10 else ""))
    if omitted or more:
        lines.append(f"Not read by the model ({'about ' if more else ''}{_files(len(omitted) + more)} past the review's size limit)"
                     + (": " + ", ".join(in_code(p) for p in omitted[:10]) if omitted else ""))
    return lines


def _left_out_line(name: str, tool: Any, left_out: list[str], contents: dict[str, str]) -> str:
    """The coverage line for the files a tool would read but didn't, each
    reason with its own files: the tool's own limit, a file too long for it
    (`MAX_FILE_CHARS`, for the tools that have one), or no text to give it."""
    longest = getattr(tool, "MAX_FILE_CHARS", None)
    untexted = [p for p in left_out if p not in contents]
    too_long = [p for p in left_out if p in contents and longest is not None and len(contents[p]) > longest]
    past = [p for p in left_out if p not in untexted and p not in too_long]
    parts = [
        f"{_files(len(paths))} {reason} (" + ", ".join(in_code(p) for p in paths[:10]) + (", …" if len(paths) > 10 else "") + ")"
        for paths, reason in ((past, f"past its limit of {tool.MAX_FILES}"), (too_long, f"over {longest or 0:,} characters"),
                              (untexted, "whose text Stratum didn't have"))
        if paths
    ]
    return f"Not read by {name}: " + "; ".join(parts)


def _walkthrough(large: LargeReview | None, findings: list[Finding], model_summary: str) -> dict[str, Any]:
    """The walkthrough's priorities and text for the summary. When its call
    failed, the fallbacks worked out from the findings still help, except as
    filler: no priorities without findings, no walkthrough without a file
    reviewed one at a time. (The summary sentence keeps the chunked review's,
    which beats the fallback's generic one: that's for when an answer of the
    walkthrough's call has none, and nor had the review's.)"""
    if large is None:
        return {"model_summary": model_summary}
    return {
        "model_summary": model_summary or (large.summary if large.synthesized else ""),
        "fallbacks": large.fallbacks - ({"summary"} if model_summary else set()),
        "priorities": large.top_priorities if large.synthesized or findings else [],
        "walkthrough": large.walkthrough if large.synthesized or large.reviewed else "",
    }


def _large_coverage(large: LargeReview | None) -> list[str]:
    """What the large profile's per-file passes covered."""
    if large is None:
        return []
    reviewed = [f for f in large.files if f.status == "reviewed"]
    lines = []
    if reviewed:
        focused = [f for f in reviewed if f.lenses]
        lenses = sorted({lens for f in focused for lens in f.lenses})
        lines.append(f"The model reviewed {_files(len(reviewed))} one at a time"
                     + (f", {len(focused)} of them again for {_and(lenses)}." if focused else "."))
    failed = [f.path for f in large.files if f.status == "failed"]
    if failed:
        lines.append("Per-file review failed for: " + ", ".join(in_code(p) for p in failed[:10]))
    return lines


def _hidden_line(hidden: list[Finding], learned: feedback.Learned | None, number: int) -> str:
    """The summary's line on what `review.learn_from_history` left out, so
    nothing disappears without a word."""
    if not hidden or learned is None:
        return ""
    prs = sorted({pr for finding in hidden for pr in learned.rejected_on(finding) or ()})
    return f"**Hidden:** {count(len(hidden), 'comment')} like ones maintainers rejected {_on_prs(prs, number)}."


def _on_prs(prs: list[int], number: int) -> str:
    """'on #12 and #30', with this PR named as such and at most five listed."""
    names = (["this PR"] if number in prs else []) + [f"#{pr}" for pr in prs if pr != number]
    if not names:
        return "before"
    shown = names[:5] + ([f"{len(names) - 5} more PRs"] if len(names) > 5 else [])
    return "on " + _and(shown)


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def _files(n: int) -> str:
    return count(n, "file")


def lost_replies(failed: int, calls: int, in_part: int, unplaced: Collection[str] = (), covered: bool = False) -> list[str]:
    """The lines for the model calls that failed (`covered`: only per-file
    ones, on files the chunked review read), the replies read in part and the
    findings that fit several files."""
    lines = []
    if failed:
        lines.append(f"{failed} of {calls} model calls failed; "
                     + ("the chunked review still covered those files." if covered else "some files weren't reviewed."))
    if in_part:
        # "1 of the model's replies wasn't ... or was cut off"; "2 of the model's replies weren't ... or were cut off"
        if in_part == 1:
            verb, pronoun = "wasn't the JSON asked for or was", "it"
        else:
            verb, pronoun = "weren't the JSON asked for or were", "they"
        lines.append(f"{in_part} of the model's replies {verb} cut off; anything {pronoun} found after the cut is missing.")
    if unplaced:
        lines.append("Left out, because the model's name for the file fits several changed ones: " + "; ".join(list(unplaced)[:10])
                     + (f"; and {len(unplaced) - 10} more." if len(unplaced) > 10 else "."))
    return lines


def model_problems(errors: list[str], per_file: bool = False) -> list[str]:
    """The summary's lines for a chunked review that produced nothing: a bug of
    ours is named as one (as the Action does), the model not answering as an
    outage, and when the calls failed for both reasons, both are said.
    `per_file`: the per-file calls did answer."""
    left = "only the checks" + (" and the per-file reviews" if per_file else "")
    bugs = [e for e in errors if e.startswith("Stratum hit a bug")]
    outages = [e for e in errors if not e.startswith("Stratum hit a bug")]
    lines = []
    if bugs:
        lines.append(f"{bugs[0].split(':', 1)[0]}, so this review has {left}.")
    if outages or not bugs:
        lead = "The model also didn't answer" if bugs else f"The model didn't answer{' the chunked review' if per_file else ''}, so this review has {left}"
        lines.append(lead + (f": {outages[0]}" if outages else "."))
    return lines


def checkout_ref(checkout: str, default_branch: str) -> str:
    """The default branch inside a checkout: its remote-tracking ref when
    there is one, so a checked-out PR branch is never read as history."""
    for ref in (f"refs/remotes/origin/{default_branch}", f"refs/heads/{default_branch}"):
        found = subprocess.run(["git", "-C", checkout, "rev-parse", "--verify", "--quiet", ref], capture_output=True, text=True)
        if found.returncode == 0:
            return ref
    return "HEAD"
