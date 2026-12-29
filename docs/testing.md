# Work on the code

This page is for people who want to change Stratum Open. [CONTRIBUTING.md](../CONTRIBUTING.md) has the rules for issues, commits and the CLA.

## Where a PR goes

```mermaid
flowchart LR
    action["action.py<br>GitHub Action"] --> runner
    app["app.py<br>GitHub App"] --> runner
    cli["cli.py<br>review a PR"] --> runner
    gitlab["gitlab/ci.py<br>GitLab CI"] --> runner
    runner["runner.py<br>one PR, start to finish"] --> engine
    local["cli.py<br>review --local"] --> engine
    mcp["mcp_server.py"] --> local
    engine["engine.py<br>diff in, findings out"] --> checks["checks/"]
    engine --> review["review.py<br>the model"]
    runner --> triage["triage.py"]
    runner --> publish["github/publish.py<br>what's posted"]
```

Everything meets in two places. `engine.analyze` turns a diff into findings and never touches the network itself. `runner.review_pull` does the rest for a PR: it reads it, calls the engine, sorts it and posts the result.

## Run the tests

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e ".[test,app,bandit,ruff,js,mcp]"
make test
make e2e
```

Neither needs a network or a model. On Windows, activate with `.venv\Scripts\activate`. If you don't have `make`, run what it runs:

```sh
python -m pytest tests --ignore=tests/e2e -q
python -m pytest tests/e2e -m "not live" -q
```

Tests that need a tool you don't have, such as Go or ShellCheck, are skipped.

## How the tests avoid GitHub

Stratum's code never creates its own GitHub client. It gets one in a `Context`, as `ctx.gh`. Tests put a fake there.

**`FakeGitHub`**, in `tests/fakes.py`, has the same methods as the real client and keeps everything in dicts and lists. Its attributes come in two groups:

| Set by the test: what GitHub already has | Filled by Stratum: what it did |
| --- | --- |
| `pulls`, `diff`, `files`, `permissions`, `ci`, `linked` | `issue_comments_`, `reviews`, `threads`, `checks`, `labels`, `closed` |

A test runs the real review, then looks at what was "posted":

```python
# In tests/test_runner.py, which has DIFF, context() and model_answer().
def test_a_review_posts_one_summary():
    gh = FakeGitHub(diff=DIFF)
    review_pull(context(gh, FakeModel(model_answer())), 7)
    [summary] = gh.issue_comments_[7]
    assert "### Stratum review" in summary["body"]
```

- **To test a second push,** call `gh.move_head(7, new_sha, new_diff)` and review again. Comments from the first review are still there.
- **To test a failure,** set `gh.reject_review = True` for the 422 GitHub gives when it won't place a comment, or `gh.refuse_resolve = True` for a 403.

**`FakeGitHubServer`**, in `tests/e2e/fake_github.py`, is a real HTTP server on your machine. The end-to-end tests use it, so they cover the request code too. `FakeGitLabServer`, in `tests/e2e/fake_gitlab.py`, does the same for GitLab.

**A live GitLab** is tested by hand, before a release or after a change in `stratum_open/gitlab/`: start the workflow `GitLab live test` on a branch of this repository (it can't test a fork's). It runs `tests/live/run_gitlab.py` against a GitLab in a container, and [this page](gitlab.md#verified-how) says what it checks. If GitLab answers otherwise than the fake, change the fake too.

## Add a check

1. Write it in `stratum_open/checks/`. A check takes the changed files and returns findings, each with a fixed `rule` name.
2. Call it from `run_checks` in `checks/__init__.py`, which also takes how its rules' names start: what it found before stays if it fails.
3. If it can be wrong often, put it behind a key in `policy.py` that's off by default, and add the key to `policy.example.yml`.
4. Test what it must catch **and what it must leave alone**.
5. Add its rule to [Checks](checks.md), and its key to [Policy file](policy.md). A test fails if you forget.

## Change these docs

The pages are Markdown files in `docs/`. To see them as a site:

```sh
pip install -e ".[docs]"
make docs
```

Then open `docs/_build/html/index.html`. Without `make`: `python -m sphinx -W -b html docs docs/_build/html`.

`tests/test_docs.py` compares the pages with the code. It fails when a policy key, a rule, a command-line option, an Action input or an environment variable is missing, when a default is wrong, or when a link leads nowhere.
