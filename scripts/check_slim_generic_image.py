#!/usr/bin/env python3
"""Check a slim Generic agent image built with scripts/build_slim_generic.sh.

    python3 scripts/check_slim_generic_image.py --image IMAGE --integrations snowflake,postgres \\
        --cloud gcp --expected-version 0.6.5,1234

Starts the image as it runs in production (its own CMD; no Monte Carlo credentials, so it never
reaches Monte Carlo), waits for its health endpoint, and fails unless:

- health, from the running server, reports the expected version, `platform_info.custom_build`
  true, the selected integrations, the cloud (`custom_build_cloud`), and that the server serves
  exactly those integrations (`custom_build_serving`: the selection it applied, not the marker),
  with no warnings;
- an agent built in a second process inside the container the same way main.py builds it
  (custom build selection, then `OnPremService`) reports exactly core's connector types plus the
  selected integrations' types, from the manifest in the image;
- every selected integration's modules import and its connections are not refused, and every
  other integration's are refused with IntegrationNotAvailableError;
- no module of an integration it was built without is installed (unless a selected integration
  lists the same module): the image really lacks those packages, whatever the selection says;
- the image's cloud (the manifest's `[clouds]`; `none` for no cloud): its SDK modules import and
  its credential backends and storage types are not refused; every other cloud's are refused
  with CloudNotAvailableError and their SDK modules are not installed (unless a selected
  integration lists the same module).

Standard library only; needs Docker. Exit status 0 when every check passed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
import uuid

PLATFORM = "linux/amd64"
PORT = 8080
VENV_PYTHON = "/app/.venv/bin/python"
NOT_AVAILABLE = "IntegrationNotAvailableError"
NO_CLOUD = "none"

# Run inside the image, from its workdir (/app). The service is built as hermes/agent/main.py
# builds it, without starting it (no connection to Monte Carlo).
IN_IMAGE = r"""
import importlib, json, os, tomllib
from importlib import metadata
os.environ["MCD_IN_PROCESS_LOGS_ENABLED"] = "false"
from apollo.agent.logging_utils import LoggingUtils
from apollo.egress.agent.config.config_manager import ConfigurationManager
from apollo.egress.agent.config.local_config import LocalConfig
from hermes.agent.custom_build import apply_custom_build_selection
from hermes.agent.service.on_prem_service import OnPremService
apply_custom_build_selection()
service = OnPremService(
    config_manager=ConfigurationManager(persistence=LocalConfig(prefix="MCD")),
    logging_utils=LoggingUtils(),
)
agent = service._agent
manifest = tomllib.loads(
    metadata.distribution("mcd-agent").locate_file("apollo/integrations/integrations.toml").read_text()
)
types = agent.get_supported_connector_types(None).result
integrations = {}
for name, table in manifest["integrations"].items():
    response = agent.execute_operation(
        connection_type=table["connection_types"][0],
        operation_name="check",
        operation_dict={"trace_id": "check", "commands": [
            {"target": "__utils", "method": "build_dict", "kwargs": {"ok": True}}
        ]},
        credentials={},
    )
    imports = {}
    for module in table.get("imports", []):
        try:
            importlib.import_module(module)
            imports[module] = None
        except BaseException as exc:
            imports[module] = f"{type(exc).__name__}: {exc}"
    integrations[name] = {
        "error_type": (response.result or {}).get("__mcd_error_type__"),
        "imports": imports,
    }
# Each cloud's SDK modules, and whether the agent refuses its credential backends and storage
# types: building a backend or storage client is the agent's own path to them. An agent from
# before the cloud split has no clouds (and no apollo.agent.clouds): nothing to probe.
if manifest.get("clouds"):
    from apollo.agent.clouds import CloudNotAvailableError
    from apollo.credentials.factory import CredentialsFactory
    from apollo.integrations.storage.factory import get_storage_client


def outcome(build):
    try:
        build()
    except BaseException as exc:
        return {
            "refused": isinstance(exc, CloudNotAvailableError),
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {"refused": False, "error": None}


def storage(storage_type):
    os.environ["MCD_STORAGE"] = storage_type
    return get_storage_client()


clouds = {}
for name, table in manifest.get("clouds", {}).items():
    imports = {}
    for module in table.get("imports", []):
        try:
            importlib.import_module(module)
            imports[module] = None
        except BaseException as exc:
            imports[module] = f"{type(exc).__name__}: {exc}"
    clouds[name] = {
        "imports": imports,
        "credentials": {
            kind: outcome(lambda: CredentialsFactory.get_credentials_service(
                {"self_hosted_credentials_type": kind}
            ))
            for kind in table.get("credentials", [])
        },
        "storage": {
            kind: outcome(lambda: storage(kind)) for kind in table.get("storage", [])
        },
    }
print("@@RESULT@@" + json.dumps(
    {"manifest": manifest, "types": types, "integrations": integrations, "clouds": clouds}
))
"""


def expected_types(manifest: dict, names: list[str]) -> tuple[set[str], set[str]]:
    """(connection types the image must serve, manifest types it must not)."""
    served = set(manifest["core"]["connection_types"])
    others: set[str] = set()
    for name, table in manifest["integrations"].items():
        (served if name in names else others).update(table["connection_types"])
    return served, others - served


def check_result(
    result: dict, names: list[str], health: dict, expected_version: str, cloud: str
) -> list[str]:
    """The problems with what the image reported; empty when it is the selection and the
    cloud."""
    problems = []
    found_version = f"{health.get('version')},{health.get('build')}"
    if found_version != expected_version:
        problems.append(f"health version {found_version} != {expected_version}")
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
    # What the running server serves, not what the marker says: the in-image probe below runs
    # in a second process, so only health shows that the server applied the selection.
    if platform_info.get("custom_build_serving") != names:
        problems.append(
            "the running agent serves "
            f"{platform_info.get('custom_build_serving')}, not {names}"
        )
    if platform_info.get("custom_build_cloud") != cloud:
        problems.append(
            f"health custom_build_cloud {platform_info.get('custom_build_cloud')} != {cloud}"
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
    if served - native:
        problems.append(f"connector types missing: {sorted(served - native)}")
    if native & others:
        problems.append(
            f"connector types of unselected integrations: {sorted(native & others)}"
        )
    selected_modules = {
        module
        for name in names
        for module in manifest["integrations"].get(name, {}).get("imports", [])
    }
    for name, found in sorted(result["integrations"].items()):
        if name in names:
            if found["error_type"] == NOT_AVAILABLE:
                problems.append(f"{name} is selected but refused with {NOT_AVAILABLE}")
            for module, error in sorted(found["imports"].items()):
                if error:
                    problems.append(f"{name} is selected but {module} fails: {error}")
            continue
        if found["error_type"] != NOT_AVAILABLE:
            problems.append(
                f"{name} not refused with {NOT_AVAILABLE}: {found['error_type']}"
            )
        for module, error in sorted(found["imports"].items()):
            if error is None and module not in selected_modules:
                problems.append(
                    f"{name} is not selected but its module {module} is installed"
                )
    problems.extend(check_clouds(result, cloud, selected_modules))
    return problems


def check_clouds(result: dict, cloud: str, selected_modules: set[str]) -> list[str]:
    """The problems with the image's clouds: ``cloud``'s SDKs and backends served, every other
    cloud's refused and not installed (unless a selected integration lists the module).
    """
    clouds = result["manifest"].get("clouds") or {}
    if not clouds:
        return ["the image's agent has no clouds in its manifest"]
    if cloud != NO_CLOUD and cloud not in clouds:
        known = ", ".join([*clouds, NO_CLOUD])
        return [f"--cloud {cloud} is not a cloud of this agent ({known})"]
    problems = []
    for name, found in sorted(result["clouds"].items()):
        own = name == cloud
        for module, error in sorted(found["imports"].items()):
            if own and error:
                problems.append(
                    f"cloud {name} is the image's but {module} fails: {error}"
                )
            elif not own and error is None and module not in selected_modules:
                problems.append(
                    f"cloud {name} is not the image's but its module {module} is installed"
                )
        for kind in ("credentials", "storage"):
            verb = "are" if kind == "credentials" else "is"
            for backend, outcome in sorted(found[kind].items()):
                if own and outcome["refused"]:
                    problems.append(
                        f"cloud {name} is the image's but its {kind} {backend} {verb}"
                        f" refused: {outcome['error']}"
                    )
                elif not own and not outcome["refused"]:
                    problems.append(
                        f"cloud {name} is not the image's but its {kind} {backend} {verb}"
                        f" not refused: {outcome['error']}"
                    )
    return problems


_CLOUD_LABELS = {"aws": "AWS", "gcp": "GCP", "azure": "Azure"}


def cloud_summary(cloud: str, clouds: dict[str, dict]) -> str:
    """What check_clouds checked, once it found no problem. ``clouds`` is the manifest's
    ``[clouds]``: only clouds with SDK modules of their own (not aws, which runs on core's
    boto3) have SDKs to be absent."""
    others: list[str] = [
        _CLOUD_LABELS.get(name, name)
        for name, table in clouds.items()
        if name != cloud and table.get("imports")
    ]
    absent = ""
    if others:
        names = (
            others[0]
            if len(others) == 1
            else f"{', '.join(others[:-1])} and {others[-1]}"
        )
        absent = f", and the {names} SDKs are not installed"
    if cloud == NO_CLOUD:
        return (
            "ok: no cloud: every cloud's credential backends and storage types are refused"
            + absent
        )
    return (
        f"ok: cloud {cloud}: its SDKs import and its backends are served; every other"
        " cloud's credential backends and storage types are refused" + absent
    )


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
    parser.add_argument(
        "--cloud", required=True, help="the cloud the image was built for (or none)"
    )
    parser.add_argument(
        "--expected-version", required=True, help="<code_version>,<build_number>"
    )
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
        cloud = args.cloud.strip().lower()
        problems = check_result(result, names, health, args.expected_version, cloud)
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
    print(
        "ok: selected integrations import; every other one is refused and not installed"
    )
    print(cloud_summary(cloud, result["manifest"].get("clouds") or {}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
