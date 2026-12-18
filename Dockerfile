# The system layer: Monte Carlo's published apollo-agent `system-base` image by default. A slim
# image (MCD_INTEGRATIONS below) is built on a system-base built locally from apollo-agent with the
# same selection; scripts/build_slim_generic.sh builds both. See docs/slim-generic-agent.md.
# When bumping this tag, also bump the matching apollo Python pin in requirements.in
# so the runtime apt deps and the venv-installed apollo source agree on the version.
ARG SYSTEM_BASE_IMAGE=montecarlodata/agent:1.16.2-system-base
FROM ${SYSTEM_BASE_IMAGE} AS base

# Allow statements and log messages to immediately appear in the logs
ENV PYTHONUNBUFFERED=True
# JSON log format for structured logging (parsed by fluentd sidecar)
# Override with MCD_LOG_FORMAT=text for local development
ENV MCD_LOG_FORMAT=json

ENV APP_HOME=/app
ENV VENV_DIR=.venv
WORKDIR $APP_HOME

# Create the non-root user up front and own the app dir, so every file created
# below (venv, pip-installed packages, copied source) is owned by mcdagent
# from the start. This avoids a final `chown -R` that would otherwise duplicate
# the entire venv into a new layer (~1 GB) just to flip ownership metadata.
# UID/GID 1000 is referenced by helm/values.yaml (podSecurityContext).
RUN groupadd --gid 1000 mcdagent \
    && useradd --uid 1000 --gid mcdagent --no-create-home --home-dir $APP_HOME --shell /usr/sbin/nologin mcdagent \
    && chown mcdagent:mcdagent $APP_HOME

USER mcdagent

RUN python -m venv $VENV_DIR

COPY --chown=mcdagent:mcdagent requirements.txt ./
# MCD_INTEGRATIONS: the integrations whose Python packages the image ships. `all` (the default)
# installs requirements.txt as is, with the same command as before selections existed. A
# comma-separated list of apollo-agent integration names (e.g. `snowflake,postgres`) installs
# `mcd-agent[<names>]` plus agent-common, constrained to the versions requirements.txt pins, and
# writes apollo-agent's custom build marker: the agent then serves only those integrations
# (hermes/agent/custom_build.py) and reports itself as a custom build. A list also needs a
# release code_version and build_number (see the version file below).
# APOLLO_AGENT_REF: the apollo-agent tag or commit to install instead of the one requirements.txt
# pins (empty, the default, keeps it); the build script passes the commit its system base was
# built from so that both stay in step.
# MCD_CLOUD: the cloud a slim image runs on, `aws`, `gcp`, `azure` or `none`, as in apollo-agent:
# the image installs that cloud's SDKs only (`mcd-agent[<names>,cloud-<cloud>]`; aws needs none,
# boto3 is core), and select_integrations.py writes apollo-agent's cloud marker next to the custom
# build marker, so the agent refuses the other clouds' credential backends and storage types.
# Required with a list, refused with `all` (a full image has every cloud).
# Only exactly `all` with no APOLLO_AGENT_REF and no MCD_CLOUD takes the default command. Every
# other build (a list, another ref, `all` written differently, such as `ALL`, or `all` with
# MCD_CLOUD, which is refused) goes through select_integrations.py and gets `pip check` and its
# check that requirements.txt pins every installed package; `all`, however written, gets no custom
# build marker.
# scripts/select_integrations.py (see its docstring) is mounted, not copied, and /tmp/selection is
# removed in the same RUN, so neither ships.
ARG MCD_INTEGRATIONS=all
ARG APOLLO_AGENT_REF=""
ARG MCD_CLOUD=""
# Bundled test suites ship public test keys and fake credentials that secret
# scanners flag. Nothing runs them; removed in the same RUN so no layer keeps them.
RUN --mount=type=bind,source=scripts/select_integrations.py,target=/tmp/build/select_integrations.py \
    . $VENV_DIR/bin/activate \
    && if [ "$MCD_INTEGRATIONS" = all ] && [ -z "$APOLLO_AGENT_REF" ] && [ -z "$MCD_CLOUD" ]; then \
         SUBSET= && pip install --no-cache-dir -r requirements.txt; \
       else \
         python /tmp/build/select_integrations.py prepare "$MCD_INTEGRATIONS" \
           --lock requirements.txt --out /tmp/selection --apollo-ref "$APOLLO_AGENT_REF" \
           --cloud "$MCD_CLOUD" \
         && if [ -f /tmp/selection/constraints.txt ]; then SUBSET=1; else SUBSET=; fi \
         && pip install --no-cache-dir -r /tmp/selection/requirements.txt \
              ${SUBSET:+-c /tmp/selection/constraints.txt} \
         && pip check --disable-pip-version-check \
         && python /tmp/build/select_integrations.py finish "$(cat /tmp/selection/selection)" \
              --cloud "$MCD_CLOUD" --lock requirements.txt \
         && rm -rf /tmp/selection; \
       fi \
    && rm -rf $VENV_DIR/lib/python*/site-packages/Crypto/SelfTest \
              $VENV_DIR/lib/python*/site-packages/pandas/tests \
              $VENV_DIR/lib/python*/site-packages/impala/tests \
    # teradatasql bundles its Go driver for every OS/CPU (Windows, macOS, AIX, POWER,
    # 32-bit, ARM) but loads only the one for the running platform: teradatasql.so,
    # or teradatasql.fips.so on FIPS hosts (see teradatasql/__init__.py). Scanners
    # flag the vendored Go modules in every copy, so keep only the native ones. An image
    # built without Teradata has no driver to trim; a full one must have it.
    && TD=$(echo $VENV_DIR/lib/python*/site-packages/teradatasql) \
    && if [ -d "$TD" ] || [ -z "$SUBSET" ]; then \
         rm -f $TD/*.dll $TD/*.dylib $TD/teradatasql.aix.so $TD/teradatasql.power.so $TD/teradatasql.x86.so \
         && if [ "$(uname -m)" = x86_64 ]; then \
              rm -f $TD/teradatasql.arm.so $TD/teradatasql.arm.fips.so && test -f $TD/teradatasql.so; fi; fi
# VULN-423: pip and setuptools must be upgraded post-install. Exact-pinned for
# reproducible builds and to bound supply-chain exposure on the upgrade step
# itself; bump explicitly when picking up new patches. pip's vendored SBOM lists
# pip-internal deps (an old setuptools) that scanners report as image CVEs; it's
# removed in the same RUN so no layer keeps it. AIKIDO-2026-777134: setuptools
# vendors platformdirs 4.4.0, which nothing imports; the `ls` fails the build if
# a setuptools bump moves it.
RUN . $VENV_DIR/bin/activate && pip install pip==26.3 setuptools==84.2.1 \
    && ls -d $VENV_DIR/lib/python*/site-packages/setuptools/_vendor/platformdirs-*.dist-info \
    && rm -rf $VENV_DIR/lib/python*/site-packages/pip/_vendor/bom.cdx.json \
              $VENV_DIR/lib/python*/site-packages/setuptools/_vendor/platformdirs \
              $VENV_DIR/lib/python*/site-packages/setuptools/_vendor/platformdirs-*.dist-info

# copy sources in the last step so we don't install python libraries due to a change in source code
COPY --chown=mcdagent:mcdagent gunicorn.conf.py ./
COPY --chown=mcdagent:mcdagent hermes/ ./hermes

ARG code_version="local"
ARG build_number="0"
# A list of integrations needs a release version: Monte Carlo decides what an agent supports from
# its build number (see select_integrations.py check-version). `all` keeps the defaults working.
RUN --mount=type=bind,source=scripts/select_integrations.py,target=/tmp/build/select_integrations.py \
    if [ "$MCD_INTEGRATIONS" != all ]; then \
      python /tmp/build/select_integrations.py check-version "$MCD_INTEGRATIONS" \
        --code-version "$code_version" --build-number "$build_number"; fi \
    && echo $code_version,$build_number > ./hermes/agent/version

FROM base AS tests

COPY --chown=mcdagent:mcdagent requirements-dev.txt ./
RUN . $VENV_DIR/bin/activate && \
    pip install --no-cache-dir -r requirements-dev.txt

COPY --chown=mcdagent:mcdagent tests ./tests
ARG CACHEBUST=1
RUN . $VENV_DIR/bin/activate && \
    PYTHONPATH=. pytest tests

FROM base AS hermes-generic

# No --bind here: gunicorn.conf.py binds 127.0.0.1:$PORT by default, or
# 0.0.0.0:$PORT when MCD_HTTP_LISTEN_ALL_INTERFACES=true (SEC-4041).
CMD ["/bin/sh", "-c", ". $VENV_DIR/bin/activate && exec gunicorn --config gunicorn.conf.py hermes.agent.main:app"]
