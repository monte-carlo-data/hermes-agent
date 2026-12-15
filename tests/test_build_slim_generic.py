"""scripts/build_slim_generic.sh refuses bad input before it fetches or builds anything.

The script reads the release tag of the checkout it sits in, so each test runs a copy of it in
a fresh repository, untagged or tagged, never in this checkout, whose tags vary (a release
pipeline checks out a tag).
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_slim_generic.sh"

if not SCRIPT.exists():
    # The tests Docker stage copies tests/ but not scripts/; run-linter runs these.
    pytest.skip("scripts/ is not in this checkout", allow_module_level=True)


# Git must see only the test repository: no GIT_DIR (git exports it to hooks, which would point
# these commands at the real checkout) and no user or system config (commit signing, hooks).
def _env() -> dict[str, str]:
    return {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        },
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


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
        env=_env(),
        timeout=30,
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
        env=_env(),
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


def test_an_exported_git_dir_is_left_alone(tmp_path, monkeypatch):
    # As in a hook of a linked worktree: GIT_DIR names the real repository.
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q", str(outer)], check=True, env=_env())
    monkeypatch.setenv("GIT_DIR", str(outer / ".git"))
    inner = tmp_path / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    _git(inner, "commit", "-q", "--allow-empty", "-m", "test")
    _git(inner, "tag", "v9.9.9")
    found = subprocess.run(
        ["git", "-C", str(outer), "tag"], capture_output=True, text=True, env=_env()
    )
    assert found.stdout == ""


def test_git_ignores_user_and_system_config(tmp_path, monkeypatch):
    # A user config that signs commits (with a signer that always fails) must not reach the tests.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n"
    )
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "test")
    # The system config cannot be replaced from a test: check it is switched off.
    assert _env()["GIT_CONFIG_NOSYSTEM"] == "1"
    assert _env()["GIT_CONFIG_GLOBAL"] == os.devnull


def _build(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """The script with valid integrations, version and build number, plus ``args``."""
    return run(
        repo,
        "--integrations",
        "snowflake",
        "--build-number",
        "1",
        "--version",
        "9.9.9",
        *args,
    )


def test_a_missing_cloud_is_refused(repo):
    result = _build(repo)
    assert result.returncode != 0
    assert (
        "--cloud is required: the cloud whose credential backends and storage the agent"
        " uses (aws, gcp, azure or none)" in result.stderr
    )


@pytest.mark.parametrize("cloud", ["mars", "gcp,azure", "all", "a ws"])
def test_an_unknown_cloud_is_refused(repo, cloud):
    result = _build(repo, "--cloud", cloud)
    assert result.returncode != 0
    assert f"--cloud: unknown cloud '{cloud}'. Known: aws, gcp, azure, none" in (
        result.stderr
    )


def test_the_cloud_option_needs_a_value(repo):
    result = _build(repo, "--cloud")
    assert result.returncode != 0
    assert "--cloud needs a value" in result.stderr


@pytest.mark.parametrize("cloud", ["aws", "GCP", "azure", "none"])
def test_a_known_cloud_passes_the_checks(repo, cloud, tmp_path):
    # Stops at the first step after the input checks: a PATH without docker.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("git", "sed", "tr", "sort", "paste", "grep", "cut", "dirname"):
        found = shutil.which(tool)
        assert found
        (bin_dir / tool).symlink_to(found)
    result = subprocess.run(
        [
            "/bin/bash",
            str(repo / "scripts" / SCRIPT.name),
            "--integrations",
            "snowflake",
            "--build-number",
            "1",
            "--version",
            "9.9.9",
            "--cloud",
            cloud,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={**_env(), "PATH": str(bin_dir)},
    )
    assert result.returncode != 0
    assert "docker is required" in result.stderr
    assert "--cloud" not in result.stderr


def test_help_documents_the_cloud_option(repo):
    result = run(repo, "--help")
    assert result.returncode == 0
    assert "--cloud CLOUD" in result.stdout
    assert "--cloud gcp" in result.stdout


def test_the_built_image_must_import_the_service():
    # An image that builds but cannot start (an import error in the service module, as when the
    # code imports something the apollo-agent ref lacks) fails the script, not the deployment.
    script = SCRIPT.read_text()
    assert (
        '--entrypoint /app/.venv/bin/python "$tag" \\\n'
        "  -c 'import hermes.agent.custom_build, hermes.agent.service.on_prem_service'"
        in script
    )
    assert '|| die "the image cannot start:' in script
