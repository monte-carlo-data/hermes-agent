from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

LOCK = Path(__file__).resolve().parent.parent / "requirements.txt"


def _locked_line(package: str) -> str:
    for line in LOCK.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        if canonicalize_name(Requirement(line).name) == canonicalize_name(package):
            return line
    raise AssertionError(f"requirements.txt does not lock {package}")


@pytest.mark.parametrize("package", ["boto3", "botocore"])
def test_lock_keeps_boto3_below_1_36(package: str):
    """Since agent-base v0.0.8 only this lock holds boto3 at 1.35. boto3/botocore 1.36 changed
    the default S3 request checksums, which S3-compatible storage may reject, and the unit tests
    mock boto3, so a dependency bump would pass them. YET-4263 upgrades boto3 on purpose, with
    tests against real storage, and removes or updates this test."""
    line = _locked_line(package)
    specifier = Requirement(line).specifier
    assert any(
        s.operator == "==" and s.version.startswith("1.35.") for s in specifier
    ), (
        f"requirements.txt locks {line}: moving boto3/botocore to 1.36+ is a "
        "deliberate, tested change tracked in YET-4263, which removes or updates this test"
    )
