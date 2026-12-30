import time

import pytest

from stratum_open.diff import approx_tokens, pack, parse_diff, render
from stratum_open.findings import Finding, anchor_to_diff, assign_fingerprints, dedupe, placeable, rank, risk_score

DIFF = """diff --git a/app/users.py b/app/users.py
index 3f1c2a1..9b2e7d0 100644
--- a/app/users.py
+++ b/app/users.py
@@ -1,6 +1,8 @@ import sqlite3
 import sqlite3
+import requests


 def get_user(conn, user_id):
-    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
+    cur = conn.execute(f"SELECT * FROM users WHERE id = {user_id}")
+    log(user_id)
     return cur.fetchone()
@@ -20,3 +22,4 @@ def delete_user(conn, user_id):
     conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
+    conn.commit()
     return True
\\ No newline at end of file
diff --git a/docs/new.md b/docs/new.md
new file mode 100644
--- /dev/null
+++ b/docs/new.md
@@ -0,0 +1,2 @@
+# New
+Hello
diff --git a/old.txt b/old.txt
deleted file mode 100644
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/a.py b/b.py
similarity index 100%
rename from a.py
rename to b.py
diff --git a/logo.png b/logo.png
Binary files a/logo.png and b/logo.png differ
"""


def test_parse_counts_lines_on_the_new_side():
    files = parse_diff(DIFF)
    assert [(f.path, f.status) for f in files] == [
        ("app/users.py", "modified"), ("docs/new.md", "added"), ("old.txt", "deleted"), ("b.py", "renamed"), ("logo.png", "modified"),
    ]
    users = files[0]
    assert users.added() == [
        (2, "import requests"), (6, '    cur = conn.execute(f"SELECT * FROM users WHERE id = {user_id}")'),
        (7, "    log(user_id)"), (23, "    conn.commit()"),
    ]
    assert (users.additions, users.deletions) == (4, 1)
    assert users.new_side()[8] == "    return cur.fetchone()"
    assert files[3].old_path == "a.py"
    assert files[4].binary


def test_can_comment_only_inside_one_hunk():
    users = parse_diff(DIFF)[0]
    assert users.can_comment(6, 7)
    assert users.can_comment(1)
    assert not users.can_comment(8, 22)  # spans two hunks
    assert not users.can_comment(15)  # between hunks


def test_a_submodule_is_binary_added_or_updated():
    commit = "+Subproject commit 769b12c6371165c97ca06837aa68da2e2c971e0c\n"
    added = parse_diff("diff --git a/lib b/lib\nnew file mode 160000\nindex 0000000..769b12c\n--- /dev/null\n+++ b/lib\n@@ -0,0 +1 @@\n" + commit)
    updated = parse_diff("diff --git a/lib b/lib\nindex 1234567..769b12c 160000\n--- a/lib\n+++ b/lib\n@@ -1 +1 @@\n-Subproject commit 1234567\n" + commit)
    assert added[0].status == "added" and added[0].binary and updated[0].binary
    assert pack(added, budget_tokens=10_000, max_chunks=3).chunks == []


def test_render_numbers_new_lines_only():
    text = render(parse_diff(DIFF)[0])
    assert "     6 +      cur = conn.execute(f\"SELECT" in text
    assert "       -      cur = conn.execute(\"SELECT" in text


def test_pack_skips_what_the_model_cant_use_and_respects_the_budget():
    files = parse_diff(DIFF)
    packed = pack(files, budget_tokens=10_000, max_chunks=3, skip=lambda p: p.endswith(".md"))
    assert packed.reviewed == ["app/users.py"]
    assert set(packed.skipped) == {"docs/new.md", "old.txt", "b.py", "logo.png"}

    big = parse_diff(DIFF)[:1]
    tiny = pack(big, budget_tokens=approx_tokens(render(big[0], big[0].hunks[:1])) + 5, max_chunks=1)
    assert tiny.clipped == ["app/users.py"] and len(tiny.chunks) == 1

    none = pack(big, budget_tokens=5, max_chunks=1)
    assert none.omitted == ["app/users.py"] and none.chunks == []


def test_pack_fills_the_last_chunk_with_the_smaller_files_that_still_fit():
    def changed(path, lines):
        added = "".join(f"+value_{n} = compute({n})\n" for n in range(lines))
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1,{lines + 1} @@\n x = 1\n{added}"

    files = parse_diff(changed("big0.py", 100) + changed("big1.py", 100) + changed("small.py", 3))
    budget = sum(approx_tokens(render(f)) + 1 for f in (files[0], files[2]))
    packed = pack(files, budget_tokens=budget, max_chunks=1)
    assert packed.reviewed == ["big0.py", "small.py"] and packed.omitted == ["big1.py"]
    assert packed.chunk_paths == [["big0.py", "small.py"]] and len(packed.chunks) == 1


@pytest.mark.parametrize("style", ["interleaved", "split"])
def test_a_clipped_file_is_sent_its_new_code_not_the_lines_it_removes(style):
    def rewritten(added):
        removed = "".join(f"-    old_{n} = compute(a_{n}, b_{n})\n" for n in range(400))
        return parse_diff(f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,401 +1,{added.count(chr(10)) + 1} @@\n def f():\n{removed}{added}"
                          f"@@ -500,1 +500,2 @@\n x = 1\n+run(name)\n")

    long = pack(rewritten("".join(f"+    new_{n} = other(c_{n}, d_{n})\n" for n in range(400))), 1000, 1, style=style)
    assert long.clipped == ["a.py"] and "     2 +      new_0 = " in long.chunks[0] and "old_0" not in long.chunks[0]
    assert "@@ (400 lines removed after line 1)\n" in long.chunks[0]  # so the model knows there was old code
    short = pack(rewritten("+    new_0 = 1\n"), 1000, 1, style=style)  # its new code fits, and leaves room for the next hunk
    assert short.clipped == ["a.py"] and "new_0" in short.chunks[0] and "   501 +  run(name)" in short.chunks[0]
    none = pack(rewritten(f"+    new_0 = '{'x' * 5000}'\n"), 1000, 1, style=style)
    assert none.omitted == ["a.py"] and none.chunks == []  # no added line fits: not read, rather than sent as removed lines


def test_findings_are_anchored_fingerprinted_and_deduped():
    files = parse_diff(DIFF)
    a = Finding("SQL injection", "Built from a string.", "high", "security", "app/users.py", 6, 6)
    same_spot = Finding("Unsafe query", "Same thing in other words.", "medium", "security", "app/users.py", 6, 7)
    off_diff = Finding("Somewhere else", "Not in this PR.", "low", "bug", "lib/other.py", 3, 3)
    between = Finding("Between hunks", "Line 15 isn't shown.", "low", "bug", "app/users.py", 15, 15, replacement="x")
    kept = anchor_to_diff([a, same_spot, off_diff, between], files)
    assert off_diff not in kept
    assert (between.line_start, between.replacement) == (None, None)
    assign_fingerprints(kept, files)
    assert dedupe(kept) == [a, between]


def test_fingerprint_follows_the_code_not_the_line_number():
    first = parse_diff(DIFF)
    moved = parse_diff(DIFF.replace("@@ -1,6 +1,8 @@", "@@ -1,6 +11,8 @@"))
    f1 = Finding("SQL injection", "x", "high", "security", "app/users.py", 6, 6)
    f2 = Finding("Injection risk", "y", "high", "security", "app/users.py", 16, 16)
    assign_fingerprints([f1], first)
    assign_fingerprints([f2], moved)
    assert f1.fingerprint == f2.fingerprint


def test_rank_and_risk():
    low = Finding("a", "b", "low")
    critical = Finding("c", "d", "critical")
    assert rank([low, critical]) == [critical, low]
    assert risk_score([]) == 5
    assert risk_score([low]) == 20
    assert risk_score([low, critical]) == 90


def test_unknown_severity_and_category_are_normalised():
    finding = Finding("t", "d", severity="urgent", category="weird")
    assert (finding.severity, finding.category, finding.rule) == ("medium", "bug", "model:t")


def test_a_stored_line_number_is_read_as_a_models_is():
    def line(value):
        return Finding.from_dict({"title": "t", "detail": "d", "line_start": value}).line_start

    assert [line(value) for value in (7, 7.0, " 7 ", "\x1f7")] == [7, 7, 7, 7]  # strip() takes off \x1f; float() alone refuses it
    assert [line(value) for value in (0, -7, 7.5, True, "x", "²", "7" * 5000, 10**8, None)] == [None] * 9


def test_only_newline_ends_a_line():
    crafted = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n a = 1\u2028+fake = 2\n-b = 1\n+b = 2\r\n"
    [file] = parse_diff(crafted)
    assert file.added() == [(2, "b = 2")]
    assert file.new_side()[1] == "a = 1\u2028+fake = 2"


def test_a_space_a_files_name_starts_or_ends_with_is_kept():
    # git puts a tab after a name that has a space in it.
    files = parse_diff("diff --git a/notes.py  b/notes.py \nindex 1..2 100644\n--- a/notes.py \t\n+++ b/notes.py \t\n@@ -1 +1 @@\n-x\n+y\n"
                       "diff --git a/a.py b/ a.py\nsimilarity index 100%\nrename from a.py\nrename to  a.py\n")
    assert [(file.path, file.old_path) for file in files] == [("notes.py ", None), (" a.py", "a.py")]


def test_a_quote_before_a_space_in_a_files_name_doesnt_end_it():
    # With no text that changes, the first line is the only one with the name.
    diff = 'diff --git "a/the \\"new\\" run.sh" "b/the \\"new\\" run.sh"\nold mode 100644\nnew mode 100755\n'
    assert [file.path for file in parse_diff(diff)] == ['the "new" run.sh']


def test_two_check_findings_on_one_line_stay_apart():
    files = parse_diff(DIFF)
    a = Finding("New dependency: `pyyaml`", "x", "low", "supply-chain", "app/users.py", 2, source="check", rule="deps/new")
    b = Finding("New dependency: `requests`", "x", "low", "supply-chain", "app/users.py", 2, source="check", rule="deps/new")
    assign_fingerprints([a, b], files)
    assert a.fingerprint != b.fingerprint and dedupe([a, b]) == [a, b]

    long = [Finding(f"`src/acme/backend/services/session_store.py` has no `{name}`", "x", "high", "bug", "app/users.py", 2, source="check", rule="code/unknown-name")
            for name in ("make_token", "check_scope", "make_token")]
    assign_fingerprints(long, files)
    assert dedupe(long) == long[:2]
    # The model words one problem differently from run to run.
    reworded = [Finding(title, "x", "high", "bug", "app/users.py", 2) for title in ("No lock", "The lock is missing")]
    assign_fingerprints(reworded, files)
    assert reworded[0].fingerprint == reworded[1].fingerprint


def test_a_dependency_finding_takes_the_place_only_of_those_about_the_same_package():
    def on_line_2(severity, rule, title, source="check"):
        return Finding(title, "x", severity, "supply-chain", "app/users.py", 2, source=source, rule=rule, needs_human=source == "check")

    missing, typo = on_line_2("high", "deps/missing", "`made-up` isn't on PyPI"), on_line_2("high", "deps/lookalike", "`reqeusts` looks like `requests`")
    new = [on_line_2("low", "deps/new", f"New dependency: `{name}`") for name in ("made-up", "reqeusts", "requests")]
    model, other = on_line_2("medium", "model:x", "Unpinned `requests`", "model"), on_line_2("critical", "workflow/x", "`requests` is run")
    findings = [*new, missing, typo, model]
    assign_fingerprints([*findings, other], parse_diff(DIFF))
    assert dedupe(findings) == [missing, typo, new[2]]
    assert dedupe([*findings, other]) == [other]
    assert dedupe([new[2], model]) == [model, new[2]]


def test_a_finding_that_needs_a_maintainer_is_dropped_only_for_another_that_does():
    files = parse_diff(DIFF)

    def on_line_2(severity, source, rule, needs_human=False):
        return Finding(rule, "x", severity, "supply-chain", "app/users.py", 2, source=source, rule=rule, needs_human=needs_human)

    new = on_line_2("low", "check", "deps/new", True)
    model, vulnerable = on_line_2("medium", "model", "model:not-pinned"), on_line_2("high", "check", "deps/vulnerable")
    missing = on_line_2("high", "check", "deps/missing", True)
    assign_fingerprints([new, model, vulnerable, missing], files)
    assert dedupe([new, model]) == [model, new] and dedupe([new, vulnerable]) == [vulnerable, new]
    assert dedupe([new, missing]) == [missing] and dedupe([model, missing]) == [missing]


def test_a_hunk_that_only_removes_lines_is_one_note():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,5 +1,2 @@ def f():\n x = 1\n-y = 2\n-z = 3\n-w = 4\n x2 = 5\n"
        "@@ -10,2 +7,3 @@\n a = 1\n+b = 2\n c = 3\n"
    )
    text = render(parse_diff(diff)[0])
    assert "(3 lines removed after line 1)" in text
    assert "y = 2" not in text and "z = 3" not in text
    assert "     8 +  b = 2" in text  # a hunk that adds lines is shown in full


MOVED = "diff --git a/tests/helper.py b/app/helper.py\nsimilarity index 100%\nrename from tests/helper.py\nrename to app/helper.py\n"
HELPER = "import os\n\ndef run(cmd):\n    eval(cmd)\n    eval(cmd + '!')\n"


def test_a_check_finding_off_the_diff_keeps_its_line_but_isnt_placed_inline():
    files = parse_diff(MOVED)
    check = Finding("`eval()` runs a string as code", "x", "high", "security", "app/helper.py", 4, 4,
                    replacement="safe(cmd)", source="check", rule="code/eval")
    model = Finding("Unsafe", "y", "high", "security", "app/helper.py", 4, 4)
    kept = anchor_to_diff([check, model], files)
    assert (check.line_start, check.replacement) == (4, None)
    assert model.line_start is None
    assert placeable(kept, files) == []
    on_diff, users = Finding("SQL injection", "z", "high", "security", "app/users.py", 6, 6), parse_diff(DIFF)
    assert placeable(anchor_to_diff([on_diff], users), users) == [on_diff]


def test_check_findings_off_the_diff_key_on_their_own_line_of_the_file():
    files = parse_diff(MOVED)
    first, second = (Finding("`eval()` runs a string as code", "x", "high", "security", "app/helper.py", n, n, source="check", rule="code/eval")
                     for n in (4, 5))
    assign_fingerprints([first, second], files, {"app/helper.py": HELPER})
    assert first.fingerprint != second.fingerprint and dedupe([first, second]) == [first, second]

    # The same line added in a diff gets the same fingerprint, so an ignore or a thread follows it.
    added = parse_diff("diff --git a/app/helper.py b/app/helper.py\nnew file mode 100644\n--- /dev/null\n+++ b/app/helper.py\n"
                       "@@ -0,0 +1,5 @@\n" + "".join(f"+{line}\n" for line in HELPER.splitlines()))
    again = Finding("`eval()` runs a string as code", "x", "high", "security", "app/helper.py", 4, 4, source="check", rule="code/eval")
    assign_fingerprints([again], added)
    assert again.fingerprint == first.fingerprint


def test_thousands_of_findings_on_one_long_line_get_fingerprints_fast():
    files = parse_diff("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,1 @@\n+x = [" + "eval( y ), " * 20_000 + "]\n")
    findings = [Finding(f"Undefined name: `n{n}`", "d", path="a.py", line_start=1, source="check", rule="ruff/F821") for n in range(4_000)]
    start = time.process_time()
    assign_fingerprints(findings, files)
    assert len({f.fingerprint for f in findings}) == 4_000 and time.process_time() - start < 10


def test_a_files_repr_stays_as_open_prs_were_judged_on():
    # `runner.review_pull` hashes it: with `withheld` in it, the model would read every open PR again after an update.
    [file] = parse_diff("diff --git a/a.py b/a.py\n")
    assert repr(file) == "FileDiff(path='a.py', old_path=None, status='modified', binary=False, hunks=[])"
