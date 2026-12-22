import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from stratum_open.repo.history import recent_commits
from stratum_open.track_record import author_identity, build_records

NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
START = NOW - timedelta(days=100)
MAINTAINER = "maint@example.com"
ALICE = "123+Alice@users.noreply.github.com"
BOB = "bob@example.com"


class Repo:
    def __init__(self, path):
        self.path = str(path)
        empty = path / "empty-gitconfig"
        empty.write_text("")
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1"}
        self.git("init", "-q", "-b", "main")
        self.commit("initial", day=0)

    def git(self, *args, email=MAINTAINER, day=0):
        stamp = (START + timedelta(days=day)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        env = {
            **self.env,
            "GIT_AUTHOR_NAME": email.split("@")[0], "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_NAME": "maint", "GIT_COMMITTER_EMAIL": MAINTAINER, "GIT_COMMITTER_DATE": stamp,
        }
        return subprocess.run(["git", "-C", self.path, *args], env=env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, *, email=MAINTAINER, day):
        self.git("commit", "-q", "--allow-empty", "-m", message, email=email, day=day)
        return self.git("rev-parse", "HEAD")

    def squash(self, number, title, *, email, day, body=""):
        return self.commit(f"{title} (#{number})" + (f"\n\n{body}" if body else ""), email=email, day=day)

    def merge(self, number, title, branch, commits, *, day, base="main", body="", subject=""):
        """`commits` is a list of (email, message) on a new branch from `base`."""
        self.git("checkout", "-q", "-b", branch, base)
        for offset, (email, message) in enumerate(commits):
            self.commit(message, email=email, day=day - 1 + offset * 0.01)
        self.git("checkout", "-q", "main")
        message = (subject or f"Merge pull request #{number} from someone/{branch}\n\n{title}") + (f"\n\n{body}" if body else "")
        self.git("merge", "-q", "--no-ff", branch, "-m", message, day=day)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def records(repo, **kwargs):
    return build_records(repo.path, now=NOW, **kwargs)


def test_author_identity_prefers_the_github_login():
    assert author_identity("123+Alice@users.noreply.github.com") == "alice"
    assert author_identity("alice@users.noreply.github.com") == "alice"
    assert author_identity("49699333+dependabot[bot]@users.noreply.github.com") == "dependabot[bot]"
    assert author_identity(" Bob@Example.com ") == "bob@example.com"
    assert author_identity("Alice") == "alice"


def test_reverted_squash_merge_counts_against_its_author(repo):
    sha = repo.squash(12, "Add login", email=ALICE, day=10)
    repo.squash(13, 'Revert "Add login"', email=BOB, day=12, body=f"This reverts commit {sha}.")

    alice = records(repo)["alice"]
    assert [pr.number for pr in alice.merged] == [12]
    assert [(s.pr.number, s.kind) for s in alice.strikes] == [(12, "revert")]
    assert alice.summary() == "1 merged PR(s), 1 later reverted or fixed"
    assert records(repo)["bob@example.com"].strikes == []


def test_merge_commit_pr_belongs_to_whoever_wrote_it_not_the_merger(repo):
    repo.merge(20, "Add cache", "cache", [(BOB, "cache"), (BOB, "tests"), (MAINTAINER, "nit")], day=10)

    result = records(repo)
    assert [pr.title for pr in result["bob@example.com"].merged] == ["Add cache"]
    assert MAINTAINER not in result


@pytest.mark.parametrize("nit_day", [19.5, 89])  # the maintainer's last commit, older than the window too or in it
def test_a_pr_merged_long_after_it_was_written_belongs_to_its_author(repo, nit_day):
    repo.squash(12, "Too old to count", email=ALICE, day=15)
    repo.git("checkout", "-q", "-b", "cache")
    for day, email in ((18, BOB), (19, BOB), (nit_day, MAINTAINER)):
        repo.commit("cache", email=email, day=day)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "cache", "-m", "Merge pull request #20 from someone/cache\n\nAdd cache", day=90)
    sha = repo.git("rev-parse", "HEAD")
    repo.squash(21, "Undo", email=ALICE, day=92, body=f"This reverts commit {sha}.")

    result = records(repo, window_days=30)
    assert {author: record.summary() for author, record in result.items()} == {
        "bob@example.com": "1 merged PR(s), 1 later reverted or fixed", "alice": "1 merged PR(s), 0 later reverted or fixed"}


def test_a_pr_a_shallow_clone_cuts_short_is_credited_to_nobody(repo, tmp_path):
    """The App clones with --shallow-since: here Bob's commits are cut off, and only the maintainer's last one is there."""
    repo.squash(19, "Other", email=ALICE, day=80)
    repo.git("checkout", "-q", "-b", "cache", "main~1")
    for day, email in ((18, BOB), (19, BOB), (89, MAINTAINER)):
        repo.commit("cache", email=email, day=day)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "cache", "-m", "Merge pull request #20 from someone/cache\n\nAdd cache", day=90)
    sha = repo.git("rev-parse", "HEAD")
    repo.squash(21, "Undo", email=ALICE, day=92, body=f"This reverts commit {sha}.")
    since = (START + timedelta(days=69)).strftime("%Y-%m-%d")
    repo.git("clone", "-q", f"--shallow-since={since}", f"file://{repo.path}", str(tmp_path / "clone"))

    result = build_records(str(tmp_path / "clone"), now=NOW, window_days=30)
    assert {author: record.summary() for author, record in result.items()} == {"alice": "1 merged PR(s), 0 later reverted or fixed"}


def test_a_merge_commit_titled_like_the_pr_counts_as_its_merge(repo):
    """As in pallets/flask and rust-lang/cargo, whose merge commits read "Add cache (#20)"."""
    sha = repo.merge(20, "", "cache", [(BOB, "cache")], day=10, subject="Add cache (#20)")
    repo.merge(21, "", "undo", [(ALICE, f"Revert\n\nThis reverts commit {sha}, reversing\nchanges made to abc1234.")],
               day=11, subject='Revert "Add cache (#20)" (#21)')

    result = records(repo)
    assert [(pr.number, pr.title) for pr in result["bob@example.com"].merged] == [(20, "Add cache")]
    assert [(s.pr.number, s.kind) for s in result["bob@example.com"].strikes] == [(20, "revert")]
    assert [pr.number for pr in result["alice"].merged] == [21] and MAINTAINER not in result


def test_github_revert_pr_is_counted_once(repo):
    merge_sha = repo.merge(20, "Add cache", "cache", [(BOB, "cache")], day=10)
    repo.merge(
        21, 'Revert "Add cache"', "revert-20-cache",
        [(ALICE, f'Revert "Merge pull request #20"\n\nThis reverts commit {merge_sha}, reversing\nchanges made to abc1234.')],
        day=11, body="Reverts someone/repo#20",
    )

    bob = records(repo)["bob@example.com"]
    assert [(s.pr.number, s.kind) for s in bob.strikes] == [(20, "revert")]


def test_follow_up_fix_within_the_window_counts(repo):
    repo.squash(30, "Parse dates", email=ALICE, day=10)
    repo.squash(31, "Fix timezone bug from #30", email=BOB, day=20)

    assert [(s.pr.number, s.kind) for s in records(repo)["alice"].strikes] == [(30, "follow-up")]


@pytest.mark.parametrize(
    "subject, day",
    [
        ("Fix timezone bug from #30", 25),  # 15 days later: outside the 14-day window
        ("Improve docs for #30", 12),  # no fix word
        ("Fix the prefix#30 thing", 12),  # not a reference
        ("Hotfix for #30", 12),  # "hotfix" isn't one of the words
    ],
)
def test_what_isnt_a_follow_up(repo, subject, day):
    repo.squash(30, "Parse dates", email=ALICE, day=10)
    repo.squash(31, subject, email=BOB, day=day)

    assert records(repo)["alice"].strikes == []


def test_a_pr_never_counts_against_itself(repo):
    repo.squash(40, "Fix crash in #40 follow-up", email=ALICE, day=10)

    assert records(repo)["alice"].strikes == []


def test_follow_up_window_is_configurable(repo):
    repo.squash(30, "Parse dates", email=ALICE, day=10)
    repo.squash(31, "Fix timezone bug from #30", email=BOB, day=25)

    assert len(records(repo, followup_days=30)["alice"].strikes) == 1


def test_ignore_trailer_on_the_landing_commit_covers_the_whole_pr(repo):
    sha = repo.squash(12, "Add login", email=ALICE, day=10)
    repo.merge(
        13, 'Revert "Add login"', "revert-12-login", [(BOB, f"Revert\n\nThis reverts commit {sha}.")],
        day=12, body="Unrelated outage, not a bug in #12.\n\nStratum-Record: ignore",
    )

    assert records(repo)["alice"].strikes == []


def test_ignore_trailer_on_one_commit(repo):
    sha = repo.squash(12, "Add login", email=ALICE, day=10)
    repo.squash(13, 'Revert "Add login"', email=BOB, day=12, body=f"This reverts commit {sha}.\n\nStratum-Record: ignore")

    assert records(repo)["alice"].strikes == []


def test_excluded_authors_have_no_record(repo):
    repo.squash(12, "Add login", email=ALICE, day=10)
    repo.squash(13, "Add cache", email=BOB, day=11)

    assert set(records(repo, exclude=["Alice", "bob@example.com"])) == set()
    assert set(records(repo, exclude=["123+alice@users.noreply.github.com"])) == {"bob@example.com"}


def test_prs_outside_the_window_are_left_out(repo):
    sha = repo.squash(12, "Add login", email=ALICE, day=10)
    repo.squash(13, "Add cache", email=BOB, day=90)
    repo.squash(14, 'Revert "Add login"', email=BOB, day=95, body=f"This reverts commit {sha}.")

    result = records(repo, window_days=30)
    assert "alice" not in result
    assert [pr.number for pr in result["bob@example.com"].merged] == [13, 14]


@pytest.mark.parametrize("window_days", [20000, 36500])
def test_a_window_back_past_1973_still_reads_the_history(repo, window_days):
    repo.squash(12, "Add login", email=ALICE, day=10)
    assert [pr.number for pr in records(repo, window_days=window_days)["alice"].merged] == [12]


def test_no_commit_message_or_date_breaks_the_read(repo):
    repo.squash(12, "Tidy \x1e the \x1f docs", email=BOB, day=10, body="One\x1e\x1ftwo")
    repo.git("checkout", "-q", "-b", "far")
    repo.git("commit", "-q", "--allow-empty", "-m", "far")
    far = {**repo.env, "GIT_AUTHOR_NAME": "alice", "GIT_AUTHOR_EMAIL": ALICE, "GIT_COMMITTER_NAME": "alice", "GIT_COMMITTER_EMAIL": ALICE,
           "GIT_COMMITTER_DATE": "@999999999999 +0000"}
    subprocess.run(["git", "-C", repo.path, "commit", "-q", "--amend", "--allow-empty", "--reset-author", "-m", "In the year 33658"], env=far, check=True)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "far", "-m", "Merge pull request #13 from someone/far\n\nFar", day=11)

    result = records(repo)
    assert [(pr.number, pr.title) for pr in result["bob@example.com"].merged] == [(12, "Tidy \x1e the \x1f docs")]
    assert [pr.number for pr in result["alice"].merged] == [13]


def test_signatures_shown_in_the_log_change_nothing(repo):
    repo.squash(12, "Add login", email=BOB, day=10)
    signature = "gpgsig -----BEGIN SSH SIGNATURE-----\n U1NIU0lH\n -----END SSH SIGNATURE-----"
    commit = repo.git("cat-file", "commit", "HEAD").replace("\n\n", f"\n{signature}\n\n", 1)
    sha = subprocess.run(["git", "-C", repo.path, "hash-object", "-t", "commit", "-w", "--stdin"], input=commit + "\n",
                         env=repo.env, check=True, capture_output=True, text=True).stdout.strip()
    repo.git("reset", "-q", "--hard", sha)
    repo.git("config", "log.showSignature", "true")
    assert "signature" in repo.git("log", "-1", "--format=%s")  # git's own answer has a line more

    assert [pr.number for pr in records(repo)["bob@example.com"].merged] == [12]
    assert [commit.author for commit in recent_commits(repo.path, now=NOW)] == ["bob@example.com"]


def test_stacked_pr_is_credited_only_with_its_own_commits(repo):
    repo.merge(50, "Base", "base", [(ALICE, "a1"), (ALICE, "a2")], day=10)
    repo.git("checkout", "-q", "-b", "stacked", "base")
    repo.commit("b1", email=BOB, day=10.5)
    repo.git("checkout", "-q", "main")
    repo.git("merge", "-q", "--no-ff", "stacked", "-m", "Merge pull request #51 from someone/stacked\n\nStacked", day=11)

    result = records(repo)
    assert [pr.number for pr in result["alice"].merged] == [50]
    assert [pr.number for pr in result["bob@example.com"].merged] == [51]


def test_rebase_merged_commits_are_not_counted_as_prs(repo):
    repo.commit("Add login", email=ALICE, day=10)

    assert records(repo) == {}


def test_the_cli_reads_the_track_record_settings_from_the_policy_at_ref(repo, monkeypatch, capsys):
    from functools import partial

    from stratum_open import cli

    monkeypatch.setattr(cli, "build_records", partial(build_records, now=NOW))
    policy = os.path.join(repo.path, ".stratum", "policy.yml")
    os.makedirs(os.path.dirname(policy))

    def set_policy(text, day):
        with open(policy, "w", encoding="utf-8") as f:
            f.write(text)
        repo.git("add", ".stratum")
        repo.commit("Set the policy", day=day)

    def record(login):
        assert cli.main(["record", login, "--repo", repo.path]) == 0
        return capsys.readouterr().out

    set_policy("track_record:\n  window_days: 30\n  exclude: [Alice]\n", day=1)
    sha = repo.squash(12, "Add login", email=ALICE, day=50)  # 50 days before NOW: outside the 30-day window
    repo.squash(13, 'Revert "Add login"', email=BOB, day=55, body=f"This reverts commit {sha}.")
    repo.squash(14, "Add cache", email=ALICE, day=90)

    assert record("Alice") == "No record is built for Alice: the project's policy excludes that login.\n"
    assert record(BOB).startswith(f"No merged PRs by {BOB} in the last 30 days of HEAD.")

    set_policy("track_record:\n  window_days: 60\n", day=91)
    assert record(BOB).startswith(f"{BOB}: 1 merged PR(s)")
    assert "#12 Add login: reverted" in record(ALICE)

    set_policy("track_record:\n  enabled: false\n", day=92)
    assert record(BOB) == "Track records are turned off in this project's policy.\n"


def test_record_cli_errors_on_invalid_repo_or_ref(repo, tmp_path, capsys):
    from stratum_open import cli

    missing_repo = str(tmp_path / "does-not-exist")
    with pytest.raises(SystemExit) as exc:
        cli.main(["record", "alice", "--repo", missing_repo])
    assert exc.value.code != 0
    assert missing_repo in str(exc.value)

    repo.commit("Initial commit", day=1)
    with pytest.raises(SystemExit) as exc:
        cli.main(["record", "alice", "--repo", repo.path, "--ref", "no-such-branch"])
    assert exc.value.code != 0
    assert "no-such-branch" in str(exc.value)

    assert cli.main(["record", "alice", "--repo", repo.path, "--ref", "HEAD"]) == 0
    assert "No merged PRs by alice" in capsys.readouterr().out
