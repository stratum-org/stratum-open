"""What the package on PyPI holds (pyproject.toml, MANIFEST.in)."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def test_the_source_package_has_the_code_and_not_the_tests(tmp_path):
    pytest.importorskip("setuptools", "77")  # the version pyproject.toml asks for
    for name in ("pyproject.toml", "MANIFEST.in", "README.md", "LICENSE"):
        shutil.copy(ROOT / name, tmp_path)
    shutil.copytree(ROOT / "stratum_open", tmp_path / "stratum_open", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").touch()
    subprocess.run([sys.executable, "-c", "from setuptools import setup; setup()", "-q", "egg_info"], cwd=tmp_path, check=True)
    files = (tmp_path / "stratum_open.egg-info" / "SOURCES.txt").read_text(encoding="utf-8").splitlines()
    assert "stratum_open/cli.py" in files and "stratum_open/agent_prs.yml" in files
    assert not [name for name in files if name.startswith("tests/")]
