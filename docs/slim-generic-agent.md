# Building a slim Generic agent image

Monte Carlo publishes one Generic agent image, `montecarlodata/agent:<version>-generic`, with every
integration's drivers in it. If you use only a few integrations, you can build an image with just
those: fewer packages to review and scan, and a smaller image. You build it yourself, from source,
on your own machine; Monte Carlo does not publish slim images.

A slim image:

- installs the Python packages of the integrations you select, at the same versions as the
  published image of that release;
- refuses connections of every other integration, with an error that says the image was built
  without it. To add an integration, build and deploy a new image;
- reports itself as a custom build in its health information: `platform_info.custom_build`, the
  integrations it was built with (`custom_build_integrations`) and those it serves
  (`custom_build_serving`). If a deployment sets `MCD_INTEGRATIONS` to serve an integration the
  image lacks, health shows a warning;
- downloads nothing when it runs: everything is fetched and installed while you build it.

The operating system layer is not slim yet. The apollo-agent release this repository pins
installs every integration's system libraries (ODBC drivers, database clients) whatever you
select, so today only the Python packages are reduced. The system layer will be reduced too once
this repository pins an apollo-agent release whose system base takes a selection; the script
prints a warning while it cannot.

## Requirements

- Docker 23 or newer (BuildKit, the default builder), and `git`.
- Images are `linux/amd64` only. On an ARM machine (Apple Silicon, Graviton) Docker emulates amd64
  and a build is several times slower.
- Network access to GitHub, Docker Hub and the package indexes while building.

## Build

From a checkout of the Generic agent release you want to run:

```shell
git checkout v<version>
scripts/build_slim_generic.sh --integrations snowflake,postgres \
  --build-number <build_number> --tag my-registry/mc-agent:<version>-slim
```

Then push the image to your registry and deploy it as you deploy the published image (for example
with the Helm chart, setting the image repository and tag).

The script runs two builds:

1. it fetches the apollo-agent source at the version this release pins (in `requirements.txt`)
   and builds its `system-base` target with your selection (see above: at the current pin this
   still installs every integration's system libraries);
2. it builds this repository's `hermes-generic` target on top of that, installing the same
   apollo-agent version with only your integrations' Python packages, constrained to the
   versions in `requirements.txt`.

Options:

| Option | Meaning |
|---|---|
| `--integrations` | Comma-separated integration names (required, see below). |
| `--build-number` | The release's build number (required, see below). |
| `--version` | The release version, without the `v`. Defaults to the `v<version>` tag of the checkout; required when the checkout is not at a release tag, and must match the tag when it is. |
| `--tag` | The image to build. Defaults to `mcd-agent-slim:<version>-generic`. |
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

## Without the script

The script only runs two `docker build` commands, which you can run yourself:

```shell
# In an apollo-agent checkout at the ref this repository's requirements.txt pins:
docker build --platform linux/amd64 --target system-base \
  --build-arg MCD_INTEGRATIONS=snowflake,postgres \
  --build-arg code_version=<version> --build-arg build_number=<build_number> \
  -t my-system-base:snowflake-postgres .

# In this repository:
docker build --platform linux/amd64 --target hermes-generic \
  --build-arg SYSTEM_BASE_IMAGE=my-system-base:snowflake-postgres \
  --build-arg MCD_INTEGRATIONS=snowflake,postgres \
  --build-arg code_version=<version> --build-arg build_number=<build_number> \
  -t my-registry/mc-agent:<version>-slim .
```

Use the same `MCD_INTEGRATIONS` in both. If you build the system base from another apollo-agent
ref, pass the same commit to the second build too, with `--build-arg APOLLO_AGENT_REF=<commit>`.
Both builds need BuildKit (`RUN --mount`).

The image records its selection in a file inside the installed agent; the agent reads it at
startup, so you do not set `MCD_INTEGRATIONS` when you run the image.

## Upgrading

A slim image is not upgraded remotely. To move to a new release, check out its tag, build a new
image with the same command and deploy it.

## Build errors

The second build fails, before anything is installed, when `MCD_INTEGRATIONS` is empty, has a
name that is not lowercase letters, digits and dashes, or combines `all` with names. It fails
after installing when the version or build number is missing or malformed:

```
select_integrations: MCD_INTEGRATIONS=snowflake is a custom build: pass --build-arg code_version=<release version> and --build-arg build_number=<that release's build number> ...
```

It fails after installing when a name is not an integration of that apollo-agent version, or
when the selection would install a package that `requirements.txt` does not pin at that version.

The same package check runs for a full image (`MCD_INTEGRATIONS=all`) built with
`--build-arg APOLLO_AGENT_REF=<ref>`: it fails when that apollo-agent version needs a package
`requirements.txt` does not pin. Build without `APOLLO_AGENT_REF`, which installs the apollo-agent
version `requirements.txt` pins, or from a checkout of this repository whose `requirements.txt` was
locked for that version.
