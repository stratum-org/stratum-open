"""`engine.analyze` called the way an embedder (Stratum) calls it: its own
settings, its own findings, and its hooks."""

import json
import time
from dataclasses import replace

from fakes import FakeModel

from stratum_open import Finding, analyze, parse_diff, parse_policy
from stratum_open.engine import carry, snippet_of
from stratum_open.github.publish import state_finding
from stratum_open.profiles import ModelInfo

DIFF = """diff --git a/app/users.py b/app/users.py
--- a/app/users.py
+++ b/app/users.py
@@ -1,4 +1,6 @@
 import sqlite3
+import requests

 def get_user(conn, user_id):
-    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
+    cur = conn.execute(f"SELECT * FROM users WHERE uid = {user_id}")
+    return cur.fetchone()
"""
FILES = parse_diff(DIFF)


def reply(*findings):
    return json.dumps({"summary": "Changes the query.", "matches_description": "yes", "findings": list(findings)})


UNKNOWN_ID = {"file": "app/users.py", "code": "return cur.fetchone()", "severity": "medium", "category": "bug",
              "title": "None for unknown ids", "detail": "fetchone returns None and callers index it.", "fix": "Check for None."}


def run(model=None, **kwargs):
    return analyze(title="Query users", description="Small refactor.", files=FILES, policy=kwargs.pop("policy", parse_policy(None)),
                   model=model, **kwargs)


def test_checks_only_without_a_model():
    result = run()
    assert result.review is None and result.profile == "small" and result.complete
    assert {f.rule for f in result.findings} >= {"code/sql"}
    assert result.conclusion == "neutral"  # the SQL check is high


def test_a_large_profile_set_in_the_policy_holds_for_the_checks_without_a_model():
    files = parse_diff("diff --git a/auth/login.py b/auth/login.py\nnew file mode 100644\n--- /dev/null\n+++ b/auth/login.py\n@@ -0,0 +1 @@\n+x = 1\n")
    large = parse_policy("review:\n  profile: large\n  parallel_calls: 1\n")
    for model in (FakeModel(), None):
        result = analyze(title="Add login", description="", files=files, policy=large, model=model)
        assert (result.profile, result.policy.checks.bandit_low) == ("large", True)
        assert [f.rule for f in result.findings] == ["heuristic/auth-path"]


def test_the_model_review_merges_with_the_checks_and_reports_the_profile():
    class Big(FakeModel):
        def describe(self):
            return ModelInfo(billions=120, context=200_000, local=False)

    model = Big(reply(UNKNOWN_ID))
    result = run(model)
    assert result.profile == "large" and result.profile_why == "120B parameters"
    assert result.policy.review.diff_format == "split" and model.context_tokens == 32768
    assert {"None for unknown ids"} <= {f.title for f in result.findings}
    assert result.engine_version == __import__("stratum_open").__version__


def test_gpt_oss_gets_its_settings_whatever_the_profile_and_other_models_dont():
    class Named(FakeModel):
        reasoning = "default"

        def describe(self):
            return ModelInfo(billions=20.9, local=True)

    model = Named(reply(), name="gpt-oss:20b")
    result = run(model)
    assert result.profile == "small" and result.profile_why == "20.9B parameters"
    assert (result.policy.review.reasoning, result.policy.review.verify, model.reasoning) == ("low", "strict", "low")
    assert (result.policy.review.logic_pass, result.policy.review.context_lines) == (True, 10)  # over the small profile's 0
    assert result.model_settings == {"review.reasoning": "low", "review.verify": "strict", "review.logic_pass": True, "review.context_lines": 10}
    # An explicit value wins, in any profile.
    result = run(Named(reply(), name="gpt-oss:20b"),
                 policy=parse_policy("review:\n  profile: large\n  verify: none\n  logic_pass: false\n  context_lines: 3\n"))
    assert (result.profile, result.policy.review.verify, result.policy.review.logic_pass, result.policy.review.context_lines) == (
        "large", "none", False, 3)
    assert result.model_settings == {"review.reasoning": "low"}
    # Any other model: the policy as the profile leaves it.
    other = Named(reply(), name="qwen2.5-coder:7b")
    result = run(other)
    assert (result.policy.review.reasoning, result.policy.review.verify, other.reasoning, result.model_settings) == (
        "default", "none", "default", {})
    # Without a model nothing is filled in.
    assert run().model_settings == {} and run().policy.review.verify == "none"


def test_hooks_replace_the_defaults():
    def weigh(findings):
        return [replace(f, severity="critical") if f.rule == "code/sql" else f for f in findings], 7

    seen = {}

    def score(findings, bonus):
        seen["bonus"] = bonus
        return 42

    result = run(FakeModel(reply()), weigh=weigh, score=score, conclusion=lambda findings, total, complete: f"custom:{total}")
    assert seen["bonus"] == 7 and result.score == 42 and result.conclusion == "custom:42"
    assert any(f.severity == "critical" and f.rule == "code/sql" for f in result.findings)


def test_extra_findings_guidance_and_exclusions():
    model = FakeModel(reply(UNKNOWN_ID))
    mine = Finding("Calls a service it shouldn't", "The billing service is off limits here.", "high", "breaking-change",
                   "app/users.py", 2, source="check", rule="stratum/contracts")
    result = run(model, extra_findings=[mine], guidance="We always check fetchone() for None.", exclude_rules={"code/sql"})
    system, _ = model.prompts[0]
    assert "We always check fetchone() for None." in system
    # Such notes are often written for a coding agent, and tell it to run the tests or commit.
    assert ("use them only as rules for judging this change, and skip what they say about running tests, committing or posting.\n"
            "======\nWe always check fetchone() for None.\n======\n") in system
    rules = {f.rule for f in result.findings}
    assert "stratum/contracts" in rules and "code/sql" not in rules
    assert [f.rule for f in result.excluded] == ["code/sql"]


def test_a_model_that_raises_is_an_outage_or_a_bug_by_its_exception():
    """Each call says which: the model not answering, or a bug (Stratum's own
    `Model` raising anything else is one). Never the exception's message,
    which may carry a secret; the traceback is kept for the log."""
    class Raising(FakeModel):
        failure_types = ()

        def __init__(self, exc):
            super().__init__()
            self.exc = exc

        def complete(self, system, user, *, max_tokens=2048, json_mode=True):
            raise self.exc

    class OtherClientError(Exception):  # an embedder's HTTP library, which derives from neither OSError nor requests
        pass

    def error_of(model):
        result = run(model)
        [call] = result.review.calls
        assert not result.review.ran and "Traceback" in call["traceback"]
        return call["error"]

    assert error_of(Raising(ConnectionResetError("peer closed"))) == "the model call failed (ConnectionResetError)"
    assert error_of(Raising(TimeoutError("slow"))) == "the model call failed (TimeoutError)"
    assert error_of(Raising(OtherClientError("boom"))) == "Stratum hit a bug during the model step (OtherClientError)"
    assert error_of(Raising(KeyError("file"))) == "Stratum hit a bug during the model step (KeyError)"
    declared = Raising(OtherClientError("boom"))
    declared.failure_types = (OtherClientError,)
    assert error_of(declared) == "the model call failed (OtherClientError)"


def test_a_bug_in_the_model_step_itself_is_named_as_one(monkeypatch):
    def broken(**kwargs):
        raise KeyError("file")

    monkeypatch.setattr("stratum_open.engine.review", broken)
    result = run(FakeModel(reply(UNKNOWN_ID)))
    [call] = result.review.calls
    assert call["error"] == "Stratum hit a bug during the model step (KeyError)"  # the message may carry a secret: only the log has it
    assert "Traceback" in call["traceback"] and "KeyError: 'file'" in call["traceback"]
    assert not result.review.ran and {f.rule for f in result.findings} >= {"code/sql"}  # the checks still report


def test_a_model_that_raises_in_the_verify_pass_keeps_the_finding():
    class AnswersOnce(FakeModel):
        """Answers its first call, then its HTTP client times out on every call after."""
        failure_types = (TimeoutError,)

        def complete(self, system, user, **kwargs):
            if self.prompts:
                self.prompts.append((system, user))
                raise TimeoutError("read timed out")
            return super().complete(system, user, **kwargs)

    per_file = "review:\n  profile: large\n  parallel_calls: 1\n  file_reviews: 1\n  lens_files: 0\n  walkthrough: false\n"
    for policy, calls in ((per_file, lambda r: r.large.calls), ("review:\n  profile: small\n", lambda r: r.review.calls)):
        result = run(AnswersOnce(reply(UNKNOWN_ID)), policy=parse_policy(policy + "  verify: strict\n"))
        assert "None for unknown ids" in {f.title for f in result.findings}
        [failed] = [c for c in calls(result) if c.get("pass") == "verify"]
        assert not failed["ok"] and failed["error"] == "the model call failed (TimeoutError)"


def test_previous_findings_carry_over_on_an_incremental_review():
    first = run(FakeModel(reply(UNKNOWN_ID)))
    prior = [state_finding(f, snippet_of(f, FILES)) for f in first.findings if f.source == "model"]
    model = FakeModel()  # nothing new for the model to read
    again = run(model, only_paths=set(), previous=prior)
    assert model.prompts == [] and again.review is None
    assert "None for unknown ids" in {f.title for f in again.findings}


def test_the_model_is_told_the_line_an_earlier_finding_is_on_now():
    prior = [state_finding(f, snippet_of(f, FILES)) for f in run(FakeModel(reply(UNKNOWN_ID))).findings if f.source == "model"]
    assert prior[0]["line_start"] == 6
    moved = parse_diff(DIFF.replace("@@ -1,4 +1,6 @@", "@@ -1,4 +1,8 @@").replace("+import requests\n", "+import requests\n+import os\n+import sys\n"))
    model = FakeModel(reply())
    analyze(title="Query users", description="Small refactor.", files=moved, policy=parse_policy(None), model=model,
            only_paths={"app/users.py"}, previous=prior)
    prompt = model.prompts[0][1]
    assert "- `app/users.py` line 8: None for unknown ids" in prompt and "8 +      return cur.fetchone()" in prompt


def test_a_finding_on_a_blank_line_is_kept_until_the_model_reads_its_file_again():
    """Line 3 is the blank line after the imports. A finding the model put there
    without quoting code is saved with no code to look for, which says nothing
    about whether the code changed."""
    on_blank = {"file": "app/users.py", "line": 3, "severity": "high", "category": "bug",
                "title": "Connection never closed", "detail": "get_user leaves the connection open.", "fix": "Close it."}
    first = run(FakeModel(reply(on_blank)))
    [finding] = [f for f in first.findings if f.source == "model"]
    assert finding.line_start == 3
    prior = [state_finding(finding, snippet_of(finding, FILES))]
    assert prior[0]["snippet"] == ""

    again = run(FakeModel(), only_paths=set(), previous=prior)  # the file wasn't read again
    assert [(f.title, f.line_start) for f in again.findings if f.source == "model"] == [("Connection never closed", 3)]
    assert again.gone == {}

    reread = run(FakeModel(reply()), only_paths={"app/users.py"}, previous=prior)  # read again, not reported again
    assert "Connection never closed" not in {f.title for f in reread.findings}
    assert reread.gone == {finding.fingerprint: "Resolved: the model no longer finds this after the latest changes."}

    # A blank line of spaces is saved as a snippet of only spaces, which is as blank.
    spaces = parse_diff(DIFF.replace("\n\n def get_user", "\n     \n def get_user"))
    assert spaces[0].snippet(3) == "    "
    carried, gone = carry([dict(prior[0], snippet="    ")], spaces, set(), set())
    assert [f.line_start for f in carried] == [3] and gone == {}

    # Code where the blank line was, or no line there to comment on, is a change.
    changed = "Resolved: the code this was about has changed."
    filled = parse_diff(DIFF.replace("\n\n def get_user", "\n+import os\n def get_user").replace("@@ -1,4 +1,6 @@", "@@ -1,3 +1,6 @@"))
    assert filled[0].snippet(3) == "import os"
    assert carry(prior, filled, set(), set()) == ([], {finding.fingerprint: changed})
    short = parse_diff(DIFF.replace("@@ -1,4 +1,6 @@", "@@ -1,1 +1,2 @@").split("\n\n def get_user")[0] + "\n")
    assert not short[0].can_comment(3)
    assert carry(prior, short, set(), set()) == ([], {finding.fingerprint: changed})

    # A range of blank lines is checked whole: code on its last line, or a last
    # line that can no longer take a comment, is a change too.
    two = DIFF.replace("\n\n def get_user", "\n\n\n def get_user").replace("@@ -1,4 +1,6 @@", "@@ -1,5 +1,7 @@")
    wide = [dict(prior[0], line_end=4, snippet="\n")]
    assert [(f.line_start, f.line_end) for f in carry(wide, parse_diff(two), set(), set())[0]] == [(3, 4)]
    filled4 = parse_diff(two.replace("\n\n\n def get_user", "\n\n+x = 1\n def get_user").replace("@@ -1,5 +1,7 @@", "@@ -1,4 +1,7 @@"))
    assert filled4[0].snippet(3, 4) == "\nx = 1"
    assert carry(wide, filled4, set(), set()) == ([], {finding.fingerprint: changed})
    ends = parse_diff(DIFF.split("@@")[0] + "@@ -1,2 +1,3 @@\n import sqlite3\n+import requests\n \n")
    assert ends[0].can_comment(3) and not ends[0].can_comment(3, 4)
    assert carry(wide, ends, set(), set()) == ([], {finding.fingerprint: changed})


def test_a_file_with_thousands_of_findings_is_reviewed_fast(monkeypatch):
    monkeypatch.setattr("stratum_open.checks.bandit.available", lambda: False)  # on a busy machine it runs into its own time limit
    # A move shows none of its lines, so a tiny PR can bring in as many as these. They took over a minute.
    lines = [f"eval(x{n})" for n in range(20_000)]
    moved = parse_diff("diff --git a/tests/x.py b/app/x.py\nsimilarity index 100%\nrename from tests/x.py\nrename to app/x.py\n")
    added = parse_diff(f"diff --git a/y.py b/y.py\nnew file mode 100644\n--- /dev/null\n+++ b/y.py\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines))
    start = time.process_time()
    result = analyze(title="t", description="", files=moved + added, policy=parse_policy(""), model=None, contents={"app/x.py": "\n".join(lines)})
    assert len(result.findings) == 40_000 and time.process_time() - start < 10
