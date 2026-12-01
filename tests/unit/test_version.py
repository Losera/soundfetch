"""The package version is declared twice; keep the two in sync."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import soundfetch

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _pyproject_version() -> str:
    text = PYPROJECT.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        return tomllib.loads(text)["project"]["version"]
    section = re.search(r"^\[project\]\s*$(.*?)(?=^\[)", text, re.M | re.S)
    assert section, "no [project] table in pyproject.toml"
    match = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', section.group(1), re.M)
    assert match, "no version in [project]"
    return match.group(1)


def test_package_version_matches_pyproject():
    assert soundfetch.__version__ == _pyproject_version()
