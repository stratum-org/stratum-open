from __future__ import annotations

from stratum_open.github import publish
from stratum_open.policy import parse_policy


def render(state: publish.State) -> str:
    return publish.render_summary(publish.Summary(findings=[], inline=set(), policy=parse_policy(""), model_name=None), state)


def test_an_ignored_rule_alone_is_not_counted_as_a_finding():
    # `/stratum ignore model:dead-code` with no finding ignored used to read "Ignored on this PR: 0 finding(s), rules ...".
    body = render(publish.State(ignored_rules=["model:dead-code"]))
    assert "Ignored on this PR: rule `model:dead-code`." in body
    assert "finding" not in body.split("Ignored on this PR")[1].split("\n")[0]


def test_one_ignored_finding_is_singular_and_rules_are_plural():
    body = render(publish.State(ignored=["abc"], ignored_rules=["code/sql", "model:dead-code"]))
    assert "Ignored on this PR: 1 finding, rules `code/sql`, `model:dead-code`." in body


def test_several_ignored_findings_are_plural():
    body = render(publish.State(ignored=["abc", "def"]))
    assert "Ignored on this PR: 2 findings." in body
