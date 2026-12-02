"""Tests for the image signing scripts and sign jobs, with cosign, docker and the registry faked."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = ROOT / "scripts" / "image_signing"
SCRIPT = SCRIPT_DIR / "sign_image.py"
VERIFY_SCRIPT = SCRIPT_DIR / "verify_image_signatures.py"
if not SCRIPT_DIR.is_dir():
    # The tests Docker stage copies tests/ but not scripts/; run-linter runs these.
    pytest.skip(
        "scripts/image_signing is not in this checkout", allow_module_level=True
    )


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sign_image = load("sign_image", SCRIPT)
verify_image = load("verify_image", VERIFY_SCRIPT)

DIGEST = "sha256:" + "ab" * 32
# A P-256 SubjectPublicKeyInfo; its DER sha256 is FINGERPRINT.
PUB = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEua1HBp8N7b5D/uAToTi8yPoF2YND
Q7AnypnKq32jJCw70QDUMvIla+nAhYd7RaV+pJrNZGngAMv1o/b0XX63dw==
-----END PUBLIC KEY-----
"""
FINGERPRINT = "4953d67d6e8d8544366df70e8a0927a564c37916ddc32ebc96405243efd4f5ea"
OTHER_PUB = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE6NH/C8M2ib/k4bXuma2kxf6PVQ40
N7sSQ/ldbkpQuJgA9ZSFsjsYMisgbipaxMT0vM53CqNBmL+XUIjnWAtQNw==
-----END PUBLIC KEY-----
"""
CHILDREN = ["sha256:" + "c1" * 32, "sha256:" + "c2" * 32]
INDEX = json.dumps({"manifests": [{"digest": d} for d in CHILDREN]})


class FakeRun:
    """Records commands and answers each tool from its own list of (code, stdout, stderr).

    The last answer in a list repeats once the earlier ones are used up.
    """

    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.kwargs = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        self.kwargs.append(kwargs)
        if cmd[0] == "cosign":
            key = tuple(cmd[:2])
        elif cmd[0] == "docker" and "--raw" in cmd:
            key = ("docker", "--raw")
        else:
            key = cmd[0]
        answers = self.responses[key]
        code, out, err = answers.pop(0) if len(answers) > 1 else answers[0]
        return subprocess.CompletedProcess(cmd, code, out, err)

    def commands(self, prefix):
        return [c for c in self.calls if c[: len(prefix)] == prefix]


def fake(monkeypatch, overrides=None):
    responses = {
        "docker": [(0, f'"{DIGEST}"\n', "")],
        ("docker", "--raw"): [(0, INDEX, "")],
        ("cosign", "public-key"): [(0, PUB, "")],
        ("cosign", "sign"): [(0, "", "")],
        ("cosign", "verify"): [(0, "[]", "")],
    }
    responses.update(overrides or {})
    runner = FakeRun(responses)
    monkeypatch.setattr(sign_image, "run", runner)
    monkeypatch.setattr(sign_image.time, "sleep", lambda s: None)
    return runner


def main(tmp_path, *args):
    return sign_image.main(
        [*args, "--key", "awskms:///alias/k", "--pub-out", str(tmp_path / "s.pub")]
    )


def test_signs_the_dockerhub_digest_in_the_legacy_format(monkeypatch, tmp_path):
    runner = fake(monkeypatch)
    assert (
        main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic", "--recursive")
        == 0
    )
    assert runner.commands(["docker"])[0][-3:] == [
        "montecarlodata/agent:1.2.3-generic",
        "--format",
        "{{json .Manifest.Digest}}",
    ]
    (sign,) = runner.commands(["cosign", "sign"])
    assert sign[-1] == f"montecarlodata/agent@{DIGEST}"
    assert {
        "--new-bundle-format=false",
        "--use-signing-config=false",
        "--recursive",
    } <= set(sign)
    assert "--tlog-upload=false" not in sign
    verifies = runner.commands(["cosign", "verify"])
    assert verifies[0] == [
        "cosign",
        "verify",
        "--key",
        str(tmp_path / "s.pub"),
        f"montecarlodata/agent@{DIGEST}",
    ]
    assert [v[-1] for v in verifies[1:]] == [
        f"montecarlodata/agent@{c}" for c in CHILDREN
    ]
    assert runner.commands(["docker"])[1][-2:] == [
        f"montecarlodata/agent@{DIGEST}",
        "--raw",
    ]
    assert (tmp_path / "s.pub").read_text() == PUB


def test_without_recursive_only_the_digest_is_verified(monkeypatch, tmp_path):
    runner = fake(monkeypatch)
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 0
    assert len(runner.commands(["cosign", "verify"])) == 1
    assert not [c for c in runner.calls if "--raw" in c]


def test_a_single_manifest_has_no_children_to_verify(monkeypatch, tmp_path):
    runner = fake(monkeypatch, {("docker", "--raw"): [(0, "{}", "")]})
    args = ["--image", "montecarlodata/agent:1.2.3-generic", "--recursive"]
    assert main(tmp_path, *args) == 0
    assert len(runner.commands(["cosign", "verify"])) == 1


def test_an_unsigned_child_fails(monkeypatch, tmp_path, capsys):
    error = (1, "", "Error: no matching signatures: invalid signature")
    verify = [(0, "[]", ""), (0, "[]", ""), error]
    runner = fake(monkeypatch, {("cosign", "verify"): verify})
    args = ["--image", "montecarlodata/agent:1.2.3-generic", "--recursive"]
    assert main(tmp_path, *args) == 1
    assert runner.commands(["cosign", "verify"])[-1][-1].endswith(CHILDREN[1])
    assert CHILDREN[1] in capsys.readouterr().err


@pytest.mark.parametrize(
    "raw",
    [
        (1, "", "ERROR: not found"),
        (0, "not json", ""),
        (0, "[]", ""),
        (0, '{"manifests": [{}]}', ""),
        (0, json.dumps({"manifests": CHILDREN}), ""),
        (0, '{"manifests": {"digest": "x"}}', ""),
        (0, '{"manifests": null}', ""),
        (0, '{"manifests": [{"digest": 1}]}', ""),
    ],
)
def test_an_unreadable_index_fails(monkeypatch, tmp_path, capsys, raw):
    fake(monkeypatch, {("docker", "--raw"): [raw]})
    args = ["--image", "montecarlodata/agent:1.2.3-generic", "--recursive"]
    assert main(tmp_path, *args) == 1
    assert capsys.readouterr().err.startswith("IMAGE SIGNING FAILED:")


def test_no_key_signs_nothing(monkeypatch, capsys):
    runner = fake(monkeypatch)
    monkeypatch.delenv("COSIGN_KMS_KEY", raising=False)
    assert sign_image.main(["--image", "montecarlodata/agent:1.2.3-generic"]) == 0
    assert runner.calls == []
    assert "not signing" in capsys.readouterr().out


def test_missing_key_with_expected_pub_fails_loud(monkeypatch, tmp_path, capsys):
    runner = fake(monkeypatch)
    monkeypatch.delenv("COSIGN_KMS_KEY", raising=False)
    monkeypatch.delenv("COSIGN_SIGNING_DISABLED", raising=False)
    (tmp_path / "cosign.pub").write_text(PUB)
    args = ["--image", "montecarlodata/agent:1.2.3-generic"]
    args += ["--expected-pub", str(tmp_path / "cosign.pub")]
    assert sign_image.main(args) == 1
    assert runner.calls == []
    err = capsys.readouterr().err
    assert err.startswith("IMAGE SIGNING FAILED:")
    assert "COSIGN_KMS_KEY" in err


def test_signing_can_be_disabled_explicitly(monkeypatch, tmp_path, capsys):
    runner = fake(monkeypatch)
    monkeypatch.setenv("COSIGN_SIGNING_DISABLED", "true")
    (tmp_path / "cosign.pub").write_text(PUB)
    args = ["--image", "montecarlodata/agent:1.2.3-generic"]
    args += ["--expected-pub", str(tmp_path / "cosign.pub")]
    assert main(tmp_path, *args) == 0
    assert runner.calls == []
    assert "COSIGN_SIGNING_DISABLED" in capsys.readouterr().out


def test_expected_pub_matches(monkeypatch, tmp_path):
    fake(monkeypatch)
    (tmp_path / "cosign.pub").write_text(PUB)
    args = [
        "--image",
        "montecarlodata/agent:1.2.3-generic",
        "--expected-pub",
        str(tmp_path / "cosign.pub"),
    ]
    assert main(tmp_path, *args) == 0


@pytest.mark.parametrize("content", [OTHER_PUB, None])
def test_wrong_or_missing_expected_pub_fails_before_signing(
    monkeypatch, tmp_path, capsys, content
):
    runner = fake(monkeypatch)
    expected = tmp_path / "cosign.pub"
    if content:
        expected.write_text(content)
    args = [
        "--image",
        "montecarlodata/agent:1.2.3-generic",
        "--expected-pub",
        str(expected),
    ]
    assert main(tmp_path, *args) == 1
    assert runner.commands(["cosign", "sign"]) == []
    err = capsys.readouterr().err
    assert err.startswith("IMAGE SIGNING FAILED:")
    assert ("does not match" if content else "is missing") in err


@pytest.mark.parametrize(
    "docker",
    [(1, "", "ERROR: not found"), (0, '"latest"\n', ""), (0, "", "")],
)
def test_unresolvable_tag_fails_before_signing(monkeypatch, tmp_path, docker):
    runner = fake(monkeypatch, {"docker": [docker]})
    assert main(tmp_path, "--image", "montecarlodata/agent:nope") == 1
    assert runner.commands(["cosign"]) == []


@pytest.mark.parametrize(
    "image",
    ["montecarlodata/agent", f"montecarlodata/agent@{DIGEST}", "localhost:5000/agent"],
)
def test_image_must_be_given_by_tag(monkeypatch, tmp_path, image):
    runner = fake(monkeypatch)
    assert main(tmp_path, "--image", image) == 1
    assert runner.calls == []


def test_sign_failure_fails(monkeypatch, tmp_path):
    runner = fake(monkeypatch, {("cosign", "sign"): [(1, "", "kms: AccessDenied")]})
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 1
    assert runner.commands(["cosign", "verify"]) == []


def test_verify_retries_transient_errors(monkeypatch, tmp_path):
    flaky = [(1, "", "GET https://index.docker.io: 503"), (0, "[]", "")]
    runner = fake(monkeypatch, {("cosign", "verify"): flaky})
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 0
    assert len(runner.commands(["cosign", "verify"])) == 2


def test_verify_gives_up_after_three_attempts(monkeypatch, tmp_path):
    runner = fake(monkeypatch, {("cosign", "verify"): [(1, "", "timeout")]})
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 1
    assert len(runner.commands(["cosign", "verify"])) == 3


def test_a_signature_not_yet_readable_is_retried(monkeypatch, tmp_path):
    lagging = [(1, "", "Error: no signatures found"), (0, "[]", "")]
    runner = fake(monkeypatch, {("cosign", "verify"): lagging})
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 0
    assert len(runner.commands(["cosign", "verify"])) == 2


def test_signature_failures_are_not_retried(monkeypatch, tmp_path):
    runner = fake(
        monkeypatch,
        {
            ("cosign", "verify"): [
                (1, "", "Error: no matching signatures: invalid signature")
            ]
        },
    )
    assert main(tmp_path, "--image", "montecarlodata/agent:1.2.3-generic") == 1
    assert len(runner.commands(["cosign", "verify"])) == 1


def test_no_tlog_skips_rekor_on_sign_and_verify(monkeypatch, tmp_path):
    runner = fake(monkeypatch)
    assert main(tmp_path, "--image", "localhost:5000/t:one", "--no-tlog") == 0
    assert "--tlog-upload=false" in runner.commands(["cosign", "sign"])[0]
    assert "--insecure-ignore-tlog" in runner.commands(["cosign", "verify"])[0]


def test_der_fingerprint_matches_openssl():
    # openssl pkey -pubin -outform DER | sha256sum
    assert sign_image.der_fingerprint(PUB) == FINGERPRINT


CONFIG_PATH = ROOT / ".circleci" / "config.yml"
COSIGN_PUB = ROOT / "cosign.pub"


def config_text():
    if not CONFIG_PATH.is_file():
        pytest.skip(".circleci/ is not in this checkout")
    return CONFIG_PATH.read_text()


def entries():
    """{name: entry text} for every named workflow entry."""
    workflow = config_text().split("\nworkflows:\n", 1)[1]
    result = {}
    for chunk in re.split(r"(?m)^      - ", workflow)[1:]:
        name = re.search(r"(?m)^          name: (\S+)$", chunk)
        if name:
            result[name.group(1)] = chunk
    return result


def param(entry, key):
    match = re.search(rf"(?m)^          {key}: (\S+)$", entry)
    return match.group(1) if match else None


def requires(entry):
    if "requires:" not in entry:
        return []
    block = entry.split("requires:", 1)[1].split("filters:", 1)[0]
    return re.findall(r"(?m)^\s+- (\S+)", block)


def job(name):
    match = re.search(rf"(?ms)^  {name}:\n.*?(?=^  [a-z#]|\Z)", config_text())
    assert match, name
    return match.group(0)


def pushing_jobs():
    """Job definitions that push a container image."""
    jobs = config_text().split("\njobs:\n", 1)[1].split("\nworkflows:\n", 1)[0]
    names = re.findall(r"(?m)^  ([a-z][\w-]*):$", jobs)
    return {n for n in names if re.search(r"--push\b|docker push", job(n))}


def pushed_suffixes():
    """Tag suffixes after the version in build-and-push's --tag lines."""
    repository = "montecarlodata/<< parameters.docker_hub_repository >>"
    pattern = rf"--tag {re.escape(repository)}:(.+?) \\$"
    tags = re.findall(pattern, job("build-and-push"), re.MULTILINE)
    version = "<< parameters.code_version >>-"
    assert "latest-generic" in tags
    return {t[len(version) :] for t in tags if t.startswith(version)}


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_every_published_image_has_a_sign_job(env):
    assert pushing_jobs() == {"build-and-push"}
    publishes = {n: e for n, e in entries().items() if e.startswith("build-and-push:")}
    assert set(publishes) == {"build-and-push-dev", "build-and-push-prod"}
    publish = publishes[f"build-and-push-{env}"]
    (suffix,) = pushed_suffixes()
    sign = entries()[f"sign-{env}"]
    assert sign.startswith("sign-image:")
    assert f"build-and-push-{env}" in requires(sign)
    repository = param(publish, "docker_hub_repository")
    version = param(publish, "code_version")
    assert param(sign, "image") == f"montecarlodata/{repository}:{version}-{suffix}"
    assert (
        sign.split("pre-steps:", 1)[1].split("context:", 1)[0]
        == publish.split("pre-steps:", 1)[1].split("context:", 1)[0]
    )


def test_sign_jobs_sign_the_index_children():
    # The pushed index holds the platform image and its SBOM/provenance manifest.
    assert "--sbom=true" in job("build-and-push")
    assert (
        "default: true"
        in job("sign-image").split("recursive:", 1)[1].split("expected_pub:", 1)[0]
    )
    for name in ("sign-dev", "sign-prod"):
        assert param(entries()[name], "recursive") is None, name


def test_verify_targets_are_the_published_suffixes():
    assert set(verify_image.HUB_TARGETS) == pushed_suffixes()


def test_dev_sign_job_runs_only_on_dev():
    entry = entries()["sign-dev"]
    assert re.search(r"branches:\n\s+only:\n\s+- dev\n", entry)
    assert "- hermes-sign-dev\n" in entry
    assert "expected_pub" not in entry


def test_prod_sign_job_runs_only_on_v_tags_and_checks_the_committed_key():
    entry = entries()["sign-prod"]
    assert "only: /^v.*/" in entry and "ignore: /.*/" in entry
    assert "expected_pub: cosign.pub" in entry
    assert "- hermes-sign-prod\n" in entry


def test_nothing_waits_on_a_sign_job():
    for name, entry in entries().items():
        assert not [r for r in requires(entry) if r.startswith("sign-")], name


def test_sign_job_sessions_are_short():
    steps = job("sign-image").split("- aws-cli/setup:")[1:]
    assert steps
    for step in steps:
        assert re.match(
            r'\s+role_arn: "\$\{AWS_ROLE_ARN\}"\n\s+session_duration: "900"', step
        )


def test_committed_key_matches_the_documented_fingerprint():
    fingerprint = sign_image.der_fingerprint(COSIGN_PUB.read_text())
    assert f"`{fingerprint}`" in (ROOT / "cosign.README.md").read_text()


def sign_step(containing):
    (step,) = [
        c for c in re.split(r"(?m)^      - ", job("sign-image")) if containing in c
    ]
    return step


def test_tag_signing_is_refused_off_main():
    step = sign_step('git merge-base --is-ancestor "$CIRCLE_SHA1"')
    check = step.index('git merge-base --is-ancestor "$CIRCLE_SHA1"')
    assert step.index('if [ -n "${CIRCLE_TAG:-}" ]') < check < step.index("exit 1")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not found")
@pytest.mark.parametrize(
    "recursive, expected_pub",
    [("true", "cosign.pub"), ("false", "")],
)
def test_sign_step_passes_its_parameters_to_the_script(
    tmp_path, recursive, expected_pub
):
    step = sign_step("Sign and verify << parameters.image >>")
    block = re.search(r"command: \|\n((?:            .*\n?)+)", step).group(1)
    script = textwrap.dedent(block)
    for key, value in {
        "image": "montecarlodata/agent:1.2.3-generic",
        "recursive": recursive,
        "expected_pub": expected_pub,
    }.items():
        script = script.replace(f"<< parameters.{key} >>", value)
    assert "<< parameters." not in script
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_file = tmp_path / "argv"
    python3 = bindir / "python3"
    python3.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {argv_file}\n")
    python3.chmod(0o755)
    (tmp_path / "run.sh").write_text(script)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", str(tmp_path / "run.sh")], env=env, cwd=tmp_path, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    argv = argv_file.read_text().splitlines()
    assert argv[0] == "scripts/image_signing/sign_image.py"
    assert argv[argv.index("--image") + 1] == "montecarlodata/agent:1.2.3-generic"
    assert ("--recursive" in argv) == (recursive == "true")
    if expected_pub:
        assert argv[argv.index("--expected-pub") + 1] == expected_pub
    else:
        assert "--expected-pub" not in argv


HUB = "https://registry-1.docker.io/v2/montecarlodata/agent/manifests/"


class FakeRegistry:
    """Answers registry HEADs from {url: [digest, ...]}; the last answer repeats."""

    def __init__(self, manifests):
        self.manifests = manifests
        self.headers = []

    def __call__(self, url, headers):
        self.headers.append(headers)
        answers = self.manifests.get(url, [None])
        return answers.pop(0) if len(answers) > 1 else answers[0]


def fake_verify(monkeypatch, manifests, cosign=(0, "", "")):
    registry = FakeRegistry(manifests)
    runner = FakeRun({("cosign", "verify"): [cosign]})
    monkeypatch.setattr(verify_image, "http_head", registry)
    monkeypatch.setattr(verify_image, "http_get_json", lambda url: {"token": "t"})
    monkeypatch.setattr(verify_image, "run", runner)
    return registry, runner


def verify_main(tmp_path, *args):
    (tmp_path / "cosign.pub").write_text(PUB)
    return verify_image.main(
        ["--version", "1.2.3", "--key", str(tmp_path / "cosign.pub"), *args]
    )


def all_hub_tags(digest=DIGEST, latest=DIGEST):
    targets = (*verify_image.HUB_TARGETS, "other")
    tags = {f"{HUB}1.2.3-{t}": [digest] for t in targets}
    tags.update({f"{HUB}latest-{t}": [latest] for t in targets})
    return tags


def test_verify_checks_every_hub_target_by_digest(monkeypatch, tmp_path, capsys):
    registry, runner = fake_verify(monkeypatch, all_hub_tags())
    assert verify_main(tmp_path, "--check-latest") == 0
    verifies = runner.commands(["cosign", "verify"])
    assert len(verifies) == len(verify_image.HUB_TARGETS)
    assert {v[-1] for v in verifies} == {f"montecarlodata/agent@{DIGEST}"}
    assert all("--insecure-ignore-tlog" not in v for v in verifies)
    assert registry.headers[0]["Authorization"] == "Bearer t"
    assert capsys.readouterr().out.endswith("all signatures verified\n")


def test_verify_reports_each_failure_and_keeps_going(monkeypatch, tmp_path, capsys):
    tags = all_hub_tags()
    del tags[f"{HUB}1.2.3-generic"]
    fake_verify(monkeypatch, tags, cosign=(1, "", "Error: no signatures found"))
    assert verify_main(tmp_path, "--targets", "generic,other") == 1
    out = capsys.readouterr().out
    assert "FAIL  montecarlodata/agent:1.2.3-generic  tag not found" in out
    assert "FAIL  montecarlodata/agent:1.2.3-other" in out


def test_latest_is_checked_only_when_asked(monkeypatch, tmp_path, capsys):
    other = "sha256:" + "cd" * 32
    fake_verify(monkeypatch, all_hub_tags(latest=other))
    assert verify_main(tmp_path) == 0
    fake_verify(monkeypatch, all_hub_tags(latest=other))
    assert verify_main(tmp_path, "--check-latest") == 1
    assert f"latest-generic points to {other}" in capsys.readouterr().out


def test_insecure_ignore_tlog_is_passed_to_cosign(monkeypatch, tmp_path):
    _, runner = fake_verify(monkeypatch, all_hub_tags())
    assert verify_main(tmp_path, "--insecure-ignore-tlog") == 0
    assert "--insecure-ignore-tlog" in runner.commands(["cosign", "verify"])[0]


def test_missing_key_is_a_usage_error(tmp_path):
    assert verify_image.main(["--version", "1.2.3", "--key", str(tmp_path / "x")]) == 2


def test_empty_targets_verify_nothing_and_fail(monkeypatch, tmp_path, capsys):
    fake_verify(monkeypatch, all_hub_tags())
    assert verify_main(tmp_path, "--targets", ",") == 2
    out = capsys.readouterr()
    assert "nothing to verify" in out.out + out.err


class FakeResponse:
    def __init__(self, headers):
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def raising(error):
    def urlopen(*args, **kwargs):
        raise error

    return urlopen


URL = "https://registry-1.docker.io/v2/x/manifests/t"


def test_http_head_returns_none_for_a_missing_tag(monkeypatch):
    error = urllib.error.HTTPError(URL, 404, "Not Found", {}, None)
    monkeypatch.setattr(verify_image.urllib.request, "urlopen", raising(error))
    assert verify_image.http_head(URL, {}) is None


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError(URL, 500, "Server Error", {}, None),
        urllib.error.URLError("boom"),
    ],
)
def test_http_head_raises_on_other_errors(monkeypatch, error):
    monkeypatch.setattr(verify_image.urllib.request, "urlopen", raising(error))
    with pytest.raises(verify_image.VerifyError):
        verify_image.http_head(URL, {})


def test_http_head_returns_the_digest_header(monkeypatch):
    response = FakeResponse({"Docker-Content-Digest": DIGEST})
    monkeypatch.setattr(
        verify_image.urllib.request, "urlopen", lambda *a, **k: response
    )
    assert verify_image.http_head(URL, {}) == DIGEST


def test_docker_hub_without_a_token_is_a_verify_error(monkeypatch):
    monkeypatch.setattr(verify_image, "http_get_json", lambda url: {})
    with pytest.raises(verify_image.VerifyError):
        verify_image.Registry.docker_hub("montecarlodata/agent")


def publish_steps():
    return re.split(r"(?m)^      - ", job("build-and-push"))


def test_publish_checks_the_version_tag_is_free_before_pushing():
    steps = publish_steps()
    (check,) = [i for i, s in enumerate(steps) if "Check the version tag is free" in s]
    (push,) = [i for i, s in enumerate(steps) if "name: Build and push" in s]
    assert "--push" in steps[push]
    assert check < push
    version_tag = (
        "<< parameters.docker_hub_repository >>:<< parameters.code_version >>-generic"
    )
    assert f"montecarlodata/{version_tag}" in steps[check]
    assert f"--tag montecarlodata/{version_tag}" in steps[push]


def test_only_release_builds_check_the_version_tag_is_free():
    # Release tags are immutable; rc tags are overwritten when a build is rerun.
    (check,) = [s for s in publish_steps() if "Check the version tag is free" in s]
    assert check.startswith(
        "when:\n          condition: << parameters.check_tag_free >>"
    )
    assert "default: false" in job("build-and-push").split("check_tag_free:", 1)[1]
    assert param(entries()["build-and-push-prod"], "check_tag_free") == "true"
    assert param(entries()["build-and-push-dev"], "check_tag_free") is None


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not found")
@pytest.mark.parametrize(
    "docker_exit, docker_output, expected_exit",
    [
        (1, "ERROR: docker.io/montecarlodata/agent:1.2.3-generic: not found", 0),
        (0, "Name: docker.io/montecarlodata/agent:1.2.3-generic", 1),
        (1, "ERROR: failed to do request: i/o timeout", 1),
    ],
)
def test_version_tag_check_fails_unless_the_tag_is_missing(
    tmp_path, docker_exit, docker_output, expected_exit
):
    (step,) = [s for s in publish_steps() if "Check the version tag is free" in s]
    block = re.search(r"command: \|\n((?:            .*\n?)+)", step).group(1)
    script = textwrap.dedent(block)
    script = script.replace("<< parameters.docker_hub_repository >>", "agent")
    script = script.replace("<< parameters.code_version >>", "1.2.3")
    assert "<< parameters." not in script
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(f"#!/bin/sh\necho '{docker_output}'\nexit {docker_exit}\n")
    docker.chmod(0o755)
    (tmp_path / "run.sh").write_text(script)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", "-eo", "pipefail", str(tmp_path / "run.sh")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
