#!/usr/bin/env bash
# Build a slim Generic agent image: only the integrations you use, built on your machine.
#
#   scripts/build_slim_generic.sh --integrations snowflake,postgres --cloud gcp \
#       --build-number <build number> [--version <version>] [--tag my-agent:generic] \
#       [--apollo-ref <tag or commit> | --apollo-src <apollo-agent checkout>]
#
# Two builds, one command (see docs/slim-generic-agent.md):
#   1. apollo-agent's `system-base` target with the selection: the operating system packages
#      the agent and the selected integrations need, nothing else;
#   2. this repository's `hermes-generic` target on top of it, with the same selection: the
#      Python packages of the selected integrations and the SDKs of the cloud the agent runs on
#      (--cloud), at the versions requirements.txt pins.
# apollo-agent is fetched at one ref (by default the one requirements.txt pins) and that same ref
# is installed in step 2, so the two stay in step. Everything is fetched and installed while
# building; the agent downloads nothing when it runs.
#
# Run it from a checkout of the release tag you are building (git checkout v<version>): the
# version defaults to that tag. The build number is the one Monte Carlo's published image of that
# version reports (see the docs). Images are linux/amd64 only.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
APOLLO_REPO_URL="https://github.com/monte-carlo-data/apollo-agent.git"
PLATFORM="linux/amd64"

usage() {
  sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
  cat <<'EOF'

Options:
  --integrations NAMES  comma-separated apollo-agent integration names (required)
  --cloud CLOUD         the cloud whose credential backends and storage the agent uses: aws, gcp,
                        azure or none (required); the image has that cloud's SDKs only
  --build-number N      build number of the release (required)
  --version V           release version, without the v (default: the v<version> tag of HEAD)
  --tag IMAGE           image to build (default: mcd-agent-slim:<version>-<cloud>-generic)
  --apollo-ref REF      apollo-agent tag or full commit to build from (default: the ref
                        requirements.txt pins)
  --apollo-src DIR      use this apollo-agent checkout instead of fetching one; it must be at
                        --apollo-ref (default: requirements.txt's ref) with no local changes
  -h, --help            show this help
EOF
}

die() {
  echo "build_slim_generic: $*" >&2
  exit 2
}

integrations=""
cloud=""
version=""
build_number=""
tag=""
apollo_ref=""
apollo_src=""
while [ $# -gt 0 ]; do
  case "$1" in
    --integrations|--cloud|--version|--build-number|--tag|--apollo-ref|--apollo-src)
      [ $# -ge 2 ] && [ -n "$2" ] && [ "${2#--}" = "$2" ] || die "$1 needs a value" ;;
  esac
  case "$1" in
    --integrations) integrations="${2:-}"; shift 2 ;;
    --cloud) cloud="${2:-}"; shift 2 ;;
    --version) version="${2:-}"; shift 2 ;;
    --build-number) build_number="${2:-}"; shift 2 ;;
    --tag) tag="${2:-}"; shift 2 ;;
    --apollo-ref) apollo_ref="${2:-}"; shift 2 ;;
    --apollo-src) apollo_src="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown argument: $1" ;;
  esac
done

[ -n "$integrations" ] || die "--integrations is required (e.g. --integrations snowflake,postgres)"
# Lowercase, sorted, no blanks or duplicates: the selection as the build writes it.
# Spaces around a comma are dropped; anything else (a space inside a name, a line break) is not
# a name, and the check below refuses it as the build would.
[[ "$integrations" != *[$'\n\r\t']* ]] || die "--integrations must be on one line, got '$integrations'"
selection="$(printf '%s' "$integrations" | tr 'A-Z' 'a-z' | sed -E 's/ *, */,/g; s/^ +//; s/ +$//' \
  | tr ',' '\n' | { grep -v '^$' || true; } | LC_ALL=C sort -u | paste -sd, -)"
[ -n "$selection" ] || die "--integrations lists no integration names: '$integrations'"
[[ "$selection" =~ ^[a-z0-9][a-z0-9-]*(,[a-z0-9][a-z0-9-]*)*$ ]] \
  || die "--integrations takes integration names (lowercase letters, digits, dashes), got '$integrations'"
case ",$selection," in
  *,all,*) die "--integrations lists names; for every integration use Monte Carlo's published image" ;;
esac

command -v git >/dev/null || die "git is required"

# The same shape the Dockerfile checks; checked here to fail before anything is fetched.
check_version_shape() {
  [[ "$1" =~ ^[0-9]+(\.[0-9]+)+[0-9a-z.-]*$ && "$1" =~ [1-9] ]] \
    || die "--version must be a release version without the v (e.g. 0.6.5), got '$1'"
}
if [ -n "$version" ]; then check_version_shape "$version"; fi
head_tag="$(git -C "$REPO" describe --tags --exact-match --match 'v[0-9]*' HEAD 2>/dev/null || true)"
if [ -z "$version" ]; then
  [ -n "$head_tag" ] || die "HEAD is not at a release tag: check out v<version>, or pass --version"
  version="${head_tag#v}"
elif [ -n "$head_tag" ] && [ "${head_tag#v}" != "$version" ]; then
  die "--version $version does not match the checkout, which is $head_tag"
elif [ -z "$head_tag" ]; then
  echo "WARNING: HEAD is not at a release tag: this image will report version $version, but its" \
    "code is not that release's. Check out v$version to build a release." >&2
fi
check_version_shape "$version"
[[ "$build_number" =~ ^[1-9][0-9]*$ ]] \
  || die "--build-number must be the release's build number (a positive integer), got '${build_number}'"
# apollo-agent's MCD_CLOUD values; the builds check it again (apollo-agent's and this repository's
# select_integrations.py).
[ -n "$cloud" ] \
  || die "--cloud is required: the cloud whose credential backends and storage the agent uses (aws, gcp, azure or none)"
case "$(printf '%s' "$cloud" | tr 'A-Z' 'a-z')" in
  aws|gcp|azure|none) cloud="$(printf '%s' "$cloud" | tr 'A-Z' 'a-z')" ;;
  *) die "--cloud: unknown cloud '$cloud'. Known: aws, gcp, azure, none" ;;
esac
command -v docker >/dev/null || die "docker is required"
tag="${tag:-mcd-agent-slim:${version}-${cloud}-generic}"

# The apollo-agent ref requirements.txt pins: the one this repository was tested with.
pinned_ref="$(sed -n 's|^mcd-agent @ git+https://github.com/monte-carlo-data/apollo-agent\.git@\([^[:space:]]*\).*|\1|p' "$REPO/requirements.txt")"
[ -n "$pinned_ref" ] || die "requirements.txt pins no apollo-agent ref"
apollo_ref="${apollo_ref:-$pinned_ref}"
[[ "$apollo_ref" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "invalid --apollo-ref '$apollo_ref'"
# A full commit hash, or else a tag (never a branch, which moves).
if [[ "$apollo_ref" =~ ^[0-9a-f]{40}$ ]]; then fetch_ref="$apollo_ref"; else fetch_ref="refs/tags/$apollo_ref"; fi

workdir=""
cleanup() { if [ -n "$workdir" ]; then rm -rf "$workdir"; fi; }
trap cleanup EXIT

if [ -n "$apollo_src" ]; then
  [ -d "$apollo_src/.git" ] || [ -f "$apollo_src/.git" ] || die "--apollo-src is not a git checkout: $apollo_src"
  want="$(git -C "$apollo_src" rev-parse --verify --quiet "${fetch_ref}^{commit}")" \
    || die "--apollo-src has no ref '$apollo_ref'"
  [ "$(git -C "$apollo_src" rev-parse HEAD)" = "$want" ] \
    || die "--apollo-src is not at '$apollo_ref': check it out first"
  [ -z "$(git -C "$apollo_src" status --porcelain)" ] || die "--apollo-src has local changes"
  apollo_dir="$apollo_src"
else
  workdir="$(mktemp -d)"
  apollo_dir="$workdir/apollo-agent"
  echo "==> Fetching apollo-agent $apollo_ref"
  git init -q "$apollo_dir"
  git -C "$apollo_dir" fetch -q --depth 1 "$APOLLO_REPO_URL" "$fetch_ref" \
    || die "could not fetch apollo-agent '$apollo_ref' (a tag or a full commit hash)"
  git -C "$apollo_dir" -c advice.detachedHead=false checkout -q FETCH_HEAD
fi
apollo_commit="$(git -C "$apollo_dir" rev-parse HEAD)"
grep -q 'AS system-base' "$apollo_dir/Dockerfile" \
  || die "apollo-agent $apollo_ref has no system-base target"
if ! grep -q 'source=/out/system-packages' "$apollo_dir/Dockerfile"; then
  echo "WARNING: apollo-agent $apollo_ref cannot limit its system-base target to a selection: the" \
    "image gets every integration's operating system packages (ODBC driver, Oracle client, JRE," \
    "Kerberos); only its Python packages are limited to the selection." >&2
fi

# Docker tags are at most 128 characters: name the selection by a short hash, not its names.
selection_id="$(echo "$selection" | git hash-object --stdin | cut -c1-12)"
base_tag="mcd-agent-slim-system-base:${apollo_commit:0:12}-${selection_id}"
# MCD_CLOUD reaches apollo-agent's build too: its integration-selection stage (which the system
# base needs) checks it with apollo-agent's own rules. An apollo-agent ref from before the cloud
# split declares no MCD_CLOUD and ignores it.
build_args=(
  --build-arg "MCD_INTEGRATIONS=$selection"
  --build-arg "MCD_CLOUD=$cloud"
  --build-arg "code_version=$version"
  --build-arg "build_number=$build_number"
)

echo "==> [1/2] apollo-agent system-base ($apollo_ref = $apollo_commit), MCD_INTEGRATIONS=$selection MCD_CLOUD=$cloud"
# The system base writes no version file; apollo-agent checks that a selection's version arguments
# are release-shaped, so it gets the same ones.
docker build --platform "$PLATFORM" --target system-base "${build_args[@]}" \
  -t "$base_tag" "$apollo_dir"

echo "==> [2/2] Generic agent $version (build $build_number) on $base_tag"
docker build --platform "$PLATFORM" --target hermes-generic "${build_args[@]}" \
  --build-arg "SYSTEM_BASE_IMAGE=$base_tag" \
  --build-arg "APOLLO_AGENT_REF=$apollo_commit" \
  -t "$tag" "$REPO"

# The modules the server imports at start (hermes/agent/main.py), with the image's own Python: an
# image that builds but cannot start fails here.
docker run --rm --platform "$PLATFORM" --entrypoint /app/.venv/bin/python "$tag" \
  -c 'import hermes.agent.custom_build, hermes.agent.service.on_prem_service' >/dev/null \
  || die "the image cannot start: importing the agent's service failed (see above)"
found="$(docker run --rm --platform "$PLATFORM" --entrypoint python "$tag" hermes/agent/settings.py)"
[ "$found" = "$version,$build_number" ] \
  || die "the image reports version '$found', expected '$version,$build_number'"
marker="$(docker run --rm --platform "$PLATFORM" --entrypoint sh "$tag" \
  -c 'cat /app/.venv/lib/python3*/site-packages/apollo/agent/custom_build')"
[ "$marker" = "$selection" ] \
  || die "the image's custom build marker lists '$marker', expected '$selection'"
# The cloud marker exists from the apollo-agent version whose manifest has clouds (1.16.0).
image_cloud="$(docker run --rm --platform "$PLATFORM" --entrypoint sh "$tag" \
  -c 'cat /app/.venv/lib/python3*/site-packages/apollo/agent/custom_build_cloud 2>/dev/null || true')"
if grep -q '^\[clouds\.' "$apollo_dir/apollo/integrations/integrations.toml" 2>/dev/null; then
  [ "$image_cloud" = "$cloud" ] \
    || die "the image's custom build cloud marker says '$image_cloud', expected '$cloud'"
else
  [ -z "$image_cloud" ] || die "the image has a cloud marker ('$image_cloud') its apollo-agent does not read"
  echo "WARNING: apollo-agent $apollo_ref has no clouds: every cloud's SDKs are in the image" \
    "and --cloud has no effect." >&2
  image_cloud="every cloud"
fi
echo "==> Built $tag: version $found, integrations $marker, cloud $image_cloud"
echo "    apollo-agent $apollo_commit; system base $base_tag (remove it with docker rmi when done)"
