# Czech DHR STAC download relay

HTTP server relay, powered by [Sanic](https://sanic.dev/en/).

It sits between an asset link published in CESNET's [STAC catalog](https://stac.cesnet.cz/)
and CESNET's [S3 storage](https://docs.du.cesnet.cz/en/docs/object-storage-s3/s3-service):
a public URL is turned into either a presigned S3 redirect or, for a few restricted
prefixes, an authenticated stream.

## Endpoints

| Public URL                          | Storage                                        | Access          |
|-------------------------------------|------------------------------------------------|-----------------|
| `/era5/<key>`                       | `S3__SERVICES.era5`                             | public          |
| `/e-obs/<key>`                      | `S3__SERVICES.eobs`                             | public          |
| `/landsat/<key>`                    | `S3__SERVICES.landsat`                          | public          |
| `/focal/<key>`                      | `S3__SERVICES.focal`                            | public + rules  |
| `/health`                           | -                                              | public          |

`GET` answers `302` with a presigned URL (valid for one hour); the client then
downloads directly from the storage, so bulk traffic does not pass through this pod.
`HEAD` is answered locally from the object metadata.

`/health` is the liveness/readiness endpoint for Kubernetes. It answers immediately
and never touches S3, so a storage outage does not restart healthy pods.

### Tar members

`/landsat/...` additionally supports reading a single member out of a tar archive,
which is how Landsat scenes are published:

```
/landsat/<scene>.tar?tarMemberFile=<name>&offset=<bytes>&size=<bytes>
```

`offset` and `size` are precalculated and registered in the STAC catalogue. They are
validated (integers, `offset >= 0`, `0 < size <= RELAY__MAX_RANGE_BYTES`) because the
endpoint is unauthenticated.

## Configuration

All configuration comes from environment variables. Rename `.env_example` to `.env` to
run locally; `.env` is git-ignored and is **never** copied into the Docker image (see
`.dockerignore`).

### Naming: `SECTION__NAME`

Every variable is named `SECTION__NAME` with **two** underscores between the section and
the key. This is the nested-key convention used by pydantic-settings and by Sanic's own
configuration loader, and it groups settings by what they control:

| Section    | Owns                                                          |
|------------|---------------------------------------------------------------|
| `BASE__`   | application identity                                          |
| `SANIC__`  | server binding — **Sanic's own namespace**, it reads these itself |
| `S3__`     | storage endpoints and credentials                             |
| `AUTH__`   | Basic auth credentials                                        |
| `RELAY__`  | relay behaviour: protection rules, size limits                |
| `LOGGER__` | logging                                                       |

`__` is a good separator precisely because it is already a recognised convention, so
the rule is simply: *every* setting has a section, and the section is real. Two names
broke that rule and were renamed, **with no backward compatibility**:

| Old name             | New name        | Why                                                   |
|----------------------|-----------------|-------------------------------------------------------|
| `SANIC_AUTH_CONFIG`  | `AUTH__USERS`   | the `SANIC_` prefix implied a Sanic setting; it is not one |
| `S3_SERVICES`        | `S3__SERVICES`  | no section at all, unlike everything else              |

Update the deployment environment (Kubernetes Secret / compose `env_file`) as well as a
local `.env`; the relay does not accept the old names. A deployment that is not migrated
does not come up half-configured: it refuses to start and names the variable it could
not find, e.g.

```
ERROR Invalid configuration: S3__SERVICES did not provide any usable service; refusing to start
```

Three changes to make when deploying this version:

1. rename `SANIC_AUTH_CONFIG` → `AUTH__USERS` and `S3_SERVICES` → `S3__SERVICES`;
2. add `RELAY__PROTECTED_PREFIXES` (see [Restricting part of a bucket](#restricting-part-of-a-bucket))
   — required as soon as any credentials are configured. List **every** restricted path:
   `nukleus` does not cover `nukleus-indices`, so a path you forget here is public;
3. set `AUTH__USERS` passwords to generated values, since the previous ones were
   published inside the container image.

| Variable                     | Default                    | Meaning                                             |
|------------------------------|----------------------------|-----------------------------------------------------|
| `BASE__APP_NAME`             | `dhr-download-stac-relay`  | Sanic app name, also the default log file name      |
| `SANIC__SERVER_HOST`         | `0.0.0.0`                  | bind address (Sanic; also `python main.py`)         |
| `SANIC__SERVER_PORT`         | `8080`                     | port                                                |
| `S3__SERVICES`               | -                          | JSON: service name -> storage credentials           |
| `AUTH__USERS`                | `{}`                       | JSON: scope name -> username/password map           |
| `RELAY__PROTECTED_PREFIXES`  | `{}`                       | JSON: service name -> protected S3 key paths        |
| `RELAY__MAX_RANGE_BYTES`     | `536870912` (512 MiB)      | upper bound for a tar-member `size`                 |
| `LOGGER__LOG_LEVEL`          | `20`                       | stdlib log level                                    |
| `LOGGER__LOG_TO_FILE`        | `false`                    | also write a rotating file (see [Logging](#logging)) |
| `LOGGER__LOG_DIRECTORY`      | `./log`                    | only used when logging to a file                    |
| `LOGGER__LOG_FILENAME`       | `{APP_NAME}.log`           | only used when logging to a file                    |

### Restricting part of a bucket

Authorisation is decided from the **resolved storage key**, not from which URL route
matched, so it cannot be dodged with `//`, `.` or `..` segments. Adding a restricted
area is a configuration change only:

```bash
AUTH__USERS='{ "focal": { "focalPartners": "..." } }'
RELAY__PROTECTED_PREFIXES='{ "focal": ["nukleus", "nukleus-indices", "up-wf3-test/nukleus_monthly"] }'
```

* The auth scope used for a key is the **service name** (`focal` above).
* Each entry is a **path**: it covers that path and everything below it, and the
  comparison stops at a directory boundary.

  | With the entry `nukleus` | Protected |
  |---|---|
  | `nukleus` | yes |
  | `nukleus/x.tif` | yes |
  | `nukleus/a/b/c.tif` | yes |
  | `nukleus-indices/x.tif` | **no** — different path |
  | `nukleus_extra/x.tif` | **no** |
  | `public/nukleus/x.tif` | no — not anchored at the key root |

* **Every restricted directory must be listed.** `nukleus` does not cover
  `nukleus-indices`; they are sibling paths and therefore separate decisions. The
  consequence is worth stating plainly: data is public unless its path is listed, so a
  new directory appearing under a protected-looking name is public until you add it.
  Review this list when a new product is published.
* Restricting a new dataset means adding its path here; no code or route change.
* Wildcards (`*`, `?`, `[`) are rejected at start-up rather than ignored — a rule that
  matches nothing would silently turn a protected path into a public one.

Two configuration mistakes stop the process at start-up rather than degrade silently:

* no usable entry in `S3__SERVICES` (nothing could be served anyway), and
* credentials in `AUTH__USERS` while `RELAY__PROTECTED_PREFIXES` restricts
  nothing - usually a half-finished migration, whose silent outcome would be serving
  protected data to everyone.

A broken `AUTH__USERS` on its own only logs an error: the protected paths keep
answering `401` while the public datasets stay online.

### Responses

* `400` malformed path or tar-member parameters
* `401` credentials required or invalid
* `404` no such route, or no such object in storage
* `405` method not allowed
* `416` requested byte range not satisfiable
* `502` storage rejected the request (own credentials, bucket config)
* `503` the service is not configured
* `504` storage unreachable or too slow
* `500` unexpected failure (logged with traceback)

## Logging

Every line has one shape. The request id and the module are attached by a
`logging.Filter`, not written into the message by the code that logs, so they cannot be
forgotten and cannot drift:

```
2026-12-16 12:30:01 [INFO] [6392] [3f2a1b] file_routes: Redirecting to storage key=era5/x.nc
                             |      |          |
                             |      |          +-- module that logged
                             |      +-- request id ("-" outside a request)
                             +-- process id, to tell Sanic workers apart
```

The request id is what connects the access line, the auth denial and the storage error
for one download; without it, concurrent requests interleave into noise. It is stored in
a `ContextVar`, so a parallel request cannot see another's id.

Two conventions keep that uniform, and both are enforced by `ruff` (`G`/`LOG` rules)
rather than by review:

* `logger.info("key=%s", key)`, never `logger.info(f"key={key}")` — an f-string builds
  the message even when the level is disabled.
* no `[%s] ... request.id` prefix in message strings; the filter provides it.

stdout is always logged; that is what Docker and Kubernetes collect and rotate.
Writing to a file is opt-in with `LOGGER__LOG_TO_FILE=true` because a
`TimedRotatingFileHandler` is not safe to share between Sanic worker processes and a
log file inside a container consumes the pod's ephemeral storage.
`docker-compose.yml` enables it; Kubernetes deployments should not.

Log levels: `CRITICAL=50, ERROR=40, WARNING=30, INFO=20, DEBUG=10, NOTSET=0`.

**What is deliberately not logged**

* Requests to `/health` — probe traffic would drown the log (~8 600 lines per pod per
  day at a 10 s interval).
* Presigned URLs — they carry a valid signature, so writing them down turns the log
  into a list of working download links. The key is logged instead.
* Credentials and storage endpoints-with-keys; the start-up summary lists service
  *names* only.

**Choosing levels.** A missing object is `INFO`: clients ask for absent assets and
scanners probe paths, and paging on that hides real incidents. Storage rejecting *our*
credentials, being unreachable, or an unexpected exception is `ERROR`, each with the
status code it produced. `main.py` writes one `access METHOD PATH from IP` line per
non-probe request; Sanic's own access log stays off so there is exactly one.

## Code layout

One request, in order — the sequence is the security-relevant part:

1. `main.py` logs the access line and tags the task with the request id.
2. `file_routes.relay_request` resolves the URL path into a storage key
   (`resolve_key`), rejecting anything that escapes the bucket root.
3. The **key** decides whether authorisation is needed (`config.auth_scope_for`), and
   `auth.authenticate` checks the credentials.
4. Only then does storage come into play: presigned redirect, `HEAD` metadata, or a tar
   byte range.
5. Storage failures are mapped to statuses by `_s3_failure`, never to a bare 500.

| Module              | Responsibility                                                                   |
|---------------------|----------------------------------------------------------------------------------|
| `main.py`           | app wiring, `/health`, request tagging, global error handler                      |
| `config.py`         | `SECTION__NAME` settings, cross-setting consistency checks, fail-fast rules        |
| `file_routes.py`    | the dataset routes, key resolution, tar ranges, error mapping                      |
| `auth.py`           | HTTP Basic auth, fail closed, constant-time comparison                             |
| `s3_connector.py`   | one boto3 client per bucket; blocking, so callers wrap it in `run_blocking`        |
| `logging_config.py` | the single log format and the request-id filter                                    |

House rules, all enforced rather than requested:

* every module, class and non-trivial function has a docstring saying *why*, not just
  what — the reason a check exists is the part that gets removed by mistake;
* `ruff check .` runs `B` (bugbear), `UP`, `G` and `LOG` (logging format), `I`;
* anything blocking (boto3, stream reads) goes through `run_blocking` so the event loop
  stays free;
* routes contain one line each. Protection is configuration, so a route is never the
  place where access control lives.

Tests live in `tests/` and cover the bypass regressions, the range-validation matrix,
error mapping, configuration rules and the log format. Storage is faked at the
`S3Connector` boundary, so no test reaches the network.

## Repository files

None of these are needed to *run* the relay; they are what makes a release checkable, and
one of them is a security control.

| Path | Purpose |
|---|---|
| `requirements.txt` | runtime dependencies only — what the image installs |
| `requirements-dev.txt` | adds test/lint tooling on top; never installed into the image |
| `ruff.toml` | linter configuration (rule sets, Python version). `ruff check .` must pass before an image is published |
| `pytest.ini` | puts the repository root on `sys.path` and points at `tests/`. Needed because `pytest` and `python -m pytest` differ: only the latter adds the current directory, so CI (`pytest`) used to fail on `import main` while local runs passed |
| `.dockerignore` | keeps `.env`, `log/`, `tests/`, `.idea/` out of the image. **This is the control that stopped live S3 credentials being published inside the image** |
| `.github/dependabot.yml` | weekly PRs for pip / Actions / base-image updates. Optional — delete it to bump versions by hand |
| `.github/workflows/ghcr_build_and_publish.yml` | CI: ruff + pytest, then build and publish |
| `tests/` | 121 tests, ~1.5 s, no network. Several exist only to re-run the past auth bypass so it cannot return; the CI quality job runs them |
| `.env_example` | documented template for the environment variables; rename to `.env` to run locally |

### Dependencies

Pinned with `~=` (this version or a compatible patch). A surprise in production costs
more than a pull request, so dependabot proposes the bumps and CI reviews them by running
the suite before any image is published. `boto3` and `botocore` must be bumped together:
boto3 pins botocore to its own version.

Current pins, checked against PyPI:

| Package | Pin | Notes |
|---|---|---|
| `sanic` | `~=25.12.1` | latest |
| `sanic-routing` | `~=23.12.0` | latest |
| `boto3` / `botocore` | `~=1.45.1` | latest |
| `python-dotenv` | `~=1.2.4` | latest |

`sanic-testing` (dev only) has had no release newer than 24.6.0 and works with Sanic 25.x;
the pin says so, because a newer-looking version would not resolve.

## Running

### Docker

```bash
docker compose up -d
```

`restart: unless-stopped` keeps it up across reboots. The container runs as uid
`10001`, so when `./log` is mounted and file logging is on, make it writable:
`sudo chown -R 10001:10001 log`.

### Kubernetes

The image is published by the CI workflow to
[`ghcr.io/cesnet/dhr-download-stac-relay`](https://ghcr.io/cesnet/dhr-download-stac-relay).
Pin a release tag rather than `edge` or `latest`, and pass the configuration through a
Secret/ConfigMap:

```yaml
containers:
  - name: relay
    image: ghcr.io/cesnet/dhr-download-stac-relay:1.0.0
    ports:
      - containerPort: 8080
    env:
      - name: S3__SERVICES
        valueFrom: { secretKeyRef: { name: stac-relay, key: s3-services } }
      - name: AUTH__USERS
        valueFrom: { secretKeyRef: { name: stac-relay, key: auth-config } }
      - name: RELAY__PROTECTED_PREFIXES
        valueFrom: { configMapKeyRef: { name: stac-relay, key: protected-prefixes } }
    readinessProbe:
      httpGet: { path: /health, port: 8080 }
    livenessProbe:
      httpGet: { path: /health, port: 8080 }
```

Scale with `replicas`; one Sanic worker runs per pod by default.

### Locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest              # 121 tests, no network access needed
ruff check .
python main.py      # development server on the SANIC__* port
```

## Releases

Releases are git tags. Pushing a tag builds and publishes the image; pushes to `main`
publish only `edge`, so no merged-but-unreleased commit can move a tag a deployment
points at.

```bash
git tag -a v1.1.0 -m "..."
git push origin v1.1.0      # -> :1.1.0, :1.1, :1, :latest
```

| Trigger        | Tags published                              |
|----------------|---------------------------------------------|
| `v1.2.3` tag   | `1.2.3`, `1.2`, `1`, `latest`, `sha-<sha>`  |
| push to `main` | `edge`, `sha-<sha>`                         |
| pull request   | image is built and tested, nothing pushed   |

CI runs `ruff` and `pytest` before any image is published.
