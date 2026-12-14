"""Tests for scripts/check_slim_generic_image.py's comparison (the Docker part runs in CI)."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_slim_generic_image.py"

if not SCRIPT.exists():
    # The tests Docker stage copies tests/ but not scripts/; run-linter runs these.
    pytest.skip("scripts/ is not in this checkout", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("check_slim_generic_image", SCRIPT)
assert _spec and _spec.loader
chk = importlib.util.module_from_spec(_spec)
sys.modules["check_slim_generic_image"] = chk
_spec.loader.exec_module(chk)

MANIFEST = {
    "core": {"connection_types": ["http", "storage"]},
    "integrations": {
        "snowflake": {"connection_types": ["snowflake"]},
        "postgres": {"connection_types": ["postgres", "redshift"]},
        "bigquery": {"connection_types": ["bigquery"]},
    },
}
NAMES = ["postgres", "snowflake"]
HEALTH = {
    "platform_info": {
        "custom_build": True,
        "custom_build_integrations": NAMES,
    },
    "env": {"MCD_AGENT_IS_REMOTE_UPGRADABLE": "false"},
}


def result(native, refused=None):
    return {
        "manifest": MANIFEST,
        "types": {"__mcd_result__": {"connector_types": {"native": native}}},
        "refused": refused
        or {
            "bigquery": "IntegrationNotAvailableError",
            "snowflake": "SomeConnectionError",
            "postgres": None,
        },
    }


def test_expected_types():
    served, others = chk.expected_types(MANIFEST, NAMES)
    assert served == {"http", "storage", "snowflake", "postgres", "redshift"}
    assert others == {"bigquery"}


def test_a_matching_image_passes():
    native = ["http", "postgres", "redshift", "snowflake", "storage", "git"]
    assert chk.check_result(result(native), NAMES, HEALTH) == []


def test_missing_and_extra_types_fail():
    problems = chk.check_result(
        result(["http", "storage", "snowflake", "bigquery"]), NAMES, HEALTH
    )
    assert "connector types missing: ['postgres', 'redshift']" in problems
    assert "connector types of unselected integrations: ['bigquery']" in problems


def test_an_unrefused_integration_fails():
    refused = {"bigquery": None}
    native = ["http", "postgres", "redshift", "snowflake", "storage"]
    problems = chk.check_result(result(native, refused), NAMES, HEALTH)
    assert problems == ["bigquery not refused with IntegrationNotAvailableError: None"]


@pytest.mark.parametrize(
    "health",
    [
        {},
        {
            "platform_info": {
                "custom_build": True,
                "custom_build_integrations": ["snowflake"],
            }
        },
        {**HEALTH, "env": {"MCD_AGENT_IS_REMOTE_UPGRADABLE": "true"}},
        {**HEALTH, "warnings": ["something"]},
    ],
)
def test_health_without_the_custom_build_fails(health):
    native = ["http", "postgres", "redshift", "snowflake", "storage"]
    assert chk.check_result(result(native), NAMES, health)
