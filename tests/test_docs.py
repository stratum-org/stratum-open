"""The docs in docs/ say what the code does. These tests compare the parts a
change most often leaves behind: every policy key with its default and
choices, every rule, command-line option, Action input and environment
variable, and every link between the pages.

The figures the pages quote are checked in test_results_page.py, and the
stored fields in test_data_page.py."""

from __future__ import annotations

import re
from dataclasses import fields, is_dataclass
from pathlib import Path

import pytest
import yaml

from stratum_open.policy import _CHOICES, _META, Policy
from stratum_open.storage import SCHEMA_VERSION

ROOT = Path(__file__).parent.parent
DOCS = ROOT / "docs"
PAGES = sorted(DOCS.glob("*.md"))
SOURCES = sorted((ROOT / "stratum_open").rglob("*.py"))
CODE_BLOCK = re.compile(r"^(`{3,})[^\n]*\n.*?^\1[ \t]*$", re.M | re.S)


def page(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


# ── the policy ───────────────────────────────────────────────────────────


def policy_defaults(obj=None, prefix: str = "") -> dict[str, object]:
    obj = Policy() if obj is None else obj
    found: dict[str, object] = {}
    for spec in fields(obj):
        if not prefix and spec.name in _META:
            continue
        value = getattr(obj, spec.name)
        found |= policy_defaults(value, f"{prefix}{spec.name}.") if is_dataclass(value) else {f"{prefix}{spec.name}": value}
    return found


def written(key: str, value: object) -> str:
    """A default as the page writes it, the way the policy file would."""
    if key == "review.ignore_paths":
        return "See below"  # too long for a table: `test_the_default_ignore_paths...` reads it where it is
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    if isinstance(value, tuple):
        return "`{}`" if key == "boundaries.modules" else f"`[{', '.join(value)}]`"
    return '`""`' if value == "" else f"`{value}`"


def policy_rows() -> dict[str, tuple[str, str]]:
    rows = re.findall(r"^\| `([\w.]+)`(?: †)? \| (.+?) \| (.+) \|$", page("policy.md"), re.M)
    return {key: (default, text) for key, default, text in rows}


def test_the_policy_page_has_every_key_with_its_default():
    assert {key: default for key, (default, _) in policy_rows().items()} == {key: written(key, value) for key, value in policy_defaults().items()}


def test_the_policy_page_names_every_choice_of_a_key():
    rows = policy_rows()
    missing = [f"{'.'.join(path)}: {choice}" for path, choices in _CHOICES.items() if path[0] != "commands"
               for choice in choices if f"`{choice}`" not in " ".join(rows[".".join(path)])]
    assert not missing


@pytest.mark.parametrize("name", ["policy.md", "tuning.md"])
def test_the_default_ignore_paths_are_the_ones_the_page_lists(name):
    text = page(name)
    missing = [pattern for pattern in Policy().review.ignore_paths if f'"{pattern}"' not in text]
    assert not missing


# ── rules, options, inputs, variables ────────────────────────────────────


def test_the_checks_page_has_every_rule():
    source = "\n".join(path.read_text(encoding="utf-8") for path in SOURCES)
    rules = set(re.findall(r'"((?:agents|boundaries|checks|code|deps|heuristic|install|paths|tests|unicode|workflow)/[a-z-]+)"', source))
    # heuristics.py puts its rules' names together.
    heuristics = (ROOT / "stratum_open" / "checks" / "heuristics.py").read_text(encoding="utf-8")
    rules |= {f"heuristic/{name}" for name in re.findall(r'^\s+file, "([a-z-]+)",', heuristics, re.M)}
    text = page("checks.md")
    assert len(rules) > 40  # the patterns above still find them
    assert not sorted(rule for rule in rules if f"`{rule}`" not in text)
    listed = set(re.findall(r"^\| `([a-z]+/[a-z-]+)` \|", text, re.M))
    assert not sorted(listed - rules), "the page has rules the code doesn't"


def test_the_checks_page_says_that_a_malicious_package_needs_a_maintainer():
    """triage.md sends readers there for the findings that make a PR "needs a maintainer"."""
    [said] = [line for line in page("checks.md").splitlines() if line.startswith("`deps/malicious`")]
    assert "needs a maintainer" in said


def test_the_command_line_page_has_every_command_and_review_option():
    source = (ROOT / "stratum_open" / "cli.py").read_text(encoding="utf-8")
    text = page("cli.md")
    commands = re.findall(r'sub\.add_parser\("([a-z-]+)"', source)
    options = re.findall(r'review\.add_argument\("(--[a-z-]+)"', source)
    assert "review" in commands and "--local" in options
    assert not [name for name in commands if not re.search(rf"^\|[^|]*`{name}\b", text, re.M)]
    assert not [name for name in options if not re.search(rf"^\| `{name}\b", text, re.M)]


def test_the_configuration_page_has_every_input_of_the_action():
    inputs = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))["inputs"]
    listed = set(re.findall(r"^\| `([a-z-]+)` \|", page("configuration.md"), re.M))
    assert listed == set(inputs)


def test_the_configuration_page_has_every_environment_variable():
    # Names in quotes are read from the environment, or passed to it; `STRATUM_*` in a comment isn't one.
    source = "\n".join(path.read_text(encoding="utf-8") for path in SOURCES)
    names = set(re.findall(r'"(STRATUM_[A-Z_]*[A-Z])"', source))
    assert "STRATUM_MODEL_ENDPOINT" in names
    assert not sorted(name for name in names if f"`{name}`" not in page("configuration.md"))


# ── links ────────────────────────────────────────────────────────────────


def test_the_upgrading_page_says_to_copy_the_apps_database_first():
    """0.3.0 reads schema version 1 and refuses a newer one, and the first start after it converts the file. A server that's
    stopped leaves its last writes, all of them in a small database, in the -wal file."""
    assert SCHEMA_VERSION > 1 and "copy its database" in page("upgrading.md") and "`/data/stratum.db-wal`" in page("upgrading.md")


def test_the_upgrading_page_gives_the_examples_time_limit():
    """0.3.0's example stopped the job after 60 minutes, and gpt-oss:20b's reviews take about three times as long now."""
    limit = yaml.safe_load((ROOT / "examples" / "stratum.yml").read_text(encoding="utf-8"))["jobs"]["stratum"]["timeout-minutes"]
    assert f"`timeout-minutes` from 60 to {limit}" in page("upgrading.md")


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(path: Path) -> set[str]:
    text = CODE_BLOCK.sub("", path.read_text(encoding="utf-8"))
    return {slug(heading) for heading in re.findall(r"^#{1,6} (.+)$", text, re.M)}


@pytest.mark.parametrize("path", [ROOT / "README.md", *PAGES], ids=lambda path: path.name)
def test_links_to_files_and_headings_lead_somewhere(path):
    text = CODE_BLOCK.sub("", path.read_text(encoding="utf-8"))
    broken = []
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if re.match(r"[a-z]+:", target):
            continue
        name, _, anchor = target.partition("#")
        linked = (path.parent / name).resolve() if name else path
        if not linked.exists() or (anchor and linked.suffix == ".md" and anchor not in anchors(linked)):
            broken.append(target)
    assert not broken


def test_the_readme_links_only_full_addresses():
    """PyPI shows the README as the project's page, without the repository's files."""
    text = CODE_BLOCK.sub("", (ROOT / "README.md").read_text(encoding="utf-8"))
    targets = [link or attribute for link, attribute in re.findall(r"\]\(([^)\s]+)\)|(?:href|src)=\"([^\"]+)\"", text)]
    assert not [target for target in targets if not re.match(r"https://|#", target)]
    files = re.findall(r"https://(?:github\.com/stratum-org/stratum-open/blob|raw\.githubusercontent\.com/stratum-org/stratum-open)/main/([^)\s\"#]+)", text)
    assert files  # the pattern still finds them
    assert not [name for name in files if not (ROOT / name).exists()]


def site_anchor(heading: str) -> str:
    """The anchor the docs site gives a heading, which isn't always GitHub's."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).lower()
    return re.sub(r"^[-0-9]+|-+$", "", re.sub(r"[^a-z0-9]+", "-", text))


LINKING = ["README.md", "CONTRIBUTING.md", "pyproject.toml", "policy.example.yml", ".pre-commit-hooks.yaml", "examples/stratum.yml",
           "examples/gitlab-ci.yml", "stratum_open/app.py"]


@pytest.mark.parametrize("name", LINKING)
def test_links_to_the_docs_site_lead_to_a_page_and_heading(name):
    links = re.findall(r"https://stratum-open\.readthedocs\.io/en/latest/(?:([\w-]+)\.html(?:#([\w-]+))?)?", (ROOT / name).read_text(encoding="utf-8"))
    assert links  # the pattern still finds them
    broken = []
    for linked, anchor in links:
        path = DOCS / f"{linked or 'index'}.md"
        headings = re.findall(r"^#{1,6} (.+)$", CODE_BLOCK.sub("", path.read_text(encoding="utf-8")), re.M) if path.exists() else []
        if not path.exists() or (anchor and anchor not in {site_anchor(heading) for heading in headings}):
            broken.append(f"{linked}#{anchor}")
    assert not broken


def test_every_page_is_in_the_table_of_contents():
    tree = "\n".join(re.findall(r"```\{toctree\}\n(.*?)```", page("index.md"), re.S)).split()
    assert not sorted({path.stem for path in PAGES} - {"index"} - set(tree))
