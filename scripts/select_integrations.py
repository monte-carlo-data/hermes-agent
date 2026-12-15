#!/usr/bin/env python3
"""Turn the image's MCD_INTEGRATIONS build argument into what the Dockerfile installs.

A build with a list of integrations runs it with the image's own Python, mounted at build time
(it never ships), in three steps.

    python select_integrations.py prepare <MCD_INTEGRATIONS> --lock requirements.txt --out DIR \\
        [--apollo-ref REF] [--cloud <MCD_CLOUD>]

before the install, writes into ``DIR``:

- ``requirements.txt``: two lines, ``mcd-agent[<names>,cloud-<cloud>] @ <apollo-agent URL>`` (at
  ``REF`` when given; ``cloud-<cloud>`` only for a cloud with SDKs of its own, gcp and azure: aws
  runs on core's boto3) and requirements.txt's agent-common line. For ``all`` (only with
  ``--apollo-ref``; the Dockerfile installs requirements.txt itself otherwise) it is
  requirements.txt with that ref.
- ``constraints.txt``, for a list only: requirements.txt without those two lines, passed with
  ``-c`` so that every package the selection needs installs at the version this repository
  tested.
- ``selection``: the canonical selection (lowercase, sorted, comma-separated), or ``all``.

It fails on an empty selection, a name that is not shaped like an integration name (lowercase
letters, digits, dashes: nothing else reaches the pip requirement line), and ``all`` combined
with names. ``MCD_CLOUD``, the cloud whose credential backends and storage the agent uses
(``aws``, ``gcp``, ``azure`` or ``none``), is required with a list and refused with ``all`` (a
full image has every cloud), with apollo-agent's own values and messages.

    python select_integrations.py finish <selection> --lock requirements.txt [--cloud <MCD_CLOUD>]

after the install, fails when a name is not an integration of the installed agent (its
``apollo/integrations/integrations.toml``), or when a package was installed that requirements.txt
does not pin at that version. For a list, it then writes the agent's custom build marker
(``apollo/agent/custom_build`` in the installed package), which makes the agent report the build
as custom in health, refuse remote upgrades and, through hermes, serve only those integrations.
With a cloud, when the installed agent's manifest has a ``[clouds]`` table (apollo-agent 1.16.0
and later), it also fails when the agent does not know the cloud, does not provide its extra, or
its SDK modules do not import, and writes the cloud marker (``apollo/agent/custom_build_cloud``),
which makes the agent refuse the other clouds' credential backends and storage types. An older
agent has every cloud's SDKs in core and gets no cloud marker.
For ``all`` (another apollo-agent ref) it only checks the install and writes no marker.

    python select_integrations.py check-version <MCD_INTEGRATIONS> --code-version V \\
        --build-number N

where the version file is written, fails for a list when ``code_version`` is not a release
version (digits and dots, such as 0.6.5, optionally followed by a pre-release suffix; not all
zeros) or ``build_number`` is not a positive integer: Monte Carlo decides what an agent supports
from its build number, and a custom image left on placeholders reads as another agent.

Errors exit 2 with one line on stderr. Standard library only (Python >= 3.11).
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import sys
import tomllib
from importlib import metadata
from pathlib import Path

ALL_INTEGRATIONS = "all"
ENV_NAME = "MCD_INTEGRATIONS"
AGENT_DISTRIBUTION = "mcd-agent"
AGENT_COMMON_DISTRIBUTION = "agent-common"
MANIFEST_PATH = "apollo/integrations/integrations.toml"
MARKER_PATH = "apollo/agent/custom_build"
CLOUD_ENV_NAME = "MCD_CLOUD"
CLOUD_MARKER_PATH = "apollo/agent/custom_build_cloud"
NO_CLOUD = "none"
# apollo-agent's clouds (manifest `[clouds]`), known before the agent is installed. Those with SDKs
# of their own install them as the extra cloud-<name>; aws runs on core (boto3). finish() checks
# this against the installed agent. Update both when apollo-agent's manifest adds a cloud.
CLOUDS = ("aws", "gcp", "azure")
CLOUDS_WITH_SDK_EXTRAS = frozenset({"gcp", "azure"})
# pip comes with `python -m venv`. setuptools is never in the lock (pip-compile leaves it out), but
# mcd-agent[looker-git] requires it; the Dockerfile's next step pins both, as for a full image.
UNLOCKED_DISTRIBUTIONS = frozenset({"pip", "setuptools"})

_URL_LINE_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)\s*@\s*(?P<url>\S+)\s*$")
_PIN_LINE_RE = re.compile(r"^(?P<name>[A-Za-z0-9._-]+)==(?P<version>\S+)\s*$")
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
# Manifest integration names. Anything else is refused before it reaches a pip requirement line.
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
# A release version (1.15.9, 0.6.5, or a pre-release such as 0.6.6rc4321), never all zeros, and
# usable in a Docker tag (no `+`).
_VERSION_RE = re.compile(r"[0-9]+(\.[0-9]+)+[0-9a-z.-]*")


class SelectionError(ValueError):
    pass


def normalize(name: str) -> str:
    """A distribution name as PEP 503 compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def canonical_selection(value: str) -> list[str] | None:
    """The sorted names ``value`` lists; None for ``all``. Names are checked later, against
    the manifest of the agent that gets installed."""
    names = [name.strip().lower() for name in value.split(",")]
    names = [name for name in names if name]
    if not names:
        raise SelectionError(
            f"{ENV_NAME} is empty: use {ALL_INTEGRATIONS!r} for every integration, or a"
            " comma-separated list of integration names"
        )
    invalid = [name for name in names if not _NAME_RE.fullmatch(name)]
    if invalid:
        raise SelectionError(
            f"{ENV_NAME}: {', '.join(repr(name) for name in invalid)} is not an integration"
            " name (lowercase letters, digits and dashes)"
        )
    if ALL_INTEGRATIONS in names:
        if len(set(names)) > 1:
            raise SelectionError(
                f"{ENV_NAME}={value!r}: {ALL_INTEGRATIONS!r} cannot be combined with"
                " integration names"
            )
        return None
    return sorted(set(names))


def cloud_extra(cloud: str) -> str:
    return f"cloud-{cloud}"


def _unknown_cloud(value: str, known: list[str]) -> SelectionError:
    return SelectionError(
        f"{CLOUD_ENV_NAME}={value!r}: unknown cloud. Known: {', '.join(known)}"
    )


def canonical_cloud(value: str, names: list[str] | None) -> str | None:
    """The cloud ``value`` (MCD_CLOUD) names, lowercase; None for ``all`` without one. Raises
    SelectionError on an unknown cloud, a list without a cloud and ``all`` with one. The
    messages are apollo-agent's (its scripts/select_integrations.py)."""
    cloud = value.strip().lower()
    if not cloud:
        if names is None:
            return None
        raise SelectionError(
            f"{ENV_NAME}={','.join(names)} is a custom build: the generic target needs "
            f"--build-arg {CLOUD_ENV_NAME}=<aws, gcp, azure or {NO_CLOUD}>, the cloud whose "
            "credential backends and storage the agent uses. See docs/slim-generic-agent.md"
        )
    if cloud not in (*CLOUDS, NO_CLOUD):
        raise _unknown_cloud(value, [*CLOUDS, NO_CLOUD])
    if names is None:
        raise SelectionError(
            f"{CLOUD_ENV_NAME}={value!r} with {ENV_NAME}={ALL_INTEGRATIONS}: a full image has"
            f" every cloud; {CLOUD_ENV_NAME} selects the cloud of a custom generic image"
        )
    return cloud


def check_version(
    names: list[str] | None, code_version: str, build_number: str
) -> None:
    """Raise SelectionError when a list of integrations is built without a release version."""
    if names is None:
        return
    # The agent reads its version file as "<code_version>,<build_number>".
    if (
        _VERSION_RE.fullmatch(code_version)
        and re.search(r"[1-9]", code_version)
        and re.fullmatch(r"[1-9][0-9]*", build_number)
    ):
        return
    raise SelectionError(
        f"{ENV_NAME}={','.join(names)} is a custom build: pass --build-arg code_version=<release "
        "version> and --build-arg build_number=<that release's build number> (found "
        f"code_version={code_version!r}, build_number={build_number!r}); Monte Carlo decides "
        "what the agent supports from its build number. See docs/slim-generic-agent.md"
    )


def url_lines(lock: str) -> dict[str, tuple[int, str]]:
    """The lock's direct-URL requirements: normalized name -> (line index, URL)."""
    found: dict[str, tuple[int, str]] = {}
    for index, line in enumerate(lock.splitlines()):
        match = _URL_LINE_RE.match(line)
        if match:
            found[normalize(match["name"])] = (index, match["url"])
    return found


def with_ref(url: str, ref: str) -> str:
    """``url`` (``git+https://...git@<ref>``) pointing at another ref."""
    if not _REF_RE.fullmatch(ref):
        raise SelectionError(f"invalid apollo-agent ref {ref!r}")
    base, sep, _ = url.rpartition("@")
    if not sep or not base.startswith("git+"):
        raise SelectionError(f"cannot set the ref of {url!r}: not a git URL with a ref")
    return f"{base}@{ref}"


def prepare(
    names: list[str] | None,
    lock: str,
    apollo_ref: str | None,
    cloud: str | None = None,
) -> tuple[str, str | None]:
    """The requirements and constraints (None for ``all``) to install; ``cloud`` is the
    canonical MCD_CLOUD (``canonical_cloud``)."""
    if names is None and not apollo_ref:
        return lock, None  # the default build: requirements.txt as is, not even parsed
    urls = url_lines(lock)
    for required in (AGENT_DISTRIBUTION, AGENT_COMMON_DISTRIBUTION):
        if required not in urls:
            raise SelectionError(
                f"requirements.txt has no '{required} @ <url>' line to install"
            )
    agent_index, agent_url = urls[AGENT_DISTRIBUTION]
    common_index, _ = urls[AGENT_COMMON_DISTRIBUTION]
    lines = lock.splitlines(keepends=True)
    if apollo_ref:
        agent_url = with_ref(agent_url, apollo_ref)
    if names is None:
        if apollo_ref:
            lines[agent_index] = f"{AGENT_DISTRIBUTION} @ {agent_url}\n"
        return "".join(lines), None
    extras = list(names)
    if cloud in CLOUDS_WITH_SDK_EXTRAS:
        extras.append(cloud_extra(cloud))
    requirements = (
        f"{AGENT_DISTRIBUTION}[{','.join(extras)}] @ {agent_url}\n"
        + lines[common_index].rstrip("\n")
        + "\n"
    )
    constraints = "".join(
        line
        for index, line in enumerate(lines)
        if index not in (agent_index, common_index)
    )
    return requirements, constraints


def locked_versions(lock: str) -> dict[str, str | None]:
    """Normalized name -> pinned version (None for a direct-URL requirement)."""
    versions: dict[str, str | None] = {}
    for line in lock.splitlines():
        pin = _PIN_LINE_RE.match(line)
        if pin:
            versions[normalize(pin["name"])] = pin["version"]
            continue
        url = _URL_LINE_RE.match(line)
        if url:
            versions[normalize(url["name"])] = None
    return versions


def unpinned_packages(installed: dict[str, str], lock: str) -> list[str]:
    """Installed packages (normalized name -> version) that requirements.txt doesn't pin at that
    version: anything a selection pulls in that the tested lock doesn't have."""
    locked = locked_versions(lock)
    problems = []
    for name, version in sorted(installed.items()):
        if name in UNLOCKED_DISTRIBUTIONS or name == AGENT_DISTRIBUTION:
            continue
        if name not in locked:
            problems.append(f"{name}=={version} (not in requirements.txt)")
        elif locked[name] is not None and locked[name] != version:
            problems.append(f"{name}=={version} (requirements.txt pins {locked[name]})")
    return problems


def unknown_integrations(names: list[str], manifest: dict) -> list[str]:
    return sorted(set(names) - set(manifest.get("integrations", {})))


def installed_distributions() -> dict[str, str]:
    return {
        normalize(dist.metadata["Name"]): dist.version
        for dist in metadata.distributions()
    }


def agent_file(relative: str) -> Path:
    return Path(str(metadata.distribution(AGENT_DISTRIBUTION).locate_file(relative)))


def agent_extras() -> set[str]:
    """The extras the installed agent provides."""
    found = metadata.distribution(AGENT_DISTRIBUTION).metadata.get_all("Provides-Extra")
    return {normalize(extra) for extra in found or []}


def module_installed(module: str) -> bool:
    """Whether ``module`` can be found, without importing it (only its parent packages)."""
    try:
        return importlib.util.find_spec(module) is not None
    except ImportError:  # a parent package is missing
        return False


def check_cloud(cloud: str | None, names: list[str], manifest: dict) -> str | None:
    """The cloud marker's content for an agent whose manifest has ``[clouds]``; None for an
    older agent, which has every cloud's SDKs in core. Raises SelectionError when the agent
    does not know the cloud, lacks its extra, or its SDK modules are not installed."""
    clouds = manifest.get("clouds")
    if not clouds:
        return None
    if cloud is None:
        canonical_cloud("", names)  # raises: a list needs a cloud
    assert cloud is not None
    if cloud == NO_CLOUD:
        return cloud
    if cloud not in clouds:
        raise _unknown_cloud(cloud, [*clouds, NO_CLOUD])
    if cloud in CLOUDS_WITH_SDK_EXTRAS and cloud_extra(cloud) not in agent_extras():
        raise SelectionError(
            f"{CLOUD_ENV_NAME}={cloud}: the installed {AGENT_DISTRIBUTION} does not provide"
            f" the extra {cloud_extra(cloud)}"
        )
    missing = [m for m in clouds[cloud].get("imports", []) if not module_installed(m)]
    if missing:
        raise SelectionError(
            f"{CLOUD_ENV_NAME}={cloud}: the cloud's SDK modules are not installed:"
            f" {', '.join(missing)}"
        )
    return cloud


def finish(names: list[str] | None, lock: str, cloud: str | None = None) -> str | None:
    """
    Checks the install against the lock; for a list of integrations (``names`` is None for
    ``all``), also checks the names and the cloud (``canonical_cloud``) and writes the custom
    build marker and, for an agent with clouds, the cloud marker. Returns the cloud marker's
    content, None when none was written.
    """
    cloud_marker = None
    if names is not None:
        # Only a list needs the manifest: an apollo-agent ref older than it still builds `all`.
        try:
            manifest = tomllib.loads(agent_file(MANIFEST_PATH).read_text())
        except FileNotFoundError:
            raise SelectionError(
                "this apollo-agent version has no integration manifest"
                f" ({MANIFEST_PATH}): it cannot build a list of integrations"
            ) from None
        unknown = unknown_integrations(names, manifest)
        if unknown:
            raise SelectionError(
                f"{ENV_NAME}={','.join(names)}: unknown integration(s): {', '.join(unknown)}."
                f" Known: {', '.join(manifest.get('integrations', {}))}"
            )
        cloud_marker = check_cloud(cloud, names, manifest)
    problems = unpinned_packages(installed_distributions(), lock)
    if problems:
        if names is not None:
            raise SelectionError(
                "the selection installed packages requirements.txt does not pin: "
                + "; ".join(problems)
            )
        raise SelectionError(
            "the install has packages requirements.txt does not pin: "
            + "; ".join(problems)
            + ". Build without APOLLO_AGENT_REF (the apollo-agent ref requirements.txt pins),"
            " or from a checkout with a requirements.txt locked for that apollo-agent ref"
        )
    if names is None:
        return None
    agent_file(MARKER_PATH).write_text(",".join(names) + "\n")
    if cloud_marker is not None:
        agent_file(CLOUD_MARKER_PATH).write_text(cloud_marker + "\n")
    return cloud_marker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("selection")
    prep.add_argument("--lock", type=Path, required=True)
    prep.add_argument("--out", type=Path, required=True)
    prep.add_argument("--apollo-ref", default="")
    prep.add_argument(
        "--cloud", default="", help=f"the {CLOUD_ENV_NAME} build argument"
    )
    ver = commands.add_parser("check-version")
    ver.add_argument("selection")
    ver.add_argument("--code-version", default="local")
    ver.add_argument("--build-number", default="0")
    fin = commands.add_parser("finish")
    fin.add_argument("selection")
    fin.add_argument("--lock", type=Path, required=True)
    fin.add_argument("--cloud", default="", help=f"the {CLOUD_ENV_NAME} build argument")
    args = parser.parse_args(argv)
    try:
        names = canonical_selection(args.selection)
        if args.command == "check-version":
            check_version(names, args.code_version, args.build_number)
            return 0
        cloud = canonical_cloud(args.cloud, names)
        lock = args.lock.read_text()
        if args.command == "prepare":
            requirements, constraints = prepare(
                names, lock, args.apollo_ref or None, cloud
            )
            args.out.mkdir(parents=True, exist_ok=True)
            (args.out / "requirements.txt").write_text(requirements)
            if constraints is not None:
                (args.out / "constraints.txt").write_text(constraints)
            selection = ALL_INTEGRATIONS if names is None else ",".join(names)
            (args.out / "selection").write_text(selection + "\n")
            print(
                f"{ENV_NAME}={selection}"
                + (f" {CLOUD_ENV_NAME}={cloud}" if cloud else "")
            )
        else:
            cloud_marker = finish(names, lock, cloud)
            if names is not None:
                print(f"custom build marker: {','.join(names)}")
                print(
                    f"custom build cloud: {cloud_marker}"
                    if cloud_marker
                    else "this apollo-agent version has no clouds (every cloud's SDKs are"
                    " core): no cloud marker"
                )
    except SelectionError as error:
        print(f"select_integrations: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
