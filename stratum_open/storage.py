"""What the GitHub App keeps between runs, in one SQLite file.

The Action and the CLI keep nothing and get `NullStorage`. The App keeps what
DATA.md promises and no more: findings and summaries, but never code, diffs,
suggested replacements or prompts (except the opt-in prompt log); a job log
that lasts 14 days; and 👍/👎 feedback and mutes that last until a maintainer
deletes them, with when an unmute or a deletion last reset the votes. Every
column is listed on that page, and tests/test_data_page.py fails when one
isn't.

Repos are stored as lower-case `owner/name`, logins in lower case, and times as
UTC ISO strings, which sort in time order.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator, Protocol

from stratum_open.findings import Finding
from stratum_open.util import redact

SCHEMA_VERSION = 2  # kept in `PRAGMA user_version`, so it needs no table; 2 added vote_resets
TABLES = ("reviews", "findings", "jobs", "votes", "mutes", "vote_resets")
FINDING_FIELDS = ("fingerprint", "rule", "severity", "category", "path", "line_start", "line_end", "title", "detail")
# A rule is muted by at least MUTE_MIN_VOTES votes of which at least MUTE_DOWN_RATE are 👎. The App counts the
# votes it stored; the Action, with `review.learn_from_history`, the ones on the repo's latest comments.
MUTE_MIN_VOTES = 5
MUTE_DOWN_RATE = 0.6

# IF NOT EXISTS makes this safe to rerun after a crash, or by two processes
# opening a new file at once.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    risk INTEGER NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_by_pr ON reviews (repo, pr);
CREATE INDEX IF NOT EXISTS reviews_by_age ON reviews (created_at);

CREATE TABLE IF NOT EXISTS findings (
    review_id INTEGER NOT NULL REFERENCES reviews (id),
    fingerprint TEXT NOT NULL,
    rule TEXT NOT NULL,
    severity TEXT NOT NULL,
    category TEXT NOT NULL,
    path TEXT NOT NULL,
    line_start INTEGER,
    line_end INTEGER,
    title TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_by_review ON findings (review_id);

CREATE TABLE IF NOT EXISTS jobs (
    repo TEXT NOT NULL,
    pr INTEGER,
    event TEXT NOT NULL,
    outcome TEXT NOT NULL,
    error TEXT NOT NULL,
    prompt_log TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_by_age ON jobs (created_at);

CREATE TABLE IF NOT EXISTS votes (
    repo TEXT NOT NULL,
    comment_id INTEGER NOT NULL,
    voter TEXT NOT NULL,
    rule TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    vote INTEGER NOT NULL CHECK (vote IN (-1, 1)),
    voted_at TEXT NOT NULL,
    PRIMARY KEY (repo, comment_id, voter)
);

CREATE TABLE IF NOT EXISTS mutes (
    repo TEXT NOT NULL,
    rule TEXT NOT NULL,
    muted_by TEXT NOT NULL,
    muted_at TEXT NOT NULL,
    PRIMARY KEY (repo, rule)
);

-- When a rule's votes were last reset, by an unmute or a deletion of the
-- votes, so 👍/👎 still on GitHub from before then aren't stored again. An
-- empty rule is every rule in the repo, and an empty repo every repo.
CREATE TABLE IF NOT EXISTS vote_resets (
    repo TEXT NOT NULL,
    rule TEXT NOT NULL,
    reset_at TEXT NOT NULL,
    PRIMARY KEY (repo, rule)
);
"""

# Credentials must never reach the database, even quoted inside an error
# message or a finding about a diff: every text column goes through
# `util.redact`, which replaces them rather than rejecting the row.


class Storage(Protocol):
    def record_review(self, repo: str, pr: int, head_sha: str, risk: int, summary: str, findings: list[Finding]) -> None:
        """Keeps the summary and each finding's listed fields, never its
        suggestion or replacement code."""

    def record_job(self, repo: str, pr: int | None, event: str, outcome: str, error: str = "", prompt_log: str | None = None) -> None:
        """Pass `prompt_log` only when the policy sets `review.log_prompts`."""

    def record_vote(self, repo: str, rule: str, fingerprint: str, comment_id: int, voter: str, vote: int) -> None:
        """One vote per voter per comment: +1 or -1 replaces theirs, 0 removes it."""

    def replace_votes(self, repo: str, rule: str, fingerprint: str, comment_id: int, votes: dict[str, int], *,
                      unsure: dict[str, int] | None = None) -> None:
        """A comment's votes become `votes` (voter -> +1 or -1), so a vote
        taken back is gone. `unsure`: the current votes of voters whose
        write access couldn't be checked; a stored vote of theirs becomes
        that one, and none is added."""

    def rule_votes(self, repo: str) -> dict[str, tuple[int, int]]:
        """rule -> (👍, 👎)."""

    def vote_resets(self, repo: str) -> dict[str, str]:
        """rule -> when its votes were last reset, by `unmute` or
        `delete_feedback`, with "" for every rule. A 👍 or 👎 made on GitHub
        at or before then doesn't count."""

    def muted_rules(self, repo: str, *, min_votes: int = MUTE_MIN_VOTES, down_rate: float = MUTE_DOWN_RATE) -> set[str]:
        """Rules muted by hand, or by at least `min_votes` votes of which at
        least `down_rate` are 👎."""

    def mute(self, repo: str, rule: str, by: str) -> None: ...

    def unmute(self, repo: str, rule: str) -> None:
        """Also clears the rule's votes and resets them, so the 👍/👎 that
        muted it don't count when they're read again; otherwise a rule muted
        by votes would stay muted."""

    def latest_findings(self, repo: str, pr: int) -> list[dict]:
        """The newest review's findings for a PR, with the FINDING_FIELDS keys."""

    def purge(self, *, findings_days: int | None = 180, jobs_days: int = 14, now: datetime | None = None, repo: str | None = None) -> dict[str, int]:
        """Deletes reviews (with their findings) and job-log rows past their
        windows, in one repo or all of them; never votes or mutes. Returns rows
        deleted per table. `findings_days=None` leaves the reviews."""

    def delete_pr(self, repo: str, pr: int) -> int:
        """A PR's reviews, findings and job-log rows; its feedback stays."""

    def delete_feedback(self, repo: str | None = None) -> int:
        """Votes and mutes, in every repo when `repo` is None. Resets the
        votes too, so they aren't read back from GitHub; the count is of
        rows deleted."""

    def delete_repo(self, repo: str, *, reset_votes: bool = False) -> int:
        """Every row for the repo, for an uninstall. With `reset_votes`
        (`data delete --repo R --all`), one vote_resets row for every rule in
        the repo is left in their place, so the 👍/👎 still on GitHub aren't
        stored again by the next push; an uninstall leaves no row. The count
        is of rows deleted."""

    def repos(self) -> list[str]:
        """Every repo with a row, in lower case."""

    def rename_repo(self, old: str, new: str) -> None:
        """Moves a repo's rows to its new name. A vote, a mute or a reset the
        new name has already stays as it is there, and the old name's is
        left for `delete_repo`."""

    def export(self, repo: str) -> dict[str, list[dict]]:
        """Every row held for a repo, table by table."""


class NullStorage:
    """For the Action and the CLI, which keep nothing between runs."""

    def record_review(self, repo: str, pr: int, head_sha: str, risk: int, summary: str, findings: list[Finding]) -> None:
        pass

    def record_job(self, repo: str, pr: int | None, event: str, outcome: str, error: str = "", prompt_log: str | None = None) -> None:
        pass

    def record_vote(self, repo: str, rule: str, fingerprint: str, comment_id: int, voter: str, vote: int) -> None:
        pass

    def replace_votes(self, repo: str, rule: str, fingerprint: str, comment_id: int, votes: dict[str, int], *,
                      unsure: dict[str, int] | None = None) -> None:
        pass

    def rule_votes(self, repo: str) -> dict[str, tuple[int, int]]:
        return {}

    def vote_resets(self, repo: str) -> dict[str, str]:
        return {}

    def muted_rules(self, repo: str, *, min_votes: int = MUTE_MIN_VOTES, down_rate: float = MUTE_DOWN_RATE) -> set[str]:
        return set()

    def mute(self, repo: str, rule: str, by: str) -> None:
        pass

    def unmute(self, repo: str, rule: str) -> None:
        pass

    def latest_findings(self, repo: str, pr: int) -> list[dict]:
        return []

    def purge(self, *, findings_days: int | None = 180, jobs_days: int = 14, now: datetime | None = None, repo: str | None = None) -> dict[str, int]:
        return {"reviews": 0, "findings": 0, "jobs": 0}

    def delete_pr(self, repo: str, pr: int) -> int:
        return 0

    def delete_feedback(self, repo: str | None = None) -> int:
        return 0

    def delete_repo(self, repo: str, *, reset_votes: bool = False) -> int:
        return 0

    def repos(self) -> list[str]:
        return []

    def rename_repo(self, old: str, new: str) -> None:
        pass

    def export(self, repo: str) -> dict[str, list[dict]]:
        return {table: [] for table in TABLES}


# Plain SQL, one statement per table: nothing is ever built into a query string.
_DELETE_REPO = (
    "DELETE FROM reviews WHERE repo = ?",
    "DELETE FROM jobs WHERE repo = ?",
    "DELETE FROM votes WHERE repo = ?",
    "DELETE FROM mutes WHERE repo = ?",
    "DELETE FROM vote_resets WHERE repo = ?",
)
_RENAME_REPO = (
    "UPDATE reviews SET repo = ? WHERE repo = ?",
    "UPDATE jobs SET repo = ? WHERE repo = ?",
    "UPDATE OR IGNORE votes SET repo = ? WHERE repo = ?",
    "UPDATE OR IGNORE mutes SET repo = ? WHERE repo = ?",
    "UPDATE OR IGNORE vote_resets SET repo = ? WHERE repo = ?",
)
_EXPORT = {
    "reviews": "SELECT * FROM reviews WHERE repo = ? ORDER BY rowid",
    "jobs": "SELECT * FROM jobs WHERE repo = ? ORDER BY rowid",
    "votes": "SELECT * FROM votes WHERE repo = ? ORDER BY rowid",
    "mutes": "SELECT * FROM mutes WHERE repo = ? ORDER BY rowid",
    "vote_resets": "SELECT * FROM vote_resets WHERE repo = ? ORDER BY rowid",
}


class SQLiteStorage:
    """One connection shared by the server's threads behind a lock. WAL lets
    a second process, such as `stratum-open data delete`, work while it runs."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self._db.close()
            raise RuntimeError(f"{path} has schema version {version}; this release reads up to {SCHEMA_VERSION}.")
        if version < SCHEMA_VERSION:
            self._db.executescript(f"BEGIN IMMEDIATE;{_SCHEMA}PRAGMA user_version = {SCHEMA_VERSION};COMMIT;")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """One transaction, committed on success and rolled back on error."""
        with self._lock, self._db:
            yield self._db

    def record_review(self, repo: str, pr: int, head_sha: str, risk: int, summary: str, findings: list[Finding]) -> None:
        with self._tx() as db:
            review_id = db.execute(
                "INSERT INTO reviews (repo, pr, head_sha, risk, summary, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (_repo(repo), pr, head_sha, risk, _clean(summary), _stamp()),
            ).lastrowid
            db.executemany(
                "INSERT INTO findings (review_id, fingerprint, rule, severity, category, path, line_start, line_end, title, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (review_id, f.fingerprint, f.rule, f.severity, f.category, _clean(f.path), f.line_start, f.line_end, _clean(f.title), _clean(f.detail))
                    for f in findings
                ],
            )

    def record_job(self, repo: str, pr: int | None, event: str, outcome: str, error: str = "", prompt_log: str | None = None) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO jobs (repo, pr, event, outcome, error, prompt_log, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_repo(repo), pr, event, outcome, _clean(error), None if prompt_log is None else _clean(prompt_log), _stamp()),
            )

    def record_vote(self, repo: str, rule: str, fingerprint: str, comment_id: int, voter: str, vote: int) -> None:
        if vote not in (-1, 0, 1):
            raise ValueError(f"vote must be 1, -1 or 0, not {vote!r}")
        key = (_repo(repo), comment_id, voter.strip().lower())
        with self._tx() as db:
            if vote == 0:
                db.execute("DELETE FROM votes WHERE repo = ? AND comment_id = ? AND voter = ?", key)
            else:
                db.execute(
                    "INSERT OR REPLACE INTO votes (repo, comment_id, voter, rule, fingerprint, vote, voted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (*key, rule, fingerprint, vote, _stamp()),
                )

    def replace_votes(self, repo: str, rule: str, fingerprint: str, comment_id: int, votes: dict[str, int], *,
                      unsure: dict[str, int] | None = None) -> None:
        if bad := [vote for vote in [*votes.values(), *(unsure or {}).values()] if vote not in (-1, 1)]:
            raise ValueError(f"vote must be 1 or -1, not {bad[0]!r}")
        votes = {voter.strip().lower(): vote for voter, vote in votes.items()}
        unsure = {voter.strip().lower(): vote for voter, vote in (unsure or {}).items() if voter.strip().lower() not in votes}
        left = set(unsure) | set(votes)
        with self._tx() as db:
            stored = db.execute("SELECT voter FROM votes WHERE repo = ? AND comment_id = ?", (_repo(repo), comment_id)).fetchall()
            db.executemany(
                "DELETE FROM votes WHERE repo = ? AND comment_id = ? AND voter = ?",
                [(_repo(repo), comment_id, row["voter"]) for row in stored if row["voter"] not in left],
            )
            for voter, vote in votes.items():
                key = (_repo(repo), comment_id, voter)
                # A vote that's the same as before keeps when it was cast.
                db.execute(
                    "INSERT INTO votes (repo, comment_id, voter, rule, fingerprint, vote, voted_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (repo, comment_id, voter) DO UPDATE SET rule = excluded.rule, fingerprint = excluded.fingerprint,"
                    " vote = excluded.vote, voted_at = excluded.voted_at WHERE vote != excluded.vote",
                    (*key, rule, fingerprint, vote, _stamp()),
                )
            db.executemany(
                "UPDATE votes SET vote = ?, voted_at = ? WHERE repo = ? AND comment_id = ? AND voter = ? AND vote != ?",
                [(vote, _stamp(), _repo(repo), comment_id, voter, vote) for voter, vote in unsure.items()],
            )

    def rule_votes(self, repo: str) -> dict[str, tuple[int, int]]:
        with self._tx() as db:
            rows = db.execute("SELECT rule, SUM(vote > 0), SUM(vote < 0) FROM votes WHERE repo = ? GROUP BY rule", (_repo(repo),)).fetchall()
        return {rule: (up, down) for rule, up, down in rows}

    def vote_resets(self, repo: str) -> dict[str, str]:
        with self._tx() as db:
            rows = db.execute("SELECT rule, MAX(reset_at) FROM vote_resets WHERE repo IN (?, '') GROUP BY rule", (_repo(repo),)).fetchall()
        return {rule: reset_at for rule, reset_at in rows}

    def muted_rules(self, repo: str, *, min_votes: int = MUTE_MIN_VOTES, down_rate: float = MUTE_DOWN_RATE) -> set[str]:
        by_votes = muted_by_votes(self.rule_votes(repo), min_votes=min_votes, down_rate=down_rate)
        with self._tx() as db:
            by_hand = {row["rule"] for row in db.execute("SELECT rule FROM mutes WHERE repo = ?", (_repo(repo),))}
        return by_hand | by_votes

    def mute(self, repo: str, rule: str, by: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO mutes (repo, rule, muted_by, muted_at) VALUES (?, ?, ?, ?)",
                (_repo(repo), rule, by.strip().lower(), _stamp()),
            )

    def unmute(self, repo: str, rule: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM mutes WHERE repo = ? AND rule = ?", (_repo(repo), rule))
            db.execute("DELETE FROM votes WHERE repo = ? AND rule = ?", (_repo(repo), rule))
            # The reactions are still on GitHub, and the next push would store them again.
            db.execute("INSERT OR REPLACE INTO vote_resets (repo, rule, reset_at) VALUES (?, ?, ?)", (_repo(repo), rule, _stamp()))

    def latest_findings(self, repo: str, pr: int) -> list[dict]:
        with self._tx() as db:
            rows = db.execute(
                "SELECT fingerprint, rule, severity, category, path, line_start, line_end, title, detail FROM findings"
                " WHERE review_id = (SELECT id FROM reviews WHERE repo = ? AND pr = ? ORDER BY id DESC LIMIT 1) ORDER BY rowid",
                (_repo(repo), pr),
            ).fetchall()
        return [dict(row) for row in rows]

    def purge(self, *, findings_days: int | None = 180, jobs_days: int = 14, now: datetime | None = None, repo: str | None = None) -> dict[str, int]:
        now = now or datetime.now(timezone.utc)
        # None keeps every review: no time is before "".
        reviews_before = _stamp(now - timedelta(days=findings_days)) if findings_days is not None else ""
        jobs_before = _stamp(now - timedelta(days=jobs_days))
        scope = _repo(repo) if repo else None  # None: every repo
        with self._tx() as db:
            findings = db.execute(
                "DELETE FROM findings WHERE review_id IN"
                " (SELECT id FROM reviews WHERE created_at < ? AND (? IS NULL OR repo = ?))", (reviews_before, scope, scope),
            ).rowcount
            reviews = db.execute("DELETE FROM reviews WHERE created_at < ? AND (? IS NULL OR repo = ?)", (reviews_before, scope, scope)).rowcount
            jobs = db.execute("DELETE FROM jobs WHERE created_at < ? AND (? IS NULL OR repo = ?)", (jobs_before, scope, scope)).rowcount
        return {"reviews": reviews, "findings": findings, "jobs": jobs}

    def delete_pr(self, repo: str, pr: int) -> int:
        key = (_repo(repo), pr)
        with self._tx() as db:
            return (
                db.execute("DELETE FROM findings WHERE review_id IN (SELECT id FROM reviews WHERE repo = ? AND pr = ?)", key).rowcount
                + db.execute("DELETE FROM reviews WHERE repo = ? AND pr = ?", key).rowcount
                + db.execute("DELETE FROM jobs WHERE repo = ? AND pr = ?", key).rowcount
            )

    def delete_feedback(self, repo: str | None = None) -> int:
        scope = (_repo(repo) if repo else None,) * 2  # None: every repo
        with self._tx() as db:
            deleted = (
                db.execute("DELETE FROM votes WHERE ? IS NULL OR repo = ?", scope).rowcount
                + db.execute("DELETE FROM mutes WHERE ? IS NULL OR repo = ?", scope).rowcount
            )
            # As for an unmute: the reactions are still on GitHub. An empty repo and rule stand for every one.
            db.execute("INSERT OR REPLACE INTO vote_resets (repo, rule, reset_at) VALUES (?, '', ?)", (scope[0] or "", _stamp()))
        return deleted

    def delete_repo(self, repo: str, *, reset_votes: bool = False) -> int:
        key = (_repo(repo),)
        with self._tx() as db:
            deleted = db.execute("DELETE FROM findings WHERE review_id IN (SELECT id FROM reviews WHERE repo = ?)", key).rowcount
            for statement in _DELETE_REPO:
                deleted += db.execute(statement, key).rowcount
            if reset_votes:
                # As for delete_feedback: the reactions are still on GitHub. Not on an uninstall,
                # which must leave nothing; a reinstall reads them again.
                db.execute("INSERT INTO vote_resets (repo, rule, reset_at) VALUES (?, '', ?)", (key[0], _stamp()))
        return deleted

    def repos(self) -> list[str]:
        with self._tx() as db:  # an empty repo in vote_resets stands for every one
            rows = db.execute("SELECT repo FROM reviews UNION SELECT repo FROM jobs UNION SELECT repo FROM votes UNION SELECT repo FROM mutes"
                              " UNION SELECT repo FROM vote_resets WHERE repo != ''").fetchall()
        return [row["repo"] for row in rows]

    def rename_repo(self, old: str, new: str) -> None:
        with self._tx() as db:
            for statement in _RENAME_REPO:
                db.execute(statement, (_repo(new), _repo(old)))

    def export(self, repo: str) -> dict[str, list[dict]]:
        """`SELECT *`, so a column added later is exported without a change here."""
        key = (_repo(repo),)
        with self._tx() as db:
            out = {table: [dict(row) for row in db.execute(statement, key)] for table, statement in _EXPORT.items()}
            out["findings"] = [
                dict(row) for row in db.execute(
                    "SELECT findings.* FROM findings JOIN reviews ON reviews.id = findings.review_id"
                    " WHERE reviews.repo = ? ORDER BY findings.rowid",
                    key,
                )
            ]
        return {table: out[table] for table in TABLES}


def muted_by_votes(votes: dict[str, tuple[int, int]], *, min_votes: int = MUTE_MIN_VOTES, down_rate: float = MUTE_DOWN_RATE) -> set[str]:
    """The rules muted by their votes: rule -> (👍, 👎)."""
    return {rule for rule, (up, down) in votes.items() if up + down >= min_votes and down / (up + down) >= down_rate}


def _repo(repo: str) -> str:
    return repo.strip().lower()


_clean = redact  # every text column goes through it before it's written


def _stamp(moment: datetime | None = None) -> str:
    """UTC, to the second; a naive datetime is taken to be UTC already."""
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
