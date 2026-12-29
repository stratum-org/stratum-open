"""Risky code on the lines a PR adds: secrets, strings run as code or as shell
commands, SQL put together from strings, and CORS opened to every origin.

Each rule matches only shapes it's sure of, so a finding is worth reading but
a quiet run proves little. Lines are judged one at a time: a call or a SQL
string split over several lines is mostly missed. When the whole of a
Python file is at hand, its parser marks the lines inside multi-line strings,
so a docstring's prose isn't read as code. SQL in it that's put together only
from the file's own constants, numbers and quoted values isn't reported, nor in
a whole PHP file SQL that takes in only fixed text, numbers and rows of `?`. Test files are skipped for
everything but token-shaped secrets, which leak just the same from a test.
A file moved to where more of the rules apply (out of `tests/`, or to another
language) is checked in full.
"""

from __future__ import annotations

import ast
import codecs
import functools
import itertools
import re
import warnings

from stratum_open.areas import _WORD
from stratum_open.checks import sql_values_php
from stratum_open.checks.common import basename, checked_lines, extension, is_comment, is_test_path, view
from stratum_open.checks.sql_values import Values
from stratum_open.diff import FileDiff
from stratum_open.findings import Finding

PYTHON = {".py"}
JAVASCRIPT = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
SQL_HOSTS = PYTHON | JAVASCRIPT | {".go", ".java", ".kt", ".scala", ".rb", ".php", ".cs", ".rs"}
DOCS = {".md", ".markdown", ".rst", ".txt", ".adoc"}
# The `/* */` comments a line starts with, and the end of one from the line above, in the languages that have them:
# code can follow, as in `/* istanbul ignore next */ eval(x)`.
_ENDED_COMMENTS = re.compile(r"\s*+(?:\*/|\*.*?\*/)?+(?:\s*/\*.*?\*/)*+")
_BLOCK_COMMENTS = SQL_HOSTS - PYTHON - {".rb"}
# A line longer than this was generated (a minified bundle, a data URI), not written: only the
# secret scan runs on it. The other rules' findings there are noise, and their cost grows with it.
MAX_LINE = 5000


def scope(path: str) -> frozenset[str]:
    """The rules that run on a file at `path`, as `check` below decides them.
    The eval and shell rules know Python and JavaScript, and the SQL rule
    reads Ruby and PHP strings its own way, so those are told apart. Go's shell
    rule isn't listed: it's off by default, and here it would have the other
    rules read the whole of a file renamed to Go from another language. Nor is
    Kotlin's `$name` in SQL, for the same reason: many are converted from Java."""
    ext, test = extension(path), is_test_path(path)
    rules: set[str] = set()
    if not _TEMPLATE_FILE.search(basename(path).lower()):
        rules.add("secret/token")
        if not test:
            rules.add("secret/generated")
            if not _NEAR_TESTS.search(path):
                rules.add("secret/assigned")
            if _ENV_FILE.match(path):
                rules.add("secret/unquoted")
    if not test:
        language = "python" if ext in PYTHON else "javascript" if ext in JAVASCRIPT else None
        if language:
            rules.update({f"eval/{language}", f"shell/{language}"})
        if ext in SQL_HOSTS:
            rules.add(f"sql{ext}" if ext in (".rb", ".php") else "sql")
        if ext not in DOCS:
            rules.add("cors")
    return frozenset(rules)


def check(files: list[FileDiff], contents: dict[str, str] | None = None, *, go_shell: bool = False,
          failed: set[str] | None = None) -> list[Finding]:
    """`go_shell`: read Go for shell commands too. Off by default: about two in
    three of those it finds in public code are true, but nothing to act on.
    `failed` gets the JavaScript files with an `exec()` that may be
    child_process's, when the diff doesn't show and there's no text to say."""
    findings: list[Finding] = []
    for file in files:
        added = checked_lines(file, contents, scope)
        if not added:
            continue
        ext = extension(file.path)
        test = is_test_path(file.path)
        lines = dict(view(file, contents))
        child_process = ext in JAVASCRIPT and any("child_process" in line for line in lines.values())
        other_exec = ext in JAVASCRIPT and _JS_OTHER_EXEC.search("\n".join(lines.values()))
        own_sql_tag = ext in JAVASCRIPT and any(_OWN_SQL_TAG.search(line) for line in lines.values())
        # Inside a docstring the secret scan still reads every word, but the other rules see only
        # the code after the string closes: a docstring that warns against `eval(` runs nothing.
        whole = (contents or {}).get(file.path) is not None or file.status == "added"
        tree = _tree(lines, whole) if ext in PYTHON else None
        starts = _code_starts(lines, tree) if tree else {}
        code_lines = {n: line[starts.get(n, 0):] for n, line in lines.items()} if starts else lines
        values: Values | sql_values_php.Values | None | bool = False  # not read yet: only a line with a SQL finding needs it
        near_tests = _NEAR_TESTS.search(file.path) is not None
        rust_tests = _rust_tests(file, lines, whole) if ext == ".rs" and not test and not near_tests else set()
        for number, text in added:
            shown = text
            in_tests = near_tests or number in rust_tests and lines.get(number) == text
            findings.extend(_secrets(file.path, number, text, lines, test, in_tests))
            # The file's text can be a push behind the diff: trim only a line the two agree on.
            if number in starts and lines.get(number) == text:
                text = text[starts[number]:]
            if ext in _BLOCK_COMMENTS:
                text = _ENDED_COMMENTS.sub("", text, count=1)
            if not text.strip() or is_comment(text) or len(text) > MAX_LINE:
                continue
            if not test:
                findings.extend(_eval(file.path, number, text, ext))
                if go_shell or ext != ".go":
                    findings.extend(shell := _shell(file.path, number, text, ext, code_lines, child_process))
                    if (failed is not None and ext in JAVASCRIPT and not (whole or other_exec or shell)
                            and _shell(file.path, number, text, ext, code_lines, True)):
                        failed.add(file.path)
                if ext in SQL_HOSTS and (sql := _sql(file.path, number, text, ext, own_sql_tag)):
                    if values is False:
                        values = _query_values(lines, whole, ext, tree)
                    if not (values and lines.get(number) == shown and _all_fixed(values, number, text, len(shown) - len(text))):
                        findings.extend(sql)
            if ext not in DOCS and not test:
                findings.extend(_cors(file.path, number, text))
    return findings


def worth_reading(file: FileDiff) -> bool:
    """Whether a changed Python or PHP file adds SQL put together from strings,
    so its full text is worth fetching: only that says where the values come
    from. A new file's diff has all of it already."""
    ext = extension(file.path)
    return (ext in PYTHON | {".php"} and file.status != "added" and not is_test_path(file.path)
            and any(len(text) <= MAX_LINE and not is_comment(text) and _sql(file.path, number, text, ext) for number, text in file.added()))


def _finding(path: str, number: int, rule: str, title: str, detail: str, suggestion: str,
             severity: str = "high", confidence: float = 0.8) -> Finding:
    return Finding(
        title=title, detail=detail, severity=severity, category="security", path=path,
        line_start=number, line_end=number, suggestion=suggestion, source="check", rule=rule,
        confidence=confidence,
    )


# ── secrets ──────────────────────────────────────────────────────────────

_TOKENS = (
    ("a GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("a GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}")),
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("an API key", re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{20,}")),
    ("a Stripe key", re.compile(r"\b[rs]k_live_[A-Za-z0-9]{20,}")),
    ("a Slack token", re.compile(r"\b(?:xox[abprs]-(?=[a-z-]{0,9}[A-Z0-9])[A-Za-z0-9-]{10,}|xoxe-\d[A-Za-z0-9-]{50,}|xapp-\d-(?:[A-Z0-9]+-\d+-)?[A-Za-z0-9]{64})")),
    ("a Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("an npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("a PyPI token", re.compile(r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}")),
    # Most of the prefixes and lengths below are from gitleaks (MIT, Copyright (c) 2019 Zachary Rice,
    # https://github.com/gitleaks/gitleaks). Docker Hub's lengths are from betterleaks (MIT), its successor,
    # and the rest from the providers: benchmark/results/2026-12-22-provider-tokens/notes.md says which.
    # A URL's slug or a class name can start with `gldt-`, and a method call or a host name with `hvs.`.
    # So a short GitLab token needs a capital near its start, a short Vault token a digit, and a Slack token one
    # or the other, since tests are full of `xoxb-valid-token`. Apple's HomeKit methods start with `hf_`, so a
    # Hugging Face token needs two capitals together.
    # Left out, with others the notes name: GitLab's job token (`glcbt-`) stops working when its job ends, and
    # Glimt is a football club, with match pages whose slugs look like an incoming mail token (`glimt-`).
    ("a GitLab token", re.compile(r"\bgl(?:agent|dt|ffct|ft|pat|ptt|rtr?|soat)-(?=[a-z0-9_-]{0,19}[A-Z])[A-Za-z0-9_-]{20,}")),
    ("a GitLab token", re.compile(r"\bgl(?:ptt-[a-f0-9]{40}|(?:ft|oas)-[a-f0-9]{64})")),
    ("a Slack webhook", re.compile(r"\bhooks\.slack\.com/(?:services|triggers|workflows)/[TE][A-Z0-9]{8,}/[A-Za-z0-9/]{30,}")),
    ("a Hugging Face token", re.compile(r"\bhf_(?=[A-Za-z]{0,32}[A-Z]{2})[A-Za-z]{34}\b")),
    ("a DigitalOcean token", re.compile(r"\bdo[opr]_v1_[a-f0-9]{64}")),
    ("a Shopify token", re.compile(r"\bshp(?:at|ca|pa|ss)_[A-Fa-f0-9]{32}")),
    ("a SendGrid API key", re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}")),
    ("a Databricks token", re.compile(r"\bdapi[a-f0-9]{32}")),
    ("a Docker Hub token", re.compile(r"\bdckr_[op]at_[A-Za-z0-9_-]{27,}")),
    ("a Linear API key", re.compile(r"\blin_api_[A-Za-z0-9]{40}")),
    ("a Notion token", re.compile(r"\bntn_[0-9]{11}[A-Za-z0-9]{35}")),
    ("a Postman API key", re.compile(r"\bPMAK-[a-f0-9]{24}-[a-f0-9]{34}")),
    ("a Sentry token", re.compile(r"\bsntr(?:y[aimu]_[a-f0-9]{64}|ys_eyJ[A-Za-z0-9+/=_-]{60,})")),
    ("a Grafana token", re.compile(r"\bgl(?:sa_[A-Za-z0-9]{32}_[A-Fa-f0-9]{8}|c_eyJ[A-Za-z0-9+/]{29,})")),
    ("a Vault token", re.compile(r"\bhv[bs]\.(?:(?=[A-Za-z]{0,23}[0-9])[A-Za-z0-9]{24}(?![\w-])|[A-Za-z0-9_-]{90,})")),
    ("a Doppler token", re.compile(r"\bdp\.(?:audit|ct|pt|sa(?:id)?|scim|st(?:\.[a-z0-9_-]{2,35})?)\.[A-Za-z0-9]{40,}")),
    ("a Pulumi token", re.compile(r"\bpul-[a-f0-9]{40}")),
    ("a Terraform Cloud token", re.compile(r"\batlasv1\.[A-Za-z0-9_=-]{60,}")),
    ("a RubyGems API key", re.compile(r"\brubygems_[a-f0-9]{48}")),
    ("an age secret key", re.compile(r"\bAGE-SECRET-KEY-(?:PQ-)?1[02-9AC-HJ-NP-Z]{58}")),
)
_PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_KEY_BODY = re.compile(r"[A-Za-z0-9+/=]{40,}")

# A name ending in api key / token / password / secret, given a quoted value. A type can stand between them, as in Rust
# (`: &'static str`) and Go (` string`). The run in it is possessive (`*+`): a space fits it and the `\s*` after it, and
# trying every split of a long run of spaces takes quadratic time. An f-string with a `{` in it, or a `$` in Scala, is
# filled in when it runs, so it isn't read.
_NAME = r"(?P<name>[a-z0-9_.-]*?(?:api[_-]?key|secret[_-]?key|access[_-]?key|private[_-]?key|token|passw(?:or)?d|secret))"
_ASSIGNED = re.compile(
    rf"""(?ix)
    (?<![\w.-])["']?
    {_NAME}
    ["']?\]?\s*
    (?::\s*&?(?:'\w+\s+)?[a-z_\[][\w\[\]., |]*+\s*(?==)|(?<=\s)string\s*(?==))?
    (?:=>|:=|=|:)[\s(]*
    (?!r?fr?["'][^"'\s]*[{{$])[rbuf]{{0,2}}(?P<q>["'`])(?P<value>(?:(?!(?P=q))[^"'\s]){{8,}})(?P=q)
    """
)
# The files that need no quotes: a `.env`, and a Dockerfile, whose ENV can have a space for the `=`. In one made for
# examples, tests or development (`.env.dev`, `examples/`), a password is there to be shared. `.env.local` is read:
# it's where people keep their own keys, and it isn't meant to be committed.
_ENV_FILE = re.compile(
    r"(?i)(?!(?:.*[/._-])?(?:examples?|samples?|templates?|tpl|dist|defaults?|demos?|docs?|mocks?|test(?:s|ing)?|e2e|ci"
    r"|dev(?:el(?:opment)?|container)?)(?:[/._-]|$))"
    r"(?:.*/)?(?:[^/]*\.env(?:[._-][^/]*)?|\.envrc|(?:[^/]*\.)?(?:docker|container)file(?:[._-][^/]*)?)$"
)
# Left out: the names whose values a frontend's build puts in its pages, the values that start with `pk_` or `pk.`, as Stripe's
# and Mapbox's keys for a page to carry do, and the key a new Django project starts with.
# After `TOKEN= SHA=3f7a...` the token is empty: the value is the next name's.
_UNQUOTED = re.compile(
    rf"""(?ix)
    (?:(?P<env>^\s*env\s+)|^\#+|(?<!\S))
    (?!\w*public_|vite_|react_app_|vue_app_|nuxt_env_|gatsby_|storybook_|mix_)
    {_NAME}(?:\s*=(?!\s+\w+=[^\s=])\s*|(?(env)\s+["']?|(?!)))
    (?P<q>)(?P<value>(?!pk[._]|django-insecure-)[^\s"'`]+)(?(env)["']?)(?!\S)
    """
)
# The words of a password, also with digits for letters (`P@ssw0rd`): they don't make the rest of it any harder to guess.
_PASSWORD_WORDS = re.compile(r"(?i)p[a4@][s5$]{2}(?:w[o0]rd)?|s[e3]cr[e3]t")
_SWITCH = re.compile(r"(?<=[a-z])(?=[A-Z\d])|(?<=[A-Z])(?=\d)|(?<=\d)(?=[A-Za-z])")
# Where backticks hold a string. Elsewhere, and in a comment, they hold a command, a name or a bit of code, and in Go
# often a field's name (`aws_secret_access_key`), so one that's only words isn't a secret at any length.
# A line that was generated isn't read for them: telling its code from its text can take quadratic time.
_BACKTICKS = JAVASCRIPT | {".go"}
_PLACEHOLDER = re.compile(
    r"(?i)change[_-]?me|example|dummy|test|sample|placeholder|your|fake|redacted|xxx|\*{3}|\.{3}|[<>]|\$\{|\{\{|%\(|%(?:\d\$)?s|^\$"
    # Made to be committed: a value that SOPS, dotenvx or Jasypt has encrypted, and the name of a secret in AWS.
    r"|^enc(?:rypted)?[\[(:]|^arn:"
    # A field that is filled in later: in a message (`Unexpected token: '{self.current}'`), a template, Ruby, PHP or Swift.
    # Of `'{token['kind']}'` the value ends at the inner quote.
    r"|^(?:#?\{|\\\()[$@]{0,2}[a-z_]++(?:\d{1,2}(?=[?&]?\.))?(?:(?:[?&]?\.|->)[a-z_]++\d{0,2}|\[[\w.:-]*\]|\([a-z_.]*\))*+(?:![rsa])?(?::\W{0,3}\d{0,3}\w?)?[})[]$"
    # A text kept elsewhere, in Home Assistant's `strings.json`, and one in a script that's written without spaces
    # (Thai, Khmer, Chinese, Japanese) or often is (Korean): it can have a digit in it, but no run that could be a key.
    r"|^\[%key:[\w:]+%\]$|^(?!.*[!-~]{6}).*[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3001-\u30ff\u3400-\u9fff\uac00-\ud7a3\uff01-\uff60]"
    # The pattern that a token has to match, and what's said when it doesn't.
    r"|^\^?\[[^\]]+\](?:[+*]|\{[\d,]+\})\$?$|^invalid[_-][a-z_-]+$"
    # The version of a package, whose name can end in `token` (`jsonwebtoken`).
    r"|^(?:catalog:[a-z-]*|workspace:[\^~*]|(?:workspace:|npm:[\w@/.-]+@)?[\^~]?\d{1,3}\.\d{1,3}\.\d+(?:-[a-z]+\.\d+)?)$"
    # A file that has the secret, and OAuth's name for a kind of token.
    r"|^(?:classpath|file):(?:[a-z_.-]*/|[\w-]+\.[a-z]{2,4}$)|^urn:ietf:"
    # Laravel's rules for a form's field.
    r"|^(?-i:(?:bail|sometimes|nullable|required(?:_[a-z_]+)?|filled|present|string|confirmed|min|max)(?::[^|]*)?(?:\|[a-z_]+(?::[^|]*)?)+)$"
    # The keys that Stripe, Mapbox and PostHog give out for a page to carry.
    r"|^pk_live_|^pk\.eyJ|^phc_"
    # The address of an Ethereum token's contract.
    r"|^0x[\da-f]{40}$"
    # Keys for a developer's machine, the same for everybody: the first of the chain that Hardhat and Anvil run, and
    # those of Azurite, the Supabase CLI and reCAPTCHA's tests.
    r"|ac0974bec39a17e3|59c6995e998f97a5|5de4111afa1a4b94|^Eby8vdM02xNOcqFl|^sb_secret_N7UND0|^6LeIxAcTAAAAAGG-"
)
# What a language fills in when it reads a double-quoted string. A `$` after a backslash or another `$`
# is only a `$`, and so is one before a digit outside a shell.
_SHELL_VARIABLE = re.compile(r"(?<![\\$])\$(?:[A-Za-z_]\w*|\d)")
_PHP_VARIABLE = re.compile(r"(?<![\\$])(?:\{\$[^{}]*\}|\$[A-Za-z_]\w*)")
_FILLED_IN = {
    **dict.fromkeys((".sh", ".bash", ".zsh", ".ksh"), _SHELL_VARIABLE),
    **dict.fromkeys((".php", ".kt", ".kts", ".dart", ".groovy", ".gradle", ".ps1", ".psm1", ".pl", ".pm", ".jl"), _PHP_VARIABLE),
    **dict.fromkeys((".rb", ".rake", ".gemspec", "Rakefile", "Gemfile", ".ex", ".exs", ".cr", ".coffee"), re.compile(r"(?<!\\)#\{(?:[^{}]|\{[^{}]*\})*\}")),
    ".swift": re.compile(r"\\\((?:[^()]|\([^()]*\))*\)"),
}
_WORDY = re.compile(r"[^\W\d_]+(?:[_.-][^\W\d_]+)*")  # a field name like "access_token", not a secret
_ENV_LOOKUP = re.compile(r"environ|getenv|process\.env|\bENV\[|\bsecrets\.|\benv\(")
_TEMPLATE_FILE = re.compile(r"\.(?:example|sample|template|tmpl|dist)(?:\.|$)")


# Tests that `is_test_path` doesn't know: Rust's and Django's `tests.rs` and `tests.py`, a folder of end-to-end tests, and in
# Rust, whose tests live among the code, a stand-in for a server (`fake_camera.rs`). Elsewhere `fake_news.py` can be the
# product, and a `test.py` is often a script or a command. The rest are a .NET project (`Shop.UnitTests/`), Android's folder
# (`src/androidTest/`), and a class named as one (`LoginTests.cs`).
_NEAR_TESTS = re.compile(
    r"(?i)(?:^|/)(?:e2e/|(?:\w+_)?tests\.py$|(?:(?:\w+_)?tests?|(?:fake|mock)_\w+|\w+_(?:fake|mock))\.rs$"
    r"|[\w.-]+\.(?:unit|integration|functional)?tests?/|src/(?-i:[a-z]+Test)/|(?-i:\w*[a-z\d]Tests?)\.(?:cs|java|kt|php|scala|swift)$)")
_CFG_TEST = re.compile(r"#\[(?:cfg\((?:test\)\]|all\((?:[^()]*,\s*)?test\b)|(?:\w+::)*test\b)")
_TESTS_MOD = re.compile(r"(?:pub(?:\([^)]*\))?\s+)?mod\s+tests?\s*\{")


def _rust_tests(file: FileDiff, lines: dict[int, str], whole: bool) -> set[int]:
    """The lines of a Rust file that are only built for its tests: the indented ones below `mod tests {`, where most of its
    tests are, or below what `#[cfg(test)]` or `#[test]` marks. Without the whole file, git's hunk header names the item that
    a hunk starts in. That item can have ended above the hunk, so there too the next line that isn't indented ends it."""
    removed = {line.strip() for line in file.removed()}  # the header is from the old file
    parts = [lines.items()] if whole else [
        [(0, "" if hunk.header in removed else hunk.header), *((line.new, line.text) for line in hunk.lines if line.new is not None)]
        for hunk in file.hunks]
    found: set[int] = set()
    for part in parts:
        marked = inside = False
        for number, text in part:
            if text[:1].strip():
                marked = marked or bool(_CFG_TEST.match(text))
                inside = text.rstrip().endswith("{") and (marked or bool(_TESTS_MOD.match(text)))
                marked = marked and bool(re.match(r"//|#\[.*\]\s*$", text))
            elif inside:
                found.add(number)
    return found


def _secrets(path: str, number: int, text: str, lines: dict[int, str], test: bool, near_tests: bool = False) -> list[Finding]:
    """`near_tests`: this line is in a test that isn't in a test file. A made-up password (`hunter2`) is what belongs there,
    so the value has to look like a program made it, as a key that leaked does."""
    if _TEMPLATE_FILE.search(basename(path).lower()):
        return []
    ext, kind = extension(path), _token_kind(text, test or near_tests) or _private_key(number, text, lines)
    if kind is None and not test:
        for match in itertools.chain(_ASSIGNED.finditer(text), _UNQUOTED.finditer(text) if _ENV_FILE.match(path) else ()):
            if match.group("q") == "`" and (ext not in _BACKTICKS or len(text) > MAX_LINE or is_comment(text)
                                            or _WORDY.fullmatch(match.group("value")) or not _is_code(text, match.start("q"), ext)):
                continue
            if not match.group("q") and not _generated(match.group("value")):
                continue
            if near_tests and not _mixed(match.group("value")):
                continue
            # Of `on ? 'ONE_TOKEN' : 'OTHER_TOKEN'` the second is a name too.
            if text.endswith(("? '", '? "'), 0, match.start("name")) and re.fullmatch("[A-Z_]+", match.group("value")):
                continue
            # `:password="form.password"` is given code.
            if (ext in (".vue", ".html") and text.endswith((":", "["), 0, match.start("name"))
                    and not (match.group("value").isdigit() or _mixed(match.group("value")))):
                continue
            if ext in SQL_HOSTS and _names_itself(match.group("name"), match.group("value")):
                continue
            if _real_value(match.group("value")) and _fixed(match.group("value"), match.group("q"), path):
                kind = f"a hard-coded {_secret_word(match.group('name'))}"
                break
    if kind is None:
        return []
    return [_finding(
        path, number, "code/secret",
        title="Possible secret in the code",
        detail=(
            f"Line {number} has what looks like {kind}. Anything committed stays in the git history, "
            "readable by anyone who can see the repo, even after a later commit removes it."
        ),
        suggestion="If it's real, revoke it now, then load it from an environment variable or a secret store.",
        severity="critical", confidence=0.9 if kind.startswith(("a GitHub", "an AWS", "a private")) else 0.75,
    )]


def _token_kind(text: str, in_test: bool = False) -> str | None:
    for kind, pattern in _TOKENS:
        for match in pattern.finditer(text):
            token = match.group(0)
            if _PLACEHOLDER.search(token) or len(set(token)) < 8 or in_test and _counts_up(token):
                continue
            if token.startswith("sk-") and not (any(c.isdigit() for c in token) and any(c.isupper() for c in token)):
                continue
            return kind
    return None


def _counts_up(token: str) -> bool:
    """Whether most of a token is letters or digits in order, four or more at a time (`ghp_1234567890abcdef...`). A provider's
    random ones aren't, so it was typed for the test that it's in."""
    runs = [len(list(run)) for _, run in itertools.groupby(enumerate(token), lambda at: ord(at[1]) - at[0])]
    return sum(run for run in runs if run >= 4) * 2 > len(token)


def _private_key(number: int, text: str, lines: dict[int, str]) -> str | None:
    """Only a header followed by key material counts, not docs naming the format."""
    match = _PRIVATE_KEY.search(text)
    if not match:
        return None
    following = text[match.end():].replace("\\n", " ") + " " + lines.get(number + 1, "")
    return "a private key" if _KEY_BODY.search(following) else None


def _names_itself(name: str, value: str) -> bool:
    """Whether the value for a token or an API key only says its name again, or is a setting's path that ends in it
    (`"web.search.brave_api_key"` for `BRAVE_API_KEY`): in code it's what the key is looked up by. In a file of settings it
    can be the token itself. So can a password, or a secret that signs things, anywhere, and then anyone can guess it. But for
    `clientSecret`, `"GOOGLE_ADS_CLIENT_SECRET"` is the environment variable that has it, and for `resetPassword`,
    `"auth/reset-password/:token"` is a page's address. A path of three words or more that ends in one of these names is a
    setting's or a text's (`"jakarta.persistence.jdbc.password"`)."""
    if re.fullmatch(r"(?i)(?:[a-z_-]+\d?\.){2,}[a-z_-]*(?:key|token|passw(?:or)?d|secret)", value):
        return True
    variable = not name.isupper() and re.fullmatch(r"_*(?!(?:MY|SUPER|THE|THIS)_)[A-Z]+(?:_[A-Z]+){2,}", value)
    address = re.fullmatch(r"(?:(?:v\d|:?[a-z]+(?:[_-][a-z]+)*)(?:/|$)){2,}", value)
    name, words = (re.sub(r"[_.]", "", text).lower() for text in (name, value))
    if name not in ("password", "passwd", "secret") and (
            variable and words.endswith(name) or address and name in words.replace("-", "").split("/")):
        return True
    return name.endswith(("token", "apikey", "accesskey")) and (
        name.endswith(words) or "." in value and bool(_WORDY.fullmatch(value)) and words.endswith(name))


def _real_value(value: str) -> bool:
    value = re.sub(r"\\u(?!00[0-7])([\da-fA-F]{4})", lambda escape: chr(int(escape[1], 16)), value)  # another script, in JSON
    if _PLACEHOLDER.search(value) or _ENV_LOOKUP.search(value) or len(set(value)) < 5:
        return False
    words = value.strip("_").removesuffix(":")  # a form's label ends with one
    if _WORDY.fullmatch(words) and len(words) < 20:
        return False
    if re.fullmatch(r"(?:[a-z]+(?:[_-][a-z]+)*/)+[a-z]+(?:[_-][a-z]+)*\.(?:[a-z]{2,4}|p12)", value):  # the path of a file
        return False
    if re.search(r"\\[wWdDsS](?![a-zA-Z\d])|\[[^][]*\\[wWdDsS]|\(\?[=!:<]|\[(?:\^[^][]+|\w-\w[^][]*)\][*+]", value):  # a pattern, that a token or a password has to match
        return False
    if re.search(r"[^\W_]", value) and not re.search(r"[a-zA-Z0-9]", value):  # a translation, in another script
        return False
    return not (value.startswith(("/", "./", "../", "~/")) or "://" in value)


def _generated(value: str) -> bool:
    """Whether a value without quotes was made by a program, not typed: it has 12 characters or more in a row that keep
    switching between letters, capitals and digits. Names, paths, dates, a word with a number after it and digits in
    order (`a1b2c3d4e5f6`) don't, and neither do most passwords people set for a database on their own machine. A file's
    name can (`my-project-3f7a9c1e5b8d.json`), so a value with an extension is left out."""
    if re.search(r"\.[a-z][a-z\d]{1,3}$", value):
        return False
    for part in re.split(r"[-_.:]", _PASSWORD_WORDS.sub("", value)):
        digits = re.findall(r"\d+", part)
        if (len(part) >= 12 and len(digits) > 1 and len(_SWITCH.findall(part)) * 4 >= len(part)
                and not re.search("1234|4321|010203", "".join(digits))):
            return True
    return False


def _mixed(value: str) -> bool:
    """Whether a value of 12 characters or more changes between words, capitals and digits as often as random ones do: every
    four characters on average, or sooner. The words of a password that a person made up are longer."""
    return len(value) >= 12 and len(_WORD.findall(value)) * 4 >= len(value)


def _fixed(value: str, quote: str, path: str) -> bool:
    """Whether a value's own text can be a secret, without the variables filled in. Next to one it takes 10
    characters: the prefixes that request signing puts before a key (`AWS4`, `JDCLOUD2`) are shorter."""
    ext = extension(path)
    filled_in = _FILLED_IN.get(ext or basename(path)) if quote == '"' or ext == ".dart" else None
    parts = filled_in.split(value) if filled_in else [value]
    return len(parts) == 1 or any(len(text) >= 10 and _real_value(text) for text in (part.strip(":/_.-") for part in parts))


def _secret_word(name: str) -> str:
    name = name.lower()
    for word, label in (("passw", "password"), ("token", "token"), ("secret", "secret"), ("api", "API key")):
        if word in name:
            return label
    return "key"


# ── strings run as code ──────────────────────────────────────────────────

_PY_EVAL = re.compile(
    r"""(?:(?<![\w.$])(?<!\bdef )|\b(?:__)?builtins(?:__)?(?:\.|\[["']))(?P<fn>eval|exec)(?:["']\])?\s*\("""
)
# After a function's name and `(`: not a method or a type's member of that name, as `eval(script) {` or `eval(script: string): any`.
_JS_CALLED = r"""(?!\s*[\w$]+\??\s*:|[^()"'`/]*\)\s*\{)"""
# The global object's `eval` is the same function, and so is the one that `(0, eval)(code)` calls. `self` is often a
# class's own name for `this`, so `self.eval()` can be any method.
_JS_GLOBAL = r"(?<![\w.$])(?:window|globalThis|global)\s*\??\.\s*"
_JS_EVAL = re.compile(
    rf"""(?:{_JS_GLOBAL}|(?<![\w.$])(?:window|globalThis|global|self)\s*(?:\?\.\s*)?\[\s*["'`]|(?<![\w.$])(?<!\bfunction ))"""
    rf"""(?P<fn>eval)(?:["'`]\s*\])?\s*(?:\)\s*)?(?:\?\.\s*)?\({_JS_CALLED}"""
    # Without `new` or the global object it can also be a method of that name, as in a Babel plugin, or "Function(s)" in prose.
    rf"""|(?:\bnew\s+(?:{_JS_GLOBAL})?|{_JS_GLOBAL}|(?<![\w.$])(?<!\bfunction )(?!Function(?:\s|\(s\)|\([^()]*\)(?:\s*\{{|:))))(?P<ctor>Function)\s*\("""
    # AWS CDK and SST have a class of that name: `new Function(this, "Resize", { handler: ... })`.
    r"""(?!\s*(?:this\s*,|\w+\s*,\s*["'`][^"'`]*["'`]\s*,\s*\{))"""
)
# A call whose first argument is a fixed string: nothing from outside gets in.
_LITERAL_ARG = re.compile(r"""\(\s*[rRbBuU]?(?P<q>["'`])[^"'`{}%\\]*(?P=q)\s*[,)]""")
# new Function() takes its code last, so every argument has to be fixed.
_ALL_LITERAL_ARGS = re.compile(r"""\((?:\s*(?P<q>["'`])[^"'`{}%\\]*(?P=q)\s*,)*\s*(?P<last>["'`])[^"'`{}%\\]*(?P=last)\s*\)""")


def _eval(path: str, number: int, text: str, ext: str) -> list[Finding]:
    pattern = _PY_EVAL if ext in PYTHON else _JS_EVAL if ext in JAVASCRIPT else None
    if pattern is None:
        return []
    for match in pattern.finditer(text):
        if not _is_code(text, match.start(), ext):
            continue
        fixed = _ALL_LITERAL_ARGS if match.groupdict().get("ctor") else _LITERAL_ARG
        if fixed.match(text, match.end() - 1) or text[match.end():].lstrip().startswith(")"):
            continue
        name = f"new {match.group('ctor')}()" if match.groupdict().get("ctor") else f"{match.group('fn')}()"
        return [_finding(
            path, number, "code/eval",
            title=f"`{name}` runs a string as code",
            detail=(
                f"`{name}` runs whatever string it's given as code. If any part of that string can come "
                "from a user, a request or a file, so can the code it runs."
            ),
            suggestion=(
                "Parse the value instead (`json.loads` or `ast.literal_eval` in Python, `JSON.parse` in "
                "JavaScript), or map the expected inputs to functions."
            ),
        )]
    return []


# ── shell commands ───────────────────────────────────────────────────────

_SHELL_TRUE = re.compile(r"\bshell\s*=\s*True\b")
_SUBPROCESS_CALL = re.compile(r"\b(?:run|call|check_call|check_output|Popen)\s*\($")
_PY_SHELL_CALL = re.compile(
    r"\b(?:os\.(?:system|popen)|subprocess\.(?:getoutput|getstatusoutput)|(?:asyncio\.)?create_subprocess_shell)\s*\("
    r"""|\b__import__\(\s*["']os["']\s*\)\.(?:system|popen)\s*\("""
)
_JS_CP_EXEC = re.compile(
    r"""(?:\b(?:child_process|childProcess|cp)|\brequire\s*\(\s*["'`](?:node:)?child_process["'`]\s*\))\s*"""
    r"""(?:\??\.\s*exec(?:Sync)?|(?:\?\.\s*)?\[\s*["'`]exec(?:Sync)?["'`]\s*\])\s*\("""
)
_JS_BARE_EXEC = re.compile(rf"(?<![\w.$])exec(?:Sync)?\s*\({_JS_CALLED}")
# An import of `exec`, over several lines too. In a file with no `child_process`, it's from another module.
_JS_OTHER_EXEC = re.compile(r"""\bexec(?:Sync)?\b(?!\s*(?:as\b|:))[^;"'`()]{0,200}\b(?:from|(?:require|import)\s*\()\s*["'`]""")
# Without the option the call still matches, up to the end of the line and with no group `on`, so a line of
# thousands of calls is read once, not once for each.
_JS_SHELL_OPTION = re.compile(r"\b(?:spawn|spawnSync|execFile|execFileSync)\s*\((?:.*\bshell\s*:\s*(?P<on>true)\b|.*)")
# The arguments are read up to the next such call, so a line of thousands of calls is read once, not once for each.
_GO_SHELL = re.compile(
    r"""\bexec\.Command(?:Context)?\((?:(?:(?!\bexec\.Command(?:Context)?\()[^"`])*,)?\s*"""
    r""""(?:/(?:usr/)?bin/)?(?:ba|da|k|z)?sh"\s*,\s*"-\w*c"\s*,\s*"""
)
# Fixed text with a value joined on, or put in by Sprintf as text (a number can't carry a `;`). A command that is or
# starts with a variable, or takes in one named like a command, is mostly what the tool's user asked it to run. The
# words count anywhere in the rest of the line, so `command -v` and a value named `description` are missed too.
_GO_BUILT = re.compile(
    r"""(?!.*(?i:quote|escape|itoa|cmd|command|script))(?:(?:"(?:[^"\\]|\\.)*"|`[^`]*`)\s*\+\s*[^\s"`]"""
    r"""|fmt\.Sprintf\(\s*(?!.%)(?:"(?:[^"\\%]|\\.|%[^"])*|`(?:[^`%]|%[^`])*)%[sv])"""
)


def _shell(path: str, number: int, text: str, ext: str, lines: dict[int, str], child_process: bool) -> list[Finding]:
    risky, calls = False, []
    if ext in PYTHON:
        calls = _code_matches(_PY_SHELL_CALL, text, ext)
        risky = _shell_true(text, number, ext, lines)
    elif ext in JAVASCRIPT:
        calls = _code_matches(_JS_CP_EXEC, text, ext)
        if child_process:  # a bare exec() is child_process's only if it's imported
            calls += _code_matches(_JS_BARE_EXEC, text, ext)
        call = _JS_SHELL_OPTION.search(_scan(text, ext)[0])
        risky = bool(call and call.group("on"))
    elif ext == ".go":
        for call in _code_matches(_GO_SHELL, text, ext):
            command = text[call.end():]
            name = re.match(r"\w+(?=\))", command)  # often put together on the line above
            above = name and re.match(rf"\s*{name[0]}\s*[:+]?=\s*(.*)", lines.get(number - 1, ""))
            risky = risky or bool(_GO_BUILT.match(above[1] if above else command))
    if not risky and all(_LITERAL_ARG.match(text, call.end() - 1) for call in calls):
        return []
    return [_finding(
        path, number, "heuristic/go-shell" if ext == ".go" else "code/shell",
        title="Command run through a shell",
        detail=(
            "This runs a command through a shell. If any part of it comes from outside (a filename, a "
            "branch name, user input), characters like `;` or `$(...)` in it run extra commands."
        ),
        suggestion=(
            "Pass the command as a list of arguments without `shell=True` in Python, use `execFile` / "
            "`spawn` without `shell` in Node, or name the program itself in `exec.Command` in Go."
        ),
        # Most of Go's are nothing to act on, so they mustn't send the PR back to its author.
        severity="medium" if ext == ".go" else "high", confidence=0.7,
    )]


def _code_matches(pattern: re.Pattern, text: str, ext: str) -> list[re.Match]:
    """The matches that are code, not text inside a string or a comment: a
    regex, a message or a note that mentions `os.system(` runs nothing."""
    return [m for m in pattern.finditer(text) if _is_code(text, m.start(), ext)]


def _is_code(text: str, pos: int, ext: str) -> bool:
    """Whether `pos` is code, or the quote that opens a string."""
    return _scan(text, ext)[0][pos] != "\0"


# What starts a comment after code. Each language has its own: `//` is floor division in Python,
# and `#` starts a private field in JavaScript.
_COMMENT_MARKER = {**dict.fromkeys(PYTHON, "#"), **dict.fromkeys(JAVASCRIPT | {".go"}, "//")}
_REGEX = re.compile(r"/(?![/*])(?:[^\\/\[]++|\\.|\[(?:[^\\\]]++|\\.)*+\])++/")
# What a regex can follow in JavaScript. After a name, a value or a `)` a `/` divides, except after the `)` of an `if`.
_BEFORE_REGEX = re.compile(
    r"(?:[(,=:\[!&|?{;*%^~]|=>|(?<!\+)\+|(?<!-)-"
    r"|(?<![\w.$])(?:return|typeof|instanceof|case|default|in|of|do|else|delete|void|throw|new|yield|await))$"
)
_CONTROL = re.compile(r"(?<![\w.$])(?:if|while|for|for\s+await|with)\s*$")
_REGEX_USED = re.compile(r"[dgimsuvy]*\s*\.\s*(?:test|exec)\s*\(")
_DIVISOR = re.compile(r"""[dgimsuvy]*+\s*+[\w$("'`\[{]""")
# What starts the code inside a string: `${` in a JavaScript template, and in Python and C# a `{` after one of these prefixes.
_FIELD = {**dict.fromkeys(JAVASCRIPT | {".kt", ".scala"}, "${"), ".rb": "#{", ".php": "{$"}
_FIELD_PREFIX = re.compile(r"(?<!\w)(?:[rR]?[fFtT]|[fFtT][rR]|\$@?|@\$)$")
_PLAIN_CODE = re.compile(r"""[^"'`/#()\[\]{}:]+""")
_PLAIN_TEXT = re.compile(r"""[^"'`\\{}$#]+""")


@functools.lru_cache(maxsize=1)  # the checks ask about the same line several times in a row
def _scan(text: str, ext: str) -> tuple[str, tuple[tuple[int, int, str, str | None], ...]]:
    """The line's code, with a NUL for each character of a string's text, a
    comment or a JavaScript regex. And every string literal as (start, end,
    quote, body), where the body leaves out the code that the string's fields
    hold, but not a string that a field gives as it is: `a {} {"b""c"}` for
    `f"a {x} {"b" if y else "c"}"`. A quote left open (a docstring or string
    that continues on the next line) runs to the end of the line with a body
    of None: there is no complete literal to read.

    It's one left-to-right scan. A regex for this is easy to write and easy to
    get exponentially wrong: `\\.` and "any character" both match a backslash,
    and a minified line with thousands of escapes then backtracks for minutes."""
    code, found, i, n = "", [], 0, len(text)
    # What's open, the innermost last: a string's start, quote, what starts a field in it and its body so far. Then, when
    # it's the code of a field that is being read, its open brackets, each with whether it's an `if (` or the like.
    stack: list[list] = [[0, "", "", "", []]]
    control = None  # that of the bracket closed last, or None when it was opened on another line
    while i < n:
        start, quote, field, body, brackets = stack[-1]
        char, end = text[i], i + 1
        if brackets is None:
            if text.startswith(quote, i):
                stack.pop()
                if quote != "}":  # one that ends a format spec ends its field too
                    i += len(quote)
                    code += quote
                    found.append((start, i, quote, body))
                    if quote != "`" and not stack[-1][4]:  # a template can have a tag that sees to its values
                        stack[-1][3] += f"{quote}{body}{quote}"
                continue
            if field and text.startswith(field, i) and not (field == "{" and text.startswith("{{", i)):
                stack[-1][3:] = body + field, []
                code += field
                i += len(field)
                continue
            if char == "\\" and not (ext == ".go" and quote == "`"):
                named = text.startswith("\\N{", i) and "r" not in text[max(0, start - 2):start].lower()
                end = i + (3 if named else 1 if field == "{" and text.startswith("{", i + 1) else 2)
            elif char == "{" == field:
                end = i + 2
            elif plain := _PLAIN_TEXT.match(text, i):
                end = plain.end()
            stack[-1][3] += text[i:end]
            code += "\0" * (min(end, n) - i)
        elif char in "\"'`":
            quote = text[i:i + 3] if text[i:i + 3] in ('"""', "'''") else char
            if ext in _FIELD:
                field = _FIELD[ext] if quote == "`" or quote != "'" and ext not in JAVASCRIPT else ""
            else:
                field = "{" if _FIELD_PREFIX.search(text, i - 2, i) else ""
            stack.append([i, quote, field, "", None])
            code += quote
            end = i + len(quote)
        elif (marker := _COMMENT_MARKER.get(ext)) and text.startswith(marker, i):
            code += "\0" * (n - i)
            end = n
        elif text.startswith("/*", i) and ext in _BLOCK_COMMENTS:
            end = text.find("*/", i + 2) + 2
            end = end if end > 1 else n
            code += "\0" * (end - i)
        elif (char == "/" and ext in JAVASCRIPT and (regex := _REGEX.match(text, i))
              and (sure := _is_regex(regex, code.rstrip("\0 \t"), control)) is not False):
            end = regex.end()
            # A quote in it opens no string either way, but a call in it can run when it's a division.
            code += "/" + "\0" * (end - i - 2) + "/" if sure else text[i:end]
        elif char == "}" and quote and not brackets:
            stack[-1][3:] = body + char, None
            code += char
        elif char == ":" and field == "{" and not brackets:
            stack.append([i, "}", "{", "", None])  # a format spec: text up to the field's end
            code += char
        else:
            if char in "([{":
                brackets.append(char == "(" and bool(_CONTROL.search(code, max(0, i - 20))))
            elif char in ")]}":
                control = brackets.pop() if brackets else None
            elif plain := _PLAIN_CODE.match(text, i):
                end = plain.end()
            code += text[i:end]
        i = end
    found += [(start, n, quote, None) for start, quote, *_ in stack[1:] if quote != "}"]
    return code, tuple(found)


def _is_regex(regex: re.Match, before: str, control: bool | None) -> bool | None:
    """Whether what looks like a JavaScript regex is one, not two divisions or
    the ends of two tags, from the line's code before it. None when it can be
    either: after a block or an object, or what the line above ends with."""
    text, end = regex.string, regex.end()
    if not before:
        return False if regex[0][1] in "> \t" else None if _DIVISOR.match(text, end) else True
    if before.endswith(")") and control is not None:
        return control
    used = bool(_REGEX_USED.match(text, end))
    if before.endswith((")", "}")):
        return None if used else False
    return bool(_BEFORE_REGEX.search(before[-12:])) or used and before.endswith(("<", ">"))


# A Python file bigger than this isn't parsed to find its multi-line strings: it was generated,
# and parsing it would cost more than the check (about 80 MB of memory at this size).
MAX_PARSE = 200_000
# An encoding line (PEP 263), which Python reads on the first two lines. Matched in any case, so
# it also stops on a few lines Python would ignore: skipping the parse is the safe direction.
_ENCODING = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.IGNORECASE)


def _code_starts(lines: dict[int, str], tree: ast.Module) -> dict[int, int]:
    """For each line of a Python file that starts inside a string opened on a
    line above (most often a docstring), where its code starts: just past the
    string's end, or the end of the line when the string runs on. Other lines
    start at 0 and aren't listed.

    Python's own parser finds the strings, so this needs the whole file (see
    `_tree`). Without it, nothing is listed and every line is read as code. A
    guess from part of the file, or a reading of the quotes that differs from
    Python's, would hide real calls whenever it was wrong."""
    starts: dict[int, int] = {}
    nodes: list[ast.AST] = [tree]
    while nodes:
        node = nodes.pop()
        if isinstance(node, ast.JoinedStr):
            continue  # an f-string's {...} is code, and 3.11 gives the parts inside the wrong places
        if (isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
                and node.end_lineno is not None and node.end_col_offset is not None
                and node.end_lineno > node.lineno):
            for number in range(node.lineno + 1, node.end_lineno):
                starts[number] = len(lines[number])
            end = lines[node.end_lineno]
            # The parser counts columns in UTF-8 bytes.
            starts[node.end_lineno] = len(end.encode()[:node.end_col_offset].decode(errors="ignore"))
        nodes.extend(ast.iter_child_nodes(node))
    return starts


def _tree(lines: dict[int, str], whole: bool) -> ast.Module | None:
    """A Python file, parsed, when `lines` is all of it (`whole`: its full
    text, or a new file's diff, which shows every line). None when it doesn't
    parse: a syntax error, or syntax newer than the Python running the review."""
    if not whole or list(lines) != list(range(1, len(lines) + 1)) or not _utf8(lines):
        return None
    text = "\n".join(lines.values())
    if len(text) > MAX_PARSE or "\r" in text:  # a lone CR is a line break to Python, not to `view`
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # an invalid escape like "\d" is a SyntaxWarning
            return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _utf8(lines: dict[int, str]) -> bool:
    """Whether Python reads the file as UTF-8, as the parse here does. Under
    another encoding line the same bytes can be other code: in UTF-7,
    `+ACIAIgAi-` is three double quotes, so a string the parse sees can end
    early and what follows it runs.

    Every encoding line found must name UTF-8, not just the first: matched in
    any case, a first line Python ignores (`# CODING: utf-8`) would otherwise
    hide the one on line 2 that it reads. A name too long to be a codec isn't
    looked up, since the codec registry keeps every name it fails to find."""
    for number in (1, 2):
        match = _ENCODING.match(lines.get(number, ""))
        if match:
            name = match.group(1)
            try:
                if len(name) > 40 or codecs.lookup(name).name != "utf-8":
                    return False
            except LookupError:
                return False
    return True


def _shell_true(text: str, number: int, ext: str, lines: dict[int, str]) -> bool:
    """Whether a `shell=True` on the line belongs to a call, opened there or up
    to five lines above, that isn't known to run a fixed string."""
    code, here = _scan(text, ext)[0], 0
    for above in range(number - 1, number - 7, -1):
        opened: list[int] = []
        for token in re.finditer(rf"[()]|{_SHELL_TRUE.pattern}", code):
            if token[0] == "(":
                opened.append(token.start())
            elif token[0] == ")":
                del opened[-1:]
            elif token.start() >= here:
                if not opened:
                    break
                if not (_SUBPROCESS_CALL.search(text, max(0, opened[-1] - 40), opened[-1] + 1) and _LITERAL_ARG.match(text, opened[-1])):
                    return True
        else:
            return False
        if above not in lines or len(lines[above]) > MAX_LINE:
            return True
        text, code, here = f"{lines[above]}\n{text}", f"{_scan(lines[above], ext)[0]}\n{code}", here + len(lines[above]) + 1
    return True


# ── SQL from strings ─────────────────────────────────────────────────────

# Only from the first `select`: a `from` after a later one is after the first too.
_SQL = re.compile(r"(?i)^(?>.*?\bselect\s).+?\sfrom\b|\b(?:insert\s+into|update\s+\S+\s+set|delete\s+from)\b")
_SQL_UPPER = re.compile(r"^(?>.*?\bSELECT\s).+?\sFROM\b|\b(?:INSERT\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM)\b")
_SQL_SIGNS = re.compile(r"(?i)\bwhere\b|\bvalues\b|\*|=")  # tells lowercase SQL from prose
_F_PREFIX = re.compile(r"(?<![\w])(?:[rRbB]?[fF]|[fF][rRbB]|\$@?|@\$)$")
# The calls of Entity Framework Core that take the values out of a `$"..."` and send them as parameters. In another
# class than its `Database`, `ExecuteSql` can take a plain string.
_FORMATTABLE = re.compile(r"\b(?:FromSql(?:Interpolated)?|ExecuteSqlInterpolated(?:Async)?|Database\s*\.\s*ExecuteSql(?:Async)?)\s*\(\s*[$@]+$")
_AFTER = re.compile(r"""^\s*(?:%\s*[\w(\[]|\.\s*format\s*\(|\+\s*[^\s"'`])""")
_BEFORE = re.compile(r"""[\w)\]]\s*\+\s*$""")
# Constants and strings joined to SQL in Java or Kotlin that's given to a call, with nothing to fill in or join after it. A name in
# capitals is a constant there, most often a table's.
_CONSTANTS = re.compile(
    r"""^(?:\s*\+\s*(?:(?:\w+\.)*+[A-Z][A-Z\d_]*+(?![\w.(\[])|"(?:[^"\\%${]|\\.)*+"|'(?:[^'\\%${]|\\.)*+'))++"""
    r"""(?=\s*(?:,[^+)]*\)|\)+\s*[;,{])[^+]*$)""")
_JOINS = re.compile(r"(?:append|concat|join|Builder|Buffer)\(")
_FORMAT_CALL = re.compile(r"(?:Sprintf|String\.format|string\.Format|format)\s*\(\s*$")
# A tag that sends a template's values as bind parameters, not as text: sql`...${id}` (postgres.js,
# @vercel/postgres, slonik, drizzle), SQL`...` (sql-template-strings) and Prisma's $queryRaw`...`,
# with or without TypeScript type arguments ($queryRaw<User[]>`...`, one level of nesting). So do slonik's
# sql.type(row)`...`, sql.fragment`...` and sql.unsafe`...`, and mssql's sql.query`...`. Only these:
# dedent`...` and String.raw`...` build a plain string, and $queryRawUnsafe(`...`) and sql.unsafe(`...`)
# are calls, so `${` in them still counts. The type arguments end at a `<` or `>` they can't pair, so
# a line of `sql<sql<...` doesn't send each try to the end of the line.
_SQL_TAG = re.compile(
    r"(?<![\w$])(?:sql(?:\.(?:fragment|unsafe|query|type(?:Alias)?\((?:[^()`]|\((?:[^()`]|\([^()`]*+\))*+\))*+\)))?|SQL|\$queryRaw|\$executeRaw)"
    r"(?:\s*<(?:[^`<>]|<[^`<>]*>)*>)?\s*$")
# The same in Scala: sql"...${id}" (doobie, Slick, ScalikeJDBC), SQL"..." (Anorm), Slick's sqlu"..." and doobie's fr"...".
# Slick's #${table}, doobie's Fragment.const(table) and ScalikeJDBC's SQLSyntax.createUnsafely(table) put in text.
_SCALA_SQL_TAG = re.compile(r"(?<![\w$])(?:sqlu?|SQL|fr0?)$")
_SCALA_SQL_RAW = re.compile(r"#\$|\bconst0?\s*\(|\bcreateUnsafely\s*\(")
# A raw-text helper inside a tagged template's ${...}: Prisma.raw(x), sql.raw(x) (drizzle) and
# sql.unsafe(x) (postgres.js) put x into the query as text, not as a bind parameter, so a template
# that calls one is built from strings even behind a SQL tag.
_SQL_RAW = re.compile(r"\b(?:raw|unsafe)\s*\(")
# A file that makes its own `sql` tag: `const sql = String.raw` (for editor highlighting) or a function
# that joins the parts. Such a tag builds a plain string, so its templates aren't bind parameters.
# A `sql` imported from another module that does the same is out of reach.
_OWN_SQL_TAG = re.compile(
    r"\b(?:sql|SQL)\s*=\s*(?:String\.raw\b|(?:async\s+)?(?:function\b|\((?:(?!\b(?:sql|SQL)\s*=\s*(?:async\s+)?\()[^)])*\)\s*=>|\w+\s*=>))"
    r"|\bfunction\s+(?:sql|SQL)\s*\("
)


def _calls_raw(body: str) -> bool:
    """Whether a template body calls a raw-text helper anywhere after its first `${`. Cutting each
    ${...} at its first `}` would miss one after an object literal or destructuring, as in
    `${sorts.map(({ col }) => sql.raw(col))}`, and one search from the first `${` stays linear."""
    start = body.find("${")
    return start != -1 and bool(_SQL_RAW.search(body, start))


def _sql(path: str, number: int, text: str, ext: str, own_tag: bool = False) -> list[Finding]:
    for start, end, quote, body in _scan(text, ext)[1]:
        if body is None or not _SQL.search(body) or not (_SQL_UPPER.search(body) or _SQL_SIGNS.search(body)):
            continue
        before, after = text[:start], text[end:]
        if ext in (".java", ".kt") and not _JOINS.search(before):
            after = _CONSTANTS.sub("", after)
        interpolated = (
            (ext != ".scala" and _F_PREFIX.search(before) and "{" in body and not (ext == ".cs" and _FORMATTABLE.search(before)))
            or (
                quote in ('"', "`", '"""') and "${" in body
                and not (quote == "`" and not own_tag and _SQL_TAG.search(before) and not _calls_raw(text[start:end]))
                and not (ext == ".scala" and _SCALA_SQL_TAG.search(before) and not _SCALA_SQL_RAW.search(text[start:end]))
            )
            or (ext == ".rb" and quote == '"' and "#{" in body)
            or (ext == ".php" and quote == '"' and re.search(r"\$[A-Za-z_]", text[start:end]))
            # A name in capitals is a constant in Kotlin, most often a table's, and `\$` is only a `$`.
            or (ext == ".kt" and quote in ('"', '"""') and re.search(r"(?<!\\)\$[a-z_]", body))
        )
        # A number can't hold a quote, so `%d` alone is fine, unless something else is joined on the line.
        built = _AFTER.match(after) or _BEFORE.search(before) or (_FORMAT_CALL.search(before) and (
            re.search(r"%[sv]|\{\d*\}", body)
            or "%d" in body and (re.search(r"%[^d%]", body) or re.search(r"\+(?!=)", before + after))))
        if interpolated or built:
            return [_finding(
                path, number, "code/sql",
                title="SQL built from strings",
                detail=(
                    "This SQL is put together with string formatting, so a value containing a quote can "
                    "change what the query does (SQL injection)."
                ),
                suggestion=(
                    "Use the database driver's placeholders and pass the values separately, for example "
                    '`cursor.execute("SELECT * FROM users WHERE id = %s", (user_id,))`.'
                ),
                confidence=0.7,
            )]
    return []


def _query_values(lines: dict[int, str], whole: bool, ext: str, tree: ast.Module | None) -> Values | sql_values_php.Values | None:
    """What the values in a Python or PHP file come from, when all of it is at hand and Python's parses."""
    text = "\n".join(lines.values())
    if ext == ".php":
        return sql_values_php.Values(text) if whole and len(text) <= MAX_PARSE and list(lines) == list(range(1, len(lines) + 1)) else None
    try:
        return Values(tree, text, lambda sql: bool(_SQL.search(sql.replace("\n", " ")))) if tree else None
    except RecursionError:
        return None


def _all_fixed(values: Values | sql_values_php.Values, number: int, text: str, start: int) -> bool:
    """Whether the SQL on a line is put together only from what can't hold a stranger's quote. Its code starts there, after a comment."""
    if isinstance(values, sql_values_php.Values):
        return all(values.fixed_at(number, start + at) for at, _, _, body in _scan(text, ".php")[1] if body and _SQL.search(body))
    try:
        return values.fixed_on(number)
    except RecursionError:  # an expression hundreds of parts long
        return False


# ── CORS ─────────────────────────────────────────────────────────────────

_CORS = (
    re.compile(r"""(?i)access-control-allow-origin["']?\]?\s*+(?:[:,=]|(?<=\s))\s*["']?\*(?![\w*.])"""),
    re.compile(
        r"""(?i)\b(?:allow_?origins|allowed_?origins|origins|origin)"""
        r"""["']?\s*[:=]\s*+(?:\[\]string\s*+)?[\[{(]?\s*["']\*["']"""
    ),
    re.compile(r"""\borigins\s+["']\*["']"""),
    re.compile(r"\bcors\s*\(\s*\{(?:(?!\bcors\s*\(\s*\{)[^}])*\borigin\s*:\s*true\b"),
    re.compile(r"\bCORS_(?:ORIGIN_ALLOW_ALL|ALLOW_ALL_ORIGINS)\s*=\s*True\b"),
)


def _cors(path: str, number: int, text: str) -> list[Finding]:
    if not any(pattern.search(text) for pattern in _CORS):
        return []
    return [_finding(
        path, number, "code/cors-any",
        title="CORS allows any origin",
        detail=(
            "This lets any website call this server from a visitor's browser and read the replies. That's "
            "fine for a public, read-only API, but not for anything that uses cookies or returns private data."
        ),
        suggestion="List the origins that need access instead of allowing all of them.",
        severity="medium",
    )]
