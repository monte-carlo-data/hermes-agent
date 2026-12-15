"""scripts/build_slim_generic.sh refuses bad input before it fetches or builds anything.

The script reads the release tag of the checkout it sits in, so each test runs a copy of it in
a fresh repository, untagged or tagged, never in this checkout, whose tags vary (a release
pipeline checks out a tag).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_slim_generic.sh"

if not SCRIPT.exists():
    # The tests Docker stage copies tests/ but not scripts/; run-linter runs these.
    pytest.skip("scripts/ is not in this checkout", allow_module_level=True)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            *args,
        ],
        check=True,
        capture_output=True,
    )


@pytest.fixture(params=[None, "v9.9.9"], ids=["untagged", "tagged"])
def repo(request, tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "test")
    if request.param:
        _git(tmp_path, "tag", request.param)
    return tmp_path


def run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(repo / "scripts" / SCRIPT.name), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    "integrations",
    ["snow flake", "snowflake\npostgres", "snowflake;postgres", "all", " , "],
)
def test_bad_integrations_are_refused(repo, integrations):
    result = run(
        repo,
        "--integrations",
        integrations,
        "--build-number",
        "1",
        "--version",
        "9.9.9",
    )
    assert result.returncode != 0
    assert "--integrations" in result.stderr


@pytest.mark.parametrize("version", ["0.6.5+x", "0.0.0", "local"])
def test_a_malformed_version_is_refused_before_the_tag_is_compared(repo, version):
    result = run(
        repo, "--integrations", "snowflake", "--build-number", "1", "--version", version
    )
    assert result.returncode != 0
    assert "--version must be a release version" in result.stderr


def test_a_version_other_than_the_checkouts_tag_is_refused(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "test")
    _git(tmp_path, "tag", "v9.9.9")
    result = run(
        tmp_path,
        "--integrations",
        "snowflake",
        "--build-number",
        "1",
        "--version",
        "0.6.5",
    )
    assert result.returncode != 0
    assert "does not match the checkout, which is v9.9.9" in result.stderr


@pytest.mark.parametrize("option", ["--integrations", "--version", "--build-number"])
def test_an_option_without_a_value_is_refused(repo, option):
    result = run(repo, option)
    assert result.returncode != 0
    assert f"{option} needs a value" in result.stderr
