"""What the docs site needs beyond Sphinx's own.

- Links out of `docs/` (`../policy.example.yml`) work on GitHub as they are.
  The site doesn't hold those files, so there they point to GitHub.
- `{triage-explorer}` lets a reader pick what a PR looks like and see its
  label. The answers come from `stratum_open.triage.triage` itself, asked
  about every combination when the site is built, so the page can't say
  something the code doesn't do.
"""

from __future__ import annotations

import json
import re
from html import escape
from itertools import product
from pathlib import Path

from docutils import nodes
from sphinx.util.docutils import SphinxDirective

from stratum_open.findings import Finding
from stratum_open.platform import CI
from stratum_open.policy import parse_policy
from stratum_open.triage import PRFacts, label_for, triage

ROOT = Path(__file__).resolve().parents[2]
GITHUB = "https://github.com/stratum-org/stratum-open"
_OUTSIDE = re.compile(r"(?<=\]\()\.\./([^)#\s]+)")

DESCRIBED = "What changes, and why it is needed: more than forty characters of it."
# Each question, and its answers in the order the page offers them. The first is the one chosen at the start.
QUESTIONS: list[tuple[str, str, list[tuple[str, object]]]] = [
    ("ci", "CI", [("Passes", CI.PASSED), ("Fails", CI.FAILED), ("Still running", CI.PENDING),
                  ("Waiting for a maintainer to approve it", CI.HELD), ("The repo has none", CI.NONE)]),
    ("tests", "The PR changes", [("Code and tests", ["src/app.py", "tests/test_app.py"]), ("Code only", ["src/app.py"]),
                                 ("Docs only", ["docs/guide.md"])]),
    ("issue", "Links an issue", [("Yes", [3]), ("No", [])]),
    ("described", "Has a real description", [("Yes", DESCRIBED), ("No, or a few words", "fix")]),
    ("matches", "The model says the change matches it", [("Yes", "yes"), ("Partly", "partly"), ("No", "no")]),
    ("finding", "Findings", [
        ("None that count", []),
        ("A critical one", [Finding("Possible secret in the code", "", "critical", source="check", rule="code/secret")]),
        ("One a maintainer must look at", [Finding("Protected path changed", "", "medium", path=".github/workflows/ci.yml", source="check",
                                                   rule="paths/always-human", needs_human=True)]),
    ]),
    ("strict", "`triage.ready_min_evidence`", [("0 (the default)", 0), ("2", 2)]),
    ("require", "`triage.require_linked_issue`", [("false (the default)", False), ("true", True)]),
]


def answers() -> dict:
    """The label and reasons for every combination, each result written once."""
    results: list[dict] = []
    seen: dict[str, int] = {}
    index = []
    for ci, paths, linked, body, matches, findings, evidence, require in product(*([value for _, value in options] for _, _, options in QUESTIONS)):
        policy = parse_policy(f"triage: {{enabled: true, ready_min_evidence: {evidence}, require_linked_issue: {str(require).lower()}}}")
        facts = PRFacts(number=1, title="", body=body, author="", draft=False, additions=20, deletions=5, paths=paths, ci=ci, linked_issues=linked)
        found = triage(facts, findings, policy, matches_description=matches)
        result = {"label": label_for(policy, found.key), "key": found.key, "reasons": found.reasons, "evidence": found.evidence}
        text = json.dumps(result)
        if text not in seen:
            seen[text] = len(results)
            results.append(result)
        index.append(seen[text])
    return {"sizes": [len(options) for _, _, options in QUESTIONS], "index": index, "results": results}


def _code(text: str) -> str:
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", escape(text))


class TriageExplorer(SphinxDirective):
    """The text inside is for GitHub, which shows it as it is; the site leaves it out."""

    has_content = True

    def run(self) -> list[nodes.Node]:
        fields = "".join(
            f'<label for="triage-{name}">{_code(question)}</label><select id="triage-{name}">'
            + "".join(f'<option value="{at}">{escape(text)}</option>' for at, (text, _) in enumerate(options)) + "</select>"
            for name, question, options in QUESTIONS)
        data = json.dumps(answers()).replace("<", "\\u003c")
        return [nodes.raw("", f'<div class="triage-explorer"><div class="triage-fields">{fields}</div>'
                              '<div class="triage-result" role="status" aria-live="polite">This needs JavaScript.</div>'
                              f'<script type="application/json">{data}</script></div>', format="html")]


def link_to_github(app, docname: str, source: list[str]) -> None:
    def link(match: re.Match) -> str:
        path = match[1]
        return f"{GITHUB}/{'tree' if (ROOT / path).is_dir() else 'blob'}/main/{path}"

    source[0] = _OUTSIDE.sub(link, source[0])


def setup(app) -> dict:
    app.add_directive("triage-explorer", TriageExplorer)
    app.connect("source-read", link_to_github)
    app.add_js_file("triage.js")
    return {"version": "1", "parallel_read_safe": True, "parallel_write_safe": True}
