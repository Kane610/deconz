"""Tests for dependency and release maintenance helpers."""

from pathlib import Path
import tomllib

from packaging.requirements import Requirement
import pytest
from script._maintenance import next_version, updated_requirement


def test_updated_requirement_preserves_extras_and_markers() -> None:
    """Keep package extras and Python markers while moving the version bounds."""
    requirement = Requirement("example[security]>=1.2,<2; python_version >= '3.14'")

    assert updated_requirement(requirement, "1.5") == (
        'example[security]>=1.5,<2; python_version >= "3.14"'
    )


def test_updated_requirement_updates_exact_pin() -> None:
    """Advance exact pins without changing their constraint style."""
    assert updated_requirement(Requirement("example==1.2"), "1.5") == "example==1.5"


@pytest.mark.parametrize("selected", ["1.1", "2.0rc1"])
def test_updated_requirement_rejects_downgrades_and_prereleases(
    selected: str,
) -> None:
    """Reject resolved versions that are unsafe to publish."""
    with pytest.raises(
        ValueError,
        match="Dependency resolution would downgrade|Dependency resolution returned a prerelease",
    ):
        updated_requirement(Requirement("example>=1.2"), selected)


def test_updated_requirement_rejects_unbounded_requirement() -> None:
    """Require a supported version constraint before updating a requirement."""
    with pytest.raises(ValueError, match="Unsupported dependency constraint"):
        updated_requirement(Requirement("example"), "1.5")


def test_next_version_increments_project_version() -> None:
    """Increment the integer version or accept an explicit higher version."""
    manifest = Path(__file__).parents[1] / "pyproject.toml"
    current = int(
        tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["version"]
    )
    assert next_version(None) == str(current + 1)
    assert next_version(current + 5) == str(current + 5)


def test_next_version_rejects_non_increasing_version() -> None:
    """Refuse a version that is not greater than the project version."""
    manifest = Path(__file__).parents[1] / "pyproject.toml"
    current = int(
        tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["version"]
    )
    with pytest.raises(ValueError, match="must be greater"):
        next_version(current)
