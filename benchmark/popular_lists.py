"""What the look-alike check makes of real packages, by which lists it uses
(#50, A3): the measurement behind popular.ESTABLISHED.

The check flags a new dependency one typo away from a name on the hand-kept
lists in popular.py. Every package on a registry's list of most-downloaded
packages is real, so a flag on one is a false alarm. This counts them:

- **Popular packages flagged:** of the top 10,000 (8,000 crates), how many
  the check flags with only the hand-kept KNOWN exempt, as it was before
  ESTABLISHED. With ESTABLISHED it's none, by construction.
- **Long tail:** ranks 10,001 to 15,000 (8,001 to 10,000 crates), which no
  list exempts, for each choice of names to compare against. Longer lists
  of targets catch more typosquats and flag more of these.
- **Planted typosquats:** the `deps/lookalike` cases in planted/risks.yml.

    python benchmark/popular_lists.py

It downloads the rankings scripts/popular_packages.py reads, at a larger
size, so the figures move a little with each day's downloads.
"""

from __future__ import annotations

import sys
from pathlib import Path

import requests
import yaml

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "scripts"), str(HERE)]

import popular_packages  # noqa: E402
from results_page import wilson  # noqa: E402

from stratum_open.checks import dependencies, run_checks  # noqa: E402
from stratum_open.checks.popular import BY_ECOSYSTEM, KNOWN  # noqa: E402
from stratum_open.diff import parse_diff  # noqa: E402
from stratum_open.policy import Policy  # noqa: E402

EXEMPT = {"pypi": 10_000, "npm": 10_000, "crates": 8_000}
TAIL = {"pypi": (10_000, 15_000), "npm": (10_000, 15_000), "crates": (8_000, 10_000)}


def main() -> int:
    session = requests.Session()
    session.headers["User-Agent"] = popular_packages.AGENT
    ranked = {"pypi": popular_packages.pypi(session)[0], "npm": popular_packages.npm(session)[0],
              "crates": popular_packages.crates(session, TAIL["crates"][1])[0]}
    hand = {registry: list(BY_ECOSYSTEM[registry]) for registry in ranked}

    print("| Registry | Popular packages flagged, KNOWN only | 95% interval | Examples |")
    print("| --- | --- | --- | --- |")
    _use(hand, {registry: [] for registry in ranked})
    for registry, names in ranked.items():
        on = {dependencies.normalise(name, registry) for name in hand[registry]}
        top = [name for name in names[: EXEMPT[registry]] if dependencies.normalise(name, registry) not in on]
        flagged = [name for name in top if dependencies.lookalike(name, registry)]
        print(f"| {registry} | {len(flagged)} of {len(top):,} | {_interval(len(flagged), len(top))} | {', '.join(f'`{n}`' for n in flagged[:6])} |")

    print("\n| Names compared against | " + " | ".join(f"Long tail, {r}" for r in ranked) + " | Planted typosquats caught |")
    print("| --- |" + " --- |" * (len(ranked) + 1))
    exempt = {registry: names[: EXEMPT[registry]] for registry, names in ranked.items()}
    for label, size in (("The hand-kept lists", 0), ("Those and the top 500", 500), ("Those and the top 1,500", 1_500),
                        ("The top 1,000 alone", -1_000), ("The top 2,000 alone", -2_000)):
        targets = {registry: (hand[registry] if size >= 0 else []) + names[: abs(size)] for registry, names in ranked.items()}
        _use(targets, exempt)
        cells = []
        for registry, names in ranked.items():
            start, stop = TAIL[registry]
            tail = names[start:stop]
            flagged = sum(1 for name in tail if dependencies.lookalike(name, registry))
            cells.append(f"{flagged} of {len(tail):,} ({_interval(flagged, len(tail))})")
        caught, cases = _planted()
        print(f"| {label} | " + " | ".join(cells) + f" | {caught} of {cases} |")
    return 0


def _use(targets: dict[str, list[str]], exempt: dict[str, list[str]]) -> None:
    dependencies._POPULAR = {registry: {dependencies.normalise(n, registry): n for n in names} for registry, names in targets.items()}
    dependencies._KNOWN = {registry: frozenset(dependencies.normalise(n, registry) for n in (*KNOWN.get(registry, ()), *exempt[registry]))
                           for registry in targets}


def _planted() -> tuple[int, int]:
    cases = [case for case in yaml.safe_load((HERE / "planted" / "risks.yml").read_text(encoding="utf-8")) if case.get("rule") == "deps/lookalike"]
    caught = 0
    for case in cases:
        diff = ""
        for path, text in case["files"].items():
            lines = text.rstrip("\n").split("\n")
            diff += (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
                     + "".join(f"+{line}\n" for line in lines))
        caught += any(f.rule == "deps/lookalike" for f in run_checks(parse_diff(diff), Policy()))
    return caught, len(cases)


def _interval(hits: int, n: int) -> str:
    low, high = wilson(hits, n)
    return f"{100 * low:.1f}% to {100 * high:.1f}%"


if __name__ == "__main__":
    raise SystemExit(main())
