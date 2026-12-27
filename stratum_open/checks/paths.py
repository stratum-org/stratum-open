"""Files the policy says a maintainer always reviews (`always_human.paths`)."""

from __future__ import annotations

from stratum_open.diff import FileDiff
from stratum_open.findings import Finding
from stratum_open.policy import POLICY_PATH, AlwaysHuman, Policy
from stratum_open.util import in_code


def check(files: list[FileDiff], policy: Policy) -> list[Finding]:
    # Without paths of its own a project has the default ones, often with no policy file at all: don't say that it chose them.
    chosen = "always_human.paths" in policy.explicit or policy.always_human.paths != AlwaysHuman().paths
    findings = []
    for file in files:
        # A rename counts from either side: moving a file out of a protected
        # folder takes its protection away, which needs review too.
        protected = [path for path in (file.path, file.old_path) if path and policy.needs_human(path)]
        if not protected:
            continue
        findings.append(Finding(
            title="Protected path changed",
            detail=(
                f"{in_code(protected[0])} is protected by this project's policy (`always_human.paths`), "
                "so a maintainer must review this change before it merges."
                if chosen else
                f"{in_code(protected[0])} is protected by default, so a maintainer must review this change before it merges. "
                f"A project can choose other paths with `always_human.paths` in `{POLICY_PATH}`."
            ),
            severity="medium",
            category="workflow",
            path=file.path,
            source="check",
            rule="paths/always-human",
            confidence=1.0,
            needs_human=True,
        ))
    return findings
