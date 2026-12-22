{{/*
Whether OAuth authentication is enabled. Any signal inside `oauthSecret`
selects it: `enabled: true` (the documented way), or a credential source —
`remoteRef` for the ESO path, `awsSecretsManager` for a credential the agent
reads itself. A source implies the method so that values files predating
`enabled` keep working.

`enabled: false` alongside a source is contradictory rather than an override,
and resolving it by precedence is how a values file silently gets an
authentication method its author did not choose. hermes.auth.validate rejects
that combination instead.
*/}}
{{- define "hermes.oauth.enabled" -}}
{{- with .Values.oauthSecret -}}
{{- $asm := .awsSecretsManager | default dict -}}
{{/* Per-field keys checked individually, so a half-configured block still
     selects OAuth and fails on the missing key rather than falling back to
     key/token authentication. Method fixed to "oauthSecret": this runs while
     the method is still being determined, so it cannot ask for "whichever
     method ends up selected". */}}
{{- $fieldSet := false -}}
{{- range $key := keys (include "hermes.auth.awsFieldKeys" "oauthSecret" | fromJson) -}}
{{- if get $asm $key -}}
{{- $fieldSet = true -}}
{{- end -}}
{{- end -}}
{{- if or .enabled .remoteRef $asm.secretId $fieldSet -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
The selected authentication method: `oauth` or `token`.
*/}}
{{- define "hermes.auth.method" -}}
{{- if include "hermes.oauth.enabled" . -}}oauth{{- else -}}token{{- end -}}
{{- end -}}

{{/*
Where the selected method's credential comes from, as one of:

  awsSecretsManager — the agent reads it directly; no Kubernetes Secret exists
  externalSecret    — ESO syncs it into a Kubernetes Secret from a remoteRef
  k8sSecret         — a Kubernetes Secret the operator created themselves

Every consumer branches on this rather than re-deriving from `remoteRef`, so
adding a source means adding a case here instead of another term to each
condition. The three are mutually exclusive by construction: a block with both
`awsSecretsManager` and `remoteRef` is rejected in hermes.auth.validate.
*/}}
{{- define "hermes.auth.source" -}}
{{- $block := ternary (.Values.oauthSecret | default dict) (.Values.tokenSecret | default dict) (eq (include "hermes.auth.method" .) "oauth") -}}
{{- if or ($block.awsSecretsManager).secretId (include "hermes.auth.awsFieldSecretIds" .) -}}awsSecretsManager
{{- else if $block.remoteRef -}}externalSecret
{{- else -}}k8sSecret
{{- end -}}
{{- end -}}

{{/*
Values keys naming one secret per credential field, mapped to the agent's
payload field, for `oauthSecret` or `tokenSecret`.
*/}}
{{- define "hermes.auth.awsFieldKeys" -}}
{{- if eq . "oauthSecret" -}}
{{- dict "clientIdSecretId" "client_id" "clientSecretSecretId" "client_secret" | toJson -}}
{{- else -}}
{{- dict "mcdIdSecretId" "mcd_id" "mcdTokenSecretId" "mcd_token" | toJson -}}
{{- end -}}
{{- end -}}

{{/*
The selected method's credential fields mapped to the secret each is read
from, as JSON — empty when one secret holds the whole credential, or when
only some fields are configured (hermes.auth.validate rejects that first).
Field names are the agent's; operators configure the friendlier
`clientIdSecretId` / `mcdIdSecretId` keys.
*/}}
{{- define "hermes.auth.awsFieldSecretIds" -}}
{{- $oauth := eq (include "hermes.auth.method" .) "oauth" -}}
{{- $method := ternary "oauthSecret" "tokenSecret" $oauth -}}
{{- $asm := (ternary (.Values.oauthSecret | default dict) (.Values.tokenSecret | default dict) $oauth).awsSecretsManager | default dict -}}
{{- $fieldKeys := include "hermes.auth.awsFieldKeys" $method | fromJson -}}
{{- $result := dict -}}
{{- $missing := false -}}
{{- range $key, $field := $fieldKeys -}}
{{- if get $asm $key -}}
{{- $result = set $result $field (get $asm $key) -}}
{{- else -}}
{{- $missing = true -}}
{{- end -}}
{{- end -}}
{{- if not $missing -}}
{{- $result | toJson -}}
{{- end -}}
{{- end -}}

{{/*
The secret id (name or ARN) for the selected method's Secrets Manager source,
or empty in the per-field shape — see hermes.auth.awsFieldSecretIds.
*/}}
{{- define "hermes.auth.awsSecretId" -}}
{{- $block := ternary (.Values.oauthSecret | default dict) (.Values.tokenSecret | default dict) (eq (include "hermes.auth.method" .) "oauth") -}}
{{- ($block.awsSecretsManager).secretId -}}
{{- end -}}

{{/*
The AWS region for the selected method's Secrets Manager source, or empty —
empty lets boto resolve it the usual way.
*/}}
{{- define "hermes.auth.awsRegion" -}}
{{- $block := ternary (.Values.oauthSecret | default dict) (.Values.tokenSecret | default dict) (eq (include "hermes.auth.method" .) "oauth") -}}
{{- ($block.awsSecretsManager).region | default "" -}}
{{- end -}}

{{/*
Whether the selected method's Secrets Manager values are base64-encoded.
Applies to every secret in the block. Opt-in because base64 text is itself a
valid secret value; binary secrets need no flag.

Checked with `kindIs "bool"` rather than plain truthiness: `text/template`
treats any non-empty string as true, so a quoted `base64Encoded: "false"`
(e.g. from `--set-string`, a values file round-tripped through `yq`, or a
Terraform `set { type = "string" }` block) would otherwise turn decoding on.
hermes.auth.validate rejects a non-bool value outright rather than silently
ignoring it.
*/}}
{{- define "hermes.auth.awsBase64Encoded" -}}
{{- $block := ternary (.Values.oauthSecret | default dict) (.Values.tokenSecret | default dict) (eq (include "hermes.auth.method" .) "oauth") -}}
{{- $flag := ($block.awsSecretsManager).base64Encoded -}}
{{- if and (kindIs "bool" $flag) $flag -}}true{{- end -}}
{{- end -}}

{{/*
The Kubernetes Secret the selected method's credential is read from, its key,
and its mount path. Defined once because the same three strings otherwise
appear across the deployment, both ExternalSecret templates, the collectors,
and NOTES.txt — and a consumer that keeps its own copy is a consumer the
source model cannot see, which is how the collectors came to mount a Secret
that no longer always exists.
*/}}
{{- define "hermes.auth.secretName" -}}
{{- if eq (include "hermes.auth.method" .) "oauth" -}}mcd-oauth-secret{{- else -}}mcd-agent-token-secret{{- end -}}
{{- end -}}

{{- define "hermes.auth.secretKey" -}}
{{- if eq (include "hermes.auth.method" .) "oauth" -}}credentials.json{{- else -}}contents.json{{- end -}}
{{- end -}}

{{- define "hermes.auth.mountPath" -}}
{{- if eq (include "hermes.auth.method" .) "oauth" -}}/etc/secrets/mcd-oauth{{- else -}}/etc/secrets/mcd-agent-token{{- end -}}
{{- end -}}

{{/*
The OAuth token endpoint: oauthSecret.tokenEndpoint, or backendServiceUrl plus
/oauth2/token over HTTPS — the same URL the agent derives.
*/}}
{{- define "hermes.oauth.tokenEndpoint" -}}
{{- with (.Values.oauthSecret | default dict).tokenEndpoint -}}
{{- . -}}
{{- else -}}
{{- printf "%s/oauth2/token" (regexReplaceAll "^[A-Za-z][A-Za-z0-9+.-]*://" (trimSuffix "/" .Values.container.backendServiceUrl) "https://") -}}
{{- end -}}
{{- end -}}

{{/*
Included from the deployment so a misconfigured release fails at template time
instead of as a backend authentication failure at runtime.

Checks are keyed on the *selected* method and source rather than on whichever
value happens to be present. The deployment mounts the secret for the selected
method non-optionally, so validating anything else lets a release render with a
mount that no template creates — the pod then waits on it forever while the
install reports success.
*/}}
{{- define "hermes.auth.validate" -}}
{{- $oauth := include "hermes.oauth.enabled" . -}}
{{- $source := include "hermes.auth.source" . -}}
{{- with .Values.oauthSecret -}}
{{- if and (hasKey . "enabled") (not .enabled) (or .remoteRef .awsSecretsManager) -}}
{{- fail "oauthSecret.enabled is false but a credential source is configured under oauthSecret. Remove the oauthSecret block to use key/token authentication, or drop oauthSecret.enabled to use OAuth." -}}
{{- end -}}
{{- end -}}
{{- $tokenAsm := (.Values.tokenSecret).awsSecretsManager | default dict -}}
{{- $tokenFieldSet := false -}}
{{- range $key := keys (include "hermes.auth.awsFieldKeys" "tokenSecret" | fromJson) -}}
{{- if get $tokenAsm $key -}}
{{- $tokenFieldSet = true -}}
{{- end -}}
{{- end -}}
{{- if and $oauth (or ((.Values.tokenSecret).remoteRef) $tokenAsm.secretId $tokenFieldSet) -}}
{{- fail "oauthSecret and tokenSecret are both configured with a credential source — the agent uses one authentication method at a time. Remove the oauthSecret block to use key/token authentication, or remove tokenSecret to use OAuth." -}}
{{- end -}}
{{/* The `if $block` is load-bearing, not defensive: an unset block arrives from
     the dict as nil, and `hasKey` rejects a non-map outright rather than
     returning false. */}}
{{- range $method, $block := dict "oauthSecret" .Values.oauthSecret "tokenSecret" .Values.tokenSecret -}}
{{- if $block -}}
{{- $asm := $block.awsSecretsManager | default dict -}}
{{/* Named for the owning method's credential fields, so an operator never
     needs the agent's payload key names. Sorted: fail messages below join
     these into text, and map key order is otherwise unspecified. */}}
{{- $fieldKeys := keys (include "hermes.auth.awsFieldKeys" $method | fromJson) | sortAlpha -}}
{{- $setFields := list -}}
{{- $unsetFields := list -}}
{{- range $key := $fieldKeys -}}
{{- if get $asm $key -}}
{{- $setFields = append $setFields $key -}}
{{- else -}}
{{- $unsetFields = append $unsetFields $key -}}
{{- end -}}
{{- end -}}
{{- $hasFields := gt (len $setFields) 0 -}}
{{- if and $asm.secretId $hasFields -}}
{{- fail (printf "%s.awsSecretsManager sets both secretId and %s. A credential is read either from one secret holding every field, or from one secret per field — keep secretId, or remove it and keep the per-field keys." $method (join ", " $setFields)) -}}
{{- end -}}
{{- if and $hasFields (gt (len $unsetFields) 0) -}}
{{- fail (printf "%s.awsSecretsManager is missing %s. Every credential field needs its own secret when they are read individually — set it, or use %s.awsSecretsManager.secretId for one secret holding the whole credential." $method (join ", " $unsetFields) $method) -}}
{{- end -}}
{{- if and ($block.remoteRef) (or $asm.secretId $hasFields) -}}
{{- fail (printf "%s sets both remoteRef and awsSecretsManager — a credential comes from one source. Keep remoteRef to sync it with the External Secrets Operator, or awsSecretsManager to have the agent read it directly." $method) -}}
{{- end -}}
{{- if and (hasKey $block "awsSecretsManager") (not $asm.secretId) (not $hasFields) -}}
{{- fail (printf "%s.awsSecretsManager is set but names no secret. Set %s.awsSecretsManager.secretId for one secret holding the whole credential, or %s for one secret per field." $method $method (join " and " $fieldKeys)) -}}
{{- end -}}
{{- if and (hasKey ($block.awsSecretsManager | default dict) "base64Encoded") (not (kindIs "bool" ($block.awsSecretsManager).base64Encoded)) -}}
{{- fail (printf "%s.awsSecretsManager.base64Encoded must be a boolean, got %q. A quoted value (e.g. \"false\") is a non-empty string, which is always true — set it unquoted." $method (toString ($block.awsSecretsManager).base64Encoded)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and .Values.oauthSecret .Values.oauthSecret.tokenEndpoint (not (hasPrefix "https://" .Values.oauthSecret.tokenEndpoint)) -}}
{{- fail "oauthSecret.tokenEndpoint must use HTTPS" -}}
{{- end -}}
{{- if and (eq $source "externalSecret") .Values.skipExternalSecrets -}}
{{- fail "A remoteRef is configured but skipExternalSecrets is true — nothing would sync the credential. Remove skipExternalSecrets to use the External Secrets Operator, or replace remoteRef with awsSecretsManager to have the agent read the credential itself." -}}
{{- end -}}
{{/* The collectors read the credential from its Kubernetes Secret with an init
     container. With awsSecretsManager no such Secret exists, so their pods
     would sit in ContainerCreating while the install reports success. */}}
{{- if eq $source "awsSecretsManager" -}}
{{- if .Values.metricsCollector.enabled -}}
{{- fail "metricsCollector.enabled is true but the agent credential comes from AWS Secrets Manager. The metrics collector reads the credential from its Kubernetes Secret, which is not created for this source, so its pods would never start. Set metricsCollector.enabled: false, or use a remoteRef credential source." -}}
{{- end -}}
{{- if eq .Values.logShipping "fluentd" -}}
{{- fail "logShipping is fluentd but the agent credential comes from AWS Secrets Manager. The logs collector reads mcd_id/mcd_token from the mcd-agent-token-secret Secret, which is not created for this source, so its pods would never start. Use logShipping: in-process (the default), or a tokenSecret.remoteRef credential source." -}}
{{- end -}}
{{- end -}}
{{/* fluentd reads its auth headers once at startup, so it cannot refresh an
     OAuth token. */}}
{{- if and $oauth (eq .Values.logShipping "fluentd") -}}
{{- fail "logShipping is fluentd but the agent uses OAuth. The logs collector only supports key/token authentication. Use logShipping: in-process (the default), which ships the same logs with the agent's own credential." -}}
{{- end -}}
{{/* A k8sSecret source means no credential source was configured at all. That
     is only valid when the operator creates the Secret by hand, which is what
     skipExternalSecrets declares. awsSecretsManager needs neither ESO nor a
     hand-made Secret. */}}
{{- if and (eq $source "k8sSecret") (not .Values.skipExternalSecrets) -}}
{{- if $oauth -}}
{{- fail "OAuth is selected but no credential source is configured. Set oauthSecret.remoteRef to sync it with the External Secrets Operator, or oauthSecret.awsSecretsManager.secretId to have the agent read it directly, or skipExternalSecrets: true when mcd-oauth-secret is created manually." -}}
{{- else -}}
{{- fail "Key/token authentication is selected but no credential source is configured. Set tokenSecret.remoteRef to sync it with the External Secrets Operator, or tokenSecret.awsSecretsManager.secretId to have the agent read it directly, or skipExternalSecrets: true when mcd-agent-token-secret is created manually." -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Log shipping mode validation. Fails on the legacy two-flag keys (renamed to
the `logShipping` enum) and rejects unknown enum values. Also rejects
in-process log levels outside a curated allowlist — DEBUG would surface
third-party-library content (request bodies, tokens) into shipped logs.
*/}}
{{- define "hermes.logShipping.validate" -}}
{{- if hasKey .Values.logsCollector "enabled" -}}
{{- fail "logsCollector.enabled has been replaced by the top-level `logShipping` setting. Use `logShipping: fluentd` (was `logsCollector.enabled: true`) or `logShipping: none` (was `logsCollector.enabled: false`, which left the agent with no log shipping). To opt into the new in-process shipper instead, set `logShipping: in-process`. See helm/README.md." -}}
{{- end -}}
{{- if not (has .Values.logShipping (list "in-process" "fluentd" "none")) -}}
{{- fail (printf "logShipping must be one of: in-process, fluentd, none (got: %q)" (toString .Values.logShipping)) -}}
{{- end -}}
{{- if and (eq .Values.logShipping "fluentd") (include "hermes.openshift.enabled" .) -}}
{{- fail "openshift: true does not support logShipping: fluentd: the fluentd DaemonSet runs as root with hostPath mounts, which restricted-v2 rejects. Use logShipping: in-process (the default) or none." -}}
{{- end -}}
{{- if eq .Values.logShipping "fluentd" -}}
{{- $tlsVersion := include "hermes.logsCollector.tlsVersion" . -}}
{{- if not (has $tlsVersion (list "TLSv1_2" "TLSv1_3")) -}}
{{- fail (printf "logsCollector.tlsVersion must be one of: TLSv1_2, TLSv1_3 (got: %q)" (toString $tlsVersion)) -}}
{{- end -}}
{{- $fluentdVersion := regexFind "^v?1\\.[0-9]+" (toString (.Values.logsCollector.image.tag | default "v1.19-debian-forward-1")) -}}
{{- if and (eq $tlsVersion "TLSv1_3") $fluentdVersion (lt (atoi (index (splitList "." $fluentdVersion) 1)) 19) -}}
{{- fail (printf "logsCollector.tlsVersion TLSv1_3 needs fluentd 1.19 or later, but logsCollector.image.tag is %q: fluentd before 1.19 rejects TLSv1_3 on every request and drops the logs. Use a v1.19 or later image, or set logsCollector.tlsVersion: TLSv1_2. If you never set this tag, helm upgrade --reuse-values carried over the previous chart default: upgrade with --reset-then-reuse-values (Helm 3.14+), or add --set logsCollector.image.tag=v1.19-debian-forward-1." (toString .Values.logsCollector.image.tag)) -}}
{{- end -}}
{{- end -}}
{{- if .Values.inProcessLogs }}
{{- $level := .Values.inProcessLogs.logLevel | default "INFO" -}}
{{- if not (has $level (list "INFO" "WARNING" "WARN" "ERROR" "CRITICAL")) -}}
{{- fail (printf "inProcessLogs.logLevel must be one of: INFO, WARNING, WARN, ERROR, CRITICAL (got: %q). DEBUG is intentionally excluded — it surfaces third-party-library content into shipped logs." $level) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
TLS version for the fluentd log shipper: logsCollector.tlsVersion when set,
otherwise TLSv1_2 behind a TLS-inspecting firewall (firewallCa) and TLSv1_3
everywhere else.
*/}}
{{- define "hermes.logsCollector.tlsVersion" -}}
{{- if .Values.logsCollector.tlsVersion -}}
{{- .Values.logsCollector.tlsVersion -}}
{{- else if include "hermes.firewallCa.enabled" . -}}
TLSv1_2
{{- else -}}
TLSv1_3
{{- end -}}
{{- end -}}

{{/*
Firewall CA — shared helpers for TLS inspection support.
Used by the agent deployment and both collector daemonsets.
*/}}

{{/* Whether firewall CA is configured (inline cert or external secret reference) */}}
{{- define "hermes.firewallCa.enabled" -}}
{{- if and .Values.firewallCa.cert .Values.firewallCa.externalSecretRef -}}
{{- fail "firewallCa.cert and firewallCa.externalSecretRef are mutually exclusive — set one or the other" -}}
{{- end -}}
{{- if or .Values.firewallCa.cert .Values.firewallCa.externalSecretRef -}}true{{- end -}}
{{- end -}}

{{/* Init container that merges system CAs + firewall CA into a combined bundle.
     Alpine is pinned to a specific minor for reproducibility — bump periodically.
     The container-level securityContext is required (not inherited from the pod)
     by clusters that enforce the K8s `restricted` Pod Security Standard.
     Sourced from .Values.firewallCa.securityContext so operators can override
     (e.g. drop seccompProfile on managed K8s tiers that reject RuntimeDefault). */}}
{{- define "hermes.firewallCa.initContainer" -}}
- name: build-ca-bundle
  image: alpine:3.21
  {{- with include "hermes.securityContext" (dict "root" . "sc" .Values.firewallCa.securityContext) }}
  securityContext:
    {{- . | nindent 4 }}
  {{- end }}
  command:
    - sh
    - -c
    - cat /etc/ssl/certs/ca-certificates.crt /etc/ssl/firewall-ca/ca.crt > /etc/ssl/combined-ca/ca-bundle.crt
  volumeMounts:
    - name: firewall-ca
      mountPath: /etc/ssl/firewall-ca
      readOnly: true
    - name: combined-ca
      mountPath: /etc/ssl/combined-ca
{{- end -}}

{{/* Volume mounts for firewall CA (add to main container) */}}
{{- define "hermes.firewallCa.volumeMounts" -}}
- name: firewall-ca
  mountPath: /etc/ssl/firewall-ca
  readOnly: true
- name: combined-ca
  mountPath: /etc/ssl/combined-ca
  readOnly: true
{{- end -}}

{{/* Volume definitions for firewall CA */}}
{{- define "hermes.firewallCa.volumes" -}}
- name: firewall-ca
  {{- if .Values.firewallCa.cert }}
  configMap:
    name: firewall-ca-cert
  {{- else }}
  secret:
    secretName: firewall-ca-cert
  {{- end }}
- name: combined-ca
  emptyDir: {}
{{- end -}}

{{/* Rejects strings so openshift: "false" can't turn OpenShift mode on. */}}
{{- define "hermes.openshift.enabled" -}}
{{- if not (or (kindIs "bool" .Values.openshift) (kindIs "invalid" .Values.openshift)) -}}
{{- fail "openshift must be true or false" -}}
{{- end -}}
{{- if .Values.openshift -}}true{{- end -}}
{{- end -}}

{{/* A securityContext map as YAML. In OpenShift mode runAsUser, runAsGroup
     and fsGroup are removed, whatever their value, so the SCC assigns them.
     Call with (dict "root" . "sc" <map>). */}}
{{- define "hermes.securityContext" -}}
{{- $sc := .sc -}}
{{- if and $sc (include "hermes.openshift.enabled" .root) -}}
{{- $sc = omit $sc "runAsUser" "runAsGroup" "fsGroup" -}}
{{- end -}}
{{- with $sc }}{{ toYaml . }}{{ end -}}
{{- end -}}

{{/*
S3-compatible storage keys read from a mounted Secret (container.storageCredentialsSecret).
*/}}
{{- define "hermes.storageCredentials.enabled" -}}
{{- if (.Values.container.storageCredentialsSecret | default dict).name -}}true{{- end -}}
{{- end -}}

{{- define "hermes.storageCredentials.validate" -}}
{{- $block := .Values.container.storageCredentialsSecret -}}
{{- if and $block (not $block.name) -}}
{{- fail "container.storageCredentialsSecret is set but has no name. Set container.storageCredentialsSecret.name to the Secret holding the storage keys." -}}
{{- end -}}
{{- if and (include "hermes.storageCredentials.enabled" .) (or .Values.container.storageAccessKey .Values.container.storageSecretKey) -}}
{{- fail "Set container.storageCredentialsSecret or container.storageAccessKey/storageSecretKey, not both." -}}
{{- end -}}
{{- end -}}
