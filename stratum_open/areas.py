"""The part of a project a changed file is in, from its path alone: the areas
where a small mistake costs the most. The `large` profile reviews these files
first and tells the model why each one matters."""

from __future__ import annotations

import re

from stratum_open.repo.hotspots import generated as looks_generated

# Each area's markers. A marker of letters only is a word: it matches a whole
# word of the path, so "token" finds access_token.py but not tokenizer.py or
# design-tokens.css. Any other marker is matched anywhere in the lowercased
# path; one that starts with "/" must start a folder or file name.
AREAS: dict[str, tuple[str, ...]] = {
    "auth": ("auth", "authn", "authz", "authenticate", "authentication", "authenticator", "authorize", "authorization",
             "oauth", "login", "logout", "permission", "permissions", "/policies/", "jwt", "token"),
    "config": ("config", "configs", "configuration", "config.", ".env", "settings", "docker", "dockerfile", "compose",
               "nginx", "vercel"),
    "migration": ("migrate", "migration", "migrations", "schema", "schemas", "model", "models", "sql"),
    "workflow": (".github/workflows", ".gitlab-ci", ".circleci", "jenkinsfile", "/ci/", "/ci.", "pipeline", "pipelines",
                 "deploy", "deployment", "deployments"),
    "dependency": ("package.json", "package-lock", "requirements", "poetry.lock", "pyproject"),
}

# A test file or folder, which triage counts as tests. It names a whole folder
# or file name, so latest_release.py, contest_entries.py and src/testimonials/
# aren't tests, as substrings like "test_" or "/test" would make them.
_TEST_FOLDER = r"(^|/)(tests?|__tests__)(/|$)|(^|/)[^/]+_tests?/"
_TEST_NAME = r"(^|/)test_[^/]+$|_test\.\w+$|\.(test|spec)\.\w+$"
# Django's tests.py, Rust's tests.rs, user_tests.py, a root test.js. Only code:
# tests.yml is usually the workflow that runs the tests. And test.py only at the
# root: in a package it's more often a module about testing (werkzeug/test.py).
_TEST_CODE = r"(^test|(^|/)tests|_tests)\.(py|rb|php|go|rs|java|kt|swift|cs|exs|c|cc|cpp|[cm]?[jt]sx?)$"
TEST_PATH = re.compile(rf"{_TEST_FOLDER}|(^|/)spec(/|$)|{_TEST_NAME}|{_TEST_CODE}")

# The "tests" area is narrower about spec/ folders: a file in one counts only
# when it's named like a spec (spec/lib/parser_spec.rb). A spec/ folder often
# holds specifications instead, such as spec/openapi.yaml or docs/spec/api.md,
# and the area raises a high "tests weakened" finding when a file in it
# shrinks. Triage only takes a test as evidence the change was checked, so it
# keeps the wider TEST_PATH.
#
# The area also keeps two kinds of file the old substring markers found and
# TEST_PATH doesn't: any other file named test.*, tests.* or *_tests.*, and a
# snapshot or other file named after a test
# (__snapshots__/Button.test.tsx.snap). Losing them would let tests be
# deleted there without a "tests weakened" finding.
_TEST_AREA_ONLY = r"(^|/)tests?\.\w+$|_tests\.\w+$|(^|/)(?>[^/]*\.(test|spec)\.(?=[^/]))[^/]*$"
_TEST_AREA = re.compile(rf"{_TEST_FOLDER}|^(?>.*?/spec/).*[^/]_spec\.\w+$|{_TEST_NAME}|{_TEST_AREA_ONLY}")

# The words of a path: runs of letters or of digits, split where camelCase
# starts a new word (OAuth2Client.java: o, auth, 2, client, java).
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")

WHY = {
    "auth": "Touches authentication or access control paths.",
    "config": "Changes shared runtime configuration or environment-sensitive behavior.",
    "migration": "Modifies schema or data migration behavior.",
    "workflow": "Affects CI or deployment workflow behavior.",
    "dependency": "Changes dependency versions or supply-chain surface area.",
}

GENERATED_NAMES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", ".min.js", ".min.css", ".min.js.map", ".min.css.map")
GENERATED_DIRS = ("dist/", "node_modules/")
BUILD_DIRS = ("build/", "coverage/")  # often a project's own code (src/build/), so the text has to look generated too
CODE_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".sql", ".yml", ".yaml")


def areas(path: str) -> list[str]:
    lowered = "/" + path.lower().lstrip("/")
    words = {word.lower() for word in _WORD.findall(path)}
    found = [name for name, markers in AREAS.items()
             if any(marker in words if marker.isalpha() else marker in lowered for marker in markers)]
    # Last, as it was when "tests" was an entry at the end of AREAS, so the
    # order areas() returns doesn't change.
    if _TEST_AREA.search(lowered):
        found.append("tests")
    return found


def why_it_matters(path: str, found: list[str]) -> str:
    for name in found:
        if name in WHY:
            return WHY[name]
    if path.endswith((".md", ".txt")):
        return "Mostly documentation impact unless the PR depends on process or API contract changes here."
    return "Carries application behavior or review-relevant code changes."


def generated(path: str, text: str = "") -> str:
    """Why a file is noise to review line by line ("" when it isn't). `text`: its new text, or what the PR adds to it."""
    lowered = path.lower()
    if lowered.endswith(GENERATED_NAMES):
        return "a lockfile or minified build output"
    folders = GENERATED_DIRS + (BUILD_DIRS if looks_generated(text) else ())
    if any("/" + folder in "/" + lowered for folder in folders):
        return "a generated build artifact"
    return ""


def priority(path: str, changed_lines: int, found: list[str]) -> int:
    """Higher is reviewed first: the size of the change (up to 40), code over
    prose, and the risky areas above all."""
    score = min(changed_lines, 40)
    if path.lower().endswith(CODE_EXTENSIONS):
        score += 8
    if found:
        score += 20
    if "tests" in found:
        score += 4
    return score
