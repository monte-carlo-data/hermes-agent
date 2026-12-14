#!/usr/bin/env python3
"""Check a slim Generic agent image built with scripts/build_slim_generic.sh.

    python3 scripts/check_slim_generic_image.py --image IMAGE --integrations snowflake,postgres

Starts the image as it runs in production (its own CMD; no Monte Carlo credentials, so it never
reaches Monte Carlo), waits for its health endpoint, and fails unless:

- health reports `platform_info.custom_build` true and the selected integrations;
- the connector types the agent reports (what `/api/v1/agent/connectors/types` returns) are core's
  plus the selected integrations' types from the manifest in the image, and none of the others;
- a connection of an integration it was built without is refused with IntegrationNotAvailableError.

Standard library only; needs Docker. Exit status 0 when every check passed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

PLATFORM = "linux/amd64"
PORT = 8080
VENV_PYTHON = "/app/.venv/bin/python"

# Run inside the image: the manifest, and the connector types and refusal through the service's
# own agent, the object `/api/v1/agent/connectors/types` and every connection operation use.
IN_IMAGE = r"""
import json, os, tomllib
from importlib import metadata
os.environ.setdefault("MCD_IN_PROCESS_LOGS_ENABLED", "false")
from apollo.agent.agent import Agent
from apollo.agent.logging_utils import LoggingUtils
manifest = tomllib.loads(
    metadata.distribution("mcd-agent").locate_file("apollo/integrations/integrations.toml").read_text()
)
agent = Agent(LoggingUtils())
types = agent.get_supported_connector_types(None).result
refused = {}
for name, table in manifest["integrations"].items():
    connection_type = table["connection_types"][0]
    response = agent.execute_operation(
        connection_type=connection_type,
        operation_name="check",
        operation_dict={"trace_id": "check", "commands": [
            {"target": "__utils", "method": "build_dict", "kwargs": {"ok": True}}
        ]},
        credentials={},
    )
    refused[name] = (response.result or {}).get("__mcd_error_type__")
print("@@RESULT@@" + json.dumps({"manifest": manifest, "types": types, "refused": refused}))
"""


def expected_types(manifest: dict, names: list[str]) -> tuple[set[str], set[str]]:
    """(connection types the image must serve, manifest types it must not)."""
    served = set(manifest["core"]["connection_types"])
    others: set[str] = set()
    for name, table in manifest["integrations"].items():
        (served if name in names else others).update(table["connection_types"])
    return served, others - served


def check_result(result: dict, names: list[str], health: dict) -> list[str]:
    """The problems with what the image reported; empty when it is the selection."""
    problems = []
    platform_info = health.get("platform_info") or {}
    if platform_info.get("custom_build") is not True:
        problems.append(
            f"health platform_info.custom_build is not true: {platform_info}"
        )
    if platform_info.get("custom_build_integrations") != names:
        problems.append(
            "health custom_build_integrations "
            f"{platform_info.get('custom_build_integrations')} != {names}"
        )
    if health.get("env", {}).get("MCD_AGENT_IS_REMOTE_UPGRADABLE") != "false":
        problems.append("health env MCD_AGENT_IS_REMOTE_UPGRADABLE is not 'false'")
    if health.get("warnings"):
        problems.append(f"health warnings: {health['warnings']}")
    manifest = result["manifest"]
    unknown = sorted(set(names) - set(manifest["integrations"]))
    if unknown:
        problems.append(f"not integrations of this agent: {unknown}")
    types = result["types"].get("__mcd_result__", result["types"])
    native = set(types["connector_types"]["native"])
    served, others = expected_types(manifest, names)
    if not served <= native:
        problems.append(f"connector types missing: {sorted(served - native)}")
    if native & others:
        problems.append(
            f"connector types of unselected integrations: {sorted(native & others)}"
        )
    for name, error_type in sorted(result["refused"].items()):
        if name not in names and error_type != "IntegrationNotAvailableError":
            problems.append(
                f"{name} not refused with IntegrationNotAvailableError: {error_type}"
            )
    return problems


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check
    )


def wait_for_health(port: int, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/api/v1/test/health"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                return json.loads(response.read())
        except (OSError, json.JSONDecodeError):  # URLError, resets, timeouts
            if time.monotonic() > deadline:
                raise
            time.sleep(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--image", required=True)
    parser.add_argument("--integrations", required=True)
    parser.add_argument("--startup-timeout", type=float, default=180)
    args = parser.parse_args(argv)
    names = sorted(
        {n.strip().lower() for n in args.integrations.split(",") if n.strip()}
    )

    name = f"slim-check-{uuid.uuid4().hex[:8]}"
    docker(
        "run", "-d", "--name", name, "--platform", PLATFORM,
        "-e", f"PORT={PORT}", "-e", "MCD_IN_PROCESS_LOGS_ENABLED=false",
        "-p", f"127.0.0.1::{PORT}", args.image,
    )  # fmt: skip
    try:
        try:
            # An ephemeral host port, so that runs at the same time don't collide.
            host = docker("port", name, f"{PORT}/tcp").stdout.splitlines()[0]
            health = wait_for_health(int(host.rsplit(":", 1)[1]), args.startup_timeout)
        except Exception as exc:
            print(f"FAIL: the image did not answer health: {exc}")
            print(docker("logs", "--tail", "50", name, check=False).stdout)
            return 1
        print(
            f"ok: health answered, version {health.get('version')},{health.get('build')}"
        )
        proc = docker("exec", name, VENV_PYTHON, "-c", IN_IMAGE, check=False)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("@@RESULT@@")]
        if proc.returncode or not lines:
            print(
                f"FAIL: could not read the agent's connector types:\n{proc.stderr[-2000:]}"
            )
            return 1
        result = json.loads(lines[-1][len("@@RESULT@@") :])
        problems = check_result(result, names, health)
    finally:
        docker("rm", "-f", name, check=False)
    for problem in problems:
        print(f"FAIL: {problem}")
    if problems:
        return 1
    native = result["types"].get("__mcd_result__", result["types"])["connector_types"][
        "native"
    ]
    print(f"ok: custom build {names}; connector types {sorted(native)}")
    print("ok: every other integration is refused with IntegrationNotAvailableError")
    return 0


if __name__ == "__main__":
    sys.exit(main())
