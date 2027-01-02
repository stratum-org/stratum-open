"""What a review looks like on GitHub: one summary comment, inline comments
on the lines, a check run, and the triage label.

The summary comment also carries a small hidden copy of the last review
(head commit, findings, ignores), so the next push can review only what
changed without Stratum keeping any database. It's only ever read back from
a comment Stratum itself wrote, so a contributor can't forge it.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from stratum_open.engine import MAX_SNIPPET, default_conclusion
from stratum_open.findings import Finding, counts, severity_rank
from stratum_open.github.api import GitHub, GitHubError
from stratum_open.model import named
from stratum_open.policy import Policy
from stratum_open.review import COMMAND, MIN_REPEATED_FILES, close_code, plain
from stratum_open.triage import COLORS, DESCRIPTIONS, KEYS, Triage, label_for
from stratum_open.util import AI_MARK, count, in_code

CHECK_NAME = "Stratum"
SUMMARY_MARKER = "<!-- stratum:summary -->"
OLDER_SUMMARY = "Two of Stratum's reviews ended at the same moment. Its summary of this PR is in a later comment."
RESOLVED_MARKER = "<!-- stratum:resolved -->"
# The last one in a comment: Stratum writes its own after the text it quotes.
_STATE = re.compile(r"<!-- stratum:state ([A-Za-z0-9+/=]+) -->(?![\s\S]*<!-- stratum:state )")
_FINDING = re.compile(r"<!-- stratum:finding ([0-9a-f]{12}) (\S+) -->(?![\s\S]*<!-- stratum:finding )")
# A fence that opens a suggestion block, which GitHub offers to commit. Only
# where a run of backticks or tildes starts, so the search stays linear.
_SUGGESTION = re.compile(r"((?<!`)`{3,}|(?<!~)~{3,})([ \t]*)suggestion", re.IGNORECASE)
MAX_STATE_FINDINGS = 220  # of the checks', the most to save: as each takes 290 characters or more, `_fit` always leaves some out first
MAX_LISTED = 15
QUIET_SHOWN = 5  # `review.quiet`: the model's findings in view at most, on the lines or in the summary; the rest are folded
QUIET_NOTES = 3  # ... and the history notes shown; the rest go under "What was reviewed"
COMMENT_LIMIT = 65000
MIN_TEXT = 4000  # characters of a comment that the state leaves to its text, which may be longer in the next one that carries it
MAX_ANNOTATIONS = 500  # on the check run, the most severe first: each 50 are a request, and a repo's Actions token has 1,000 an hour
LABEL = {"critical": "Critical", "high": "High", "medium": "Medium", "low": "Low"}
_JOB_PAGE = re.compile(r"/actions/runs/\d+/job/")  # in the address of a check run GitHub made for a workflow's job
# How every inline comment of Stratum's starts: with its severity, or struck through once it's closed.
_STARTS = ("~~", *(f"**{word} · " for word in LABEL.values()))
# The hint under each inline comment, and the one 0.1 and 0.2 posted.
HINT = "Reply `/stratum ignore` to hide it on this PR, or `/stratum explain` for more."
OLD_HINT = "Reply `@stratum ignore` to hide it on this PR, or `@stratum explain` for more."
# The command that sends a file the model stopped being sent on a commit again, as the summary
# offers it next to a push. GitLab has no commands (a note doesn't start a pipeline), so
# `gitlab_body` drops it there, and a push is the only way.
RETRY_COMMAND = ", or comment `/stratum review`,"
# The hint where a reply can't reach Stratum: with the Action, on a PR from a
# fork, GitHub runs a reply with a read-only token (#124). A comment on the
# PR can, and the fingerprint names the finding there.
FINGERPRINT_HINT = ("Comment `/stratum ignore {fp}` on this PR to hide it, or `/stratum explain {fp}` for more. "
                    "A reply here can't reach Stratum on a PR from a fork.")
# `review.early_checks`: the summary's line while the model reads the PR, and once it's clear it won't finish.
EARLY_PENDING = "still running. This comment becomes the full review when it's done."
EARLY_STOPPED = "didn't finish, so this review has only the checks. Comment `/stratum review` to run it again."
# Before each part of a summary that `shown_walkthrough` reads back, so that nothing else the model wrote passes for one.
PART_MARKERS = {"priorities": "<!-- stratum:priorities -->", "walkthrough": "<!-- stratum:walkthrough -->"}
_EARLY = re.compile(r"\n?<!-- stratum:early (\S+) (\d+) (success|neutral|failure) ([0-9a-f,]*) -->")


@dataclass
class Early:
    """`review.early_checks`: what the checks posted before the model ran, kept
    in the summary so the full review can finish it. `check_run` is the run
    left in progress (0: none could be started), `conclusion` what it says if
    the model never finishes, `inline` the fingerprints posted on the lines."""
    head: str
    check_run: int = 0
    conclusion: str = "neutral"
    inline: list[str] = field(default_factory=list)

    def encode(self) -> str:
        return f"<!-- stratum:early {self.head} {self.check_run} {self.conclusion} {','.join(self.inline)} -->"

    @classmethod
    def decode(cls, body: str, head: str) -> Early | None:
        """The early post for `head` in a summary, if it's still waiting for the model."""
        match = _EARLY.search(body or "")
        if not match or match.group(1) != head:
            return None
        return cls(head, int(match.group(2)), match.group(3), [fp for fp in match.group(4).split(",") if fp])


def render_early(summary: Summary, state: State, raw_state: str, early: Early) -> str:
    """The summary the checks post before the model has run. It carries the
    last review's state as it was, byte for byte, so the full review reads
    the same state as it would without this post. When that leaves too little
    room, the end of the list of findings is cut off, and then that of the rest."""
    body = render_summary(summary, replace(state))
    found, pending, rest = body[: body.rfind("\n<!-- stratum:state ")].partition("\n\n**The model's review:** ")
    rest, end = pending + rest, "\n" + early.encode() + "\n" + (raw_state or State().encode())
    room = COMMENT_LIMIT - len(end)
    return (found[: max(len(SUMMARY_MARKER) + 1, room - len(rest))] + rest)[:room] + end


def stopped_body(body: str) -> str | None:
    """An early summary whose model review won't come: the line that said it was
    running says it didn't finish. None when the body isn't one."""
    pending = f"**The model's review:** {EARLY_PENDING}"
    if pending not in body or not _EARLY.search(body):
        return None
    return _EARLY.sub("", body.replace(pending, f"**The model's review:** {EARLY_STOPPED}"), count=1)


@dataclass
class State:
    head: str = ""  # the last commit reviewed; the model read it all except `unread`
    # The commit the last review was for. `head` stays at an older one when `unread` is too long to keep, and moves
    # with a redraw (an ignore's), which isn't a review unless no model is on.
    reviewed: str = ""
    base: str = ""  # the base branch of the diff read up to `head`; "" in an older release's state
    # The model's findings, and the checks' that take a registry's or OSV's answer, with "snippet". Then, with "covered", those
    # left out for another on the same lines, or as ignored, muted or not shown by the policy, and whether they were on the PR
    # before that ("reported"). Last, the other checks'.
    findings: list[dict[str, Any]] = field(default_factory=list)
    cut: bool = False  # `findings` isn't all of them: there was no room, or an older release, which saved fewer, wrote it
    # Some that the model found, and that were shown, have had no room since it last read every file. None: an older
    # release wrote it, which doesn't say.
    lost: bool | None = False
    # What the model said of the PR as a whole, as in `Summary`; "" when it hasn't answered. `said_of`: a hash
    # of what it said it of (the title, the description, and the diff of the files it can be sent), with a "?" when it
    # was asked about that and gave no verdict, so the one here is on an older title or description.
    said_of: str = ""
    model_summary: str = ""
    matches_description: str = ""
    mismatch: str = ""
    ignored: list[str] = field(default_factory=list)  # fingerprints
    ignored_rules: list[str] = field(default_factory=list)
    triage: dict[str, Any] = field(default_factory=dict)
    unread: list[str] = field(default_factory=list)  # paths the model hasn't read at `head` (paths, not passes: each goes through every pass again)
    # For each path in `unread`, in the same order: how many reviews of `head` sent it and got
    # an answer that was cut off or wasn't the JSON asked for. A list, not a map, to keep the
    # comment small; it's dropped on decode when it doesn't match `unread`.
    tries: list[int] = field(default_factory=list)
    clipped: list[str] = field(default_factory=list)  # paths the model has read only in part, as too big for one call
    omitted: list[str] = field(default_factory=list)  # paths the model hasn't read, as past the review's size limit
    omitted_more: int = 0  # about how many more of both there are, that had no room
    unplaced: dict[str, str] = field(default_factory=dict)  # the model's findings left out as on a file name that fits several, each with the first of those files
    profile: str = ""  # `review.profile` as the review ran with it, for a run that can't ask the model its size

    def tries_by_path(self) -> dict[str, int]:
        return dict(zip(self.unread, self.tries)) if len(self.tries) == len(self.unread) else {}

    def encode(self) -> str:
        return f"<!-- stratum:state {base64.b64encode(_json(asdict(self))).decode('ascii')} -->"

    @classmethod
    def decode(cls, body: str) -> State:
        match = _STATE.search(body or "")
        if not match:
            return cls()
        try:
            data = json.loads(base64.b64decode(match.group(1)))
            return cls(
                head=str(data.get("head", "")),
                reviewed=str(data.get("reviewed", data.get("head", ""))),  # an older release's state has only `head`
                base=str(data.get("base") or ""),
                findings=[f for f in data.get("findings", []) if isinstance(f, dict)],
                cut=bool(data.get("cut", True)),
                lost=data["lost"] if isinstance(data.get("lost"), bool) else None,
                said_of=str(data.get("said_of") or ""),
                model_summary=str(data.get("model_summary") or ""),
                matches_description=str(data.get("matches_description") or ""),
                mismatch=str(data.get("mismatch") or ""),
                ignored=[str(x) for x in data.get("ignored", [])],
                ignored_rules=[str(x) for x in data.get("ignored_rules", [])],
                triage=data.get("triage") if isinstance(data.get("triage"), dict) else {},
                unread=[str(x) for x in data.get("unread", []) if isinstance(x, str)],
                tries=[n for n in data.get("tries", []) if isinstance(n, int) and not isinstance(n, bool) and n >= 0],
                clipped=[str(x) for x in data.get("clipped", []) if isinstance(x, str)],
                omitted=[str(x) for x in data.get("omitted", []) if isinstance(x, str)],
                omitted_more=int(data.get("omitted_more") or 0),
                unplaced={str(k): str(v) for k, v in data["unplaced"].items()} if isinstance(data.get("unplaced"), dict) else {},
                profile=str(data.get("profile") or ""),
            )
        except (ValueError, TypeError, AttributeError):
            return cls()


def _json(data: dict[str, Any]) -> bytes:
    # In UTF-8, since escapes take up to three times the room and names from the PR in here could then fill the
    # comment. A lone surrogate has no UTF-8 form, so it stays an escape.
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "backslashreplace")


def _fit(body: str, state: State) -> str:
    """The state as it's written in a summary, with what there's no room for next to `body` taken out of it: the lines
    for the queue, and then the last findings."""
    room = COMMENT_LIMIT - max(len(body), MIN_TEXT) - 1
    encoded = state.encode()
    if len(encoded) > room and state.triage.get("lines"):
        state.triage = {**state.triage, "lines": ""}
        encoded = state.encode()
    while len(encoded) > room and state.findings:
        over, state.cut = (len(encoded) - room) * 3 // 4, True  # base64 has 4 characters for 3 bytes
        while over >= 0 and state.findings:
            *state.findings, dropped = state.findings
            over -= len(_json(dropped)) + 1
            state.lost = dropped.get("source") == "model" and not dropped.get("covered") or state.lost
        encoded = state.encode()
    return encoded


def state_text(body: str) -> str:
    """The state as it's written in a summary, or "" when there's none."""
    match = _STATE.search(body or "")
    return match.group(0) if match else ""


def replace_state(body: str, state: State) -> str:
    match = _STATE.search(body)
    before, after = (body[:match.start()], body[match.end():]) if match else (body + "\n", "")
    return before + _fit(before + after, state) + after


def state_finding(finding: Finding, snippet: str) -> dict[str, Any]:
    data = finding.to_dict()
    data.pop("replacement", None)
    data["detail"] = data["detail"][:500]
    data["snippet"] = snippet[:MAX_SNIPPET]
    return data


def find_summary(comments: list[dict], bot: str) -> dict | None:
    """The latest summary comment Stratum wrote. Comments by anyone else are
    never trusted, even if they copy the marker. With the Action, other
    workflows post under the same login and may quote a PR's title, so the
    marker counts only where Stratum writes it: first, on a line of its own."""
    return next(reversed(_summaries(comments, bot)), None)


def _summaries(comments: list[dict], bot: str) -> list[dict]:
    first = (SUMMARY_MARKER + "\n", SUMMARY_MARKER + "\r\n")  # \r\n once someone has edited the comment on GitHub
    return [c for c in comments if _is_bot(c, bot) and (c.get("body") or "").startswith(first)]


def retire_summaries(gh: GitHub, comments: list[dict], bot: str) -> None:
    """Two first reviews that end together each post a summary. Only the last is read and kept up to date."""
    for older in _summaries(comments, bot)[:-1]:
        gh.edit_comment(older["id"], OLDER_SUMMARY)


def unmarked(text: str) -> str:
    """Text Stratum didn't word (the model's, a file's name, a PR's title) with
    no "<!--", so no hidden marker in it can pass for one of Stratum's own, and
    no suggestion block, so there's no change to commit but the one Stratum adds."""
    return _SUGGESTION.sub(r"\1\2text", text.replace("<!--", "&lt;!--"))


def current_state(comments: list[dict], bot: str) -> tuple[dict | None, State]:
    """`find_summary`, and the state in it: an empty one when there's none."""
    summary = find_summary(comments, bot)
    return summary, State.decode(summary["body"]) if summary else State()


def _is_bot(comment: dict, bot: str) -> bool:
    return ((comment.get("user") or {}).get("login") or comment.get("author") or "").lower() == bot.lower()


# ── inline comments ──────────────────────────────────────────────────────


def comment_body(finding: Finding, *, feedback: bool, by_fingerprint: bool = False) -> str:
    """An inline comment. `by_fingerprint`: its hint names the finding's
    fingerprint for a comment on the PR, where a reply can't be read."""
    lines = [plain(f"**{LABEL[finding.severity]} · {finding.category}:** {finding.title}"), "", plain(finding.detail)]
    if finding.suggestion:
        lines += ["", plain(f"**Fix:** {finding.suggestion}")]
    lines = [unmarked("\n".join(lines))]
    # Code to commit can't be put in backticks the way demention() does, so a
    # suggestion with a line that would read as a `/stratum` command is left
    # out, even one inside a fence of its own: the fences around it can change.
    # So is one with a marker like Stratum's own, which can't be escaped either.
    if finding.replacement is not None and not COMMAND.search(finding.replacement) and "<!-- stratum:" not in finding.replacement:
        # The fence has to be longer than any run of backticks inside, or GitHub ends the block early.
        longest = max((len(run) for run in re.findall(r"`+", finding.replacement)), default=0)
        fence = "`" * max(3, longest + 1)
        lines += ["", f"{fence}suggestion", finding.replacement.rstrip("\n"), fence]
    source = f"From a check (`{finding.rule}`)" if finding.source == "check" else f"{AI_MARK}, from the model"
    hint = f"{source}. {FINGERPRINT_HINT.format(fp=finding.fingerprint) if by_fingerprint else HINT}"
    if feedback:
        hint += " 👍 or 👎 tells Stratum whether this was useful."
    lines += ["", f"<sub>{hint}</sub>", f"<!-- stratum:finding {finding.fingerprint} {finding.rule} -->"]
    return "\n".join(lines)


def thread_marker(thread: dict, bot: str) -> tuple[str, str] | None:
    """(fingerprint, rule) of a thread Stratum started. Another workflow's
    comment, such as a linter's that quotes the PR's code, isn't one, even
    under the same login and with a marker in it."""
    first = thread["comments"][0]
    body = first.get("body") or ""
    if not _is_bot(first, bot) or not body.startswith(_STARTS):
        return None
    match = _FINDING.search(body)
    return (match.group(1), match.group(2)) if match else None


def thread_fingerprint(thread: dict, bot: str) -> str | None:
    marker = thread_marker(thread, bot)
    return marker[0] if marker else None


def resolved_by_stratum(thread: dict, bot: str) -> bool:
    """Stratum closed this thread: its comment carries the resolved marker
    (or, before comments were edited, a reply did)."""
    return any(_is_bot(c, bot) and RESOLVED_MARKER in c["body"] for c in thread["comments"])


def is_open(thread: dict, bot: str) -> bool:
    return not thread["resolved"] and not resolved_by_stratum(thread, bot)


def closed_body(body: str, reason: str) -> str:
    """The comment, struck through with the reason, the original folded away.
    The finding marker stays, so Stratum still knows the thread."""
    marker = _FINDING.search(body)
    original = _FINDING.sub("", body).strip()
    title = unmarked(original.split("\n", 1)[0].replace("**", "").strip())
    return (
        f"~~{title}~~\n\n**{reason}**\n\n<details><summary>The original comment</summary>\n\n{original}\n\n</details>\n"
        f"{RESOLVED_MARKER}\n{marker.group(0) if marker else ''}"
    )


def publish_inline(gh: GitHub, number: int, head_sha: str, findings: list[Finding], threads: list[dict], *, bot: str, limit: int, feedback: bool,
                   early: dict[str, dict] | None = None, by_fingerprint: bool = False) -> list[str]:
    """Post the anchored findings that don't have a thread yet. A thread a
    person resolved stays resolved: the finding isn't posted again.

    `early`: the threads `review.early_checks` started on this head, by
    fingerprint, left out of `threads`. The choice is made as if they weren't
    there; a chosen one is kept (its text made the same as this review's) and
    one not chosen is deleted, unless someone has replied to it. So the lines
    end up as they would without the early post.

    `by_fingerprint`: see `comment_body`."""
    existing: dict[str, dict] = {}
    for thread in threads:
        fp = thread_fingerprint(thread, bot)
        if fp:
            existing[fp] = thread
    still_open = sum(1 for t in existing.values() if is_open(t, bot))
    def returned(fp: str) -> bool:  # Stratum closed it when its code changed, and it's back
        return resolved_by_stratum(existing[fp], bot)

    fresh = [f for f in findings if f.anchored and (f.fingerprint not in existing or returned(f.fingerprint))]
    fresh = fresh[: max(0, limit - still_open)]
    kept = _settle_early(gh, early, fresh, feedback, by_fingerprint) if early else []
    fresh = [f for f in fresh if f.fingerprint not in kept]
    if not fresh:
        return kept
    comments = [_inline(f, feedback, by_fingerprint) for f in fresh]
    try:
        gh.create_review(number, head_sha, comments)
        return kept + [f.fingerprint for f in fresh]
    except GitHubError as exc:
        if exc.status != 422:
            raise
    posted = list(kept)  # one comment GitHub won't place shouldn't sink the rest
    for finding, comment in zip(fresh, comments):
        try:
            gh.create_review(number, head_sha, [comment])
            posted.append(finding.fingerprint)
        except GitHubError as exc:
            if exc.status != 422:
                raise
    return posted


def drop_doubles(gh: GitHub, threads: list[dict], bot: str) -> list[dict]:
    """Two reviews that end together each post what they found, before either can see the other's comments. Of two open
    ones on the same finding the later goes, unless someone has replied to it. Returns the threads that are left."""
    seen, doubles = set(), []
    for thread in sorted(threads, key=lambda t: len(t["comments"]) == 1):  # those with a reply first
        fp = thread_fingerprint(thread, bot)
        if not fp or not is_open(thread, bot):
            continue
        if fp in seen and len(thread["comments"]) == 1:
            try:
                gh.delete_review_comment(thread["comments"][0]["id"])
                doubles.append(thread)
            except GitHubError:  # the other review has just deleted it, or GitHub won't
                pass
        seen.add(fp)
    return [t for t in threads if not any(t is d for d in doubles)]


def _settle_early(gh: GitHub, early: dict[str, dict], chosen: list[Finding], feedback: bool, by_fingerprint: bool = False) -> list[str]:
    """The early threads this review keeps, by fingerprint; the others are
    deleted. A thread someone replied to is never deleted, and one GitHub
    won't delete or edit stays as it is."""
    wanted = {f.fingerprint: f for f in chosen}
    kept = []
    for fp, thread in early.items():
        root = thread["comments"][0]
        try:
            if fp in wanted:
                kept.append(fp)
                body = comment_body(wanted[fp], feedback=feedback, by_fingerprint=by_fingerprint)
                if root.get("body") != body:
                    gh.edit_review_comment(root["id"], body)
            elif len(thread["comments"]) == 1:
                gh.delete_review_comment(root["id"])
        except GitHubError:
            pass
    return kept


def _inline(finding: Finding, feedback: bool, by_fingerprint: bool = False) -> dict[str, Any]:
    comment: dict[str, Any] = {"path": finding.path, "line": finding.line_end, "side": "RIGHT",
                               "body": comment_body(finding, feedback=feedback, by_fingerprint=by_fingerprint)}
    if finding.line_start != finding.line_end:
        comment.update(start_line=finding.line_start, start_side="RIGHT")
    return comment


def _new_hint(body: str) -> str:
    """The comment with the hint from before 0.3.0 rewritten, and nothing else
    changed. The hint is in the last <sub>, after any suggestion, whose code
    has to stay as it was posted."""
    head, sub, tail = body.rpartition("<sub>")
    return head + sub + tail.replace(OLD_HINT, HINT, 1) if sub else body


def move_threads(gh: GitHub, threads: list[dict], moved: dict[str, str], *, bot: str, log=lambda line: None) -> None:
    """Give a comment whose finding moved with its file the finding's new
    fingerprint (`engine.follow`), on GitHub and in `threads`, so it stays that
    finding's comment, with its replies and votes."""
    for thread in threads:
        fp, root = thread_fingerprint(thread, bot), thread["comments"][0]
        if fp not in moved:
            continue
        body = root["body"].replace(fp, moved[fp])  # in its marker, and in the hint that names it (`FINGERPRINT_HINT`)
        try:
            gh.edit_review_comment(root["id"], body)
        except GitHubError as exc:
            log(f"couldn't move a finding's comment along with its file: {exc}")
            continue
        root["body"] = body


def update_threads(gh: GitHub, number: int, threads: list[dict], gone: dict[str, str], *, bot: str,
                   log=lambda line: None) -> int:
    """Close Stratum's open threads whose finding is gone, saying why, and
    rewrite the hint 0.2 posted in the open ones, so it names `/stratum`, the
    form that's read now. `gone` maps a fingerprint to the reason. A comment
    is edited at most once per review; once no open thread has the old hint,
    only closing edits anything. Returns how many were closed.

    The comment itself is edited to say it's closed, because GitHub refuses
    to let an Actions token resolve threads, even its own; resolving is tried
    too, for tokens that may. A thread closed here is closed in `threads`
    too, so what the review does next with them counts it as closed."""
    closed = 0
    for thread in threads:
        fp = thread_fingerprint(thread, bot)
        if not fp or not is_open(thread, bot):
            continue
        root = thread["comments"][0]
        body = _new_hint(root["body"])
        if fp in gone:
            new_body = closed_body(body, gone[fp])
            try:
                gh.edit_review_comment(root["id"], new_body)
            except GitHubError as exc:
                log(f"couldn't mark a finding's comment as closed: {exc}")
                continue
            # The caller goes on to use these threads in the same review
            # (max_inline_comments counts the open ones), and GitHub's edit
            # doesn't reach the list it fetched.
            root["body"] = new_body
            closed += 1
            try:
                gh.resolve_thread(thread["id"])
            except GitHubError:
                pass  # the edit already says it's closed
        elif body != root["body"]:
            try:
                gh.edit_review_comment(root["id"], body)
            except GitHubError as exc:
                log(f"couldn't update the hint in a finding's comment: {exc}")
    return closed


# ── summary comment ──────────────────────────────────────────────────────


# Where the model is turned off: the policy file, or the endpoint the Action, the App or GitLab CI is given.
MODEL_OFF = "`review.endpoint: off`, or an endpoint of `off` given to Stratum"


@dataclass
class Summary:
    findings: list[Finding]
    inline: set[str]  # fingerprints with an inline comment
    policy: Policy
    model_name: str | None
    model_summary: str = ""
    matches_description: str = ""
    mismatch: str = ""
    triage: Triage | None = None
    notes: list[str] = field(default_factory=list)
    coverage: list[str] = field(default_factory=list)  # what was and wasn't reviewed
    problems: list[str] = field(default_factory=list)  # the model failed, the policy was broken...
    muted: list[str] = field(default_factory=list)
    priorities: list[str] = field(default_factory=list)  # what to check first (the large profile's walkthrough call)
    walkthrough: str = ""
    # Of "summary" (`model_summary`), "priorities" and "walkthrough", those worked out without the model, which left them out.
    fallbacks: set[str] = field(default_factory=set)
    hidden: str = ""  # a line on the findings left out for being like ones maintainers rejected (review.learn_from_history)
    pending: str = ""  # `review.early_checks`: the checks alone, posted before the model has run; this says where the model is
    label_held: str = ""  # why the triage label wasn't applied this time, though labels are on
    agent: str = ""  # `triage.agent_prs`: the line on whether a coding agent wrote the PR (AgentResult.line)
    same_issue: dict[int, list[str]] = field(default_factory=dict)  # an issue this PR closes -> the other open PRs that close it
    model_off: bool = False  # no model because the maintainers turned it off (`review.endpoint: off`), not for want of one
    hosted_by: str = ""  # who hosts the model, when the maintainers don't (`Model.hosted_by`)


def render_summary(summary: Summary, state: State) -> str:
    def mark(part: str) -> str:
        return "" if part in summary.fallbacks else f" ({AI_MARK})"

    def said(text: str) -> str:
        """The model's words, with what follows a line break in a quote, so none of it reads as a part of the summary."""
        rows = text.splitlines()
        return "\n> ".join(rows) + ("\n" if len(rows) > 1 else "")

    about = []
    if summary.model_summary:
        about.append(said(f"**What this PR does{mark('summary')}:** {summary.model_summary}"))
    if summary.matches_description in ("partly", "no"):
        word = "Partly" if summary.matches_description == "partly" else "No"
        about.append(said(f"**Matches its description ({AI_MARK}):** {word}. {summary.mismatch}".rstrip()))
    lines = ["### Stratum review", ""] + ([plain("\n".join(about))] if about else [])  # as one: it's one paragraph
    if summary.priorities:
        lines += ["", PART_MARKERS["priorities"], f"**Check first{mark('priorities')}:**"] + [plain(f"- {p}") for p in summary.priorities]
    if lines[-1] != "":
        lines.append("")

    if summary.agent:
        lines += [summary.agent, ""]
    if summary.triage is not None:
        label = label_for(summary.policy, summary.triage.key)
        state_word = (" (labels are off in this project's policy, so nothing was applied)" if not summary.policy.triage.enabled
                      else f" (not applied: {summary.label_held})" if summary.label_held else "")
        lines.append(f"**Triage:** `{label}`{state_word}")
        lines += [plain(f"- {reason}") for reason in summary.triage.reasons]
        if summary.triage.evidence:
            lines.append("- In its favour: " + " ".join(summary.triage.evidence))
        if summary.policy.triage.contributor_note and summary.triage.key in ("needs_work", "low_effort"):
            lines += ["", f"**From the maintainers:** {summary.policy.triage.contributor_note}"]
        lines.append("")
    if summary.same_issue:
        lines += ["**Same issue:** " + " ".join(_same_issue(issue, others) for issue, others in sorted(summary.same_issue.items())), ""]

    quiet = summary.policy.review.quiet
    folded: list[Finding] = []  # `review.quiet`: the model's findings past QUIET_SHOWN, for a block of their own further down
    if summary.pending:  # the checks' list only: the model hasn't said anything yet
        _checks_list(summary, lines)
        lines += ["", f"**The model's review:** {summary.pending}"]
    elif quiet:
        folded = _two_lists(summary, lines)
    else:
        tally = counts(summary.findings)
        found = ", ".join(f"{n} {LABEL[s].lower()}" for s, n in tally.items() if n)
        shown = sum(1 for f in summary.findings if f.fingerprint in summary.inline)
        if summary.findings:
            lines.append(f"**Findings:** {found}." + (f" {shown} on the changed lines below." if shown else ""))
        else:
            lines.append("**Findings:** none.")
        listed = [f for f in summary.findings if f.fingerprint not in summary.inline]
        if listed:
            lines += ["", "Listed here instead:"] if shown else [""]
            lines += _capped(listed)
    lines.append("")
    if summary.hidden:
        lines += [summary.hidden, ""]

    notes, more_notes = _lead_notes(summary.notes) if quiet else (summary.notes, [])
    if notes:
        lines += ["**From the project's history:**"] + [f"- {note}" for note in notes]
        if more_notes:
            lines.append(f'- {len(more_notes)} more under "What was reviewed".')
        lines.append("")
    if summary.walkthrough:
        lines += [PART_MARKERS["walkthrough"], f"<details><summary>Walkthrough{mark('walkthrough')}</summary>", "", plain(summary.walkthrough), "", "</details>", ""]
    if summary.problems:
        lines += ["**Couldn't do everything:**"] + [plain(f"- {p}") for p in summary.problems] + [""]
    if folded:
        # Below the problems, so the check run's summary (the text before the first folded block) doesn't lose them to this one.
        lines += [f"<details><summary>{len(folded)} more from the model</summary>", ""] + _capped(folded) + ["", "</details>", ""]

    details = list(summary.coverage)
    details.append(f"Model: {named(summary.model_name, summary.hosted_by)}, chosen by this project's maintainers." if summary.model_name
                   else f"Model: off, as this project's maintainers chose ({MODEL_OFF}); checks only." if summary.model_off
                   else "Model: none configured; checks only.")
    policy = summary.policy
    details.append("Rules: `.stratum/policy.yml` on the default branch." if policy.source == "file" else "Rules: the defaults (no `.stratum/policy.yml`)." if policy.source == "defaults" else "Rules: the defaults, because `.stratum/policy.yml` couldn't be used.")
    details += [f"Policy problem: {e}" for e in policy.errors] + [f"Policy warning: {w}" for w in policy.warnings]
    if summary.muted:
        details.append("Muted by maintainers' 👎: " + ", ".join(f"`{r}`" for r in summary.muted))
    if state.ignored or state.ignored_rules:
        # Only the kinds that were used are named: "0 finding(s)" read as if a finding had been ignored.
        ignored = [count(len(state.ignored), "finding")] if state.ignored else []
        if state.ignored_rules:
            ignored.append(("rule" if len(state.ignored_rules) == 1 else "rules") + " " + ", ".join(f"`{r}`" for r in state.ignored_rules))
        details.append("Ignored on this PR: " + ", ".join(ignored) + ".")
    if quiet:  # what was left out is never listed, so the reader is at least told that something may have been
        details.append(f"Quiet review: comments from the model that name no defect are left out, and one it repeats on {MIN_REPEATED_FILES} "
                       "or more files is kept once.")
    if more_notes:
        details.append("More from the project's history:" + "".join(f"\n  - {note}" for note in more_notes))
    lines += ["<details><summary>What was reviewed</summary>", ""] + [plain(f"- {d}") for d in details] + ["", "</details>", ""]
    lines.append(f"<sub>[Stratum Open](https://github.com/stratum-org/stratum-open): review and triage on a model the maintainers {'chose' if summary.hosted_by else 'run'}. Comment `/stratum help` for commands.</sub>")
    body = "\n".join([SUMMARY_MARKER, *(line if line in PART_MARKERS.values() else unmarked(line) for line in lines)])
    encoded = _fit(body, state)
    return body[: COMMENT_LIMIT - len(encoded) - 1] + "\n" + encoded


def shown_walkthrough(body: str) -> dict[str, Any]:
    """The walkthrough call's part of a summary, for `Summary`, to show it again as it is."""
    mark = rf"(?P<mark> \({AI_MARK}\))?"
    parts = {"priorities": rf"\*\*Check first{mark}:\*\*\n- (?P<text>.*?)\n\n",
             "walkthrough": rf"<details><summary>Walkthrough{mark}</summary>\n\n(?P<text>.*?)\n\n</details>$"}
    found = {name: re.search(f"^{PART_MARKERS[name]}\n{part}", body, re.MULTILINE | re.DOTALL) for name, part in parts.items()}
    fallbacks = {name for name, part in found.items() if part and not part["mark"]}
    # A version from before the marks wrote it, so it doesn't say who wrote these: the model, unless the walkthrough is the one worked out.
    if not re.match(rf"{SUMMARY_MARKER}\n.*\n\n\*\*[\w ]+ \({AI_MARK}\):", body) and not any(found.values()):
        found = {name: re.search(f"^{part}", body, re.MULTILINE | re.DOTALL) for name, part in parts.items()}
        fallbacks = set() if found["walkthrough"] and not found["walkthrough"]["text"].startswith("This PR touches:\n- ") else set(parts)
    first, text = found["priorities"], found["walkthrough"]
    return {"priorities": [first["text"]] if first else [], "walkthrough": text["text"] if text else "", "fallbacks": fallbacks}


def _two_lists(summary: Summary, lines: list[str]) -> list[Finding]:
    """`review.quiet`: the checks' findings and the model's as two lists, each
    with its own count, so a rule that matched is never added up with a
    model's reading. Of the model's, QUIET_SHOWN at most are in view: the
    ones on the lines, then the ones it's surest of. Returns the rest, which
    go in a folded block."""
    _checks_list(summary, lines)
    model = [f for f in summary.findings if f.source == "model"]
    if not model:
        if summary.model_name is not None:  # with no model there is nobody to have suggested nothing
            lines += ["", "**Suggested by the model:** nothing."]
        return []

    on_lines = sum(1 for f in model if f.fingerprint in summary.inline)
    rest = surest([f for f in model if f.fingerprint not in summary.inline])
    room = max(0, QUIET_SHOWN - on_lines)
    listed, folded = rest[:room], rest[room:]
    lines.append("")
    where = ([f"{on_lines} on the changed lines below"] if on_lines else []) + ([f"{len(folded)} folded at the end of this comment"] if folded else [])
    lines.append(f"**Suggested by the model:** {_tally(model)}." + (f" {', '.join(where)}." if where else "")
                 + " The model can be wrong, so check each one before acting on it.")
    if listed:
        lines += ["", "Listed here instead:"] if on_lines else [""]
        lines += [_listed(f) for f in listed]
    return folded


def _checks_list(summary: Summary, lines: list[str]) -> None:
    """The checks' findings, with their own count: the first of the two lists."""
    checks = [f for f in summary.findings if f.source != "model"]
    on_lines = sum(1 for f in checks if f.fingerprint in summary.inline)
    if checks:
        lines.append(f"**Found by the checks:** {_tally(checks)}." + (f" {on_lines} on the changed lines below." if on_lines else "")
                     + " These need no model: each is a rule that matched the diff.")
    else:
        lines.append("**Found by the checks:** nothing.")
    listed = [f for f in checks if f.fingerprint not in summary.inline]
    if listed:
        lines += ["", "Listed here instead:"] if on_lines else [""]
        lines += _capped(listed)


def _lead_notes(notes: list[str]) -> tuple[list[str], list[str]]:
    """`review.quiet`: the QUIET_NOTES history notes to show, and the rest,
    which go under "What was reviewed". The first note of each kind is shown
    before a second of any (the file most of the code imports, who owns the
    files, one hotspot): ten lines of one kind say less than one of each.
    Notes are of a kind when they read the same but for their names and
    numbers."""
    def kind(note: str) -> str:
        return " ".join(re.sub(r"`[^`]*`|\d+", "", note).split()[:3])

    first: dict[str, int] = {}
    for index, note in enumerate(notes):
        first.setdefault(kind(note), index)
    lead = sorted(first.values())[:QUIET_NOTES]
    lead = sorted(lead + [i for i in range(len(notes)) if i not in lead][:QUIET_NOTES - len(lead)])
    return [notes[i] for i in lead], [note for i, note in enumerate(notes) if i not in lead]


def surest(findings: list[Finding]) -> list[Finding]:
    """The findings the model is surest of first: one that two of its answers
    agreed on (the review and `review.logic_pass`) before one it said
    once, whatever severity each was given. `review.quiet` fills its places
    in this order."""
    return sorted(findings, key=lambda f: (-f.confidence, -severity_rank(f.severity), f.path, f.line_start or 0))


def quiet_inline(findings: list[Finding], threads: list[dict], *, bot: str) -> list[Finding]:
    """`review.quiet`: the findings to post inline. All of the checks', and of
    the model's as many as bring its open threads to QUIET_SHOWN, the ones
    it's surest of first. An open thread keeps its place, so a push never
    swaps one comment for another; one a person resolved isn't offered again
    (`publish_inline` wouldn't post it), so it doesn't hold a place either."""
    started = {thread_fingerprint(thread, bot): thread for thread in threads}
    open_now = {fp for fp, thread in started.items() if fp and is_open(thread, bot)}
    model = [f for f in findings if f.source == "model"]
    room = max(0, QUIET_SHOWN - sum(1 for f in model if f.fingerprint in open_now))
    fresh = [f for f in model if f.fingerprint not in started or resolved_by_stratum(started[f.fingerprint], bot)]
    chosen = {id(f) for f in surest(fresh)[:room]}
    return [f for f in findings if f.source != "model" or id(f) in chosen]


def _tally(findings: list[Finding]) -> str:
    return ", ".join(f"{n} {LABEL[s].lower()}" for s, n in counts(findings).items() if n)


def _same_issue(issue: int, others: list[str]) -> str:
    """The summary's sentence on the other open PRs that close `issue`, such
    as `#165, open when this was reviewed, closes #132 too.`"""
    who = others[0] if len(others) == 1 else ", ".join(others[:-1]) + " and " + others[-1]
    return f"{who}, open when this was reviewed, {'closes' if len(others) == 1 else 'close'} #{issue} too."


def _listed(finding: Finding) -> str:
    where = in_code(finding.path) + (f" line {finding.line_start}" if finding.line_start else "") if finding.path else "the PR"
    return plain(f"- **{LABEL[finding.severity]} · {finding.category}**{finding.mark} in {where}: {finding.title}. {_short(finding.detail, 220)}")


def _capped(findings: list[Finding]) -> list[str]:
    """At most MAX_LISTED findings as lines, and a line saying how many were left out."""
    more = len(findings) - MAX_LISTED
    return [_listed(f) for f in findings[:MAX_LISTED]] + ([f"- and {more} more."] if more > 0 else [])


def upsert_summary(gh: GitHub, number: int, existing: dict | None, body: str) -> None:
    if existing:
        gh.edit_comment(existing["id"], body)
    else:
        gh.comment(number, body)


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else close_code(text[: limit - 1].rsplit(" ", 1)[0] + "…")


# ── check run and labels ─────────────────────────────────────────────────

_LEVEL = {"critical": "failure", "high": "failure", "medium": "warning", "low": "notice"}


# The rule lives in the engine, which computes it for every review.
conclusion = default_conclusion


def check_text(body: str) -> str:
    """The check run's summary: the comment above its first folded block, in
    whole lines, so a cut never leaves a file's name half in its code span. A
    "<details>" inside a line is part of a name."""
    text = body.split("\n<details>")[0]
    if len(text) <= 2000:
        return text
    notice = "\n\nThe summary is truncated. See the PR comment below for the remaining findings."
    shortened = text[:2000 - len(notice)].rpartition("\n")[0]
    return shortened + notice


def publish_check(gh: GitHub, head_sha: str, findings: list[Finding], summary_text: str, *, conclusion: str,
                  name: str = CHECK_NAME, quiet_inline: set[str] | None = None, run_id: int | None = None) -> None:
    """`quiet_inline`: with `review.quiet`, the fingerprints that have an
    inline comment. The title then counts the checks' findings and the
    model's apart, as the summary does, and of the model's findings only
    those are annotated: GitHub shows an annotation on its line too, so one
    for each folded finding would unfold them all. `run_id`: the run
    `review.early_checks` left in progress, which this completes."""
    tally = counts(findings)
    title = ", ".join(f"{n} {s}" for s, n in tally.items() if n) or "No findings"
    if quiet_inline is not None and findings:
        by_model = [f for f in findings if f.source == "model"]
        title = f"Checks: {_tally([f for f in findings if f.source != 'model']) or 'nothing'}. Model: {_tally(by_model) or 'nothing'}."
        findings = [f for f in findings if f.source != "model" or f.fingerprint in quiet_inline]
    annotations = [
        {
            "path": f.path, "start_line": f.line_start, "end_line": f.line_end,
            "annotation_level": _LEVEL[f.severity], "title": f.title[:255 - len(f.mark)] + f.mark, "message": _short(f.detail, 1000),
        }
        for f in findings if f.anchored
    ][:MAX_ANNOTATIONS]
    gh.check_run(head_sha, name, conclusion, title, summary_text, "", annotations, **({"run_id": run_id} if run_id else {}))


def last_result(runs: list[dict], name: str, app: str) -> dict | None:
    """The newest check run called `name` that the App `app` (its slug) made,
    among a commit's `runs`. A workflow's job can have any name, also in a PR
    from a fork, and GitHub makes its run as the Action's own App, so no job's
    run counts."""
    own = [run for run in runs if run["name"] == name and (run.get("app") or {}).get("slug") == app and not _JOB_PAGE.search(run.get("html_url") or "")]
    return max(own, key=lambda run: run["id"], default=None)


def early_check_title(findings: list[Finding]) -> str:
    """The title of the check run `review.early_checks` leaves in progress."""
    return f"Checks: {_tally(findings) or 'nothing'}. Model: still running."


AGENT_COLOR = "c5def5"
AGENT_DESCRIPTION = "Stratum: probably written by a coding agent"


def apply_agent_label(gh: GitHub, number: int, policy: Policy, likely: bool, known: bool, current: list[str]) -> None:
    """`triage.agent_prs.label`: the label on a PR a coding agent likely
    wrote, and off one that no longer looks it. `known` is False when the
    PR's commits couldn't be read; a label already there then stays."""
    name = policy.triage.labels.agent_written
    carried = [label for label in current if label.lower() == name.lower()]
    if likely and not carried:
        gh.ensure_label(name, AGENT_COLOR, AGENT_DESCRIPTION)
        gh.add_labels(number, [name])
    elif not likely and known and carried:
        gh.remove_label(number, carried[0])


def apply_label(gh: GitHub, number: int, policy: Policy, key: str, current: list[str]) -> None:
    """Make the PR carry exactly one triage label. GitHub ignores the case of
    a label's name, and a PR shows the repo's spelling, not the policy's."""
    wanted = label_for(policy, key)
    others = {label_for(policy, other).lower() for other in KEYS} - {wanted.lower()}
    for name in current:
        if name.lower() in others:
            gh.remove_label(number, name)
    if wanted.lower() not in {name.lower() for name in current}:
        gh.ensure_label(wanted, COLORS[key], DESCRIPTIONS[key])
        gh.add_labels(number, [wanted])
