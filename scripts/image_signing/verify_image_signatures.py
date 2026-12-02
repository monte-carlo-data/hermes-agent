#!/usr/bin/env python3
"""Verify the Cosign signatures on the images of a generic agent release.

Usage:
    python3 scripts/image_signing/verify_image_signatures.py --version 1.2.3 \\
        [--key cosign.pub] [--check-latest] [--hub-repository montecarlodata/agent] \\
        [--insecure-ignore-tlog]

Needs ``cosign``; Docker Hub needs no credentials. Each tag is resolved to its digest and
verified by digest. Prints one line per image; exits 1 if any check fails.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HUB_TARGETS = ("generic",)
DEFAULT_KEY = Path(__file__).resolve().parents[2] / "cosign.pub"
ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


class VerifyError(Exception):
    pass


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True)


def http_head(url: str, headers: dict[str, str]) -> str | None:
    """The manifest digest at ``url``, or None if the registry has no such manifest."""
    request = urllib.request.Request(url, method="HEAD", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.headers.get("Docker-Content-Digest")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise VerifyError(f"{url}: HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise VerifyError(f"{url}: {e.reason}") from e


def http_get_json(url: str) -> dict:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response)
    except urllib.error.URLError as e:
        raise VerifyError(f"{url}: {e}") from e


class Registry:
    """Resolves Docker Hub tags to digests through the registry's HTTP API."""

    def __init__(self, repository: str, auth: str):
        self.repository, self.auth = repository, auth
        self.ref_prefix = repository  # what cosign is given: <prefix>@<digest>

    def digest(self, tag: str) -> str | None:
        url = f"https://registry-1.docker.io/v2/{self.repository}/manifests/{tag}"
        return http_head(url, {"Accept": ACCEPT, "Authorization": self.auth})

    @classmethod
    def docker_hub(cls, repository: str) -> Registry:
        scope = f"repository:{repository}:pull"
        token = http_get_json(
            f"https://auth.docker.io/token?service=registry.docker.io&scope={scope}"
        ).get("token")
        if not token:
            raise VerifyError(f"Docker Hub returned no pull token for {repository}")
        return cls(repository, f"Bearer {token}")


class Report:
    def __init__(self) -> None:
        self.failures = 0
        self.checks = 0

    def ok(self, ref: str, detail: str) -> None:
        self.checks += 1
        print(f"OK    {ref}  {detail}")

    def fail(self, ref: str, detail: str) -> None:
        self.checks += 1
        self.failures += 1
        print(f"FAIL  {ref}  {detail}")


def cosign_verify(key: Path, ref: str, ignore_tlog: bool) -> str | None:
    """None when the signature verifies, else cosign's error."""
    cmd = ["cosign", "verify", "--key", str(key)]
    if ignore_tlog:
        cmd.append("--insecure-ignore-tlog")
    result = run(cmd + [ref])
    if result.returncode == 0:
        return None
    lines = result.stderr.strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def verify_tag(
    registry: Registry,
    tag: str,
    latest: str,
    args: argparse.Namespace,
    report: Report,
) -> None:
    name = f"{registry.ref_prefix}:{tag}"
    digest = registry.digest(tag)
    if not digest:
        report.fail(name, "tag not found")
        return
    ref = f"{registry.ref_prefix}@{digest}"
    error = cosign_verify(args.key, ref, args.insecure_ignore_tlog)
    if error:
        report.fail(name, f"{digest}: {error}")
        return
    if args.check_latest:
        latest_digest = registry.digest(latest)
        if latest_digest != digest:
            report.fail(name, f"{latest} points to {latest_digest or 'nothing'}")
            return
    report.ok(name, digest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify the signatures on a generic agent release."
    )
    parser.add_argument("--version", required=True, help="Release version, e.g. 1.2.3")
    parser.add_argument("--key", type=Path, default=DEFAULT_KEY)
    parser.add_argument(
        "--check-latest",
        action="store_true",
        help="Also require the latest tags to point to this release",
    )
    parser.add_argument("--hub-repository", default="montecarlodata/agent")
    parser.add_argument("--targets", default=",".join(HUB_TARGETS))
    parser.add_argument(
        "--insecure-ignore-tlog",
        action="store_true",
        help="Skip the Rekor transparency log check (offline verification)",
    )
    args = parser.parse_args(argv)
    if not args.key.is_file():
        print(f"public key {args.key} not found; pass --key", file=sys.stderr)
        return 2

    report = Report()
    try:
        hub = Registry.docker_hub(args.hub_repository)
        for target in filter(None, args.targets.split(",")):
            verify_tag(
                hub, f"{args.version}-{target}", f"latest-{target}", args, report
            )
    except VerifyError as e:
        report.fail(args.hub_repository, str(e))
    if report.failures:
        print(f"{report.failures} check(s) failed")
        return 1
    if not report.checks:
        print("nothing to verify: no Docker Hub targets", file=sys.stderr)
        return 2
    print("all signatures verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
