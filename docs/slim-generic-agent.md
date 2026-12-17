# Building a slim Generic agent image

Monte Carlo publishes one Generic agent image, `montecarlodata/agent:<version>-generic`, with every
integration's drivers in it. If you use only a few integrations, you can build an image with just
those: fewer packages to review and scan, and a smaller image. You build it yourself, from source,
on your own machine; Monte Carlo does not publish slim images.

A slim image:

- installs the Python packages of the integrations you select, at the same versions as the
  published image of that release, and the operating system libraries (ODBC drivers, database
  clients) of those integrations only;
- installs the SDKs of one cloud only, the one it runs on (see [Cloud](#cloud));
- refuses connections of every other integration, with an error that says the image was built
  without it. To add an integration, build and deploy a new image;
- reports itself as a custom build in its health information: `platform_info.custom_build`, the
  integrations it was built with (`custom_build_integrations`), those it serves
  (`custom_build_serving`) and its cloud (`custom_build_cloud`). If a deployment sets
  `MCD_INTEGRATIONS` to serve an integration the image lacks, health shows a warning;
- downloads nothing when it runs: everything is fetched and installed while you build it.

## Requirements

- Docker 23 or newer (BuildKit, the default builder), and `git`.
- Images are `linux/amd64` only. On an ARM machine (Apple Silicon, Graviton) Docker emulates amd64
  and a build is several times slower.
- Network access to GitHub, Docker Hub and the package indexes while building.

## Build

From a checkout of the Generic agent release you want to run:

```shell
git checkout v<version>
scripts/build_slim_generic.sh --integrations snowflake,postgres --cloud aws \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim
```

Then push the image to your registry and deploy it as you deploy the published image (for example
with the Helm chart, setting the image repository and tag).

The script runs two builds:

1. it fetches the apollo-agent source at the version this release pins (in `requirements.txt`)
   and builds its `system-base` target with your selection: the operating system packages the
   agent and your integrations need;
2. it builds this repository's `hermes-generic` target on top of that, installing the same
   apollo-agent version with only your integrations' and your cloud's Python packages,
   constrained to the versions in `requirements.txt`.

Options:

| Option | Meaning |
|---|---|
| `--integrations` | Comma-separated integration names (required, see below). |
| `--cloud` | The cloud the agent runs on: `aws`, `gcp`, `azure` or `none` (required, see [Cloud](#cloud)). |
| `--build-number` | The release's build number (required, see below). |
| `--version` | The release version, without the `v`. Defaults to the `v<version>` tag of the checkout; required when the checkout is not at a release tag, and must match the tag when it is. |
| `--tag` | The image to build. Defaults to `mcd-agent-slim:<version>-<cloud>-generic`. |
| `--apollo-ref` | The apollo-agent tag or full 40-character commit hash to build from, instead of the one `requirements.txt` pins (branch names are refused: they move). Both builds use the commit it resolves to. The Python packages are still pinned by this repository's `requirements.txt`. |
| `--apollo-src` | An apollo-agent checkout to build the system base from instead of fetching one, for example one you reviewed. It must be at the apollo-agent ref (above) with no local changes. |

The script also leaves the intermediate system base image, named
`mcd-agent-slim-system-base:<commit>-<selection hash>`; remove it with `docker rmi` when you no
longer need it.

### Version and build number

A slim image must report the version and build number of the release it was built from. Monte
Carlo decides which features and connection types an agent supports from its build number: with
a number that is too low, or none, its connections fail with "Agent needs to be upgraded"; one
that is too high makes Monte Carlo use features the agent does not have. The build fails when
they are missing or malformed (a version is numbers separated by dots, such as `0.6.5`, not
`0.0.0`; a build number is a positive integer), but it cannot tell whether they are the right
ones.

Use the pair Monte Carlo's published image of the same version reports:

```shell
docker run --rm --platform linux/amd64 --entrypoint python \
  montecarlodata/agent:<version>-generic hermes/agent/settings.py
# prints <version>,<build_number>
```

Pass the first value as `--version` (or check out its tag) and the second as `--build-number`.
That pulls the published image; remove it afterwards with
`docker rmi montecarlodata/agent:<version>-generic`.

### Integration names

| Name | Connection types |
|---|---|
| `snowflake` | snowflake |
| `bigquery` | bigquery |
| `gcp-dataform` | gcp-dataform |
| `databricks` | databricks, databricks-rest |
| `postgres` | postgres, redshift |
| `sql-server` | sql-server, azure-sql-database, azure-dedicated-sql-pool, microsoft-fabric |
| `oracle` | oracle |
| `db2` | db2 |
| `teradata` | teradata |
| `sap-hana` | sap-hana |
| `motherduck` | motherduck |
| `mysql` | mysql |
| `clickhouse` | clickhouse |
| `hive` | hive |
| `trino` | starburst-galaxy, starburst-enterprise |
| `presto` | presto |
| `dremio` | dremio |
| `salesforce-crm` | salesforce-crm |
| `salesforce-data-cloud` | salesforce-data-cloud |
| `aws-services` | s3, glue, athena, msk-connect, msk-kafka |
| `looker` | looker |
| `looker-git` | git |
| `tableau` | tableau |
| `power-bi` | power-bi |
| `azure-data-factory` | azure-data-factory |
| `informatica` | informatica, informatica-v2 |
| `mulesoft` | mulesoft |
| `fivetran` | fivetran |
| `mcp` | mcp |

The authoritative list is `apollo/integrations/integrations.toml` in the apollo-agent version you
build from. Names are case-insensitive. A name that is not in it fails the build. Every image
also serves the agent's core connection types (`http`, `storage`) and custom connectors.

### Cloud

The published image has the SDKs of every cloud. A slim image has those of the cloud you name
with `--cloud` (the `MCD_CLOUD` build argument) and no other: the cloud whose services the agent
itself uses to read self-hosted credentials and to store data.

| `--cloud` | SDKs installed | Self-hosted credentials | Storage (`MCD_STORAGE`) |
|---|---|---|---|
| `aws` | none extra (`boto3` is always installed) | `aws_secrets_manager` | `S3` |
| `gcp` | Google Cloud Secret Manager and Storage | `gcp_secret_manager` | `GCS` |
| `azure` | Azure Identity, Key Vault, Blob Storage and Storage management | `azure_key_vault` | `AZURE_BLOB` |
| `none` | none | none of the above | none of the above |

Every image, whatever its cloud, serves the credentials types that belong to no cloud (`env_var`,
`file`) and `S3_COMPATIBLE` storage. A credentials type or storage type of another cloud is
refused with an error that says the image was built without that cloud's support; to use it,
build a new image with that cloud. Integrations bring their own packages: for example `bigquery`
still installs the Google libraries it needs with `--cloud aws`, and `power-bi` and
`azure-data-factory` install the Microsoft authentication library with any cloud.

The agent's own Monte Carlo credentials (a mounted file, or AWS Secrets Manager) work with every
`--cloud`.

Examples:

```shell
# On AWS (EKS, EC2), credentials in AWS Secrets Manager:
scripts/build_slim_generic.sh --integrations snowflake --cloud aws \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim-aws

# On Google Cloud (GKE), credentials in Secret Manager, data in GCS:
scripts/build_slim_generic.sh --integrations bigquery,looker --cloud gcp \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim-gcp

# On Azure (AKS), credentials in Key Vault, data in Blob Storage:
scripts/build_slim_generic.sh --integrations sql-server,power-bi --cloud azure \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim-azure

# Anywhere, credentials in environment variables or files only, S3-compatible storage:
scripts/build_slim_generic.sh --integrations postgres --cloud none \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim
```

Clouds exist from apollo-agent 1.16.0. A slim image built with `--apollo-ref` at an older version
has every cloud's SDKs, whatever `--cloud` says, and the script prints a warning.

## Without the script

The script only runs two `docker build` commands, which you can run yourself:

```shell
# In an apollo-agent checkout at the ref this repository's requirements.txt pins:
docker build --platform linux/amd64 --target system-base \
  --build-arg MCD_INTEGRATIONS=snowflake,postgres --build-arg MCD_CLOUD=aws \
  --build-arg code_version=<version> --build-arg build_number=<build_number> \
  -t my-system-base:snowflake-postgres .

# In this repository:
docker build --platform linux/amd64 --target hermes-generic \
  --build-arg SYSTEM_BASE_IMAGE=my-system-base:snowflake-postgres \
  --build-arg MCD_INTEGRATIONS=snowflake,postgres --build-arg MCD_CLOUD=aws \
  --build-arg code_version=<version> --build-arg build_number=<build_number> \
  -t my-registry/mc-agent:<version>-slim .
```

Use the same `MCD_INTEGRATIONS` and `MCD_CLOUD` in both. If you build the system base from another apollo-agent
ref, pass the same commit to the second build too, with `--build-arg APOLLO_AGENT_REF=<commit>`.
Both builds need BuildKit (`RUN --mount`).

The image records its selection and its cloud in files inside the installed agent; the agent
reads them at startup, so you do not set `MCD_INTEGRATIONS` or `MCD_CLOUD` when you run the
image.

## Checking an image

apollo-agent's image harness can check a slim (or full) Generic image on your machine before you
deploy it, including connections to your databases: run its
`scripts/harness/check_agent_image.py` with `--target egress`, described in apollo-agent's
`docs/image-harness.md`. Inside the container it serves `hermes.agent.harness` on 127.0.0.1
only, a local entry point that runs operations without connecting to Monte Carlo; the image's own
command never serves it.

## Upgrading

A slim image is not upgraded remotely. To move to a new release, check out its tag, build a new
image with the same command and deploy it.

## Build errors

The second build fails, before anything is installed, when `MCD_INTEGRATIONS` is empty, has a
name that is not lowercase letters, digits and dashes, or combines `all` with names. It also
fails there when `MCD_CLOUD` is missing for a list of integrations, is not a cloud, or is given
with `all` (apollo-agent's build refuses the last two with the same messages):

```
select_integrations: MCD_INTEGRATIONS=snowflake is a custom build: the generic target needs --build-arg MCD_CLOUD=<aws, gcp, azure or none>, the cloud whose credential backends and storage the agent uses. See docs/slim-generic-agent.md
select_integrations: MCD_CLOUD='mars': unknown cloud. Known: aws, gcp, azure, none
select_integrations: MCD_CLOUD='gcp' with MCD_INTEGRATIONS=all: a full image has every cloud; MCD_CLOUD selects the cloud of a custom generic image
```

It fails after installing when the version or build number is missing or malformed:

```
select_integrations: MCD_INTEGRATIONS=snowflake is a custom build: pass --build-arg code_version=<release version> and --build-arg build_number=<that release's build number> ...
```

It fails after installing when a name is not an integration of that apollo-agent version, when
the selection would install a package that `requirements.txt` does not pin at that version, or
when the installed apollo-agent does not provide the cloud (its SDK extra or modules missing).
With `APOLLO_AGENT_REF` at an apollo-agent version from before the integration manifest (before
1.15.8), a list of integrations cannot be built at all:

```
select_integrations: this apollo-agent version has no integration manifest (apollo/integrations/integrations.toml): it cannot build a list of integrations
```

The same package check runs for a full image (`MCD_INTEGRATIONS=all`) built with
`--build-arg APOLLO_AGENT_REF=<ref>`: it fails when that apollo-agent version needs a package
`requirements.txt` does not pin. Build without `APOLLO_AGENT_REF`, which installs the apollo-agent
version `requirements.txt` pins, or from a checkout of this repository whose `requirements.txt` was
locked for that version.
