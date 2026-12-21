"""Release notes come from CHANGELOG.md, and the version being released must have them."""

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from changelog_notes import section  # noqa: E402

SAMPLE = """# Changelog

## [Unreleased]

- next thing

## [1.2.0] - 2027-01-02

### Added
- a tool

## [1.1.0]

- older
"""


def test_section_takes_the_body_up_to_the_next_version():
    assert section(SAMPLE, "1.2.0") == "### Added\n- a tool"
    assert section(SAMPLE, "v1.1.0") == "- older"
    assert section(SAMPLE, "Unreleased") == "- next thing"


def test_section_does_not_match_a_version_prefix_or_a_missing_one():
    assert section(SAMPLE, "1.2") is None
    assert section(SAMPLE, "9.9.9") is None
    assert section("## [2.0.0]\n\n", "2.0.0") is None


def test_the_packaged_version_has_release_notes():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert section((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), version), (
        f"CHANGELOG.md needs a '## [{version}]' section: bump the version and write its notes together"
    )
