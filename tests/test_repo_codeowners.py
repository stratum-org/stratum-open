from stratum_open.repo import codeowners
from stratum_open.repo.graph import Importers, importers, related_note

# The examples from GitHub's documentation of CODEOWNERS.
GITHUB_EXAMPLE = """
# These owners will be the default owners for everything in the repo.
*       @global-owner1 @global-owner2
*.js    @js-owner #This is an inline comment.
*.go docs@example.com
/build/logs/ @doctocat
docs/*  docs@example.com
apps/ @octocat
/docs/ @doctocat
/scripts/ @doctocat @octocat
**/logs @octocat
/apps/ @octocat
/apps/github
"""


def owners(path, text=GITHUB_EXAMPLE, **kwargs):
    return codeowners.owners_for(codeowners.parse(text, **kwargs), path)


def test_the_last_matching_line_wins():
    assert owners("README.md") == ("@global-owner1", "@global-owner2")
    assert owners("src/app.js") == ("@js-owner",)  # the inline comment isn't an owner
    assert owners("cmd/main.go") == ("docs@example.com",)


def test_folders_anchors_and_globs_follow_github():
    assert owners("build/logs/today.txt") == ("@octocat",)  # **/logs comes later, so it wins
    assert owners("build/logs/old/today.txt", "/build/logs/ @doctocat\n") == ("@doctocat",)  # and its subfolders
    assert owners("docs/getting-started.md") == ("@doctocat",)  # /docs/ comes after docs/*
    only = "*       @default\ndocs/* @docs\n"
    assert owners("docs/getting-started.md", only) == ("@docs",)
    assert owners("docs/build-app/troubleshooting.md", only) == ("@default",)  # docs/* is only docs' own files
    root = "*  @default\n/* @root\n"
    assert owners("README.md", root) == ("@root",)
    assert owners("src/app.py", root) == owners("src/deep/app.py", root) == ("@default",)  # /* is only the root's own files
    assert owners("src/deep/app.py", "* @default\n/** @all\n") == owners("src/deep/app.py", "* @default\n**/* @all\n") == ("@all",)
    assert owners("deeply/nested/logs/a.txt") == ("@octocat",)  # **/logs
    assert owners("web/apps/a.ts", "apps/ @octocat\n") == ("@octocat",)  # apps/ anywhere
    assert owners("web/build/logs/a.txt", "/build/logs/ @doctocat\n") == ()  # anchored to the root
    assert owners("tools/apps", "apps/ @octocat\n") == ()  # a trailing slash is a folder, not a file
    assert owners("src/pkg/file.py", "* @default\nsrc/*/ @src\n") == ("@src",)  # every folder in src, and what's in it
    assert owners("src/file.py", "* @default\nsrc/*/ @src\n") == ("@default",)  # but not src's own files


def test_a_pattern_without_owners_takes_ownership_away():
    assert owners("apps/github/index.js") == ()
    assert owners("apps/web/index.js") == ("@octocat",)


def test_a_line_without_a_valid_owner_is_skipped_on_github():
    """GitHub's docs: a line with invalid syntax is skipped, and an owner such as `docs@` is a syntax error.
    GitLab's: a malformed owner is ignored, and an entry left with none is approved without anybody."""
    for line in ("/api/ backend-team", "/api/ docs@", "/api/ @"):
        assert owners("api/x.py", f"* @admin\n{line}\n") == ("@admin",), line
        assert owners("api/x.py", f"* @admin\n{line}\n", gitlab=True) == (), line
    mixed = "* @admin\n/api/ @acme/api backend-team docs@ docs@example.com\n"
    assert owners("api/x.py", mixed) == owners("api/x.py", mixed, gitlab=True) == ("@acme/api", "docs@example.com")


def test_a_review_reads_an_owner_that_isnt_one_as_its_forge_does(tmp_path):
    from fakes import FakeGitHub

    from stratum_open.policy import Policy
    from stratum_open.runner import Context, review_pull

    (tmp_path / "CODEOWNERS").write_text("* @admin\n/api/ backend-team\n")
    gh = FakeGitHub(diff="diff --git a/api/x.py b/api/x.py\n--- a/api/x.py\n+++ b/api/x.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    ctx = Context(gh=gh, policy=Policy(), model=None, bot="stratum[bot]", log=lambda line: None, checkout=str(tmp_path))
    assert "CODEOWNERS: `@admin` for `api/x.py`." in review_pull(ctx, 7).summary
    gh.platform = "GitLab"
    assert "CODEOWNERS" not in review_pull(ctx, 7).summary


def test_a_bare_name_covers_the_folder_of_that_name():
    assert owners("apps/x/y.py", "apps @team\n") == ("@team",)  # legacy matched nothing here


def test_a_file_whose_name_holds_a_newline_still_has_its_owner():
    text = "/docs/ @docs\n**/logs @ops\n/db/**/x.sql @dba\napps @web\n"
    assert [owners(path, text) for path in ("docs/a\nb.md", "a\nb/logs/x", "db/a\nb/x.sql", "apps/a\nb.ts")] == [
        ("@docs",), ("@ops",), ("@dba",), ("@web",)]


def test_github_reads_the_github_folder_first(tmp_path):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "CODEOWNERS").write_text("* @from-github-folder\n")
    (tmp_path / "CODEOWNERS").write_text("* @from-root\n")
    assert codeowners.read(str(tmp_path)) == "* @from-github-folder\n"
    assert codeowners.read(str(tmp_path / "nowhere")) is None


def test_the_note_names_owners_in_code_style():
    rules = codeowners.parse("* @acme/core\napi/ @acme/api\n/docs/\n")
    [note] = codeowners.owners_note(rules, ["api/users.py", "api/teams.py", "lib/x.py", "docs/a.md"])
    assert note == ("CODEOWNERS: `@acme/api` for `api/teams.py` and 1 more; `@acme/core` for `lib/x.py`. "
                    "No owner is listed for 1 of the changed files.")
    assert codeowners.owners_note(codeowners.parse("/docs/ @d\n"), ["src/x.py"]) == []


def test_the_note_counts_owner_groups_past_three_in_the_right_plural():
    rules = codeowners.parse("a/ @a\nb/ @b\nc/ @c\nd/ @d\n")
    [note] = codeowners.owners_note(rules, ["a/1", "b/1", "c/1", "d/1"])
    assert note.endswith("; 1 more owner group.")
    rules = codeowners.parse("a/ @a\nb/ @b\nc/ @c\nd/ @d\ne/ @e\n")
    [note] = codeowners.owners_note(rules, ["a/1", "b/1", "c/1", "d/1", "e/1"])
    assert note.endswith("; 2 more owner groups.")


def test_the_note_keeps_a_files_name_in_its_code_span():
    [note] = codeowners.owners_note(codeowners.parse("* @acme/core\n"), ["a` @mona `.md"])
    assert note == "CODEOWNERS: `@acme/core` for `a @mona .md`."


def test_each_changed_file_gets_who_imports_it_and_what_it_imports(tmp_path):
    for path, text in {
        "app/__init__.py": "",
        "app/db.py": "",
        "app/auth.py": "from app.db import connect\n",
        "app/routes.py": "from app.auth import login\n",
        "app/admin.py": "from app.auth import login\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    found = importers(str(tmp_path), ["app/auth.py"])["app/auth.py"]
    assert found.imports == ["app/db.py"]
    assert related_note(found) == "Imported by 2 files: `app/admin.py`, `app/routes.py`. It imports `app/db.py`."
    assert related_note(Importers(9, ["a.py"], [])) == "Imported by 9 files: `a.py` and others."
    assert related_note(Importers(0)) == ""


def test_the_runner_passes_owners_and_per_file_notes_and_keeps_a_renamed_hotspot(tmp_path):
    import json

    from fakes import FakeGitHub, FakeModel
    from test_repo_history import Repo, branches

    from stratum_open.policy import parse_policy
    from stratum_open.runner import Context, review_pull

    repo = Repo(tmp_path)
    repo.commit({"CODEOWNERS": "app/ @acme/app\n", "app/__init__.py": "", "app/util.py": "x = 1\n",
                 "app/auth.py": "from app.util import x\n" + branches(3), "app/routes.py": "from app.auth import f\n"}, day=1)
    repo.commit({"app/auth.py": "from app.util import x\n" + branches(6)}, day=2)
    repo.commit({"app/auth.py": "from app.util import x\n" + branches(9)}, day=3)
    diff = ("diff --git a/app/auth.py b/app/session.py\nsimilarity index 90%\nrename from app/auth.py\nrename to app/session.py\n"
            "--- a/app/auth.py\n+++ b/app/session.py\n@@ -1,2 +1,3 @@\n from app.util import x\n+y = x + 1\n def f(x):\n")
    gh = FakeGitHub(diff=diff)
    model = FakeModel(json.dumps({"risk_score": 30, "change_summary": "Adds y.", "findings": []}),
                      json.dumps({"summary": "Renames auth.", "matches_description": "yes", "findings": []}), "{}")
    review_pull(Context(gh=gh, policy=parse_policy("review:\n  profile: large\n  parallel_calls: 1\n  lens_files: 0\n"), model=model,
                        bot="stratum[bot]", log=lambda line: None, checkout=repo.path, history_ref="HEAD"), 7)
    file_prompt, chunk_prompt = model.prompts[0][1], model.prompts[1][0]
    assert "File to review: app/session.py." in file_prompt
    assert "- Imported by 1 file: `app/routes.py`. It imports `app/util.py`." in file_prompt  # under its new name
    assert "review them strictly: app/session.py" in chunk_prompt  # still a hotspot after the rename
    assert "CODEOWNERS: `@acme/app` for `app/session.py`." in gh.issue_comments_[7][0]["body"]
