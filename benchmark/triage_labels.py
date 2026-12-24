"""Are triage's labels right? Replay them on closed PRs of projects Stratum
was never tuned on, and compare each label with what became of the PR.

    python benchmark/triage_labels.py pick --out benchmark/results/<name>     # the projects and the pinned PRs
    python benchmark/triage_labels.py run --out benchmark/results/<name>      # start it again to go on
    python benchmark/triage_labels.py sample benchmark/results/<name> --to <a folder outside the repository>     # the PRs to read
    python benchmark/triage_labels.py score benchmark/results/<name>          # after read-1.csv and read-2.csv are in it

What counts as right, and which result means a label isn't to be trusted, was
settled before any PR was replayed: results/2026-12-23-triage-labels/protocol.md.

`pick` chooses the projects and the PRs by rule and a fixed seed. It writes
prs.json, each PR pinned by its head commit, and projects.csv: every project
it looked at, why it was left out, and how many PRs each rule left out.

`run` gives each pinned PR to stratum_open/replay.py and keeps what it says in
raw/, one file per PR. It says how far it is and never what a label was, so
nobody can stop or change the run because of what it finds. It keeps to one
version of stratum_open, waits when fewer than --reserve requests are left this
hour or GitHub can't be reached, and ends with code 2 while a PR isn't read.

`score` writes summary.md. It uses GITHUB_TOKEN or `gh auth token`, only ever
to read, and keeps what `pick` read in benchmark/.cache.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime
from importlib import metadata
from itertools import groupby
from pathlib import Path
from statistics import NormalDist

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench import CACHE, _token  # noqa: E402
from results_page import Z, wilson  # noqa: E402
from stratum_open import replay  # noqa: E402
from stratum_open.checks import bandit  # noqa: E402
from stratum_open.checks.common import BINARY_EXTENSIONS, extension  # noqa: E402
from stratum_open.github.api import GitHub, GitHubError  # noqa: E402
from stratum_open.policy import Policy  # noqa: E402
from stratum_open.runner import Context  # noqa: E402
from stratum_open.triage import KEYS, is_doc, is_test  # noqa: E402

HERE = Path(__file__).resolve().parent
SEED = "2026-12-23"
OPENED = ("2026-09-08", "2026-11-30")  # not older, see HELD_KEPT; each has had 3 weeks or more to be decided
HELD_KEPT = 120  # days for which GitHub still shows a workflow run that nobody approved
LANGUAGES = ("Python", "JavaScript", "TypeScript", "Go", "Rust", "Java", "C++", "C#", "PHP", "Ruby")
SIZES = {"large": ">=20000", "medium": "4000..8000"}  # stars
SWEEP = 10  # PRs one person closes unmerged in a day, from which on it clears the queue and judges none of them
MIN_MERGED, MIN_DECLINED, MIN_OUTSIDE = 30, 15, 10  # PRs a project must have once the rules have left some out
COLLECTION = re.compile(r"awesome|algorithms|interview|tutorial|(?<!dis)course|curriculum|cheat-?sheet|examples?\b|template|public-apis", re.I)  # a list or lessons, not software
MIN_CODE = 0.5  # the share of those that change code: lists of links and prose take PRs too
MAX_LANDED = 0.05  # of the PRs closed unmerged, the share that was in fact merged by hand
LOOK_BACK = 400  # the newest PRs of the period that are read for a project
DRAW = {"merged, first": 15, "merged, other": 30, "declined": 30}
GRACE = 3600  # seconds after opening in which a push or an edit still counts as opening it
STOP_BELOW = 1500  # requests or points left this hour

OFFLINE = 300  # seconds to wait when GitHub can't be reached

# The PRs that two agents read without seeing the label: how many of each, and of one project at most.
READ = {"ready": 40, "low_effort": 40, "needs_work": 20, "needs_human": 20}
READ_PER_PROJECT = 4
READERS = (1, 2)
QUESTIONS = {"start_review": "Would start reviewing it", "checked": "Its author checked it"}
ANSWERS = ("yes", "no", "can't tell")
READ_DIFF = 40_000  # characters of a diff on a page to read
DRAWS = 10_000
MIN_LABELLED, MIN_PROJECTS = 30, 10  # with fewer PRs or projects than this, nothing is said of a label
MAX_FIRST = 0.10  # of the merged PRs by first-time contributors, the share that may be called low effort
WHO = {"first-time contributors": lambda pr: pr["first"], "others from outside": lambda pr: not pr["first"] and not pr["inside"],
       "people with write access": lambda pr: pr["inside"]}
ROWS = (("All: merged", "base ready"), ("`ready`: merged", "right ready"), ("... against all PRs of the same projects", "lift ready"),
        ("... against those that don't need a maintainer", "over judged ready"),
        ("As many PRs, the smallest: merged", "size ready"), ("`ready` against those", "over size ready"),
        ("CI passes: merged", "ci ready"), ("`ready` against those", "over ci ready"),
        ("All: declined", "base low_effort"), ("`low effort`: declined", "right low_effort"), ("... against all PRs of the same projects", "lift low_effort"),
        ("As many PRs, the largest: declined", "size low_effort"), ("`low effort` against those", "over size low_effort"),
        ("`needs work`: declined", "right needs_work"), ("... against all PRs of the same projects", "lift needs_work"),
        ("`needs a maintainer`: merged", "merged needs_human"))

# Projects whose PRs or templates were read to write or tune triage, the queue or replay. Those of the benchmark's
# own lists and of agent_prs.yml are read from there.
TUNED_ON = """
angular/angular ansible/ansible apache/airflow apache/arrow apache/superset astral-sh/ruff astral-sh/ty astropy/astropy
bevyengine/bevy bitwarden/clients blakeblackshear/frigate calcom/cal.com celery/celery celery/kombu denoland/deno
django/django electron/electron facebook/react fluxcd/pkg ggml-org/llama.cpp go-gitea/gitea godotengine/godot
gohugoio/hugo gradio-app/gradio grafana/grafana hashicorp/terraform helm/helm home-assistant/core
huggingface/transformers jupyterlab/jupyterlab keycloak/keycloak langgenius/dify laravel/framework mastodon/mastodon
matplotlib/matplotlib microsoft/vscode n8n-io/n8n neovim/neovim nextcloud/server nodejs/node numpy/numpy
open-webui/open-webui opencv/opencv oxc-project/oxc-resolver pandas-dev/pandas prettier/prettier pydata/xarray
pytest-dev/pytest python/cpython pytorch/pytorch rails/rails redis/redis-py rust-lang/rust rust-lang/rust-clippy
scikit-learn/scikit-learn scipy/scipy spring-projects/spring-boot sveltejs/kit sympy/sympy tldraw/tldraw traefik/traefik
vercel/next.js vercel/workflow vitessio/vitess vuejs/core zulip/zulip
""".split()

# ── the rules that leave a PR out, first match first ─────────────────────

BOT = re.compile(r"\[bot\]$|(?:^|[-_])(?:bot|robot)(?:$|[-_])|[a-z]-?bot$|^(?:renovate|dependabot|weblate|crowdin|transifex)", re.I)
BACKPORT = re.compile(r"\b(?:back-?port|cherry[- ]?pick|forward[- ]?port|uplift)", re.I)
REVERT = re.compile(r"^\W*(?:\w+(?:\([^)]*\))?!?:\s*)?(?:revert|re-?revert|re-?apply|re-?land)\b", re.I)
RELEASE = re.compile(
    r"^\W*(?:\w+(?:\([^)]*\))?!?:\s*)?(?:(?:prepare|cut|start|publish|tag|draft|create|finali[sz]e|new)\b.*\breleas(?:e|ing)\b"
    r"|releas(?:e|ing)[\s:]+\S*\d+\.\d|release$|(?:bump|set|update|increase)\s+(?:the\s+)?version\b|version packages|(?:bump(?: to)?\s+)?v?\d+\.\d+(?:\.\d+)?[\w.-]*$"
    r"|(?:update|add)\s+(?:the\s+)?changelog\b)", re.I)
# What the last comments say, bots' left out. "Pushed abc1234" is an author's update, not a merge.
LANDED = re.compile(r"\b(?:merged|landed|committed|applied|integrated|cherry[- ]?picked)\b(?: \w+){0,3}?(?: (?:in|as|with|via|by|to|into|on|at))? "
                    r"[`'(\[]*(?:(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|https?://\S+/commit/|(?<=(?:in|to|on) )(?:main|master|trunk|develop|upstream)\b)"
                    r"|\b(?:your|the|these|this)\b[^.\n#]{0,100}\b(?:has|have)(?: already)? been (?:merged|integrated|incorporated)\b|\bclosing as merged\b", re.I)
PR_OR_COMMIT = r"(?:https?://\S+/(?:pull|commit)/|\S*#)\w*\d"
SUPERSEDED = re.compile(
    r"\bsuper[sc]eded (?:by|in|with)\b|\b(?:as|been|is|now|largely|this is) super[sc]eded\b|^super[sc]eded\b|\bsuper[sc]edes this\b|\breplaced (?:by|with) \S*(?:#|/pull/)\d"
    r"|\bclos\w+\b[^.\n]{0,40}\b(?:(?<!more )in favou?r of|as (?:an? )?(?:dup|already|done|obsolete|replaced)|duplicate)|\b(?:dup|dupe|duplicate) of\b"
    r"|\balready (?:been )?(?:fixed|done|merged|implemented|addressed|resolved|landed|handled|solved|added|included|integrated) (?:in|by|via|on|with|upstream)\b"
    rf"|\b(?:fix|fixed|done|handled|covered|implemented|addressed|resolved|solved|landed|merged|included) (?:in|by|via|with|through) {PR_OR_COMMIT}"
    r"|\bclos(?:e|ed|ing)\b(?: (?:this|the|it|PR|one|out|as|now|in|for|by|via|with|and|since|of|favou?r|due|to|because)){0,6} (?:https?://\S+/pull/|\S*#)\d+"
    rf"|{PR_OR_COMMIT}[^.\n]{{0,20}} the same (?:fix|change)\b|\bthe same (?:fix|change)\b[^.\n]{{0,40}} {PR_OR_COMMIT}"
    rf"|\b(?:fix|address|solv|resolv|implement)(?:ing|ed) (?:this|it|that) (?:in|by|via|with) {PR_OR_COMMIT}"
    r"|(?<!must be )(?<!should be )(?<!to be )(?<!can )\b(?:address|fix|solv|resolv|implement)(?:ed|ing)?\b[^.\n]{0,60}\b(?:differently|ourselves|(?:in|with) an?(?: \w+)? different (?:way|fix|implementation|approach))\b"
    r"|\b(?:merged|going with|went with) (?:\S*#\d+ instead|the other (?:one|PR))\b|\bfixed in another PR\b|#\d+ (?:also |already |will )?(?:address|fix|solv|implement|cover)\w* (?:this|it)\b|\b[0-9a-f]{8,40}\b already\b"
    r"|\bour own (?:fix|implementation|version)\b|\bobsolete\b|\b(?:main|master)\b[`'\"]?(?: is)? (?:already|now)\b"
    r"|\b(?:fixed|covered|implemented|solved) (?:in|on) [`'\"]?(?:main|master)\b"
    r"|\b(?:is|are|landed)(?: now| all| already)* (?:in|on) [`'\"]?(?:main|master)\b(?!:)|\bdirectly (?:to|on) [`'\"]?(?:main|master)\b"
    r"|\bin (?:its|their) favou?r\b|\bas part of (?:https?://\S+/pull/|\S*#)\d+|\bcontinues? (?:to|in) (?:https?://\S+/pull/|\S*#)\d+"
    r"|\bselected instead\b|\byou(?:'re)?(?: \w+)? co-author\b|\bcredited to you\b|\byou(?:'re| are)? credited\b"
    r"|已(?:在|由)[^\n。]{0,25}#\d|新版已实现|替代实现|已过时"
    rf"|\b(?:merged|cherry[- ]?picked) (?:in|into)(?: here)?\W+{PR_OR_COMMIT}|\bvia this PR\W+{PR_OR_COMMIT}"
    rf"|\bduplicate\b(?: \w+){{0,2}} {PR_OR_COMMIT}|\bcontinued (?:it|this) in {PR_OR_COMMIT}", re.I | re.M)
STALE = re.compile(r"\bclos\w+\b[^.\n]{0,60}\b(?:stale|inactiv\w+|abandoned|no (?:activity|response|reply|updates?))\b|\bstale\b[^.\n]{0,40}\bclos", re.I)
TAKES_OVER = re.compile(r"\b(?:super[sc]ed|replac|continu|carr(?:y|ie)|tak(?:e|es|ing) over|re-?open|re-?submi|alternative to)\w*\W+(?:[\w']+\W+){0,4}?"
                        r"(?:\S*#|https?://\S+/pull/)(\d+)", re.I)
INSIDE = {"OWNER", "MEMBER", "COLLABORATOR"}

LISTED = """query($q: String!, $first: Int!, $after: String) { rateLimit { cost remaining }
  search(query: $q, type: ISSUE, first: $first, after: $after) { pageInfo { hasNextPage endCursor } nodes { ... on PullRequest {
    number title body createdAt closedAt merged lastEditedAt isDraft baseRefName headRefName headRefOid
    author { login __typename } authorAssociation mergedBy { login __typename } labels(first: 20) { nodes { name } }
    closed: timelineItems(last: 1, itemTypes: [CLOSED_EVENT]) { nodes { ... on ClosedEvent { actor { login __typename } closer { __typename } } } }
  } } } }"""
# What is read of fewer PRs, as each part of a query takes GitHub a second or more: the end of the talk on those that
# look declined, and what the drawn ones changed.
TALK = "comments(last: 5) { nodes { author { login __typename } body } }"
CHANGES = """commits(last: 1) { nodes { commit { committedDate } } } files(first: 100) { nodes { path changeType } }
  forced: timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) { nodes { ... on HeadRefForcePushedEvent { createdAt } } }"""
COUNTS = "is:pr is:merged created:{0}..{1}", "is:pr is:closed is:unmerged created:{0}..{1}", "is:pr is:open created:{0}..{1}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    pick = sub.add_parser("pick")
    pick.add_argument("--out", required=True)
    run = sub.add_parser("run")
    run.add_argument("--out", required=True)
    run.add_argument("--reserve", type=int, default=1500, help="wait for the next hour when fewer requests than this are left (default 1500)")
    run.add_argument("--give-up", action="store_true", help="count the PRs GitHub still gives no answer about as unread, instead of trying again")
    sample = sub.add_parser("sample")
    sample.add_argument("out")
    sample.add_argument("--to", required=True, help="a new folder outside the repository, for the two readers")
    sub.add_parser("score").add_argument("out")
    args = parser.parse_args()
    out = Path(args.out)
    return {"pick": _pick, "run": lambda out: _run(out, args.reserve, args.give_up), "sample": lambda out: _sample(out, Path(args.to)), "score": _score}[args.command](out)


# ── the projects and their PRs ───────────────────────────────────────────


def used() -> set[str]:
    """The projects a rule, a prompt or a label was ever tried on."""
    lists = [HERE / "prs.json", *(HERE / "planted").glob("*.json")]
    named = {item["repo"] for path in lists for item in json.loads(path.read_text(encoding="utf-8")) if isinstance(item, dict) and "repo" in item}
    named |= set(re.findall(r"github\.com/([\w.-]+/[\w.-]+)/pull/", (HERE.parent / "stratum_open" / "agent_prs.yml").read_text(encoding="utf-8")))
    return {repo.lower() for repo in named | set(TUNED_ON)}


def _pick(out: Path) -> int:
    gh = GitHub(_token(), "")
    projects, prs = [], []
    for language in LANGUAGES:
        waiting = {}
        for size, stars in SIZES.items():
            found = candidates(gh, language, stars)
            random.Random(f"{SEED} {language} {size}").shuffle(found)
            totals = counts(gh, f"{language} {size}", [repo["full_name"] for repo in found])
            waiting[size] = [(repo, totals[repo["full_name"]]) for repo in found]
        sizes = list(SIZES)
        for size in sizes:
            mine: list[dict] = []
            while waiting[size] and not mine:
                repo, total = waiting[size].pop(0)
                project = {"language": language, "size": size, "repo": repo["full_name"], "stars": repo["stargazers_count"], "left_out": ""}
                project |= dict(zip(("merged", "unmerged", "still_open"), total))
                projects.append(project)
                mine = look(gh, repo, project)
            prs += mine
            if not mine and len(sizes) == len(SIZES):  # none of this size fits: a second one of the other size
                sizes += [other for other in SIZES if other != size]
            print(f"{language}, {size}: {mine[0]['repo'] if mine else 'none'}", flush=True)
    out.mkdir(parents=True, exist_ok=True)
    (out / "prs.json").write_text("[\n" + ",\n".join(json.dumps(pr) for pr in prs) + "\n]\n", encoding="utf-8")
    columns = list(dict.fromkeys(key for project in projects for key in project))
    with (out / "projects.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(projects)
    print(f"{len(prs)} PRs of {len({pr['repo'] for pr in prs})} projects")
    return 0


def look(gh: GitHub, repo: dict, project: dict) -> list[dict]:
    """The PRs drawn from a project, or none, and why in `project`."""
    name = project["repo"]
    if name.lower() in used():
        project["left_out"] = "used before"
        return []
    if COLLECTION.search(name):
        project["left_out"] = "a list or lessons, by its name"
        return []
    if project["merged"] < MIN_MERGED or project["unmerged"] < MIN_DECLINED:
        project["left_out"] = "too few closed PRs"
        return []
    main = repo["default_branch"]
    # Most projects fall here, on the first 100 PRs: at twice the rate seen in them there still wouldn't be enough.
    pulls = listing(gh, name, 100)
    why = sift(pulls, main)[1]
    rate = 2 * min(LOOK_BACK, project["merged"] + project["unmerged"]) / len(pulls)
    if any(rate * sum(not why[p["number"]] for p in pulls if p["merged"] == merged) < least for merged, least in ((True, MIN_MERGED), (False, MIN_DECLINED))):
        project |= {"left_out": "too few PRs that someone else decided on", "read": len(pulls)}
        return []
    pulls = listing(gh, name, LOOK_BACK)
    why = sift(pulls, main)[1]
    talk = more(gh, name, "talk", [p["number"] for p in pulls if not p["merged"] and why[p["number"]] in ("", *RULES[-5:])], TALK)
    pulls = [pull | talk.get(pull["number"], {}) for pull in pulls]
    inside, why = sift(pulls, main)
    rules = Counter(reason for reason in why.values() if reason)
    project |= {"read": len(pulls), "opened_from": min(pull["createdAt"] for pull in pulls)[:10], **{f"rule: {rule}": rules[rule] for rule in RULES}}
    kept = [pull for pull in pulls if not why[pull["number"]]]
    merged, declined = [p for p in kept if p["merged"]], [p for p in kept if not p["merged"]]
    outside = [p for p in kept if p["author"]["login"] not in inside]
    if rules["landed by hand"] > MAX_LANDED * len(talk):
        project["left_out"] = "PRs are merged by hand"
    elif len(merged) < MIN_MERGED or len(declined) < MIN_DECLINED:
        project["left_out"] = "too few PRs that someone else decided on"
    elif sum(1 for p in outside if p["merged"]) < MIN_OUTSIDE:
        project["left_out"] = "too few merged PRs from outside"
    if project["left_out"]:
        return []
    first = first_time(gh, name, outside, pulls)
    strata = {"merged, first": [p for p in merged if p["number"] in first], "merged, other": [p for p in merged if p["number"] not in first],
              "declined": declined}
    drawn = {stratum: sorted(random.Random(f"{SEED} {name} {stratum}").sample(sorted(p["number"] for p in members), min(DRAW[stratum], len(members))))
             for stratum, members in strata.items()}
    changes = more(gh, name, "changes", [number for numbers in drawn.values() for number in numbers], CHANGES)
    if sum(changes_code(change) for change in changes.values()) < MIN_CODE * len(changes):
        project["left_out"] = "most PRs change no code"
        return []
    project |= {f"in: {stratum}": len(members) for stratum, members in strata.items()} | {f"drawn: {stratum}": len(numbers) for stratum, numbers in drawn.items()}
    by_number = {pull["number"]: pull | changes.get(pull["number"], {}) for pull in kept}
    return [{"repo": name, "pr": number, "head": by_number[number]["headRefOid"], "stratum": stratum, "weight": round(len(strata[stratum]) / len(numbers), 4),
             "first": number in first, "inside": by_number[number]["author"]["login"] in inside, "unchanged": unchanged(by_number[number])}
            for stratum, numbers in drawn.items() for number in numbers]


def sift(pulls: list[dict], main: str) -> tuple[set[str], dict[int, str]]:
    """Who has write access, as far as their merging and closing others' PRs
    shows it, and for each PR the rule that leaves it out, or ""."""
    inside = {pull["author"]["login"] for pull in pulls if pull["author"] and pull["authorAssociation"] in INSIDE}
    inside |= {who["login"] for pull in pulls for who in [decided_by(pull)] if who and pull["author"] and who["login"] != pull["author"]["login"]}
    taken_over = {int(number) for pull in pulls for number in TAKES_OVER.findall(f"{pull['title']}\n{pull['body']}")}
    closings = [None if pull["merged"] or not (who := decided_by(pull)) or who == pull["author"] else (who["login"], pull["closedAt"][:10]) for pull in pulls]
    a_day = Counter(closings)
    return inside, {pull["number"]: left_out(pull, main, inside, taken_over) or ("closed in a sweep" if closing and a_day[closing] >= SWEEP else "")
                    for pull, closing in zip(pulls, closings)}


RULES = ("a bot's", "no author", "a draft", "another base branch", "a backport", "a revert", "a release", "merged by its author", "merged by a bot for a maintainer",
         "closed by its author", "closed by nobody known", "edited after it was closed", "landed by hand", "superseded", "closed by a bot or as stale", "closed in a sweep")


def left_out(pull: dict, main: str, inside: set[str], taken_over: set[int]) -> str:
    """The first of RULES that leaves a PR out, or ""."""
    author, title, branch = pull["author"], pull["title"], pull["headRefName"]
    if not author:
        return "no author"
    if author["__typename"] == "Bot" or BOT.search(author["login"]):
        return "a bot's"
    if pull["isDraft"]:
        return "a draft"
    if pull["baseRefName"] != main:
        return "another base branch"
    if BACKPORT.search(title) or BACKPORT.search(branch):
        return "a backport"
    if REVERT.search(title) or branch.startswith("revert-"):
        return "a revert"
    if RELEASE.search(title) or re.match(r"(?:changeset-)?releases?[/-]", branch):
        return "a release"
    who = decided_by(pull)
    if pull["merged"]:
        if who and who["login"] == author["login"]:
            return "merged by its author"
        if (not who or is_bot(who)) and author["login"] in inside:
            return "merged by a bot for a maintainer"
    elif not who:
        return "closed by nobody known"
    elif who["login"] == author["login"]:
        return "closed by its author"
    if (pull["lastEditedAt"] or "") > pull["closedAt"]:  # replay reads today's description
        return "edited after it was closed"
    if pull["merged"]:
        return ""
    comments = [c for c in pull.get("comments", {"nodes": []})["nodes"] if c["author"] and not is_bot(c["author"])]
    said = "\n".join(comment["body"] for comment in comments)
    others = "\n".join(comment["body"] for comment in comments if comment["author"]["login"] != author["login"])
    closer = (pull["closed"]["nodes"][0].get("closer") or {}).get("__typename")
    if closer == "Commit" or LANDED.search(others) or any(re.fullmatch(r"\W*(?:merged|landed)\W*", label["name"], re.I) for label in pull["labels"]["nodes"]):
        return "landed by hand"
    if closer == "PullRequest" or pull["number"] in taken_over or SUPERSEDED.search(said):
        return "superseded"
    return "closed by a bot or as stale" if is_bot(who) or STALE.search(others) else ""


def changes_code(change: dict) -> bool:
    """As triage sees it: a file that isn't a document, a test or a binary."""
    paths = [file["path"] for file in (change["files"] or {"nodes": []})["nodes"]]
    return any(not is_doc(path) and not is_test(path) and extension(path) not in BINARY_EXTENSIONS for path in paths)


def is_bot(who: dict) -> bool:
    return who["__typename"] == "Bot" or bool(BOT.search(who["login"]))


def decided_by(pull: dict) -> dict | None:
    """Who merged the PR, or closed it."""
    closed = pull["closed"]["nodes"]
    return pull["mergedBy"] if pull["merged"] else closed[0].get("actor") if closed else None


def unchanged(pull: dict) -> bool:
    """Whether the PR is still as it was opened: nothing pushed and no edit to
    its description since. A commit made before and pushed after isn't seen."""
    since = [pull["lastEditedAt"], *(node["createdAt"] for node in pull["forced"]["nodes"]),
             *(node["commit"]["committedDate"] for node in pull["commits"]["nodes"])]
    opened = datetime.fromisoformat(pull["createdAt"])
    return all((datetime.fromisoformat(when) - opened).total_seconds() <= GRACE for when in since if when)


# ── reading GitHub ───────────────────────────────────────────────────────


def cached(name: str, read):
    """`read()`'s answer, kept on disk under `name`."""
    path = CACHE / "triage" / (re.sub(r"[^\w.-]+", "_", name.replace("#", "sharp")) + ".json")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(read()), encoding="utf-8")
    return json.loads(path.read_text(encoding="utf-8"))


def digest(numbers: list[int]) -> str:
    return hashlib.sha256(json.dumps(numbers).encode()).hexdigest()[:12]


def ask(gh: GitHub, query: str, **variables) -> dict:
    data = gh.graphql(query, **variables)
    if data["rateLimit"]["remaining"] < STOP_BELOW:
        sys.exit(f"Stopping: {data['rateLimit']['remaining']} GraphQL points left this hour. Start it again later.")
    return data


def candidates(gh: GitHub, language: str, stars: str) -> list[dict]:
    """The 100 projects of a language and size with the most stars."""
    query = f'language:"{language}" stars:{stars} pushed:>=2026-12-01 archived:false fork:false'
    found = cached(f"found {language} {stars}", lambda: gh.get("/search/repositories", q=query, sort="stars", per_page=100)["items"])
    return [{key: repo[key] for key in ("full_name", "stargazers_count", "default_branch")} for repo in found]


def counts(gh: GitHub, name: str, repos: list[str]) -> dict[str, list[int]]:
    """How many PRs of OPENED each project merged, closed and still has open."""
    def read() -> dict:
        found: dict[str, list[int]] = {}
        for start in range(0, len(repos), 5):
            some = repos[start:start + 5]
            asked = " ".join(f'r{i}c{j}: search(type: ISSUE, query: "repo:{repo} {kind.format(*OPENED)}") {{ issueCount }}'
                             for i, repo in enumerate(some) for j, kind in enumerate(COUNTS))
            data = ask(gh, f"{{ rateLimit {{ cost remaining }} {asked} }}")
            found |= {repo: [data[f"r{i}c{j}"]["issueCount"] for j in range(len(COUNTS))] for i, repo in enumerate(some)}
        return found
    return cached(f"counts {name} {OPENED} {len(repos)}", read)


def listing(gh: GitHub, repo: str, most: int) -> list[dict]:
    """The `most` newest closed PRs of OPENED, newest first."""
    query = f"repo:{repo} is:pr is:closed created:{OPENED[0]}..{OPENED[1]} sort:created-desc"
    pulls: list[dict] = []
    after = None
    while len(pulls) < most:
        page = cached(f"pulls {repo} {OPENED} {len(pulls)}", lambda: ask(gh, LISTED, q=query, first=50, after=after)["search"])
        pulls += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return pulls


def more(gh: GitHub, repo: str, name: str, numbers: list[int], fields: str) -> dict[int, dict]:
    """`fields` of some PRs, by number."""
    def read(some: list[int]) -> dict:
        asked = " ".join(f"p{number}: pullRequest(number: {number}) {{ {fields} }}" for number in some)
        owner, short = repo.split("/")
        return ask(gh, f'{{ rateLimit {{ cost remaining }} repository(owner: "{owner}", name: "{short}") {{ {asked} }} }}')["repository"]
    found = {}
    for start in range(0, len(numbers), 30):
        some = numbers[start:start + 30]
        found |= cached(f"{name} {repo} {digest(some)}", lambda: read(some))
    return {int(key[1:]): value for key, value in found.items()}


def first_time(gh: GitHub, repo: str, outside: list[dict], pulls: list[dict]) -> set[int]:
    """The PRs whose author had none merged in the project when they opened it."""
    known = {pull["number"] for pull in outside
             if any(p["merged"] and p["author"] and p["author"]["login"] == pull["author"]["login"] and p["closedAt"] < pull["createdAt"] for p in pulls)}
    asked = [pull for pull in outside if pull["number"] not in known]

    def read() -> list[int]:
        first = []
        for start in range(0, len(asked), 25):
            some = asked[start:start + 25]
            data = ask(gh, "{ rateLimit { cost remaining } " + " ".join(
                f'p{p["number"]}: search(type: ISSUE, query: "repo:{repo} is:pr is:merged author:{p["author"]["login"]} merged:<{p["createdAt"]}") '
                "{ issueCount }" for p in some) + " }")
            first += [p["number"] for p in some if not data[f"p{p['number']}"]["issueCount"]]
        return first
    return set(cached(f"first {repo} {digest([pull['number'] for pull in asked])}", read))


# ── replaying the pinned PRs ─────────────────────────────────────────────


def raw_path(out: Path, pr: dict) -> Path:
    return out / "raw" / f"{pr['repo'].replace('/', '__')}__{pr['pr']}.json"


class Session(replay.ReadOnlySession):
    """Knows which reads GitHub gave no answer to. The checks go on without a
    file they couldn't read, and the label would be of a PR read in part."""

    def __init__(self) -> None:
        super().__init__()
        self.unanswered: set[tuple] = set()

    def request(self, method, url, *args, **kwargs):
        response = super().request(method, url, *args, **kwargs)
        read = url, str(kwargs.get("params"))
        if response.status_code in (403, 429) or response.status_code >= 500:
            self.unanswered.add(read)
        else:
            self.unanswered.discard(read)
        return response


def _run(out: Path, reserve: int, give_up: bool = False) -> int:
    if (datetime.now() - datetime.fromisoformat(OPENED[0])).days > HELD_KEPT:
        sys.exit(f"The oldest PRs were opened more than {HELD_KEPT} days ago, and GitHub drops the workflow runs nobody approved. A declined PR would look as if it had no CI.")
    prs = json.loads((out / "prs.json").read_text(encoding="utf-8"))
    (out / "raw").mkdir(exist_ok=True)
    same_version(out / "raw" / "run.json")
    session = Session()
    failed = 0
    for repo, mine in groupby(prs, key=lambda pr: pr["repo"]):
        todo = [pr for pr in mine if not raw_path(out, pr).exists()]
        if not todo:
            continue
        lines: list[str] = []
        gh = GitHub(_token(), repo, session=session, log=lines.append)
        # The defaults, whatever policy the project may have: they are what is measured.
        ctx = Context(gh=gh, policy=Policy(), model=None, bot="-", log=lines.append)
        for pr in todo:
            lines.clear()
            session.unanswered.clear()
            before = session.calls
            try:
                saved = patiently(session, reserve, lambda: one(ctx, pr))
                if session.unanswered:
                    raise GitHubError(0, "a part of the PR couldn't be read")
            except requests.RequestException as exc:
                failed += 1
                print(f"{repo}#{pr['pr']}: {type(exc).__name__}, to be tried again. Waiting {OFFLINE // 60} minutes", flush=True)
                time.sleep(OFFLINE)
                continue
            except GitHubError as exc:
                if not give_up:
                    failed += 1
                    print(f"{repo}#{pr['pr']}: {type(exc).__name__}, to be tried again", flush=True)
                    continue
                saved = {"unread": True}
            path = raw_path(out, pr)
            path.with_suffix(".part").write_text(json.dumps({**pr, **saved, "requests": session.calls - before, "log": lines}, indent=1) + "\n", encoding="utf-8")
            path.with_suffix(".part").replace(path)
        done = sum(raw_path(out, pr).exists() for pr in prs)
        print(f"{repo}: done. {done} of {len(prs)} PRs saved, {session.remaining} requests left this hour", flush=True)
    if failed:
        print(f"{failed} PRs couldn't be read. Start it again to try them once more.")
    return 2 if failed else 0


def one(ctx: Context, pr: dict) -> dict:
    """What replay says of a pinned PR, or that the PR isn't what was pinned."""
    try:
        pull = ctx.gh.pull(pr["pr"])
    except GitHubError as exc:
        if exc.status not in (404, 410, 451):
            raise
        return {"changed": True}  # it's gone, or its project is: asking again would never end
    merged = bool(pull.get("merged_at"))
    if pull["head"]["sha"] != pr["head"] or pull["state"] != "closed" or merged == (pr["stratum"] == "declined"):
        return {"changed": True}
    row = replay._row(ctx, pull, pull["base"]["repo"]["default_branch"])
    if row.note.startswith("Couldn't read it"):
        raise GitHubError(0, row.note)
    # A label such as "low effort" doesn't belong in a public file beside a person's name.
    return {"row": {key: value for key, value in asdict(row).items() if key != "author"}}


def patiently(session: replay.ReadOnlySession, reserve: int, read):
    """`read()`, once `reserve` requests or more are left this hour, and again
    after a rate limit."""
    while True:
        if session.remaining is not None and session.remaining < reserve:
            until = (session.reset or time.time() + 3600) + 5
            print(f"{session.remaining} requests left this hour: waiting until {time.strftime('%H:%M', time.gmtime(until))} UTC", flush=True)
            time.sleep(max(0, until - time.time()))
            session.remaining = None
        try:
            return read()
        except GitHubError as exc:
            if not replay._rate_limited(exc):
                raise
            if session.remaining:  # it's the limit on requests in a short time
                print("GitHub asks for fewer requests: waiting 2 minutes", flush=True)
                time.sleep(120)
            else:
                session.remaining = -1  # below any reserve, 0 too


def same_version(path: Path) -> None:
    """One run is one version of stratum_open, with the Bandit the Action installs."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(HERE.parent), *args], capture_output=True, text=True, check=True).stdout.strip()

    if git("status", "--porcelain", "--", "stratum_open"):
        sys.exit("stratum_open/ has changes that aren't committed, so nobody could run this again.")
    if not bandit.available():
        sys.exit("Install Bandit first (pip install -e '.[bandit]'): the Action has it, and its findings count in triage.")
    now = {"stratum_open": git("rev-parse", "HEAD:stratum_open"), "commit": git("rev-parse", "HEAD"), "bandit": metadata.version("bandit")}
    if not path.exists():
        path.write_text(json.dumps(now, indent=1) + "\n", encoding="utf-8")
    before = json.loads(path.read_text(encoding="utf-8"))
    if any(before[key] != now[key] for key in ("stratum_open", "bandit")):
        sys.exit(f"{path.parent} was begun with another version of stratum_open or Bandit ({before}). Go back to it, or start a new folder.")


# ── the PRs to read by hand ──────────────────────────────────────────────


def _sample(out: Path, to: Path) -> int:
    """read.csv, which says what PR each page is, and a folder for each
    reader with the pages, the instructions and an empty marks.csv."""
    if (out / "read.csv").exists():
        sys.exit(f"{out / 'read.csv'} is there already: drawing again would lose the marks.")
    if to.resolve().is_relative_to(HERE.parent):
        sys.exit("Choose a folder outside the repository, which has the outcomes and the labels.")
    prs, missing, _ = load(out)
    if missing:
        sys.exit(f"{missing} pinned PRs aren't collected yet. Finish `run` first.")
    drawn = []
    for key, wanted in READ.items():
        mine = [pr for pr in prs if pr["key"] == key]
        random.Random(f"{SEED} read {key}").shuffle(mine)
        taken: Counter = Counter()
        for pr in mine:
            if sum(taken.values()) < wanted and taken[pr["repo"]] < READ_PER_PROJECT:
                taken[pr["repo"]] += 1
                drawn.append(pr)
    random.Random(f"{SEED} order").shuffle(drawn)
    pages = []
    for number, pr in enumerate(drawn, start=1):
        gh = GitHub(_token(), pr["repo"])
        pull, diff = gh.pull(pr["pr"]), gh.pull_diff(pr["pr"])
        cut = f"\n\n(The diff goes on for {len(diff) - READ_DIFF:,} more characters.)" if len(diff) > READ_DIFF else ""
        pages.append(f"# {number}. {pull['title']}\n\n{pr['repo']}, +{pr['added']}/-{pr['size'] - pr['added']} lines, CI: {pr['ci']}\n\n"
                     f"## Its description\n\n{pull['body'] or '(none)'}\n\n## Its diff\n\n{diff[:READ_DIFF]}{cut}\n")
    for reader in READERS:
        folder = to / f"reader-{reader}"
        (folder / "pages").mkdir(parents=True)
        shutil.copy(out / "reading.md", folder / "README.md")
        for number, page in enumerate(pages, start=1):
            (folder / "pages" / f"{number:03}.md").write_text(page, encoding="utf-8")
        _write(folder / "marks.csv", ["no", *QUESTIONS, "note"], [(number,) for number in range(1, len(drawn) + 1)])
    _write(out / "read.csv", ["no", "repo", "pr", "why_closed"], ((number, pr["repo"], pr["pr"]) for number, pr in enumerate(drawn, start=1)))
    print(f"{len(drawn)} PRs to read, in {to}. Each reader's marks.csv goes to {out / 'read-1.csv'} or read-2.csv.")
    return 0


def _write(path: Path, columns: list[str], rows) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows([*row, *[""] * (len(columns) - len(row))] for row in rows)


# ── the summary ──────────────────────────────────────────────────────────


def load(out: Path) -> tuple[list[dict], int, Counter]:
    """The PRs that got a label, each with its weight: one project's sum to 1,
    whatever its size, and within it a merged PR counts for as many as the
    draw left out. Also how many aren't collected, and why others have none."""
    pinned = json.loads((out / "prs.json").read_text(encoding="utf-8"))
    drawn = Counter((pr["repo"], pr["stratum"]) for pr in pinned)
    prs, missing, unlabelled = [], 0, Counter()
    for pr in pinned:
        path = raw_path(out, pr)
        if not path.exists():
            missing += 1
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        row = saved.get("row")
        if not row or not row["key"]:
            unlabelled["GitHub gave no answer" if saved.get("unread") else "changed or gone since it was pinned" if not row else row["note"]] += 1
            continue
        prs.append({**pr, "key": row["key"], "ci": row["ci"], "added": row["additions"], "size": row["additions"] + row["deletions"],
                    "merged": pr["stratum"] != "declined"})
    kept = Counter((pr["repo"], pr["stratum"]) for pr in prs)
    for pr in prs:
        pr["weight"] *= drawn[pr["repo"], pr["stratum"]] / kept[pr["repo"], pr["stratum"]]
    totals: dict[str, float] = defaultdict(float)
    for pr in prs:
        totals[pr["repo"]] += pr["weight"]
    for pr in prs:
        pr["weight"] /= totals[pr["repo"]]
    return prs, missing, unlabelled


def share(prs: list[dict], among, hit) -> dict[str, tuple[float, float]]:
    """For each project, the weight of the PRs that `among` takes, and of
    those that also `hit`."""
    sums: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for pr in prs:
        if among(pr):
            sums[pr["repo"]][0] += hit(pr) * pr["weight"]
            sums[pr["repo"]][1] += pr["weight"]
    return {repo: (hits, all_) for repo, (hits, all_) in sums.items()}


def alike(sums: dict, mine: dict) -> dict:
    """`sums`, with each project weighing what it does in `mine`. Otherwise a
    label that is only more common where more is merged would look right."""
    return {repo: (sums[repo][0] / sums[repo][1] * weight, weight) for repo, (_, weight) in mine.items()}


def estimate(repos: list[str], one: dict, other: dict | None = None) -> tuple[float, float, float] | None:
    """A share, or how much higher it is than another, and its 95% interval.

    PRs of one project are alike, so the interval is a cluster bootstrap's:
    projects are drawn with replacement, all their PRs with them, and both
    shares are taken from the same draw. With some 20 projects its plain
    percentiles are too narrow, so they're widened as a t interval is
    (Hesterberg 2015, "expanded percentile")."""
    def value(drawn) -> float | None:
        shares = []
        for sums in (one, other) if other is not None else (one,):
            hits = total = 0.0
            for repo in drawn:
                if repo in sums:
                    hits, total = hits + sums[repo][0], total + sums[repo][1]
            if not total:
                return None
            shares.append(hits / total)
        return shares[0] - shares[1] if len(shares) == 2 else shares[0]

    here = value(repos)
    n = len(repos)
    if here is None or n < 3:
        return None
    draw = random.Random(SEED)
    values = sorted(v for v in (value(draw.choices(repos, k=n)) for _ in range(DRAWS)) if v is not None)
    # Student's t from the normal's quantile (Cornish and Fisher), so no statistics library is needed.
    z, freedom = Z, n - 1
    t = z + (z**3 + z) / (4 * freedom) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * freedom**2)
    tail = NormalDist().cdf(-t * math.sqrt(n / freedom))
    return here, values[int(tail * (len(values) - 1))], values[math.ceil((1 - tail) * (len(values) - 1))]


def by_size(prs: list[dict], key: str) -> set[tuple[str, int]]:
    """In each project, as many PRs as have the label, by size alone: the
    smallest for `ready`, the largest for `low_effort`."""
    chosen = set()
    for repo in {pr["repo"] for pr in prs}:
        mine = sorted((pr for pr in prs if pr["repo"] == repo), key=lambda pr: (pr["size"], pr["pr"]), reverse=key == "low_effort")
        chosen |= {(repo, pr["pr"]) for pr in mine[:sum(pr["key"] == key for pr in mine)]}
    return chosen


def numbers(prs: list[dict]) -> dict:
    """Every estimate the summary prints, by name."""
    repos = sorted({pr["repo"] for pr in prs})
    everyone = lambda pr: True  # noqa: E731
    merged, declined = (lambda pr: pr["merged"]), (lambda pr: not pr["merged"])
    base = {"ready": share(prs, everyone, merged), "low_effort": share(prs, everyone, declined), "needs_work": share(prs, everyone, declined)}
    found = {"base ready": estimate(repos, base["ready"]), "base low_effort": estimate(repos, base["low_effort"])}
    for key in KEYS:
        found[f"share {key}"] = estimate(repos, share(prs, everyone, lambda pr: pr["key"] == key))
        found[f"merged {key}"] = estimate(repos, share(prs, lambda pr: pr["key"] == key, merged))
    for key, right in (("ready", merged), ("low_effort", declined), ("needs_work", declined)):
        mine = share(prs, lambda pr: pr["key"] == key, right)
        found |= {f"right {key}": estimate(repos, mine), f"lift {key}": estimate(repos, mine, alike(base[key], mine))}
        if key != "needs_work":
            chosen = by_size(prs, key)
            size = alike(share(prs, lambda pr: (pr["repo"], pr["pr"]) in chosen, right), mine)
            found |= {f"size {key}": estimate(repos, size), f"over size {key}": estimate(repos, mine, size)}
    ready, judged = share(prs, lambda pr: pr["key"] == "ready", merged), share(prs, lambda pr: pr["key"] != "needs_human", merged)
    found["over judged ready"] = estimate(repos, ready, alike(judged, ready))
    passing = share(prs, lambda pr: pr["ci"] == "passed", merged)
    both = {repo: sums for repo, sums in ready.items() if repo in passing}
    found |= {"ci ready": estimate(repos, passing), "over ci ready": estimate(repos, both, alike(passing, both))}
    for who, among in WHO.items():
        found[f"low effort if merged, {who}"] = estimate(repos, share(prs, lambda pr: pr["merged"] and among(pr), lambda pr: pr["key"] == "low_effort"))
        found[f"right ready, {who}"] = estimate(repos, share(prs, lambda pr: pr["key"] == "ready" and among(pr), merged))
        found[f"base ready, {who}"] = estimate(repos, share(prs, among, merged))
    return found


def verdicts(prs: list[dict], found: dict, as_opened: dict) -> dict[str, tuple[str, list[str]]]:
    """What the numbers mean for each label, by the rule in protocol.md, which
    was settled before there were any."""
    out = {}
    for key in ("ready", "low_effort"):
        mine = [pr for pr in prs if pr["key"] == key]
        if len(mine) < MIN_LABELLED or len({pr["repo"] for pr in mine}) < MIN_PROJECTS:
            out[key] = ("too few to say", [f"{len(mine)} PRs of {len({pr['repo'] for pr in mine})} projects have it"])
            continue
        lift, over, early = found[f"lift {key}"], found[f"over size {key}"], as_opened.get(f"lift {key}")
        against = []
        if lift[1] <= 0:
            against.append("it isn't shown to be right more often than giving every PR the label would be")
        if over[0] <= 0:
            against.append("size alone is right as often")
        if early is None or early[0] <= 0:
            against.append("on the PRs that are still as they were opened, it's right no more often than giving every PR the label")
        if key == "low_effort":
            first = found["low effort if merged, first-time contributors"]
            if found["right low_effort"][0] < 0.5:
                against.append("most of the PRs it's on were merged")
            if first is None or first[2] >= MAX_FIRST:
                against.append(f"it may be on {MAX_FIRST:.0%} or more of the merged PRs by first-time contributors")
        out[key] = ("not to be trusted" if against else "holds up", against)
    return out


def _score(out: Path) -> int:
    prs, missing, unlabelled = load(out)
    if not prs:
        sys.exit(f"Nothing collected in {out / 'raw'} yet.")
    text = render(prs, missing, unlabelled, read_marks(out, prs))
    notes = out / "notes.md"
    if notes.exists():
        text += "\n" + notes.read_text(encoding="utf-8").strip() + "\n"
    (out / "summary.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


def render(prs: list[dict], missing: int, unlabelled: Counter, marks: list[str]) -> str:
    found = numbers(prs)
    opened = [pr for pr in prs if pr["unchanged"]]
    as_opened = numbers(opened)
    names = {"ready": "ready", "needs_work": "needs work", "low_effort": "low effort", "needs_human": "needs a maintainer"}
    lines = ["# Triage's labels against what became of the PRs", "",
             f"{len(prs)} closed PRs of {len({pr['repo'] for pr in prs})} projects. What the numbers mean, and what they can't show, is in [protocol.md](protocol.md).", ""]
    if missing:
        lines += [f"**{missing} of the pinned PRs aren't collected yet, so nothing here is final.**", ""]
    if unlabelled:
        lines += ["Pinned, but without a label: " + "; ".join(f"{n} ({why})" for why, n in unlabelled.most_common()) + ".", ""]
    for key, (verdict, against) in verdicts(prs, found, as_opened).items():
        lines.append(f"- **`{names[key]}`: {verdict}.**" + (f" {'; '.join(against)[0].upper()}{'; '.join(against)[1:]}." if against else ""))
    counted = Counter((pr["key"], pr["merged"]) for pr in prs)
    lines += ["", "## Label against outcome", "",
              "PRs as drawn, and in brackets the share of an average project's PRs once the draw is undone.", "",
              "| Label | Merged | Declined | Of all PRs |", "| --- | --- | --- | --- |"]
    total = sum(pr["weight"] for pr in prs)
    for key in KEYS:
        cells = [f"{counted[key, merged]} ({sum(pr['weight'] for pr in prs if pr['key'] == key and pr['merged'] == merged) / total:.0%})" for merged in (True, False)]
        lines.append(f"| `{names[key]}` | {' | '.join(cells)} | {_range(found[f'share {key}'])} |")
    lines += ["", "## How often a label is right", "", "| | All PRs | PRs still as they were opened |", "| --- | --- | --- |",
              f"| PRs | {len(prs)} | {len(opened)} |"]
    for title, name in ROWS:
        lines.append(f"| {title} | {_range(found.get(name), name)} | {_range(as_opened.get(name), name)} |")
    lines += ["", "## By who opened the PR", "", "| | PRs | `low effort`, of the merged | `ready` that were merged | All that were merged |", "| --- | --- | --- | --- | --- |"]
    for who, among in WHO.items():
        lines.append(f"| {who[0].upper()}{who[1:]} | {sum(map(among, prs))} | " + " | ".join(
            _range(found[f"{name}, {who}"]) for name in ("low effort if merged", "right ready", "base ready")) + " |")
    lines += ["", "## By project", "", "| Project | PRs | " + " | ".join(f"`{names[key]}`" for key in KEYS) + " |", "| --- | --- |" + " --- |" * len(KEYS)]
    for repo in sorted({pr["repo"] for pr in prs}):
        mine = [pr for pr in prs if pr["repo"] == repo]
        cells = [f"{sum(pr['merged'] for pr in mine if pr['key'] == key)} of {sum(pr['key'] == key for pr in mine)} merged" for key in KEYS]
        lines.append(f"| {repo} | {len(mine)} | {' | '.join(cells)} |")
    return "\n".join(lines + marks) + "\n"


def read_marks(out: Path, prs: list[dict]) -> list[str]:
    """What the two readers said, by label, once both are done."""
    if not (out / "read.csv").exists():
        return []

    def rows(name: str) -> list[dict]:
        with (out / name).open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    drawn = rows("read.csv")
    labels = {(pr["repo"], str(pr["pr"])): pr["key"] for pr in prs}
    keys = {row["no"]: labels.get((row["repo"], row["pr"])) for row in drawn}
    lines = ["", "## Read by two coding agents", "",
             f"{len(drawn)} PRs. **No person read them.** Neither agent was shown a label, an outcome or the other's marks. A maintainer's reading would be worth more. "
             "The PRs were drawn by label from a list with more declined ones than there are, so these are shares of the PRs read, not of all PRs with the label."]
    marks = [{row["no"]: row for row in rows(name)} for name in (f"read-{reader}.csv" for reader in READERS) if (out / name).exists()]
    missing = sum(mark.get(no, {}).get(question) not in ANSWERS for mark in marks for no in keys for question in QUESTIONS)
    if len(marks) < len(READERS) or missing:
        return lines + ["", f"**Not finished: {len(marks)} of {len(READERS)} readers' marks are in, with {missing} answers missing.**"]
    for question, heading in QUESTIONS.items():
        lines += ["", f"| {heading} | PRs | " + " | ".join(f"Agent {reader}" for reader in READERS) + " | Same answer |", "| --- | --- |" + " --- |" * (len(READERS) + 1)]
        for key in KEYS:
            mine = [no for no in keys if keys[no] == key]
            cells = []
            for mark in marks:
                yes, no_ = (sum(mark[no][question] == answer for no in mine) for answer in ("yes", "no"))
                low, high = wilson(yes, yes + no_) if yes + no_ else (0, 1)
                cells.append(f"{yes} of {yes + no_} ({low:.0%} to {high:.0%}), {len(mine) - yes - no_} can't tell")
            lines.append(f"| `{key}` | {len(mine)} | {' | '.join(cells)} | {sum(marks[0][no][question] == marks[1][no][question] for no in mine)} |")
        same = sum(marks[0][no][question] == marks[1][no][question] for no in keys) / len(keys)
        chance = sum(math.prod(sum(mark[no][question] == answer for no in keys) / len(keys) for mark in marks) for answer in ANSWERS)
        lines += ["", f"The two gave the same answer on {same:.0%} of the PRs; by chance it would be {chance:.0%}."]
    why = Counter(row["why_closed"] for row in drawn if row["why_closed"])
    if why:
        lines += ["", "Why the `ready` ones that were declined were closed, by a third agent that saw the outcome: "
                  + ", ".join(f"{n} {reason}" for reason, n in why.most_common()) + "."]
    return lines


def _range(value: tuple[float, float, float] | None, name: str = "") -> str:
    if value is None:
        return "-"
    if name.startswith(("lift", "over")):
        return f"{100 * value[0]:+.0f} points ({100 * value[1]:+.0f} to {100 * value[2]:+.0f})"
    return f"{value[0]:.0%} ({value[1]:.0%} to {value[2]:.0%})"


if __name__ == "__main__":
    raise SystemExit(main())
