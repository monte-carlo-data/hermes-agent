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
        "snowflake": {
            "connection_types": ["snowflake"],
            "imports": ["snowflake.connector"],
        },
        "postgres": {
            "connection_types": ["postgres", "redshift"],
            "imports": ["psycopg2"],
        },
        "bigquery": {
            "connection_types": ["bigquery"],
            "imports": ["google.cloud.bigquery"],
        },
    },
}
NAMES = ["postgres", "snowflake"]
VERSION = "0.6.5,42"
HEALTH = {
    "version": "0.6.5",
    "build": "42",
    "platform_info": {
        "custom_build": True,
        "custom_build_integrations": NAMES,
        "custom_build_serving": NAMES,
    },
    "env": {"MCD_AGENT_IS_REMOTE_UPGRADABLE": "false"},
}
NATIVE = ["http", "postgres", "redshift", "snowflake", "storage", "git"]


def result(native=NATIVE, **integrations):
    found = {
        "bigquery": {
            "error_type": "IntegrationNotAvailableError",
            "imports": {"google.cloud.bigquery": "ModuleNotFoundError: no"},
        },
        "snowflake": {
            "error_type": "SomeConnectionError",
            "imports": {"snowflake.connector": None},
        },
        "postgres": {"error_type": None, "imports": {"psycopg2": None}},
    }
    found.update(integrations)
    return {
        "manifest": MANIFEST,
        "types": {"__mcd_result__": {"connector_types": {"native": native}}},
        "integrations": found,
    }


def check(res, health=HEALTH, version=VERSION):
    return chk.check_result(res, NAMES, health, version)


def test_expected_types():
    served, others = chk.expected_types(MANIFEST, NAMES)
    assert served == {"http", "storage", "snowflake", "postgres", "redshift"}
    assert others == {"bigquery"}


def test_a_matching_image_passes():
    assert check(result()) == []


def test_missing_and_extra_types_fail():
    problems = check(result(["http", "storage", "snowflake", "bigquery"]))
    assert "connector types missing: ['postgres', 'redshift']" in problems
    assert "connector types of unselected integrations: ['bigquery']" in problems


def test_an_unrefused_integration_fails():
    problems = check(
        result(bigquery={"error_type": None, "imports": {"google.cloud.bigquery": "x"}})
    )
    assert problems == ["bigquery not refused with IntegrationNotAvailableError: None"]


def test_an_unselected_driver_that_is_installed_fails():
    # The image refuses bigquery (the selection says so), but its package is there.
    problems = check(
        result(
            bigquery={
                "error_type": "IntegrationNotAvailableError",
                "imports": {"google.cloud.bigquery": None},
            }
        )
    )
    assert problems == [
        "bigquery is not selected but its module google.cloud.bigquery is installed"
    ]


def test_a_selected_driver_that_is_missing_fails():
    problems = check(
        result(
            snowflake={
                "error_type": "IntegrationNotAvailableError",
                "imports": {"snowflake.connector": "ModuleNotFoundError: no"},
            }
        )
    )
    assert problems == [
        "snowflake is selected but refused with IntegrationNotAvailableError",
        "snowflake is selected but snowflake.connector fails: ModuleNotFoundError: no",
    ]


def test_a_wrong_version_fails():
    assert check(result(), version="0.6.5,43") == [
        "health version 0.6.5,42 != 0.6.5,43"
    ]


@pytest.mark.parametrize(
    "health",
    [
        {"version": "0.6.5", "build": "42"},
        {
            **HEALTH,
            "platform_info": {
                "custom_build": True,
                "custom_build_integrations": ["snowflake"],
            },
        },
        {**HEALTH, "env": {"MCD_AGENT_IS_REMOTE_UPGRADABLE": "true"}},
        # The running agent did not apply the selection (found by mutating main.py).
        {
            **HEALTH,
            "platform_info": {
                **HEALTH["platform_info"],
                "custom_build_serving": ["all"],
            },
        },
        {**HEALTH, "warnings": ["something"]},
    ],
)
def test_health_without_the_custom_build_fails(health):
    assert check(result(), health=health)
