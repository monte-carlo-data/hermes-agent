import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

LOCK = Path(__file__).resolve().parent.parent / "requirements.txt"
APOLLO_LOCK_URL = "https://raw.githubusercontent.com/monte-carlo-data/apollo-agent/{ref}/requirements.txt"
BOTO_PACKAGES = ["boto3", "botocore", "s3transfer"]


def _locked(lock: str, package: str) -> Requirement:
    for line in lock.splitlines():
        line = line.split(" #")[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        requirement = Requirement(line)
        if canonicalize_name(requirement.name) == canonicalize_name(package):
            return requirement
    raise AssertionError(f"the lock has no {package}")


def _apollo_ref(lock: str) -> str:
    url = _locked(lock, "mcd-agent").url or ""
    match = re.search(r"/apollo-agent\.git@([^#]+)", url)
    assert match, f"no apollo-agent git ref in the mcd-agent pin: {url!r}"
    return match.group(1)


@pytest.fixture(scope="module")
def apollo_lock() -> str:
    """requirements.txt of the apollo-agent ref this lock pins. The installed mcd-agent does not
    ship it, so it is read from GitHub. An unreachable GitHub skips the check, except in CI's
    lint job (CI is set there, not inside `docker build`), where it fails."""
    url = APOLLO_LOCK_URL.format(ref=_apollo_ref(LOCK.read_text()))
    for attempts_left in (2, 1, 0):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read().decode()
        except OSError as ex:
            if isinstance(ex, urllib.error.HTTPError) and ex.code == 404:
                raise
            if attempts_left:
                time.sleep(2)
            elif os.getenv("CI"):
                raise
            else:
                pytest.skip(f"could not read {url}: {ex}")
    raise AssertionError("unreachable")


@pytest.mark.parametrize("package", BOTO_PACKAGES)
def test_boto_lock_matches_the_pinned_apollo_agent(package: str, apollo_lock: str):
    """The agent's S3 and STS code is apollo-agent's, and boto releases change what it sends
    (1.36 changed the S3 checksums, 1.40 the default STS endpoint). apollo-agent adapts to and
    tests the versions it locks. The tests here mock boto3 and agent-base asks only for a minimum,
    so nothing else notices a relock that moves away from them. Only boto3, botocore and s3transfer
    are compared: they build and send those requests. Their own dependencies (jmespath, six, ...)
    may differ from apollo-agent's lock."""
    ours = _locked(LOCK.read_text(), package)
    apollos = _locked(apollo_lock, package)
    assert ours.specifier == apollos.specifier, (
        f"requirements.txt locks {ours}, but the apollo-agent it pins was tested with "
        f"{apollos}: relock with --upgrade-package '{apollos}'"
    )
