import re
import time
from datetime import datetime, timezone

import pytest

from stratum_open.agent_prs import LIKELY, AgentResult
from stratum_open.diff import parse_diff
from stratum_open.findings import Finding
from stratum_open.platform import CI
from stratum_open.policy import parse_policy
from stratum_open.track_record import AuthorRecord, MergedPR, Strike
from stratum_open.triage import (
    AGENT_TESTS, HELD, MAX_LINES, PRFacts, changed_lines, description_length, is_doc, is_test, render_queue, triage, unfilled_sections, whose_turn,
)

POLICY = parse_policy(None)


def facts(**overrides):
    base = dict(number=1, title="Fix parsing", body="Fixes the date parser when the input has no timezone; adds tests.", author="dana",
                draft=False, additions=20, deletions=4, paths=["src/dates.py", "tests/test_dates.py"], ci=CI.PASSED, linked_issues=[9])
    base.update(overrides)
    return PRFacts(**base)


def test_a_tested_linked_pr_with_green_ci_is_ready():
    result = triage(facts(), [], POLICY, matches_description="yes")
    assert result.key == "ready" and result.reasons == []
    assert result.evidence == ["CI passes.", "Linked to #9.", "Changes tests.", "The change matches its description (AI-generated)."]


def test_needs_human_beats_everything():
    finding = Finding("Workflow uses pull_request_target", "x", "high", "workflow", ".github/workflows/ci.yml", source="check",
                      rule="workflow/pull-request-target", needs_human=True)
    result = triage(facts(ci=CI.FAILED), [finding], POLICY)
    assert result.key == "needs_human"
    assert result.reasons == ["CI is failing.", "Workflow uses pull_request_target (`.github/workflows/ci.yml`)."]


def test_ci_held_for_approval_is_no_pass_and_goes_to_a_maintainer():
    result = triage(facts(ci=CI.HELD), [], POLICY, matches_description="yes")
    assert result.key == "needs_human" and "CI passes." not in result.evidence
    assert result.reasons == [HELD]
    finding = Finding("Workflow uses pull_request_target", "x", "high", "workflow", ".github/workflows/ci.yml", source="check",
                      rule="workflow/pull-request-target", needs_human=True)
    assert triage(facts(ci=CI.HELD), [finding], POLICY).reasons[1:] == ["Workflow uses pull_request_target (`.github/workflows/ci.yml`)."]
    # Something for the author to fix comes first; the held CI is one more reason, never a pass.
    secret = Finding("Secret in code", "x", "critical", "security", "a.py", 3, source="check", rule="code/secret")
    work = triage(facts(ci=CI.HELD), [secret], POLICY)
    assert work.key == "needs_work" and "CI passes." not in work.evidence
    assert work.reasons == ["1 serious finding to fix: Secret in code.",
                            HELD]
    # Little effort shown still reads as low effort; held CI is one more reason, never a pass.
    bare = facts(ci=CI.HELD, body="", linked_issues=[], paths=["src/dates.py"])
    assert triage(facts(ci=CI.PASSED, body="", linked_issues=[], paths=["src/dates.py"]), [], POLICY).key == "low_effort"
    low = triage(bare, [], POLICY)
    assert low.key == "low_effort" and low.reasons == ["The description is empty or only a few words.", "No linked issue.",
                                                       "Code changed with no test changes.", HELD]
    off = parse_policy("triage:\n  label_low_effort: false\n")
    assert (triage(bare, [], off).key, triage(bare, [], off).reasons) == ("needs_human", [HELD])
    for state in (CI.PENDING, CI.NONE, None):
        assert triage(facts(ci=state), [], POLICY).key == "ready" and "CI passes." not in triage(facts(ci=state), [], POLICY).evidence


def test_needs_work_for_failing_ci_serious_findings_or_a_mismatch():
    assert triage(facts(ci=CI.FAILED), [], POLICY).reasons == ["CI is failing."]
    secret = Finding("Secret in code", "x", "critical", "security", "a.py", 3, source="check", rule="code/secret")
    assert triage(facts(), [secret], POLICY).key == "needs_work"
    model_high = Finding("Maybe a bug", "x", "high", "bug", "a.py", 3)
    assert triage(facts(), [model_high], POLICY).key == "ready"  # a small model's "high" alone doesn't block
    mismatch = triage(facts(), [], POLICY, matches_description="no", mismatch="It also deletes users.")
    assert mismatch.reasons == ["The code doesn't do what the description says (AI-generated): It also deletes users."]


def test_low_effort_needs_three_signals():
    bare = facts(body="", linked_issues=[], paths=["src/dates.py"])
    assert triage(bare, [], POLICY).key == "low_effort"
    docs_only = facts(body="", linked_issues=[], paths=["README.md"])
    assert triage(docs_only, [], POLICY).key == "ready"
    off = parse_policy("triage:\n  label_low_effort: false\n")
    assert triage(bare, [], off).key == "ready"


def test_a_change_to_djangos_tests_py_is_a_test_change():
    result = triage(facts(body="", linked_issues=[], paths=["polls/views.py", "polls/tests.py"]), [], POLICY)
    assert result.key == "ready" and result.evidence == ["CI passes.", "Changes tests."]


def test_deleting_a_test_isnt_evidence():
    paths = ["src/dates.py", "tests/test_dates.py"]
    result = triage(facts(body="", linked_issues=[], paths=paths, deleted={"tests/test_dates.py"}), [], POLICY)
    assert result.key == "low_effort" and result.evidence == ["CI passes."]
    assert result.reasons[-1] == "Code changed, and tests were only deleted."
    # One test deleted and another changed is a test change.
    kept = facts(paths=paths + ["tests/test_times.py"], deleted={"tests/test_dates.py"})
    assert "Changes tests." in triage(kept, [], POLICY).evidence


def pay_diff(hunk):
    return PRFacts.from_pull({"number": 1}, parse_diff(
        "diff --git a/src/pay.py b/src/pay.py\n--- a/src/pay.py\n+++ b/src/pay.py\n@@ -1 +1 @@\n-RATE = 2\n+RATE = 3\n"
        f"diff --git a/tests/test_pay.py b/tests/test_pay.py\n--- a/tests/test_pay.py\n+++ b/tests/test_pay.py\n{hunk}\n"))


@pytest.mark.parametrize("hunk", [
    "@@ -1,2 +0,0 @@\n-def test_rate():\n-    assert RATE == 2",  # emptied
    "@@ -1,4 +1,2 @@\n def test_other():\n     assert True\n-def test_skips_zero():\n-    assert skip_zero(RATE) == 2",  # one test taken out
])
def test_only_taking_tests_out_of_a_file_isnt_evidence(hunk):
    result = triage(pay_diff(hunk), [], POLICY)
    assert result.key == "low_effort" and result.evidence == []
    assert result.reasons[-1] == "Code changed, and tests were only deleted."


@pytest.mark.parametrize("hunk", [
    "@@ -1,2 +1,2 @@\n def test_rate():\n-    assert RATE == 2\n+    assert RATE == 3",
    "@@ -1,4 +1,2 @@\n-import pytest\n-@pytest.mark.skip(reason='broken')\n def test_rate():\n     assert RATE == 3",  # switched back on
    "@@ -1,3 +1,2 @@\n it 'rates' do\n-  skip 'a flaky assertion'\n   expect(RATE).to eq 3",
    "@@ -1,3 +1,2 @@\n def test_rate():\n-    time.sleep(1)\n     assert RATE == 3",
])
def test_changing_a_test_without_deleting_one_is_evidence(hunk):
    assert triage(pay_diff(hunk), [], POLICY).evidence == ["Changes tests."]


@pytest.mark.parametrize("line", [
    "from numpy.testing import assert_allclose",
    "    assert_allclose,",  # one name of an import that spans several lines
    "import static org.junit.jupiter.api.Assertions.assertTrue;",
    "import assert from 'node:assert';",
    "const assert = require('assert');",
    "const should = require('chai').should();",
    '\t"github.com/stretchr/testify/assert"',
    "use pretty_assertions::assert_eq;",
    "using static Xunit.Assert;",
    "#include <assert.h>",
])
def test_taking_out_an_import_of_an_assertion_deletes_no_test(line):
    assert triage(pay_diff(f"@@ -1,3 +1,2 @@\n a\n-{line}\n b"), [], POLICY).evidence == ["Changes tests."]
    # With the assertion that used it, a test is gone.
    assert triage(pay_diff(f"@@ -1,4 +1,2 @@\n a\n-{line}\n-    assert RATE == 2\n b"), [], POLICY).evidence == []


@pytest.mark.parametrize("line", [
    "    require.NoError(t, err)",
    "const error = assert.throws(() => require('./pay'));",
    "require('assert').equal(rate, 2);",
    "using (var error = Assert.Throws<RateError>(Pay)) {",
    'assert_output "2"',
    "import('./pay').then(({ rate }) => expect(rate).toBe(2));",
    "assertEquals(2, rate)",
])
def test_an_assertion_that_looks_like_an_import_still_counts(line):
    assert triage(pay_diff(f"@@ -1,3 +1,2 @@\n a\n-{line}\n b"), [], POLICY).reasons[-1] == "Code changed, and tests were only deleted."


@pytest.mark.parametrize("paths, label", [
    (["assets/logo.png"], "ready"),
    (["assets/Logo.PNG", "fonts/inter.woff2"], "ready"),
    (["assets/logo.png", "src/dates.py"], "low_effort"),
    (["package-lock.json"], "low_effort"),  # it changes which code runs
    (["src/png.py"], "low_effort"),
])
def test_an_image_isnt_code_that_needs_a_test(paths, label):
    result = triage(facts(body="", linked_issues=[], paths=paths), [], POLICY)
    assert result.key == label and ("Code changed with no test changes." in result.reasons) == (label == "low_effort")
    rules = parse_policy("triage:\n  agent_prs:\n    require_tests: true\n")
    asked = triage(facts(paths=paths), [], rules, agent=AgentResult(LIKELY))
    assert (AGENT_TESTS in asked.reasons) == (label == "low_effort")


def test_ready_can_ask_for_evidence():
    """B3 in #50: with `triage.ready_min_evidence`, a PR nothing else fits is
    `ready` only with that many things in its favour, and `low effort` with
    fewer, unless low effort is switched off. 0, the default, changes nothing."""
    unknown_ci = facts(body="", linked_issues=[], paths=["README.md"], ci=None)  # two low-effort signals, nothing in its favour
    assert triage(unknown_ci, [], POLICY).key == "ready"
    two = parse_policy("triage:\n  ready_min_evidence: 2\n")
    result = triage(unknown_ci, [], two)
    assert result.key == "low_effort"
    assert result.reasons == ["The description is empty or only a few words.", "No linked issue.",
                              "Nothing in its favour, and this project's `ready` needs 2 (`triage.ready_min_evidence`)."]
    green_ci = facts(body="", linked_issues=[], paths=["README.md"])
    assert triage(green_ci, [], two).reasons == [
        "The description is empty or only a few words.", "No linked issue.",
        "Only 1 thing in its favour, and this project's `ready` needs 2 (`triage.ready_min_evidence`)."]
    assert triage(facts(), [], two).key == "ready"  # CI passes, a linked issue and tests: three
    assert triage(facts(ci=CI.HELD), [], two).key == "needs_human"  # held CI still goes to a maintainer first
    off = parse_policy("triage:\n  ready_min_evidence: 2\n  label_low_effort: false\n")
    assert triage(unknown_ci, [], off).key == "ready"


def test_ready_min_evidence_never_counts_what_isnt_known_against_a_pr():
    three = parse_policy("triage:\n  ready_min_evidence: 3\n")
    for ci in (CI.PENDING, None):  # a linked issue and tests; CI could make three
        assert triage(facts(ci=ci), [], three).key == "ready"
    assert triage(facts(ci=CI.NONE), [], three).key == "low_effort"  # no CI at all is known: two of three
    assert triage(facts(linked_issues=None), [], three).key == "ready"
    untested = facts(paths=["src/dates.py"])  # CI passes and a linked issue; the model's verdict could make three
    assert triage(untested, [], three, description_unknown=True).key == "ready"
    assert triage(untested, [], three).key == "low_effort"
    assert triage(untested, [], three, matches_description="partly").key == "low_effort"
    # What isn't known only makes up the shortfall: two of them don't make up three.
    unread = triage(facts(paths=["src/dates.py"], linked_issues=None, ci=CI.PENDING), [], three)
    assert unread.key == "low_effort"
    assert unread.reasons[-1] == "Nothing in its favour, and this project's `ready` needs 3 (`triage.ready_min_evidence`)."


def test_an_issue_in_another_repository_is_named_in_full_and_never_linked():
    """`#5` would link to this repository's #5, and a bare `acme/other#5` would leave a mention there."""
    policy = parse_policy("triage:\n  require_linked_issue: true\n")
    result = triage(facts(linked_issues=["acme/other#5", 9]), [], policy)
    assert result.key == "ready" and "Linked to `acme/other#5`, #9." in result.evidence


def test_required_issue():
    policy = parse_policy("triage:\n  require_linked_issue: true\n")
    assert triage(facts(linked_issues=[]), [], policy).reasons == ["No linked issue, and this project asks for one."]


def test_linked_issues_that_couldnt_be_read_count_neither_way():
    # #122: a failed lookup (None) isn't "no linked issue": no reason, no low-effort signal, and no evidence either.
    policy = parse_policy("triage:\n  require_linked_issue: true\n  label_low_effort: true\n")
    unknown = facts(body="", linked_issues=None, paths=["src/dates.py"])
    result = triage(unknown, [], policy)
    assert result.key == "ready" and result.reasons == []
    assert not any("Linked to" in line for line in result.evidence)
    # The same PR with a lookup that found nothing has three low-effort signals, the linked issue one of them.
    low = parse_policy("triage:\n  label_low_effort: true\n")
    assert triage(facts(body="", linked_issues=[], paths=["src/dates.py"]), [], low).key == "low_effort"
    assert triage(unknown, [], low).key == "ready"
    assert (facts(linked_issues=[]).unlinked, facts(linked_issues=None).unlinked, facts(linked_issues=[3]).unlinked) == (True, False, False)


SECTIONS = parse_policy('triage:\n  require_sections: ["AI disclosure", "How was it tested"]\n')
LACKING = "The description doesn't have every section this project asks for: "
TEMPLATE = """## Summary
<!-- What changes, and why? -->

## AI disclosure
<!--
Which tools did you use, and for what?
## Not a heading
-->

### How was it tested
<!-- How do you know it works? -->
- [ ] Unit tests
- [ ] By hand

---

## Checklist
- [x] I read the contributing guide
"""


def test_required_sections_are_off_by_default(monkeypatch):
    monkeypatch.setattr("stratum_open.triage.unfilled_sections", None)  # it isn't even called: a long description takes it a while
    assert triage(facts(body=TEMPLATE), [], POLICY) == triage(facts(body=TEMPLATE), [], parse_policy("triage:\n  require_sections: []\n"))
    assert triage(facts(body=TEMPLATE), [], POLICY).key == "ready"


def test_a_description_without_a_required_section_needs_work_and_is_told_which():
    result = triage(facts(), [], SECTIONS)
    assert result.key == "needs_work"
    assert result.reasons == [LACKING + "add `AI disclosure`, add `How was it tested`."]
    assert triage(facts(body=""), [], SECTIONS).reasons == result.reasons
    assert triage(facts(body=TEMPLATE), [], SECTIONS).reasons == [LACKING + "fill in `AI disclosure`, fill in `How was it tested`."]
    half = TEMPLATE.replace("### How was it tested", "None used.").replace("- [ ] By hand", "- [x] By hand")
    assert triage(facts(body=half), [], SECTIONS).reasons == [LACKING + "add `How was it tested`."]
    filled = TEMPLATE.replace("- [ ] By hand", "- [x] By hand").replace("### How", "None used.\n\n### How")
    assert triage(facts(body=filled), [], SECTIONS) == triage(facts(body=filled), [], POLICY)


@pytest.mark.parametrize("heading", [
    "## AI disclosure", "# AI DISCLOSURE", "###### ai disclosure ######", "## AI disclosure:", "## **AI Disclosure**", "### 🤖 AI disclosure",
    "## ℹ️ AI disclosure", "## 1️⃣ AI disclosure",
    "## :robot: AI disclosure", "## AI disclosure (required)", "## [AI disclosure](https://example.com/ai_policy)", "**AI disclosure**",
    "**AI disclosure:**", "__AI disclosure__:", "AI disclosure:", "AI Disclosure", "<h3>AI disclosure</h3>",
    "<b>AI disclosure:</b>", "**AI disclosure** (required):", ":robot: AI disclosure: ",
])
def test_a_required_section_is_found_however_its_heading_is_written(heading):
    wanted = ("AI disclosure",)
    assert unfilled_sections(f"Fixes the parser.\n\n{heading}\n\nNone used.\n", wanted) == []
    assert unfilled_sections(f"Fixes the parser.\r\n\r\n{heading}\r\n<!-- Which tools? -->\r\n\r\n# Notes\r\nSee the issue.\r\n", wanted) == [("AI disclosure", True)]
    assert unfilled_sections("## Test\nNone used.\n", (heading,)) == [(heading, False)]  # nor does it matter how the policy writes it
    assert unfilled_sections("## AI disclosure\nNone used.\n", (heading,)) == []


@pytest.mark.parametrize("answer", [
    "None.", "N/A", "- [x] No AI was used\n- [ ] AI was used", "- [x] AI was used\n  for the tests",
    "- [ ] AI was used\nNone.", "- [ ] AI was used\n\n  None.", "- [ ] AI was used\n  - Claude, for the tests", "- [ ] AI was used\n  1. Claude", "  - [ ] AI was used\n  None.",
    "* [X] No AI was used", "- Claude, for the tests", "1. Claude", "> none", "```\n# all of it\npytest\n```",
    "![the output](https://example.com/a.png)", "**None used**", "### Tools\nClaude", "| Tool | For |\n| --- | --- |\n| Claude | tests |", "✅",
])
def test_what_counts_as_an_answer_under_a_required_heading(answer):
    assert unfilled_sections(f"## AI disclosure\n<!-- Which tools? -->\n{answer}\n\n## Notes\n", ("AI disclosure",)) == []


@pytest.mark.parametrize("nothing", ["", "<!-- none -->", "- [ ] No AI was used\n* [ ] AI was used\n- [] Both", "- [\u00a0] No AI was used",
                                     "- [ ] No AI was used\n- [ ] AI was used, and I have read and tested\n      every line\n  it wrote", "1. [ ] AI was used\r\n   for the tests\r\n  ",
                                     "-\n- ", "1.\n2.", "---", "* * *", "### Tools\n#### For what"])
def test_what_doesnt(nothing):
    assert unfilled_sections(f"## AI disclosure\n{nothing}\n\n## Notes\nSee the issue.", ("AI disclosure",)) == [("AI disclosure", True)]


@pytest.mark.parametrize("line", ["**AI disclosure:** none", "**AI disclosure**: none", "- **AI disclosure:** none", "AI disclosure: none", "## AI disclosure: none",
                                  "**AI disclosure (required)** none", "- **AI disclosure:** (none used)\n- **Dependencies:** none", "AI disclosure (required): ❌",
                                  "**AI disclosure**: <https://example.com/chat>", "- AI disclosure: :x:"])
def test_an_answer_can_follow_its_heading_on_the_line(line):
    assert unfilled_sections(f"Fixes the parser.\n{line}\n## Notes\n", ("AI disclosure",)) == []


def test_a_required_section_ends_where_the_next_one_starts():
    wanted = ("Summary", "Testing")
    # Real templates nest headings by size alone: an answer in a smaller one that's asked for too isn't this one's.
    assert unfilled_sections("# Summary\n## Testing\npytest", wanted) == [("Summary", True)]
    assert unfilled_sections("**Summary**\n\n**Screenshots**\nnone\n\n**Testing:** pytest", wanted) == [("Summary", True)]
    assert unfilled_sections("**Summary:**\nTesting: pytest", wanted) == [("Summary", True)]
    # Bold lines divide a section whose own heading isn't one.
    assert unfilled_sections("<summary>Testing</summary>\n\n**By hand**\n- [x] Clicked it", ("Testing",)) == []
    # A box in a list isn't a heading, and other headings that hold the words aren't this one.
    assert unfilled_sections("## Checklist\n- [ ] Testing\n- [x] Docs\n## Testing the summary\npytest", wanted) == [("Summary", False), ("Testing", False)]
    # In a description that's indented, as a whole or in part, what's under a box isn't always the box's text.
    assert unfilled_sections("  - [ ] Linted\n  **Summary:** x\n- [ ] Linted\n  ## Testing\n  pytest", wanted) == []
    # The same heading twice: one answer will do.
    assert unfilled_sections("## Testing\n\n## Summary\nx\n\n## Testing\npytest", wanted) == []


@pytest.mark.parametrize("label", ["- **AI disclosure:**", "* AI disclosure:", "  - **AI disclosure**"])
def test_a_label_in_a_list_ends_where_the_lists_next_label_starts(label):
    bullet = label[:label.index("AI")].rstrip("*")
    for after in (f"{bullet}**Dependencies:** none", f"{bullet}Dependencies: none\nSee the issue.", f"{bullet}Dependencies:"):
        assert unfilled_sections(f"{label}\n{after}", ("AI disclosure",)) == [("AI disclosure", True)]
    # What's under the label is its answer, and so is an item that isn't a label.
    for answer in (f"  {bullet}**Claude:** the tests", f"{bullet}Claude", f"{bullet}https://example.com/chat", "    none",
                   f"{bullet}[x] Tools: Claude", f"{bullet}ran `tests::ai`", f"{bullet}**Claude** wrote the tests", f"{bullet}**None**"):
        assert unfilled_sections(f"{label}\n{answer}\n{bullet}**Dependencies:** none", ("AI disclosure",)) == []


def test_labels_can_be_the_answer_to_one_outside_a_list():
    for answer in ("**Before:** two dialogs\n**After:** one", "- **Before:** two dialogs\n- **After:** one"):  # real PRs do both
        assert unfilled_sections(f"**Screenshots:**\n\n{answer}", ("Screenshots",)) == []


@pytest.mark.parametrize("line", ["-" + " " * 60_000 + "x", "(" * 60_000, "<" * 60_000, "**" + "a" * 60_000, "- [" + " " * 60_000 + "x", ":a" * 30_000, "a:\n" * 20_000, "AI disclosure" + ":(" * 30_000,
                                  "- [ ] a\n" + "  b\n" * 20_000, "- [ ] a\n" + " " * 60_000, "\n" * 60_000 + "x"])
def test_a_long_description_is_searched_for_sections_in_linear_time(line):
    start = time.perf_counter()
    unfilled_sections(f"## AI disclosure\n{line}", ("AI disclosure",))
    assert time.perf_counter() - start < 2


WHEN = datetime(2026, 10, 1, tzinfo=timezone.utc)
ON = parse_policy("track_record:\n  affects_triage: true\n")
STRUCK = "merged PRs were later reverted or fixed."


def record_of(count, struck, newest=False, author="dana"):
    """`count` merged PRs, oldest first, `struck` of them struck: the oldest by default."""
    prs = [MergedPR(n, f"{n:040x}", author, WHEN, f"PR {n}") for n in range(1, count + 1)]
    hit = prs[-struck:] if newest and struck else prs[:struck]
    return AuthorRecord(author, prs, [Strike(pr, "revert", f"c{pr.number}", "Revert") for pr in hit])


def test_track_record_counts_only_when_the_policy_says_so():
    record = record_of(4, 2)
    low = facts(body="", linked_issues=[], paths=["README.md"])
    # The rule is off by default: the same PR and record stay ready, since two
    # low-effort signals aren't enough on their own.
    assert triage(low, [], POLICY, record=record).key == "ready"
    # Two struck out of the last four is a share of 0.5, and with two other low-effort
    # signals the rule is what tips this PR into low effort.
    result = triage(low, [], ON, record=record)
    assert result.key == "low_effort"
    assert "2 of the author's last 4 merged PRs were later reverted or fixed." in result.reasons


def test_the_track_record_rule_wants_three_merged_prs():
    # 2 struck out of a record of 2 is a share of 1.0, but the rule only speaks about a
    # record of at least 3, so nothing is said here.
    low = facts(body="", linked_issues=[], paths=["src/dates.py"])
    result = triage(low, [], ON, record=record_of(2, 2))
    assert result.key == "low_effort"
    assert not any(STRUCK in reason for reason in result.reasons)
    # With a third merged PR the record is long enough, and 2 of 3 speaks.
    assert "2 of the author's last 3 merged PRs were later reverted or fixed." in triage(low, [], ON, record=record_of(3, 2)).reasons


def test_the_track_record_rule_reads_the_last_ten_merged_prs_only():
    # 6 struck out of 13 is a share of 0.46, but the rule reads the last 10, where the
    # share is 0.6. Reading the whole record would say nothing.
    low = facts(body="", linked_issues=[], paths=["src/dates.py"])
    result = triage(low, [], ON, record=record_of(13, 6, newest=True))
    assert result.key == "low_effort"
    assert "6 of the author's last 10 merged PRs were later reverted or fixed." in result.reasons
    # And the other way round: the 6 oldest of 12 are struck, but only 4 of them are in
    # the last 10, a share of 0.4, so nothing is said. Counting the 2 outside the window
    # would make it 6 of 10 (or 6 of 12 over the whole record), and the rule would speak.
    assert not any(STRUCK in reason for reason in triage(low, [], ON, record=record_of(12, 6)).reasons)


def test_a_clean_track_record_is_evidence():
    result = triage(facts(), [], ON, record=record_of(3, 0))
    assert result.evidence == ["CI passes.", "Linked to #9.", "Changes tests.",
                               "None of the author's last 3 merged PRs needed a revert or fix."]
    # Below 3 merged PRs there is nothing to say either way.
    assert not any("merged PRs" in line for line in triage(facts(), [], ON, record=record_of(2, 0)).evidence)
    # One strike and the record isn't clean, though it's too few for the rule to speak.
    assert not any("needed a revert or fix" in line for line in triage(facts(), [], ON, record=record_of(4, 1)).evidence)


def test_path_and_description_helpers():
    assert is_test("tests/test_x.py") and is_test("src/x.test.ts") and is_test("pkg/x_test.go") and not is_test("src/latest.py")
    # Django's tests.py, a *_tests file or folder, and Rust's tests.rs; not the workflow that runs them, or a module about testing.
    for path in ("polls/tests.py", "tests.py", "test.js", "app/user_tests.py", "src/tests.rs", "integration_tests/api.py", "unit_test/a.cpp"):
        assert is_test(path), path
    for path in (".github/workflows/tests.yml", ".github/workflows/release_tests.yml", "requirements/tests.txt", "src/werkzeug/test.py"):
        assert not is_test(path), path
    assert is_doc("docs/guide/intro.md") and is_doc("README.rst") and not is_doc("src/doc.py")
    for path in ("LICENSE", "LICENSE-MIT", "vendor/LICENSE.APACHE", "License", "debian/changelog", "CHANGELOG.old", "AUTHORS.md"):
        assert is_doc(path), path
    for path in ("src/license.go", "app/models/authors.py", "app/authors_controller.rb", "lib/changelog.js", "src/LicenseValidator.java"):
        assert not is_doc(path), path
    assert description_length("<!-- template -->\n- [ ] I ran the tests\n\n") == 0


@pytest.mark.parametrize("body, left", [
    ("Opens with `<!--`, ends with `-->`.", None),
    ("```html\n<!-- start\n```\nand\n```html\nend -->\n```", None),
    ("- ```html\n  <!-- toc -->\n  ```", None),
    ("<!-- Say `what` it does,\nand paste logs between ``` -->\nAdds y.\n```\ny\n```", "Adds y.\n```\ny\n```"),
    ("Run `make` <!-- or `just` --> first.", "Run `make`  first."),
    ("A lone ` here.\n<!-- `template` -->\nAdds y.", "A lone ` here.\n\nAdds y."),
    ("``a`` and ```b``` <!-- template -->", "``a`` and ```b```"),
], ids=["spans", "fences", "fence in a list", "code in a comment", "between spans", "lone backtick", "longer spans"])
def test_a_comment_written_in_code_is_the_authors_own_words(body, left):
    assert description_length(body) == len(body if left is None else left)


def test_queue_groups_and_orders():
    small = facts(number=2, title="Small fix", additions=3, deletions=1)
    big = facts(number=3, title="Big change", additions=900, deletions=400, paths=[f"src/{i}.py" for i in range(30)])
    rows = [(big, triage(big, [], POLICY)), (small, triage(small, [], POLICY)), (facts(number=4, title="New"), None)]
    text = render_queue(rows, POLICY)
    assert text.index("#2 Small fix") < text.index("#3 Big change")
    assert "### triage: ready (2)" in text and "### Not reviewed yet (1)" in text


def test_the_queue_groups_prs_that_close_the_same_issue():
    """B5 in #50: open PRs closing the same issue are listed together first, and
    each one's line names the others. A PR whose links weren't read (None), or
    that links an issue twice, isn't grouped by it."""
    first = facts(number=165, title="Match labels whatever the case", linked_issues=[132])
    second = facts(number=253, title="fix(review): match skip_labels whatever the case", linked_issues=[132, 132])
    unrelated = facts(number=270, title="Other", linked_issues=[142])
    unknown = facts(number=271, title="Links unknown", linked_issues=None)
    waiting = facts(number=280, title="Also 142", linked_issues=[142, 9])
    rows = [(f, triage(f, [], POLICY)) for f in (first, second, unrelated, unknown)] + [(waiting, None)]
    text = render_queue(rows, POLICY)
    head, rest = text.split("### triage: ready")
    assert ("### Open PRs for the same issue (2)\n\n- #132: #165 (`triage: ready`), #253 (`triage: ready`)\n"
            "- #142: #270 (`triage: ready`), #280 (not reviewed yet)\n") in head
    assert "- #165 Match labels whatever the case · +20/−4 · same issue as #253 ·" in rest
    assert "- #253 fix(review): match skip_labels whatever the case · +20/−4 · same issue as #165 ·" in rest
    assert "- #280 Also 142 · same issue as #270\n" in rest
    assert "- #271 Links unknown · +20/−4 ·" in rest and "#9" not in text
    assert "same issue" not in render_queue([(first, triage(first, [], POLICY)), (unrelated, None)], POLICY)


def test_a_queue_line_names_five_of_the_other_prs_for_its_issue():
    rows = [(facts(number=n, title="Fix", linked_issues=[9]), None) for n in range(1, 101)]
    text = render_queue(rows, POLICY)
    assert "- #1 Fix · same issue as #2, #3, #4, #5, #6 and 94 more\n" in text
    assert "- #7 Fix · same issue as #1, #2, #3, #4, #5 and 94 more\n" in text
    assert "and" not in render_queue(rows[:6], POLICY).split("### Not reviewed yet")[1]


OVERLAPPING = parse_policy("triage:\n  overlapping_prs: true\n")


def edit(*lines, at=10, path="src/dates.py", head=None):
    return f"{head or f'diff --git a/{path} b/{path}'}\n--- a/{path}\n+++ b/{path}\n@@ -{at},9 +{at},9 @@\n" + "".join(f"{line}\n" for line in lines)


def changed(*diffs, base="main"):
    return changed_lines(parse_diff("".join(diffs)), base, POLICY)


def test_a_changed_line_is_known_by_its_file_and_what_is_before_it():
    line = changed(edit(" a", " b", " c", "-old", "+new"))
    assert len(line) == 8
    # Another start commit gives the line another number, and another PR changes it in another way or with the one before it.
    assert changed(edit(" a", " b", " c", "-old", at=300)) == line
    assert line in changed(edit(" a", " b", "-c", "+C", "-old", "+other"))
    assert line in changed(edit(" z", " a", "+more", " b", " c", "-old"))  # the hunk starts earlier
    renamed = "diff --git a/src/dates.py b/src/when.py\nsimilarity index 90%\nrename from src/dates.py\nrename to src/when.py"
    assert changed(edit(" a", " b", " c", "-old", head=renamed).replace("+++ b/src/dates.py", "+++ b/src/when.py")) == line
    deleted = "diff --git a/src/dates.py b/src/dates.py\ndeleted file mode 100644"
    assert line in changed(edit("-a", "-b", "-c", "-old", head=deleted).replace("+++ b/src/dates.py", "+++ /dev/null"))
    # The same text elsewhere is another line.
    for other in (edit(" x", " b", " c", "-old"), edit(" a", " b", " c", "-old", path="src/other.py")):
        assert changed(other) != line and len(changed(other)) == 8
    assert changed(edit(" a", " b", " c", "-old"), base="1.x") != line


def test_only_lines_that_were_there_and_that_the_review_reads_count_as_changed():
    assert changed(edit(" a", " b", " c", "+new")) == ""
    assert changed(edit(" a", "-old", "+new", path="package-lock.json")) == ""
    assert changed("diff --git a/logo.png b/logo.png\nindex 1..2 100644\nBinary files a/logo.png and b/logo.png differ\n") == ""
    assert len(changed(edit(*(f"-{n}" for n in range(MAX_LINES))))) == 8 * MAX_LINES
    assert changed(edit(*(f"-{n}" for n in range(MAX_LINES + 1)))) == ""


def test_a_queue_line_names_the_prs_by_others_that_change_the_same_lines():
    first, second = facts(number=1, lines={"a", "b", "c", "d"}), facts(number=2, author="erin", lines=set("d123456789"))
    rows = [(first, triage(first, [], POLICY)), (second, None)]
    text = render_queue(rows, OVERLAPPING)
    assert "- #1 Fix parsing · +20/−4 · same issue as #2 · changes some of the same lines as #2 · CI passes.;" in text
    assert "- #2 Fix parsing · same issue as #1 · changes some of the same lines as #1\n" in text
    assert "same lines" not in render_queue(rows, POLICY)  # off by default
    # Not for less than a quarter of the smaller PR, one author's own, or a PR with nothing to compare.
    for more in ({"lines": set("d1234")}, {"lines": set("d123"), "author": "dana"}, {"lines": set()}):
        text = render_queue([(facts(number=1, lines=set("abcde")), None), (facts(**{"number": 2, "author": "erin", **more}), None)], OVERLAPPING)
        assert "same lines" not in text, more
    rows = [(facts(number=n, author=f"a{n}", linked_issues=[], lines={"a"}), None) for n in range(1, 101)]
    assert "- #1 Fix parsing · changes some of the same lines as #2, #3, #4, #5, #6 and 94 more\n" in render_queue(rows, OVERLAPPING)


def test_an_approved_pr_isnt_waiting_for_a_maintainer_when_stratum_says_what_to_fix():
    pull = {"user": {"login": "dana"}, "comments": [], "mergeable": "MERGEABLE", "open_threads": False,
            "reviews": [{"state": "APPROVED", "on_head": True, "submitted_at": "2026-01-02T00:00:00Z", "user": {"login": "erin"}}]}
    protected = Finding("Protected path changed", "x", "medium", "maintainability", "ci.yml", source="check", rule="path/protected", needs_human=True)
    for ci, turn in ((CI.PASSED, "approved by a maintainer"), (CI.FAILED, ""), (CI.HELD, "")):
        assert whose_turn(pull, triage(facts(ci=ci), [], POLICY)) == turn
        # The label is "needs a maintainer", with or without something for the author to fix as well.
        assert whose_turn(pull, triage(facts(ci=ci), [protected], POLICY)) == whose_turn(pull, triage(facts(ci=ci), [protected], SECTIONS)) == turn
    assert whose_turn({**pull, "open_threads": None}, None) == whose_turn({**pull, "reviews": None}, None) == ""  # not known
    assert whose_turn({**pull, "mergeable": "CONFLICTING"}, None) == "merge conflict for the author to resolve"


def test_a_queue_line_says_whose_turn_it_is_before_the_reasons():
    first, second = facts(number=1, turn="approved by a maintainer"), facts(number=2, turn="waiting for the author: changes requested")
    text = render_queue([(first, triage(first, [], POLICY)), (second, None)], POLICY)
    assert "- #1 Fix parsing · +20/−4 · same issue as #2 · approved by a maintainer · CI passes.;" in text
    assert "- #2 Fix parsing · same issue as #1 · waiting for the author: changes requested\n" in text
    assert "done already" not in render_queue([(facts(done=True, linked_issues=[]), None)], POLICY)  # it closes another repository's issue


def test_the_queue_starts_with_the_prs_that_are_ready_to_merge_the_first_approved_first():
    def pr(number, approved_at=None, findings=(), **more):
        pull = facts(**{"number": number, "title": f"PR {number}", "linked_issues": [], "approved_at": approved_at, **more})
        return pull, triage(pull, list(findings), POLICY)

    protected = Finding("Protected path changed", "x", "medium", "workflow", "ci.yml", source="check", rule="paths/always-human", needs_human=True)
    unlisted = pr(8)
    rows = [pr(9, "2026-01-03T09:00:00Z"), unlisted, pr(7, "2026-01-02T00:00:00Z", additions=900), (facts(number=5, linked_issues=[12]), None),
            pr(6, "2026-01-03T09:00:00Z", [protected], title="PR 6 @octocat " + "x" * 80, linked_issues=[12]),
            pr(4, "2026-01-04T00:00:00Z", done=True, linked_issues=[13])]
    text = render_queue(rows, POLICY)
    _, first, second, *_ = text.split("### ")
    assert first.startswith("Ready to merge (4)\n\n") and second.startswith("Open PRs for the same issue (1)")
    # Two approved at the same moment go by their number, whatever their size or label.
    assert re.findall(r"^- #(\d+) ", first, re.M) == ["7", "6", "9", "4"]
    assert "- #7 PR 7 · +900/−4 · CI passes.;" in first and "- #6 PR 6 `@octocat`" in first and "x" * 70 not in first
    assert "· same issue as #5 · Protected path changed (`ci.yml`).\n" in first
    # Listed once, and named as what they are where the queue compares PRs.
    assert re.findall(r"^- #(\d+) [^(\n]*$", text.split("### ", 2)[2], re.M) == ["8", "5"] and "needs a maintainer" not in text
    assert "- #12: #5 (not reviewed yet), #6 (ready to merge)\n" in text and "- #4 (ready to merge): #13\n" in text
    assert "Ready to merge" not in render_queue([unlisted], POLICY)


def test_the_queue_pings_nobody_named_in_a_title():
    titled = facts(number=5, title="Ping @acme/security-team and @octocat")
    text = render_queue([(titled, triage(titled, [], POLICY)), (facts(number=6, title="cc @mona"), None)], POLICY)
    assert "Ping `@acme`/security-team and `@octocat`" in text and "#6 cc `@mona`" in text


@pytest.mark.parametrize("title, shown", [
    ("Fix ` thing @octocat", "Fix ` thing ``@octocat``"),
    ("Fix typo, thanks @a@octocat", "Fix typo, thanks `@a@octocat`"),
    ("`` @a-@octocat fix", "`` `@a-@octocat` fix"),
    ("_Thanks to all_@octocat", "_Thanks to all_`@octocat`"),
    ("<b title='`'>@octocat`", "&lt;b title='`'>@octocat`"),  # with the tag gone, the backticks are a code span
    ("<details> fold the rest", "&lt;details> fold the rest"),
    ("<!-- hide the rest", "&lt;!-- hide the rest"),
    ("Make `Vec<T>` Send", "Make `Vec<T>` Send"),
])
def test_a_title_in_the_queue_pings_nobody_and_folds_nothing(title, shown):
    titled = facts(number=5, title=title)
    text = render_queue([(titled, triage(titled, [], POLICY)), (facts(number=6, title=title, linked_issues=[]), None)], POLICY)
    assert f"- #5 {shown} · +20/−4" in text and f"- #6 {shown}\n" in text


def test_a_title_cut_inside_code_leaves_the_rest_of_its_line_as_it_is():
    titled = facts(number=5, title=f"Keep the comma after {'a ' * 26}`**kwargs`", linked_issues=[])
    protected = Finding("Protected path changed", "x", "medium", "workflow", "ci.yml", source="check", rule="paths/always-human", needs_human=True)
    lines = render_queue([(titled, triage(titled, [protected], POLICY)), (facts(number=6, title=titled.title), None)], POLICY).splitlines()
    [line] = [line for line in lines if line.startswith("- #5 ")]
    assert "a `**kwar` · +20/−4" in line and line.endswith("Protected path changed (`ci.yml`).")
    assert any(line.endswith("a `**kwar`") for line in lines if line.startswith("- #6 "))


def test_the_queue_pings_nobody_named_in_the_reasons():
    pr = facts(number=5)
    result = triage(pr, [], POLICY, matches_description="no", mismatch="It also emails @octocat.")
    assert "emails `@octocat`." in render_queue([(pr, result)], POLICY)


def test_text_cut_short_closes_its_code_span():
    """A cut inside a file's name would leave the rest of the name as Markdown."""
    path = f"db/{'a ' * 80}**x**.sql"
    protected = Finding("Protected path changed", "x", "medium", "workflow", path, source="check", rule="paths/always-human", needs_human=True)
    result = triage(facts(), [protected], POLICY)
    assert result.reasons == [f"Protected path changed (`{path}`)."]
    [line] = [line for line in render_queue([(facts(), result)], POLICY).splitlines() if line.startswith("- #1 ")]
    assert line.count("`") == 2 and line.endswith("`")
    named = Finding(f"New dependency: `{'n' * 190}`", "x", "critical", "security", "a.py", source="check", rule="deps/new")
    [reason, *_] = triage(facts(), [named], POLICY).reasons
    assert reason.count("`") == 2 and reason.endswith("`.")
