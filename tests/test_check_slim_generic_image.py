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
    "clouds": {
        "aws": {
            "credentials": ["aws_secrets_manager"],
            "storage": ["S3"],
            "imports": [],
        },
        "gcp": {
            "credentials": ["gcp_secret_manager"],
            "storage": ["GCS"],
            "imports": ["google.cloud.storage"],
        },
        "azure": {
            "credentials": ["azure_key_vault"],
            "storage": ["AZURE_BLOB"],
            "imports": ["azure.identity"],
        },
    },
}
NAMES = ["postgres", "snowflake"]
CLOUD = "gcp"
VERSION = "0.6.5,42"
HEALTH = {
    "version": "0.6.5",
    "build": "42",
    "platform_info": {
        "custom_build": True,
        "custom_build_integrations": NAMES,
        "custom_build_serving": NAMES,
        "custom_build_cloud": CLOUD,
    },
    "env": {"MCD_AGENT_IS_REMOTE_UPGRADABLE": "false"},
}
NATIVE = ["http", "postgres", "redshift", "snowflake", "storage", "git"]


REFUSED = {"refused": True, "error": "CloudNotAvailableError: built without"}
SERVED = {"refused": False, "error": None}


def clouds_found(**changes):
    """What a gcp image reports for each cloud: its own served, the others refused."""
    found = {
        "aws": {
            "imports": {},
            "credentials": {"aws_secrets_manager": REFUSED},
            "storage": {"S3": REFUSED},
        },
        "gcp": {
            "imports": {"google.cloud.storage": None},
            "credentials": {"gcp_secret_manager": SERVED},
            # Not refused; the client may still fail without credentials.
            "storage": {
                "GCS": {"refused": False, "error": "DefaultCredentialsError: x"}
            },
        },
        "azure": {
            "imports": {"azure.identity": "ModuleNotFoundError: no"},
            "credentials": {"azure_key_vault": REFUSED},
            "storage": {"AZURE_BLOB": REFUSED},
        },
    }
    for name, change in changes.items():
        found[name] = {**found[name], **change}
    return found


def result(native=NATIVE, clouds=None, **integrations):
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
        "clouds": clouds_found() if clouds is None else clouds,
    }


def check(res, health=HEALTH, version=VERSION, cloud=CLOUD):
    return chk.check_result(res, NAMES, health, version, cloud)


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


# The cloud ---------------------------------------------------------------------------------


def test_health_must_report_the_cloud():
    health = {
        **HEALTH,
        "platform_info": {**HEALTH["platform_info"], "custom_build_cloud": "azure"},
    }
    assert check(result(), health=health) == ["health custom_build_cloud azure != gcp"]


def test_another_clouds_sdk_installed_fails():
    problems = check(
        result(clouds=clouds_found(azure={"imports": {"azure.identity": None}}))
    )
    assert problems == [
        "cloud azure is not the image's but its module azure.identity is installed"
    ]


def test_another_clouds_sdk_a_selected_integration_brings_is_accepted():
    manifest = {
        **MANIFEST,
        "integrations": {
            **MANIFEST["integrations"],
            "snowflake": {
                "connection_types": ["snowflake"],
                "imports": ["snowflake.connector", "azure.identity"],
            },
        },
    }
    res = result(clouds=clouds_found(azure={"imports": {"azure.identity": None}}))
    res["manifest"] = manifest
    assert check(res) == []


def test_the_images_cloud_sdk_missing_fails():
    problems = check(
        result(
            clouds=clouds_found(
                gcp={"imports": {"google.cloud.storage": "ModuleNotFoundError: no"}}
            )
        )
    )
    assert problems == [
        "cloud gcp is the image's but google.cloud.storage fails: ModuleNotFoundError: no"
    ]


def test_another_clouds_backends_not_refused_fails():
    problems = check(
        result(
            clouds=clouds_found(
                azure={
                    "credentials": {"azure_key_vault": SERVED},
                    "storage": {
                        "AZURE_BLOB": {"refused": False, "error": "ValueError: x"}
                    },
                }
            )
        )
    )
    assert problems == [
        "cloud azure is not the image's but its credentials azure_key_vault are not refused:"
        " None",
        "cloud azure is not the image's but its storage AZURE_BLOB is not refused:"
        " ValueError: x",
    ]


def test_the_images_cloud_backends_refused_fails():
    problems = check(
        result(
            clouds=clouds_found(gcp={"credentials": {"gcp_secret_manager": REFUSED}})
        )
    )
    assert problems == [
        "cloud gcp is the image's but its credentials gcp_secret_manager are refused:"
        " CloudNotAvailableError: built without"
    ]


def test_no_cloud_refuses_every_cloud():
    every_refused = clouds_found(
        gcp={
            "imports": {"google.cloud.storage": "ModuleNotFoundError: no"},
            "credentials": {"gcp_secret_manager": REFUSED},
            "storage": {"GCS": REFUSED},
        }
    )
    health = {
        **HEALTH,
        "platform_info": {**HEALTH["platform_info"], "custom_build_cloud": "none"},
    }
    assert check(result(clouds=every_refused), health=health, cloud="none") == []
    # And a gcp image is not a `none` one.
    assert check(result(), health=health, cloud="none") != []


def test_an_agent_without_clouds_fails():
    res = result(clouds={})
    res["manifest"] = {k: v for k, v in MANIFEST.items() if k != "clouds"}
    assert "the image's agent has no clouds in its manifest" in check(res)


def test_an_unknown_cloud_fails():
    assert "--cloud mars is not a cloud of this agent (aws, gcp, azure, none)" in check(
        result(), cloud="mars"
    )


def test_the_summary_for_no_cloud_says_what_was_checked():
    # `none` has no SDKs or backends of its own: the check asserts every cloud's backends are
    # refused, and the modules of the clouds that have SDKs (not aws: boto3 is core) are absent.
    assert chk.cloud_summary("none", MANIFEST["clouds"]) == (
        "ok: no cloud: every cloud's credential backends and storage types are refused,"
        " and the GCP and Azure SDKs are not installed"
    )


def test_the_summary_for_a_cloud():
    assert chk.cloud_summary("gcp", MANIFEST["clouds"]) == (
        "ok: cloud gcp: its SDKs import and its backends are served; every other cloud's"
        " credential backends and storage types are refused, and the Azure SDKs are not"
        " installed"
    )
    assert chk.cloud_summary("aws", MANIFEST["clouds"]) == (
        "ok: cloud aws: its SDKs import and its backends are served; every other cloud's"
        " credential backends and storage types are refused, and the GCP and Azure SDKs"
        " are not installed"
    )
