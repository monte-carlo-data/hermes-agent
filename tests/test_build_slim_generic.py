"""scripts/build_slim_generic.sh refuses bad input before it fetches or builds anything."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_slim_generic.sh"

if not SCRIPT.exists():
    # The tests Docker stage copies tests/ but not scripts/; run-linter runs these.
    pytest.skip("scripts/ is not in this checkout", allow_module_level=True)


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize(
    "integrations",
    ["snow flake", "snowflake\npostgres", "snowflake;postgres", "all", " , "],
)
def test_bad_integrations_are_refused(integrations):
    result = run(
        "--integrations", integrations, "--build-number", "1", "--version", "0.6.5"
    )
    assert result.returncode != 0
    assert "--integrations" in result.stderr


def test_a_version_that_is_no_docker_tag_is_refused():
    result = run(
        "--integrations", "snowflake", "--build-number", "1", "--version", "0.6.5+x"
    )
    assert result.returncode != 0
    assert "--version must be a release version" in result.stderr


@pytest.mark.parametrize("option", ["--integrations", "--version", "--build-number"])
def test_an_option_without_a_value_is_refused(option):
    result = run(option)
    assert result.returncode != 0
    assert f"{option} needs a value" in result.stderr
