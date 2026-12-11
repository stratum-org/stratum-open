"""Writes stratum_open/checks/popular/{pypi,npm,crates}.txt: the most-downloaded
packages on each registry, which the look-alike check never flags.

A new dependency one typo away from a popular package is flagged as a likely
typosquat, unless it's a popular package itself. The hand-kept lists in
popular.py are the names compared against; these files are the much longer
lists of packages too widely used to be someone's typosquat (#50, A3). The
look-alike check reads them; nothing here is compared against.

    python scripts/popular_packages.py

Run it before a release. It reads:
- PyPI: the 15,000 most-downloaded projects of the last 30 days, from
  https://hugovk.dev/top-pypi-packages/ (built from PyPI's BigQuery data);
- npm: npm-high-impact's `topDownload` list, packages with more than about a
  million downloads a week, sorted by downloads (MIT, https://github.com/wooorm/npm-high-impact);
- crates.io: its own API, sorted by downloads in the last 90 days.

Each file keeps the top TOP[registry] names, sorted alphabetically, so a run's
diff shows only the names that came and went. Nothing downloaded is run.
"""

from __future__ import annotations

import io
import json
import re
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

OUT = Path(__file__).resolve().parent.parent / "stratum_open" / "checks" / "popular"
# How many of each registry's names are kept, as measured in #50's A3: a list this long
# exempts the packages the look-alike check flagged in #237 and many more like them.
TOP = {"pypi": 10_000, "npm": 10_000, "crates": 8_000}
AGENT = "stratum-open popular-packages script (https://github.com/stratum-org/stratum-open)"
PYPI = "https://hugovk.dev/top-pypi-packages/top-pypi-packages.min.json"
NPM = "https://registry.npmjs.org/npm-high-impact/latest"
CRATES = "https://crates.io/api/v1/crates"


def main() -> int:
    session = requests.Session()
    session.headers["User-Agent"] = AGENT
    lists = {"pypi": pypi(session), "npm": npm(session), "crates": crates(session, TOP["crates"])}
    OUT.mkdir(exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()
    for registry, (names, source) in lists.items():
        if len(names) < TOP[registry]:
            sys.exit(f"{registry}: only {len(names)} names from {source}, fewer than the {TOP[registry]} kept; nothing written.")
        kept = sorted(set(names[: TOP[registry]]))
        header = [f"# The {TOP[registry]:,} most-downloaded packages on {registry}, from {source}, on {today}.",
                  "# Written by scripts/popular_packages.py; the look-alike check never flags these."]
        (OUT / f"{registry}.txt").write_text("\n".join(header + kept) + "\n", encoding="utf-8", newline="\n")
        print(f"{registry}: {len(kept)} names")
    return 0


def pypi(session: requests.Session) -> tuple[list[str], str]:
    data = session.get(PYPI, timeout=60).json()
    return [row["project"] for row in data["rows"]], f"hugovk.dev/top-pypi-packages ({data.get('last_update', '?')[:10]})"


def npm(session: requests.Session) -> tuple[list[str], str]:
    latest = session.get(NPM, timeout=60).json()
    tarball = session.get(latest["dist"]["tarball"], timeout=60).content
    with tarfile.open(fileobj=io.BytesIO(tarball)) as archive:
        text = archive.extractfile("package/lib/top-download.js").read().decode("utf-8")
    return re.findall(r"'([^']+)'", text), f"npm-high-impact {latest['version']}"


def crates(session: requests.Session, wanted: int) -> tuple[list[str], str]:
    names: list[str] = []
    page = 1
    while len(names) < wanted:
        response = session.get(CRATES, params={"sort": "recent-downloads", "per_page": 100, "page": page}, timeout=60)
        response.raise_for_status()
        found = [crate["name"] for crate in response.json()["crates"]]
        if not found:
            break
        names += found
        page += 1
        time.sleep(1.5)  # crates.io asks crawlers for at most one request a second
    return names, "the crates.io API (recent downloads)"


if __name__ == "__main__":
    raise SystemExit(main())
