#!/usr/bin/env bash
set -euo pipefail

# render.sh — helm-template regression matrix for the hermes-agent chart.
#
# Nothing else in CI executes the Helm template engine: run-linter checks
# black/pyright/NOTICE, run-test-docker runs pytest, and the helm-chart
# publish job runs `helm package`, which validates Chart.yaml metadata but
# never renders a single template. A Go-template syntax error, or a values
# combination that silently renders a Secret/ConfigMap mount that nothing
# creates, passes PR CI untouched and ends up published to the OCI registry.
#
# The chart's auth gating (helm/templates/_helpers.tpl: hermes.auth.*) compares
# three credential sources — ExternalSecret remoteRef, AWS Secrets Manager,
# and a manually created Kubernetes Secret — at eight call sites across four
# templates (deployment, token/oauth ExternalSecret, metrics/logs collector
# DaemonSets). The failure mode is silent: `helm install` succeeds while a
# DaemonSet or Deployment mounts a Secret that will never exist, and the pod
# just sits in CrashLoopBackOff/ContainerCreating. This matrix was previously
# re-run by hand on every chart change; this script makes it repeatable and
# makes CI fail before a bad chart is published.
#
# Usage: ./helm/tests/render.sh (run from anywhere; paths are resolved
# relative to this script).
#
# Runs on the Helm that packages the release (3.19.5). The NOTES cases need
# Helm >= 4 and are skipped below that — see the note by the version check.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHART_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${CHART_DIR}/.." && pwd)"
RELEASE_NAME="hermes-render-test"

# The NOTES cases need Helm >= 4: they go through `helm install
# --dry-run=client`, and Helm 3 still reaches for the cluster's version in
# client mode without a kubeconfig. `helm template` takes --kube-version but
# never renders NOTES.txt, so there is no way to assert the notes on 3.x.
#
# They are skipped rather than fatal, because CI renders with the version that
# packages the release (3.19.5) — rendering only on a Helm nobody ships with
# would let a 4-only construct pass CI and break Helm 3 users. The cost is that
# NOTES assertions are not enforced in CI; run this on Helm 4 to get them.
HELM_VERSION="$(helm version --template '{{.Version}}')"
NOTES_SUPPORTED=true
if [[ ! "${HELM_VERSION}" =~ ^v?4\. ]]; then
  NOTES_SUPPORTED=false
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0

# --- output helpers --------------------------------------------------------

pass() {
  local name="$1"
  PASS_COUNT=$((PASS_COUNT + 1))
  echo "[PASS] ${name}"
}

skip() {
  local name="$1" reason="$2"
  SKIP_COUNT=$((SKIP_COUNT + 1))
  echo "[SKIP] ${name} — ${reason}"
}

fail() {
  local name="$1" expectation="$2" output="$3"
  FAIL_COUNT=$((FAIL_COUNT + 1))
  echo "[FAIL] ${name}"
  echo "  expected: ${expectation}"
  echo "  --- relevant output ---"
  echo "${output}" | sed 's/^/    /'
  echo "  -----------------------"
}

# --- rendering --------------------------------------------------------------

# render <values-file> [helm-arg]...
# Renders the chart with the shared baseline values plus the case-specific
# values file and any extra helm arguments, and sets RENDER_OUT / RENDER_RC.
# Never aborts the script on a non-zero helm exit (negative cases expect that).
render() {
  local values_file="$1"
  shift
  set +e
  RENDER_OUT="$(helm template "${RELEASE_NAME}" "${CHART_DIR}" -f "${BASE_VALUES}" -f "${values_file}" "$@" 2>&1)"
  RENDER_RC=$?
  set -e
}

# assert_rendered <renderer-fn> <case-name> <values-file> [--present PATTERN]... [--absent PATTERN]... [--env NAME=VALUE]... [--set-string KEY=VALUE]...
# Calls <renderer-fn> <values-file> [--set-string args...], which must set
# RENDER_OUT / RENDER_RC, then asserts each --present pattern is a substring
# of the output and each --absent pattern is not. --env NAME=VALUE asserts a
# container env entry renders `- name: NAME` immediately followed by
# `value: "VALUE"`, so the value is tied to its name rather than matched
# anywhere in the output. Shared by assert_success and assert_notes so pattern
# matching only lives in one place.
assert_rendered() {
  local renderer="$1" name="$2" values_file="$3"
  shift 3
  local -a present=()
  local -a absent=()
  local -a env_entries=()
  local -a set_args=()
  local mode="present"
  local arg
  for arg in "$@"; do
    case "${arg}" in
      --present) mode="present" ;;
      --absent) mode="absent" ;;
      --env) mode="env" ;;
      --set-string) mode="set-string" ;;
      *)
        case "${mode}" in
          present) present+=("${arg}") ;;
          absent) absent+=("${arg}") ;;
          env) env_entries+=("${arg}") ;;
          set-string) set_args+=(--set-string "${arg}") ;;
        esac
        ;;
    esac
  done

  "${renderer}" "${values_file}" "${set_args[@]}"
  if [[ ${RENDER_RC} -ne 0 ]]; then
    local success_expectation="helm template to succeed"
    if [[ "${renderer}" == "render_notes" ]]; then
      success_expectation="dry-run install to succeed"
    fi
    fail "${name}" "${success_expectation}" "${RENDER_OUT}"
    return
  fi

  local -a problems=()
  local pattern
  for pattern in "${present[@]}"; do
    if ! grep -qF -- "${pattern}" <<<"${RENDER_OUT}"; then
      problems+=("missing expected substring: ${pattern}")
    fi
  done
  for pattern in "${absent[@]}"; do
    if grep -qF -- "${pattern}" <<<"${RENDER_OUT}"; then
      problems+=("found forbidden substring: ${pattern}")
    fi
  done
  local entry env_name env_value
  for entry in "${env_entries[@]}"; do
    env_name="${entry%%=*}"
    env_value="${entry#*=}"
    if ! grep -A1 -F -- "- name: ${env_name}" <<<"${RENDER_OUT}" \
        | grep -qE -- "^[[:space:]]*value: \"${env_value}\"$"; then
      problems+=("env ${env_name} not rendered with value \"${env_value}\"")
    fi
  done

  if [[ ${#problems[@]} -eq 0 ]]; then
    pass "${name}"
  else
    fail "${name}" "$(printf '%s; ' "${problems[@]}")" "${RENDER_OUT}"
  fi
}

# assert_success <case-name> <values-file> [--present PATTERN]... [--absent PATTERN]... [--set-string KEY=VALUE]...
# Renders successfully, then asserts each --present pattern is a substring of
# the output and each --absent pattern is not.
assert_success() {
  assert_rendered render "$@"
}

# assert_failure <case-name> <values-file> <expected-substring> [helm-arg]...
# Renders expecting a non-zero exit, and asserts the error output contains
# the expected substring. Trailing helm args are passed through, so a case can
# reject something only reachable via --set-string.
assert_failure() {
  local name="$1" values_file="$2" expected="$3"
  shift 3
  render "${values_file}" "$@"
  if [[ ${RENDER_RC} -eq 0 ]]; then
    fail "${name}" "helm template to fail, containing: ${expected}" "${RENDER_OUT}"
    return
  fi
  if grep -qF -- "${expected}" <<<"${RENDER_OUT}"; then
    pass "${name}"
  else
    fail "${name}" "error output to contain: ${expected}" "${RENDER_OUT}"
  fi
}

# render_notes <values-file> [helm-arg]...
# NOTES.txt is not part of `helm template` output, so notes cases go through a
# client-side dry-run install instead. Sets RENDER_OUT / RENDER_RC, same as
# render, so assert_rendered can drive either one.
render_notes() {
  local values_file="$1"
  shift
  set +e
  RENDER_OUT="$(helm install "${RELEASE_NAME}" "${CHART_DIR}" --dry-run=client \
    -f "${BASE_VALUES}" -f "${values_file}" "$@" 2>&1)"
  RENDER_RC=$?
  set -e
}

# assert_notes <case-name> <values-file> [--present PATTERN]... [--absent PATTERN]... [--set-string KEY=VALUE]...
# Same contract as assert_success, against the release notes.
assert_notes() {
  if [[ "${NOTES_SUPPORTED}" != true ]]; then
    skip "$1" "needs Helm >= 4, found ${HELM_VERSION}"
    return
  fi
  assert_rendered render_notes "$@"
}

# lint_and_template <path-to-values-file>
# Runs `helm lint` and `helm template` against a real environment values
# file, expecting both to succeed.
lint_and_template() {
  local values_file="$1"
  local rel_path="${values_file#"${REPO_ROOT}"/}"

  set +e
  local lint_out
  lint_out="$(helm lint "${CHART_DIR}" -f "${values_file}" 2>&1)"
  local lint_rc=$?
  set -e
  if [[ ${lint_rc} -ne 0 ]]; then
    fail "helm lint: ${rel_path}" "helm lint to succeed" "${lint_out}"
  else
    pass "helm lint: ${rel_path}"
  fi

  set +e
  local template_out
  template_out="$(helm template "${RELEASE_NAME}" "${CHART_DIR}" -f "${values_file}" 2>&1)"
  local template_rc=$?
  set -e
  if [[ ${template_rc} -ne 0 ]]; then
    fail "helm template: ${rel_path}" "helm template to succeed" "${template_out}"
  else
    pass "helm template: ${rel_path}"
  fi
}

# --- baseline values ---------------------------------------------------------
# Every case needs the chart's required values. logShipping and the metrics
# collector default off so most cases render the smallest possible manifest;
# the collector cases below turn metricsCollector back on explicitly.

BASE_VALUES="${TMP_DIR}/base.yaml"
cat >"${BASE_VALUES}" <<'EOF'
container:
  backendServiceUrl: https://artemis.example.com
  storageBucketName: test-bucket
  storageType: S3
logShipping: none
metricsCollector:
  enabled: false
EOF

# --- positive cases -----------------------------------------------------------

KEY_TOKEN_ESO="${TMP_DIR}/key_token_eso.yaml"
cat >"${KEY_TOKEN_ESO}" <<'EOF'
secretStore:
  provider:
    aws:
      role: arn:aws:iam::123456789012:role/example
      region: us-east-1
      service: SecretsManager
tokenSecret:
  remoteRef:
    key: example-secret
EOF
assert_success "key/token via ExternalSecret" "${KEY_TOKEN_ESO}" \
  --present "MCD_TOKEN_FILE_PATH" "kind: ExternalSecret" "name: mcd-agent-token-secret" \
  --absent "MCD_OAUTH_FILE_PATH" "mcd-oauth-secret"

OAUTH_ESO="${TMP_DIR}/oauth_eso.yaml"
cat >"${OAUTH_ESO}" <<'EOF'
secretStore:
  provider:
    aws:
      role: arn:aws:iam::123456789012:role/example
      region: us-east-1
      service: SecretsManager
oauthSecret:
  enabled: true
  remoteRef:
    key: example-oauth-secret
EOF
assert_success "OAuth via ExternalSecret" "${OAUTH_ESO}" \
  --present "MCD_OAUTH_FILE_PATH" "mcd-oauth-secret" \
  --absent "MCD_TOKEN_FILE_PATH"

KEY_TOKEN_ASM="${TMP_DIR}/key_token_asm.yaml"
cat >"${KEY_TOKEN_ASM}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
EOF
assert_success "key/token via AWS Secrets Manager" "${KEY_TOKEN_ASM}" \
  --present "MCD_AWS_SECRET_ID_KEY_TOKEN" \
  --absent "MCD_TOKEN_FILE_PATH" "secretName: mcd-agent-token-secret" "kind: ExternalSecret"

OAUTH_ASM="${TMP_DIR}/oauth_asm.yaml"
cat >"${OAUTH_ASM}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  enabled: true
  awsSecretsManager:
    secretId: example-oauth-secret-id
EOF
assert_success "OAuth via AWS Secrets Manager" "${OAUTH_ASM}" \
  --present "MCD_AWS_SECRET_ID_OAUTH" \
  --absent "MCD_OAUTH_FILE_PATH" "secretName: mcd-oauth-secret"

ASM_WITH_REGION="${TMP_DIR}/asm_with_region.yaml"
cat >"${ASM_WITH_REGION}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
    region: us-east-1
EOF
assert_success "ASM with a region" "${ASM_WITH_REGION}" \
  --present "MCD_AWS_SECRET_REGION"

ASM_WITHOUT_REGION="${TMP_DIR}/asm_without_region.yaml"
cat >"${ASM_WITHOUT_REGION}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
EOF
assert_success "ASM without a region" "${ASM_WITHOUT_REGION}" \
  --absent "MCD_AWS_SECRET_REGION"

# One secret per credential field: one env var each, named after the field.
KEY_TOKEN_ASM_FIELDS="${TMP_DIR}/key_token_asm_fields.yaml"
cat >"${KEY_TOKEN_ASM_FIELDS}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
EOF
assert_success "key/token via one ASM secret per field" "${KEY_TOKEN_ASM_FIELDS}" \
  --present "MCD_AWS_SECRET_ID_MCD_ID" "MCD_AWS_SECRET_ID_MCD_TOKEN" \
    "example-mcd-id-secret" "example-mcd-token-secret" \
  --absent "MCD_TOKEN_FILE_PATH" "secretName: mcd-agent-token-secret" "kind: ExternalSecret"

OAUTH_ASM_FIELDS="${TMP_DIR}/oauth_asm_fields.yaml"
cat >"${OAUTH_ASM_FIELDS}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  enabled: true
  awsSecretsManager:
    clientIdSecretId: example-client-id-secret
    clientSecretSecretId: example-client-secret-secret
EOF
assert_success "OAuth via one ASM secret per field" "${OAUTH_ASM_FIELDS}" \
  --present "MCD_AWS_SECRET_ID_CLIENT_ID" "MCD_AWS_SECRET_ID_CLIENT_SECRET" \
    "example-client-id-secret" "example-client-secret-secret" \
  --absent "MCD_OAUTH_FILE_PATH" "secretName: mcd-oauth-secret" "kind: ExternalSecret"

# No `enabled` key at all: the per-field terms in hermes.oauth.enabled must
# still select OAuth.
OAUTH_ASM_FIELDS_NO_ENABLED="${TMP_DIR}/oauth_asm_fields_no_enabled.yaml"
cat >"${OAUTH_ASM_FIELDS_NO_ENABLED}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  awsSecretsManager:
    clientIdSecretId: example-client-id-secret
    clientSecretSecretId: example-client-secret-secret
EOF
assert_success "OAuth via one ASM secret per field, no enabled key" "${OAUTH_ASM_FIELDS_NO_ENABLED}" \
  --present "MCD_AWS_SECRET_ID_CLIENT_ID" "MCD_AWS_SECRET_ID_CLIENT_SECRET" \
  --absent "MCD_TOKEN_FILE_PATH"

ASM_FIELDS_WITH_REGION="${TMP_DIR}/asm_fields_with_region.yaml"
cat >"${ASM_FIELDS_WITH_REGION}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
    region: us-east-1
EOF
assert_success "one ASM secret per field, with a region" "${ASM_FIELDS_WITH_REGION}" \
  --present "MCD_AWS_SECRET_REGION"

ASM_BASE64="${TMP_DIR}/asm_base64.yaml"
cat >"${ASM_BASE64}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
    base64Encoded: true
EOF
assert_success "ASM values marked base64-encoded" "${ASM_BASE64}" \
  --present "MCD_AWS_SECRET_BASE64_ENCODED"

OAUTH_ASM_BASE64="${TMP_DIR}/oauth_asm_base64.yaml"
cat >"${OAUTH_ASM_BASE64}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  enabled: true
  awsSecretsManager:
    secretId: example-oauth-secret-id
    base64Encoded: true
EOF
assert_success "OAuth ASM values marked base64-encoded" "${OAUTH_ASM_BASE64}" \
  --present "MCD_AWS_SECRET_BASE64_ENCODED"

ASM_BASE64_FIELDS="${TMP_DIR}/asm_base64_fields.yaml"
cat >"${ASM_BASE64_FIELDS}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
    base64Encoded: true
EOF
assert_success "per-field ASM values marked base64-encoded" "${ASM_BASE64_FIELDS}" \
  --present "MCD_AWS_SECRET_BASE64_ENCODED" "MCD_AWS_SECRET_ID_MCD_ID"

# Decoding is opt-in, so the env var must be absent unless asked for.
assert_success "ASM without base64Encoded" "${KEY_TOKEN_ASM}" \
  --absent "MCD_AWS_SECRET_BASE64_ENCODED"

# --set-string forces a string rather than a YAML bool. Rejected outright: a
# quoted value is truthy whatever it says, so "false" used to enable decoding,
# and silently reading "true" as off would be the same trap in reverse.
assert_failure "ASM base64Encoded=false as a string is rejected" "${KEY_TOKEN_ASM}" \
  "base64Encoded must be a boolean" \
  --set-string tokenSecret.awsSecretsManager.base64Encoded=false

assert_failure "ASM base64Encoded=true as a string is rejected" "${KEY_TOKEN_ASM}" \
  "base64Encoded must be a boolean" \
  --set-string tokenSecret.awsSecretsManager.base64Encoded=true

# The notes are the only confirmation the flag took effect — see the note in
# templates/NOTES.txt.
assert_notes "notes name base64-encoded values" "${ASM_BASE64}" \
  --present "(base64-encoded)"

assert_notes "notes name base64-encoded OAuth values" "${OAUTH_ASM_BASE64}" \
  --present "(base64-encoded)"

assert_notes "notes stay quiet without base64Encoded" "${KEY_TOKEN_ASM}" \
  --present "read from AWS Secrets Manager" "that secret" \
  --absent "(base64-encoded)"

assert_notes "notes list every per-field secret" "${OAUTH_ASM_FIELDS}" \
  --present "example-client-id-secret (client_id)" \
    "example-client-secret-secret (client_secret)" "each of those secrets"
# This shape creates no Kubernetes Secret either, so it must reject the
# collectors for the same reason.
ASM_FIELDS_COLLECTORS="${TMP_DIR}/asm_fields_collectors.yaml"
cat >"${ASM_FIELDS_COLLECTORS}" <<'EOF'
skipExternalSecrets: true
metricsCollector:
  enabled: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
EOF
assert_failure "collectors + per-field ASM: metrics collector rejected" "${ASM_FIELDS_COLLECTORS}" \
  "metricsCollector.enabled is true"

MANUAL_KEY_TOKEN="${TMP_DIR}/manual_key_token.yaml"
cat >"${MANUAL_KEY_TOKEN}" <<'EOF'
skipExternalSecrets: true
EOF
assert_success "manual key/token" "${MANUAL_KEY_TOKEN}" \
  --present "MCD_TOKEN_FILE_PATH" "secretName: mcd-agent-token-secret" \
  --absent "kind: ExternalSecret"

MANUAL_OAUTH="${TMP_DIR}/manual_oauth.yaml"
cat >"${MANUAL_OAUTH}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  enabled: true
EOF
assert_success "manual OAuth" "${MANUAL_OAUTH}" \
  --present "MCD_OAUTH_FILE_PATH" "secretName: mcd-oauth-secret" \
  --absent "kind: ExternalSecret"

EMPTY_OAUTH_BLOCK="${TMP_DIR}/empty_oauth_block.yaml"
cat >"${EMPTY_OAUTH_BLOCK}" <<'EOF'
skipExternalSecrets: true
oauthSecret: {}
EOF
assert_success "empty oauthSecret block falls back to key/token" "${EMPTY_OAUTH_BLOCK}" \
  --present "MCD_TOKEN_FILE_PATH" \
  --absent "MCD_OAUTH_FILE_PATH"

NAMESPACE_DEFAULT="${TMP_DIR}/namespace_default.yaml"
cat >"${NAMESPACE_DEFAULT}" <<'EOF'
skipExternalSecrets: true
EOF
assert_success "namespaceCreate default" "${NAMESPACE_DEFAULT}" \
  --present "kind: Namespace"

NAMESPACE_FALSE="${TMP_DIR}/namespace_false.yaml"
cat >"${NAMESPACE_FALSE}" <<'EOF'
skipExternalSecrets: true
namespaceCreate: false
EOF
assert_success "namespaceCreate: false" "${NAMESPACE_FALSE}" \
  --absent "kind: Namespace"

COLLECTORS_ASM="${TMP_DIR}/collectors_asm.yaml"
cat >"${COLLECTORS_ASM}" <<'EOF'
skipExternalSecrets: true
metricsCollector:
  enabled: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
EOF
assert_failure "collectors + ASM: metrics collector rejected" "${COLLECTORS_ASM}" \
  "metricsCollector.enabled is true but the agent credential comes from AWS Secrets Manager"

COLLECTORS_OAUTH="${TMP_DIR}/collectors_oauth.yaml"
cat >"${COLLECTORS_OAUTH}" <<'EOF'
skipExternalSecrets: true
metricsCollector:
  enabled: true
oauthSecret:
  enabled: true
EOF
assert_success "metrics collector + OAuth (manual Secret): authenticates with oauth2client" "${COLLECTORS_OAUTH}" \
  --present "kind: DaemonSet" "secretName: mcd-oauth-secret" \
    "/etc/secrets/mcd-oauth/credentials.json | tr -d '\n' > /shared/client_secret" \
    "client_id_file: /shared/client_id" "client_secret_file: /shared/client_secret" \
    "token_url: https://artemis.example.com/oauth2/token" \
    "authenticator: oauth2client" "extensions: [oauth2client]" \
  --absent "mcd-agent-token-secret" "x-mcd-token"

COLLECTORS_OAUTH_ESO="${TMP_DIR}/collectors_oauth_eso.yaml"
cat >"${COLLECTORS_OAUTH_ESO}" <<'EOF'
secretStore:
  provider:
    aws:
      role: arn:aws:iam::123456789012:role/example
      region: us-east-1
      service: SecretsManager
metricsCollector:
  enabled: true
oauthSecret:
  remoteRef:
    key: example-oauth-secret
  tokenEndpoint: https://auth.example.com/oauth2/token
firewallCa:
  cert: example-ca
EOF
assert_success "metrics collector + OAuth remoteRef: tokenEndpoint override and firewall CA" "${COLLECTORS_OAUTH_ESO}" \
  --present "secretName: mcd-oauth-secret" "token_url: https://auth.example.com/oauth2/token" \
    "authenticator: oauth2client" \
  --absent "mcd-agent-token-secret"
# The CA must reach the token request as well as the exporter.
if [[ "$(grep -c "ca_file: /etc/ssl/combined-ca/ca-bundle.crt" <<<"${RENDER_OUT}")" -eq 2 ]]; then
  pass "metrics collector + OAuth: firewall CA on token request and exporter"
else
  fail "metrics collector + OAuth: firewall CA on token request and exporter" \
    "ca_file rendered twice" "${RENDER_OUT}"
fi

COLLECTORS_OAUTH_ASM="${TMP_DIR}/collectors_oauth_asm.yaml"
cat >"${COLLECTORS_OAUTH_ASM}" <<'EOF'
metricsCollector:
  enabled: true
oauthSecret:
  awsSecretsManager:
    secretId: example-oauth-secret
EOF
assert_failure "metrics collector + OAuth from ASM: rejected" "${COLLECTORS_OAUTH_ASM}" \
  "metricsCollector.enabled is true but the agent credential comes from AWS Secrets Manager"

LOGS_COLLECTOR_OAUTH="${TMP_DIR}/logs_collector_oauth.yaml"
cat >"${LOGS_COLLECTOR_OAUTH}" <<'EOF'
skipExternalSecrets: true
logShipping: fluentd
oauthSecret:
  enabled: true
EOF
assert_failure "logs collector + OAuth: rejected" "${LOGS_COLLECTOR_OAUTH}" \
  "logShipping is fluentd but the agent uses OAuth"

COLLECTORS_KEY_TOKEN="${TMP_DIR}/collectors_key_token.yaml"
cat >"${COLLECTORS_KEY_TOKEN}" <<'EOF'
skipExternalSecrets: true
logShipping: fluentd
metricsCollector:
  enabled: true
EOF
assert_success "collectors + key/token file: DaemonSets render with token headers" "${COLLECTORS_KEY_TOKEN}" \
  --present "name: metrics-collector" "name: logs-collector" "secretName: mcd-agent-token-secret" \
    "/etc/secrets/mcd-agent-token/contents.json | tr -d '\n' > /shared/mcd_token" \
    'x-mcd-token: "${file:/shared/mcd_token}"' \
  --absent "oauth2client" "mcd-oauth-secret"

# fluentd's out_http takes one TLS version (min = max), and TLS 1.3 needs
# fluentd >= 1.19: on 1.18 `tls_version TLSv1_3` fails every request.
LOGS_COLLECTOR_FLUENTD="${TMP_DIR}/logs_collector_fluentd.yaml"
cat >"${LOGS_COLLECTOR_FLUENTD}" <<'EOF'
skipExternalSecrets: true
logShipping: fluentd
EOF
assert_success "fluentd log shipping: no firewallCa, tlsVersion unset: TLS 1.3 on a fluentd 1.19 image" "${LOGS_COLLECTOR_FLUENTD}" \
  --present "tls_version TLSv1_3" \
    'image: "fluent/fluentd-kubernetes-daemonset:v1.19-debian-forward-1"' \
  --absent "TLSv1_2"
assert_success "fluentd log shipping: no firewallCa, explicit TLSv1_2" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string logsCollector.tlsVersion=TLSv1_2 \
  --present "tls_version TLSv1_2" --absent "TLSv1_3"
assert_success "fluentd log shipping: empty tlsVersion and image fall back to the defaults" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string logsCollector.tlsVersion= --set-string logsCollector.image.repository= \
  --set-string logsCollector.image.tag= \
  --present "tls_version TLSv1_3" \
    'image: "fluent/fluentd-kubernetes-daemonset:v1.19-debian-forward-1"'
assert_success "fluentd log shipping: firewallCa, tlsVersion unset: TLSv1_2" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string firewallCa.cert=fake-ca-cert \
  --present "tls_version TLSv1_2" --absent "TLSv1_3"
assert_success "fluentd log shipping: firewallCa, explicit TLSv1_3" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string firewallCa.cert=fake-ca-cert --set-string logsCollector.tlsVersion=TLSv1_3 \
  --present "tls_version TLSv1_3"
assert_failure "fluentd log shipping: tlsVersion outside the allowlist is rejected" "${LOGS_COLLECTOR_FLUENTD}" \
  'logsCollector.tlsVersion must be one of: TLSv1_2, TLSv1_3 (got: "tlsv1_3")' \
  --set-string logsCollector.tlsVersion=tlsv1_3
assert_failure "fluentd log shipping: TLSv1_3 with a pre-1.19 fluentd image is rejected" "${LOGS_COLLECTOR_FLUENTD}" \
  'logsCollector.tlsVersion TLSv1_3 needs fluentd 1.19 or later, but logsCollector.image.tag is "v1.18-debian-forward-1"' \
  --set-string logsCollector.image.tag=v1.18-debian-forward-1
assert_failure "fluentd log shipping: the pre-1.19 rejection names the --reuse-values fix" "${LOGS_COLLECTOR_FLUENTD}" \
  'helm upgrade --reuse-values carried over the previous chart default: upgrade with --reset-then-reuse-values (Helm 3.14+), or add --set logsCollector.image.tag=v1.19-debian-forward-1.' \
  --set-string logsCollector.image.tag=v1.18-debian-forward-1
assert_success "fluentd log shipping: TLSv1_2 with a pre-1.19 fluentd image" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string logsCollector.image.tag=v1.18-debian-forward-1 --set-string logsCollector.tlsVersion=TLSv1_2 \
  --present "tls_version TLSv1_2"
assert_success "fluentd log shipping: firewallCa with a pre-1.19 image resolves to TLSv1_2" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string firewallCa.cert=fake-ca-cert --set-string logsCollector.image.tag=v1.18-debian-forward-1 \
  --present "tls_version TLSv1_2"
assert_failure "fluentd log shipping: firewallCa, explicit TLSv1_3 with a pre-1.19 image is rejected" "${LOGS_COLLECTOR_FLUENTD}" \
  'logsCollector.tlsVersion TLSv1_3 needs fluentd 1.19 or later' \
  --set-string firewallCa.cert=fake-ca-cert --set-string logsCollector.tlsVersion=TLSv1_3 \
  --set-string logsCollector.image.tag=v1.18-debian-forward-1
assert_success "fluentd log shipping: TLSv1_3 with a later fluentd image tag" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string logsCollector.image.tag=v1.20.1-debian-forward-1.1 \
  --present "tls_version TLSv1_3" 'fluentd-kubernetes-daemonset:v1.20.1-debian-forward-1.1"'
assert_success "fluentd log shipping: TLSv1_3 with a non-semver image tag" "${LOGS_COLLECTOR_FLUENTD}" \
  --set-string logsCollector.image.tag=my-mirror-latest \
  --present "tls_version TLSv1_3"

# --- in-process log shipping ---------------------------------------------

IN_PROCESS_LOGS_DEFAULT="${TMP_DIR}/in_process_logs_default.yaml"
cat >"${IN_PROCESS_LOGS_DEFAULT}" <<'EOF'
skipExternalSecrets: true
logShipping: in-process
EOF
assert_success "in-process log shipping with defaults" "${IN_PROCESS_LOGS_DEFAULT}" \
  --env "MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA=false" "MCD_IN_PROCESS_LOGS_LEVEL=INFO"

IN_PROCESS_LOGS_CUSTOM="${TMP_DIR}/in_process_logs_custom.yaml"
cat >"${IN_PROCESS_LOGS_CUSTOM}" <<'EOF'
skipExternalSecrets: true
logShipping: in-process
inProcessLogs:
  logLevel: "WARNING"
  includeExtra: true
EOF
assert_success "in-process log shipping with extras on and a custom level" "${IN_PROCESS_LOGS_CUSTOM}" \
  --env "MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA=true" "MCD_IN_PROCESS_LOGS_LEVEL=WARNING"

# logShipping: none comes from BASE_VALUES, so any baseline case pins this;
# reuses manual key/token's values file rather than introducing a new one.
assert_success "logShipping: none omits the in-process extras env var" "${MANUAL_KEY_TOKEN}" \
  --absent "MCD_IN_PROCESS_LOGS_INCLUDE_EXTRA"

# --- negative cases -----------------------------------------------------------

BOTH_METHODS="${TMP_DIR}/both_methods.yaml"
cat >"${BOTH_METHODS}" <<'EOF'
oauthSecret:
  enabled: true
  remoteRef:
    key: example-oauth-secret
tokenSecret:
  remoteRef:
    key: example-secret
EOF
assert_failure "oauthSecret and tokenSecret both configured" "${BOTH_METHODS}" \
  "one authentication method at a time"

DISABLED_WITH_SOURCE="${TMP_DIR}/disabled_with_source.yaml"
cat >"${DISABLED_WITH_SOURCE}" <<'EOF'
oauthSecret:
  enabled: false
  remoteRef:
    key: example-oauth-secret
EOF
assert_failure "oauthSecret.enabled: false with a source configured" "${DISABLED_WITH_SOURCE}" \
  "enabled is false"

TOKEN_ENDPOINT_NOT_HTTPS="${TMP_DIR}/token_endpoint_not_https.yaml"
cat >"${TOKEN_ENDPOINT_NOT_HTTPS}" <<'EOF'
oauthSecret:
  enabled: true
  tokenEndpoint: "http://example.com/token"
EOF
assert_failure "oauthSecret.tokenEndpoint not HTTPS" "${TOKEN_ENDPOINT_NOT_HTTPS}" \
  "must use HTTPS"

NO_CREDENTIAL_SOURCE="${TMP_DIR}/no_credential_source.yaml"
cat >"${NO_CREDENTIAL_SOURCE}" <<'EOF'
EOF
assert_failure "ESO path with no auth configured at all" "${NO_CREDENTIAL_SOURCE}" \
  "no credential source is configured"

TOKEN_TWO_SOURCES="${TMP_DIR}/token_two_sources.yaml"
cat >"${TOKEN_TWO_SOURCES}" <<'EOF'
tokenSecret:
  remoteRef:
    key: example-secret
  awsSecretsManager:
    secretId: example-secret-id
EOF
assert_failure "tokenSecret with both remoteRef and awsSecretsManager" "${TOKEN_TWO_SOURCES}" \
  "one source"

TOKEN_REMOTEREF_SKIP="${TMP_DIR}/token_remoteref_skip.yaml"
cat >"${TOKEN_REMOTEREF_SKIP}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  remoteRef:
    key: example-secret
EOF
assert_failure "tokenSecret.remoteRef with skipExternalSecrets: true" "${TOKEN_REMOTEREF_SKIP}" \
  "skipExternalSecrets"

ASM_REGION_NO_SECRET_ID="${TMP_DIR}/asm_region_no_secret_id.yaml"
cat >"${ASM_REGION_NO_SECRET_ID}" <<'EOF'
tokenSecret:
  awsSecretsManager:
    region: us-east-1
EOF
assert_failure "tokenSecret.awsSecretsManager with region but no secretId" "${ASM_REGION_NO_SECRET_ID}" \
  "secretId"

ASM_BOTH_SHAPES="${TMP_DIR}/asm_both_shapes.yaml"
cat >"${ASM_BOTH_SHAPES}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    secretId: example-secret-id
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
EOF
assert_failure "ASM secretId together with per-field secrets" "${ASM_BOTH_SHAPES}" \
  "sets both secretId and"

# A half-configured block must not fall back: it still selects its method,
# and fails naming the missing key.
ASM_FIELDS_PARTIAL_TOKEN="${TMP_DIR}/asm_fields_partial_token.yaml"
cat >"${ASM_FIELDS_PARTIAL_TOKEN}" <<'EOF'
skipExternalSecrets: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
EOF
assert_failure "per-field ASM missing mcdTokenSecretId" "${ASM_FIELDS_PARTIAL_TOKEN}" \
  "is missing mcdTokenSecretId"

ASM_FIELDS_PARTIAL_OAUTH="${TMP_DIR}/asm_fields_partial_oauth.yaml"
cat >"${ASM_FIELDS_PARTIAL_OAUTH}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  enabled: true
  awsSecretsManager:
    clientSecretSecretId: example-client-secret-secret
EOF
assert_failure "per-field ASM missing clientIdSecretId" "${ASM_FIELDS_PARTIAL_OAUTH}" \
  "is missing clientIdSecretId"

# Pins that a half-configured block is rejected rather than falling back to
# key/token auth. The missing-key message comes from the per-block key list
# in hermes.auth.validate, keyed on the block name — it fires the same way
# whether or not oauthSecret.enabled was ever set, so this does not exercise
# the per-field terms in hermes.oauth.enabled (see the case above for that).
ASM_FIELDS_PARTIAL_NO_ENABLED="${TMP_DIR}/asm_fields_partial_no_enabled.yaml"
cat >"${ASM_FIELDS_PARTIAL_NO_ENABLED}" <<'EOF'
skipExternalSecrets: true
oauthSecret:
  awsSecretsManager:
    clientIdSecretId: example-client-id-secret
EOF
assert_failure "per-field ASM missing a key with no oauthSecret.enabled" "${ASM_FIELDS_PARTIAL_NO_ENABLED}" \
  "is missing clientSecretSecretId"

ASM_FIELDS_WITH_REMOTEREF="${TMP_DIR}/asm_fields_with_remoteref.yaml"
cat >"${ASM_FIELDS_WITH_REMOTEREF}" <<'EOF'
tokenSecret:
  remoteRef:
    key: example-secret
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
EOF
assert_failure "per-field ASM together with remoteRef" "${ASM_FIELDS_WITH_REMOTEREF}" \
  "one source"

BOTH_METHODS_FIELDS="${TMP_DIR}/both_methods_fields.yaml"
cat >"${BOTH_METHODS_FIELDS}" <<'EOF'
oauthSecret:
  enabled: true
tokenSecret:
  awsSecretsManager:
    mcdIdSecretId: example-mcd-id-secret
    mcdTokenSecretId: example-mcd-token-secret
EOF
assert_failure "oauthSecret enabled with tokenSecret configured via per-field ASM keys" "${BOTH_METHODS_FIELDS}" \
  "one authentication method at a time"

# --- extraObjects ---------------------------------------------------------------

EXTRA_OBJECTS="${TMP_DIR}/extra_objects.yaml"
cat >"${EXTRA_OBJECTS}" <<'EOF'
skipExternalSecrets: true
namespace: agent-ns
extraObjects:
  - apiVersion: secrets.hashicorp.com/v1beta1
    kind: VaultStaticSecret
    metadata:
      name: mcd-agent-token-secret
    spec:
      destination:
        name: mcd-agent-token-secret
        create: true
      transformation:
        templates:
          contents:
            json:
              text: '{{ get .Secrets "token" }}'
  - |
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: extra-from-string
      labels:
        release: {{ .Release.Name }}
  - apiVersion: v1
    kind: ConfigMap
    metadata:
      name: extra-explicit-namespace
      namespace: other-ns
EOF
# toYaml sorts keys, so metadata.namespace follows metadata.name.
render "${EXTRA_OBJECTS}" -s templates/extra-objects.yaml
EXTRA_OBJECTS_PROBLEMS=()
if [[ ${RENDER_RC} -ne 0 ]]; then
  EXTRA_OBJECTS_PROBLEMS+=("helm template failed")
else
  for pair in mcd-agent-token-secret=agent-ns extra-from-string=agent-ns extra-explicit-namespace=other-ns; do
    if ! grep -A1 -E "^  name: ${pair%%=*}$" <<<"${RENDER_OUT}" | grep -qE "^  namespace: ${pair#*=}$"; then
      EXTRA_OBJECTS_PROBLEMS+=("${pair%%=*} not in namespace ${pair#*=}")
    fi
  done
  if ! grep -qF "release: hermes-render-test" <<<"${RENDER_OUT}"; then
    EXTRA_OBJECTS_PROBLEMS+=("tpl not applied to the string item")
  fi
  if ! grep -qF '{{ get .Secrets "token" }}' <<<"${RENDER_OUT}"; then
    EXTRA_OBJECTS_PROBLEMS+=("map item template text was not kept verbatim")
  fi
fi
if [[ ${#EXTRA_OBJECTS_PROBLEMS[@]} -eq 0 ]]; then
  pass "extraObjects: map and string items, tpl and default namespace"
else
  fail "extraObjects: map and string items, tpl and default namespace" \
    "$(printf '%s; ' "${EXTRA_OBJECTS_PROBLEMS[@]}")" "${RENDER_OUT}"
fi

assert_success "extraObjects default renders nothing" "${MANUAL_KEY_TOKEN}" \
  --absent "templates/extra-objects.yaml"

EXTRA_OBJECTS_MULTI_DOC="${TMP_DIR}/extra_objects_multi_doc.yaml"
cat >"${EXTRA_OBJECTS_MULTI_DOC}" <<'EOF'
extraObjects:
  - |
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: multi-one
    ---
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: multi-two
EOF
assert_failure "extraObjects: string item with several documents is rejected" "${EXTRA_OBJECTS_MULTI_DOC}" \
  "extraObjects: each item must be a single object"

EXTRA_OBJECTS_COMMENTED_SEP="${TMP_DIR}/extra_objects_commented_sep.yaml"
cat >"${EXTRA_OBJECTS_COMMENTED_SEP}" <<'EOF'
extraObjects:
  - |
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: multi-one
    --- # second
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: multi-two
EOF
assert_failure "extraObjects: a separator with a comment still splits documents" "${EXTRA_OBJECTS_COMMENTED_SEP}" \
  "extraObjects: each item must be a single object"

# A bare leading separator must not swallow the line after it.
EXTRA_OBJECTS_LEADING_SEP="${TMP_DIR}/extra_objects_leading_sep.yaml"
cat >"${EXTRA_OBJECTS_LEADING_SEP}" <<'EOF'
skipExternalSecrets: true
extraObjects:
  - |
    ---
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: leading-sep
EOF
assert_success "extraObjects: a leading separator keeps the next line" "${EXTRA_OBJECTS_LEADING_SEP}" \
  --present "name: leading-sep" "apiVersion: v1"

EXTRA_OBJECTS_EMPTY="${TMP_DIR}/extra_objects_empty.yaml"
cat >"${EXTRA_OBJECTS_EMPTY}" <<'EOF'
skipExternalSecrets: true
extraObjects:
  - ""
  - |
    {{- if .Values.nonexistentFlag }}
    apiVersion: v1
    kind: ConfigMap
    metadata:
      name: extra-conditional-off
    {{- end }}
  - apiVersion: v1
    kind: ConfigMap
    metadata:
      name: extra-after-empty
EOF
assert_success "extraObjects: items that render empty are skipped" "${EXTRA_OBJECTS_EMPTY}" \
  --present "name: extra-after-empty" --absent "extra-conditional-off"

EXTRA_OBJECTS_NO_KIND="${TMP_DIR}/extra_objects_no_kind.yaml"
cat >"${EXTRA_OBJECTS_NO_KIND}" <<'EOF'
extraObjects:
  - apiVersion: v1
    metadata:
      name: no-kind
EOF
assert_failure "extraObjects: item without kind is rejected" "${EXTRA_OBJECTS_NO_KIND}" \
  "extraObjects: an item has no kind or apiVersion"

EXTRA_OBJECTS_INVALID="${TMP_DIR}/extra_objects_invalid.yaml"
cat >"${EXTRA_OBJECTS_INVALID}" <<'EOF'
extraObjects:
  - |
    kind: [ConfigMap
EOF
assert_failure "extraObjects: invalid YAML item is rejected" "${EXTRA_OBJECTS_INVALID}" \
  "extraObjects: an item is not a single valid YAML object"

# --- OpenShift ------------------------------------------------------------------

OPENSHIFT_OFF="${TMP_DIR}/openshift_off.yaml"
cat >"${OPENSHIFT_OFF}" <<'EOF'
skipExternalSecrets: true
metricsCollector:
  enabled: true
firewallCa:
  cert: example-ca
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    allowPrivilegeEscalation: false
    capabilities:
      drop:
        - ALL
    seccompProfile:
      type: RuntimeDefault
    seLinuxOptions:
      level: s0:c123,c456
EOF
assert_success "openshift default: UID/GID pins kept, no HOME" "${OPENSHIFT_OFF}" \
  --present "runAsUser: 1000" "runAsGroup: 1000" "fsGroup: 1000" \
    "runAsUser: 10001" "runAsGroup: 10001" "fsGroup: 10001" \
  --absent "name: HOME"

# The firewall CA init container is checked on its own, not via the pod-level contexts.
CA_BLOCK="$(printf '%s\n' "${RENDER_OUT}" | awk '/- name: build-ca-bundle/{f=1} f&&/command:/{exit} f')"
CA_OFF_NAME="openshift default: firewall CA init container keeps its securityContext"
CA_OFF_OK=1
for want in "level: s0:c123,c456" "allowPrivilegeEscalation: false" "type: RuntimeDefault" "runAsUser: 1000"; do
  printf '%s\n' "${CA_BLOCK}" | grep -qF -- "${want}" || CA_OFF_OK=0
done
if [[ "${CA_OFF_OK}" == 1 ]]; then
  pass "${CA_OFF_NAME}"
else
  fail "${CA_OFF_NAME}" "build-ca-bundle has level, allowPrivilegeEscalation, seccomp type, runAsUser 1000" "${CA_BLOCK}"
fi

OPENSHIFT_ON="${TMP_DIR}/openshift_on.yaml"
cat >"${OPENSHIFT_ON}" <<'EOF'
skipExternalSecrets: true
openshift: true
metricsCollector:
  enabled: true
firewallCa:
  cert: example-ca
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    allowPrivilegeEscalation: false
    capabilities:
      drop:
        - ALL
    seccompProfile:
      type: RuntimeDefault
    seLinuxOptions:
      level: s0:c123,c456
EOF
assert_success "openshift: true drops every UID/GID pin and sets HOME" "${OPENSHIFT_ON}" \
  --present "runAsNonRoot: true" "name: build-ca-bundle" "name: metrics-collector" \
  --absent "runAsUser:" "runAsGroup:" "fsGroup:" \
  --env HOME=/tmp

CA_BLOCK="$(printf '%s\n' "${RENDER_OUT}" | awk '/- name: build-ca-bundle/{f=1} f&&/command:/{exit} f')"
CA_ON_NAME="openshift: true: firewall CA init container keeps hardening, drops runAsUser"
CA_ON_OK=1
for want in "level: s0:c123,c456" "allowPrivilegeEscalation: false" "type: RuntimeDefault"; do
  printf '%s\n' "${CA_BLOCK}" | grep -qF -- "${want}" || CA_ON_OK=0
done
printf '%s\n' "${CA_BLOCK}" | grep -q "runAsUser" && CA_ON_OK=0
if [[ "${CA_ON_OK}" == 1 ]]; then
  pass "${CA_ON_NAME}"
else
  fail "${CA_ON_NAME}" "build-ca-bundle has level, allowPrivilegeEscalation, seccomp type; no runAsUser" "${CA_BLOCK}"
fi

# Server-side apply rejects duplicate env names, so extraEnv HOME must replace the chart's.
OPENSHIFT_HOME="${TMP_DIR}/openshift_home.yaml"
cat >"${OPENSHIFT_HOME}" <<'EOF'
skipExternalSecrets: true
openshift: true
container:
  extraEnv:
    - name: HOME
      value: /data
EOF
HOME_NAME="openshift: extraEnv HOME replaces the chart's HOME"
render "${OPENSHIFT_HOME}"
if [[ "${RENDER_RC}" != 0 ]]; then
  fail "${HOME_NAME}" "helm template succeeds" "${RENDER_OUT}"
elif [[ "$(printf '%s\n' "${RENDER_OUT}" | grep -c -- '- name: HOME')" != 1 ]]; then
  fail "${HOME_NAME}" "exactly one '- name: HOME' entry" "${RENDER_OUT}"
elif ! printf '%s\n' "${RENDER_OUT}" | grep -A1 -- '- name: HOME' | grep -qE 'value: "?/data"?'; then
  fail "${HOME_NAME}" "HOME value is /data" "${RENDER_OUT}"
else
  pass "${HOME_NAME}"
fi

assert_failure "openshift: true with fluentd log shipping is rejected" "${OPENSHIFT_ON}" \
  "openshift: true does not support logShipping: fluentd" --set logShipping=fluentd

assert_failure "openshift as a string is rejected" "${OPENSHIFT_ON}" \
  "openshift must be true or false" --set-string openshift=false

# --- storageCredentialsSecret ---------------------------------------------------

STORAGE_SECRET="${TMP_DIR}/storage_secret.yaml"
cat >"${STORAGE_SECRET}" <<'EOF'
skipExternalSecrets: true
container:
  storageType: S3_COMPATIBLE
  storageEndpointUrl: http://minio.example:9000
  storageCredentialsSecret:
    name: example-storage-keys
EOF
assert_success "storageCredentialsSecret mounts the Secret and sets the _FILE vars" "${STORAGE_SECRET}" \
  --env MCD_STORAGE_ACCESS_KEY_FILE=/etc/secrets/storage/access-key \
  --env MCD_STORAGE_SECRET_KEY_FILE=/etc/secrets/storage/secret-key \
  --present "mountPath: /etc/secrets/storage" "secretName: example-storage-keys"

STORAGE_SECRET_KEYS="${TMP_DIR}/storage_secret_keys.yaml"
cat >"${STORAGE_SECRET_KEYS}" <<'EOF'
skipExternalSecrets: true
container:
  storageType: S3_COMPATIBLE
  storageCredentialsSecret:
    name: example-storage-keys
    accessKeyKey: AWS_ACCESS_KEY_ID
    secretKeyKey: AWS_SECRET_ACCESS_KEY
EOF
assert_success "storageCredentialsSecret with custom key names" "${STORAGE_SECRET_KEYS}" \
  --env MCD_STORAGE_ACCESS_KEY_FILE=/etc/secrets/storage/AWS_ACCESS_KEY_ID \
  --env MCD_STORAGE_SECRET_KEY_FILE=/etc/secrets/storage/AWS_SECRET_ACCESS_KEY

assert_success "no storageCredentialsSecret: nothing mounted" "${MANUAL_KEY_TOKEN}" \
  --absent "MCD_STORAGE_ACCESS_KEY_FILE" "/etc/secrets/storage" "mcd-storage-credentials"

STORAGE_SECRET_AND_KEYS="${TMP_DIR}/storage_secret_and_keys.yaml"
cat >"${STORAGE_SECRET_AND_KEYS}" <<'EOF'
skipExternalSecrets: true
container:
  storageType: S3_COMPATIBLE
  storageAccessKey: example
  storageCredentialsSecret:
    name: example-storage-keys
EOF
assert_failure "storageCredentialsSecret with storageAccessKey is rejected" "${STORAGE_SECRET_AND_KEYS}" \
  "Set container.storageCredentialsSecret or container.storageAccessKey/storageSecretKey, not both."
assert_failure "storageCredentialsSecret with storageSecretKey is rejected" "${STORAGE_SECRET}" \
  "Set container.storageCredentialsSecret or container.storageAccessKey/storageSecretKey, not both." \
  --set-string container.storageSecretKey=example

STORAGE_SECRET_NO_NAME="${TMP_DIR}/storage_secret_no_name.yaml"
cat >"${STORAGE_SECRET_NO_NAME}" <<'EOF'
skipExternalSecrets: true
container:
  storageType: S3_COMPATIBLE
  storageCredentialsSecret:
    accessKeyKey: access-key
EOF
assert_failure "storageCredentialsSecret without name is rejected" "${STORAGE_SECRET_NO_NAME}" \
  "container.storageCredentialsSecret is set but has no name"

# --- environment values files -------------------------------------------------

ENV_VALUES_FILES=(
  "${REPO_ROOT}/environments/examples/aws/values.yaml"
  "${REPO_ROOT}/environments/examples/azure/values.yaml"
  "${REPO_ROOT}/environments/examples/gcp/values.yaml"
  "${REPO_ROOT}/environments/local/values.yaml"
)
for env_file in "${ENV_VALUES_FILES[@]}"; do
  if [[ -f "${env_file}" ]]; then
    lint_and_template "${env_file}"
  fi
done

# --- summary -------------------------------------------------------------------

TOTAL=$((PASS_COUNT + FAIL_COUNT))
echo
echo "==============================================="
echo "render.sh: ${PASS_COUNT}/${TOTAL} passed, ${FAIL_COUNT} failed, ${SKIP_COUNT} skipped"
if [[ ${SKIP_COUNT} -ne 0 ]]; then
  echo "  NOTES cases need Helm >= 4 (found ${HELM_VERSION})"
fi
echo "==============================================="

if [[ ${FAIL_COUNT} -ne 0 ]]; then
  exit 1
fi
