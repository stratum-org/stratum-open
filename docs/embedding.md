# Use it from Python

You can run the review engine inside your own program. Give it a diff and a policy, and it returns findings. It doesn't read environment variables or call GitHub.

```python
from stratum_open import analyze, parse_diff, parse_policy, placeable

diff = """\
diff --git a/app/users.py b/app/users.py
--- a/app/users.py
+++ b/app/users.py
@@ -1,2 +1,2 @@
 def find(db, name):
-    return db.execute("SELECT * FROM users WHERE name = ?", (name,))
+    return db.execute(f"SELECT * FROM users WHERE name = '{name}'")
"""
files = parse_diff(diff)
result = analyze(
    title="Search users by name",
    description="",
    files=files,
    policy=parse_policy("version: 1"),
    model=None,  # the checks only; pass a stratum_open.Model for a review
)
print(result.conclusion, result.score)
for finding in placeable(result.findings, files):
    print(finding.path, finding.line_start, finding.severity, finding.rule)
```

```text
neutral 70
app/users.py 2 high code/sql
```

Stratum Open is licensed under the [AGPL-3.0](../LICENSE). Read [what it asks of you](license.md) before you build it into something you distribute or offer as a service.

## What you can rely on

Import only from `stratum_open` itself. Those names are the public API, and a change to one of them comes with a new minor version. Anything in a submodule can change at any time.

## What to pass

- **`contents`**: the full new text of changed files, by path. Without it the checks see only the diff and catch less. Bandit and Ruff don't run at all.
- **`lookup`**: how to ask package registries about new dependencies. Without it, they aren't asked.
- **`previous`**: the findings of the last review, so that a finding stays until its code changes.
- **`only_paths`**: the files that changed since then, so the model reads only those.

The docstring of `analyze` describes the rest.

## Post only what fits on a line

`placeable(findings, files)` returns the findings GitHub accepts as a comment on a line. Put the others in a summary, or GitHub refuses the whole review.

## Files that move

A file that moves out of `tests/`, or into `.github/workflows/`, falls under more checks than before. `moved_in(file)` says whether a file did. Pass the text of those in `contents`, or you get a `checks/moved-unread` finding that names them.

Leave out binary files: if a moved file has no hunks and `looks_binary(text)` is true, set `file.binary = True` instead of passing its text.
