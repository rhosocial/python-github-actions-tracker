# Installation

## Two installations: fresh and legacy

“Fresh” and “legacy” describe **the database**, not the package.

The database schema has not stabilized yet, and the tables may still be replaced wholesale.
A legacy installation is therefore appropriate only for a deployment that can manage its own schema;
when the data can be discarded, a fresh installation is preferable, because it keeps later schema
rebuilds free of the old table shapes.

| Type | Database state | Order |
|---|---|---|
| **Fresh installation** | The service is using this database for the first time | initialize the database first, then start the service |
| **Legacy installation** | The database exists, and you manage its schema and credentials yourself | do not initialize; start the service directly |

The distinction is simple: if the `ghat_*` tables do not exist, install fresh; if they already exist
and the data must be preserved, install as a legacy installation.

---

## Fresh installation

### Step 1: initialize the database

A fresh installation must have the database before the service starts. The initialization creates
the `ghat_*` tables and does not clear existing data.

Native:

```bash
# creates the database too when the user may; add --no-create-database for managed services
rhosocial-github-actions-tracker-db init
```

Container:

```bash
docker compose --env-file docker/stack.env up -d      # init runs first; web and mcp start after it succeeds
# or as a one-shot init container
docker compose run --rm -e GHAT_INITDB=auto init
```

Single container: mount the `init.d` directory, or the first boot fails explicitly:

```bash
docker run -d --name tracker-web --restart unless-stopped \
  -v "$PWD/docker/init.d:/docker-entrypoint-init.d:ro" \
  -v /path/to/certs:/certs:ro \
  -e RHOSOCIAL_GHAT_DB_HOST=<db-host> -e RHOSOCIAL_GHAT_DB_PORT=5432 \
  -e RHOSOCIAL_GHAT_DB_USER=<user> -e RHOSOCIAL_GHAT_DB_PASSWORD=<password> \
  -e RHOSOCIAL_GHAT_DB_NAME=github_actions_tracker \
  -e RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET=<session-secret> \
  -e GHAT_BOOTSTRAP_PAT=<fine-grained-pat> \
  -e RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE=/certs/fullchain.pem \
  -e RHOSOCIAL_GHAT_WEBHOOK_SSL_KEYFILE=/certs/privkey.pem \
  registry.cn-shanghai.aliyuncs.com/vistart_public/github-actions-tracker:latest   # domestic China
  # docker.io/vistart/github-actions-tracker:latest                               # everywhere else
```

`GHAT_INITDB` accepts three values: `auto` runs when the tables are absent, `force` always runs, and
`skip` never runs. `GHAT_LEGACY=1` is equivalent to `GHAT_INITDB=skip`.

### Step 2: register the credential

A native install registers the credential explicitly, which is the same step `20-pat.sh` performs
inside the container:

```bash
rhosocial-github-actions-tracker credential pat ensure \
  --name work --token-file /path/to/github-actions-tracker-pat --probe-repo owner/repo
```

A container install puts the PAT into `docker/stack.env`, and `20-pat.sh` reads it at initialization:

```dotenv
GHAT_BOOTSTRAP_PAT=github_pat_xxx
GHAT_BOOTSTRAP_PAT_NAME=work
GHAT_BOOTSTRAP_PROBE_REPO=owner/repo
```

To keep the token out of `docker inspect`, place it in a directory and mount that directory into
the `init` container:

```yaml
volumes:
  - ./docker/secrets:/run/secrets:ro
```

```dotenv
GHAT_BOOTSTRAP_PAT_FILE=/run/secrets/github-actions-tracker-pat
```

### Step 3: start the service

**Native:**

```bash
pip install rhosocial-github-actions-tracker                # if the package is not installed yet
rhosocial-github-actions-tracker serve all                  # rest 8000, web 8002, mcp 8001, webhook 18080
rhosocial-github-actions-tracker serve mcp                  # MCP only :8001
```

**Compose**, after initialization:

```bash
cp docker/stack.env.example docker/stack.env   # database, session secret, webhook secret, PAT
mkdir -p docker/certs && cp <fullchain.pem> <privkey.pem> docker/certs/
docker compose --env-file docker/stack.env up -d
curl -k https://127.0.0.1:18080/readyz        # {"status":"ready",...}
```

#### Preparing a native environment

Docker is not required. The native install is the same service with the same behavior; the differences
are who triggers the first initialization, and who supervises the long-running processes.

Everything in the compose `environment:` block comes from `RHOSOCIAL_GHAT_*` environment variables, read by
both entry points: the database coordinates, the session secret, the webhook callback address, the TLS paths
and the PAT name. There is no config file, no init directory and no data volume. `docker/stack.env.example`
is still a ready-made checklist.

| In the container | Natively |
|---|---|
| `init` runs once, then `web` and `mcp` start | run `db init`, then start both processes |
| `restart: unless-stopped` brings the containers back | supervise the two `serve` processes |

Check the environment first:

```bash
python .claude/skills/ops-deploy-image/scripts/check_native_env.py
```

Exit `0` is ready, `2` is usable with findings, `1` cannot run. The script reports the interpreter
version 3.10+, whether both commands are installed, whether psycopg 3 is importable, and the Windows
event-loop caveat.

**Windows**: psycopg's async mode needs `asyncio.SelectorEventLoop`, and the CLI installs it for its
own processes. Anything else driving the controllers (a custom runner, an IDE test harness) must do
the same:

```python
import asyncio, selectors
asyncio.set_event_loop(asyncio.SelectorEventLoop(selectors.SelectSelector()))
```

#### Running as a service

The two processes are independent and can be supervised separately:

```ini
# /etc/systemd/system/tracker-web.service
[Unit]
Description=github-actions-tracker — REST and webhook
After=network-online.target

[Service]
EnvironmentFile=/etc/github-actions-tracker/env
ExecStart=/opt/github-actions-tracker/venv/bin/rhosocial-github-actions-tracker serve all
Restart=unless-stopped

[Install]
WantedBy=multi-user.target
```

Use the same unit with `ExecStart=... serve mcp` for the MCP listener. `EnvironmentFile` is where the
`RHOSOCIAL_GHAT_*` values live, the native equivalent of `docker/stack.env`, and it belongs in the same
“not committed” category.

---

## Legacy installation

An installation that already manages its own schema and credentials must not initialize:

```dotenv
GHAT_INITDB=skip
```

`init` runs no scripts, and `web` / `mcp` neither create tables nor touch PATs.

A legacy installation therefore does these steps by hand:

```bash
# tables only; idempotent, and creates the database when it is missing
docker compose run --rm web rhosocial-github-actions-tracker-db init

# register the credential
docker compose exec web rhosocial-github-actions-tracker credential pat ensure \
  --name work --token <PAT> --probe-repo owner/repo
```

Initialization and these three deletion commands are different things: `db init` only performs
`CREATE DATABASE` when the database is missing and `CREATE TABLE IF NOT EXISTS`; the commands below
delete data and are unrelated to “first initialization”.

| Command | Effect |
|---|---|
| `rhosocial-github-actions-tracker-db reset --yes` | drop and rebuild every `ghat_*` table; credential rows go with them; the database remains |
| `rhosocial-github-actions-tracker-db drop --yes` | drop the whole database (refuses `--maintenance-db`) |
| `docker compose ... down -v` | in the bundled shape, deletes the data volume, which is dropping the database |

---

## The image

```text
registry.cn-shanghai.aliyuncs.com/vistart_public/github-actions-tracker:latest   # mainland China
docker.io/vistart/github-actions-tracker:latest                                  # everywhere else
```

One tag, `latest`: what main last published. Which build *that* was is answered from inside the
container by `build.revision` (`/readyz`, `ci_status`), stamped at build time. Pinning a deployment
still works — point `GHAT_IMAGE` at a registry address, then confirm with `build.revision`.

A dispatch at a commit is a deliberate re-publish — that is how a rollback works
(`gh workflow run images.yml --ref <older-sha>`). A run on a branch or a tag only builds: feature code
must not become what production pulls.

- Multi-arch: `linux/amd64`, `linux/arm64`.
- The image contains only the Python runtime, the service code and an entrypoint; **no database, no
  certificates, and no proxy / pip-mirror configuration**.
- The proxy is a **runtime** choice: users outside mainland China do not need it. A mainland user
  injects it in its own compose file or environment; see
  [runtime proxy](operations.md#runtime-proxy-mainland-china-only).
- Build it yourself: `docker buildx bake --load` for the current architecture,
  `docker buildx bake github-actions-tracker-all --push` for every platform.

### ARM64, including ARM-based NAS

The image is a real `linux/arm64` build, not an emulated one — the same manifest, two architectures, so
`docker pull` picks whichever the host is and nothing is translated at runtime. That makes a 64-bit ARM
NAS with a container manager a viable host: it is a small server that is already on, and CI status is
exactly the kind of thing you want answered from it.

Check the machine before planning around it:

```bash
uname -m                                    # aarch64 → the arm64 image
docker version --format '{{.Server.Arch}}'
docker pull docker.io/vistart/github-actions-tracker:latest       # resolves to the host's arch
docker image inspect docker.io/vistart/github-actions-tracker:latest --format '{{.Architecture}}'
```

Both of these families have provided container management on their 64-bit ARM models — **as examples,
not a compatibility list**: Synology's Container Manager on DSM 7.2 (DS223, DS423 and other `aarch64`
models; the low-end `j` series often ships without container support) and QNAP's Container Station on
QTS 5 (TS-233, TS-433 and other Cortex-A55 models). Model support moves with firmware, so the vendor's
own app centre is the authority: if it offers a container manager and `uname -m` says `aarch64`, this
image runs.

Two practical notes for a NAS:

- **Memory is the constraint, not CPU.** The service is two `serve` processes plus PostgreSQL; 2 GB is
  the comfortable floor for both in one box. If the NAS is the database host too, either give PostgreSQL
  a small `shared_buffers` or point `RHOSOCIAL_GHAT_DB_*` at a database somewhere else — the service does not care
  where the database is.
- **Do not put the log volume on a spinning disk you also use for backups.** The log tables are the
  biggest thing this service writes, and `db partitions --drop-before` is cheap only when the filesystem
  lets a table drop be a metadata operation.

## Ports and deployment shapes

| Port | Process | Meaning |
|---|---|---|
| 8000 | `serve all` / `serve rest` | REST API, plain HTTP, container-only by default |
| 8002 | `serve all` / `serve web` | browser pages: sign-in, task pages, task inbox, self-service management, capture console |
| 8001 | `serve all` / `serve mcp` | MCP Streamable HTTP, plain HTTP |
| 18080 | `serve all` / `serve webhook` | GitHub webhook receiver; can terminate TLS |

`serve all` runs every listener in one process; each may also run alone.

`docker-compose.yml` splits the service into one one-shot container and one container per listener:

- `init`: runs `./docker/init.d` on first boot (database, tables, PAT), then exits; every listener
  waits for it to succeed.
- `rest`: `serve rest`, 8000, published on loopback.
- `webhook`: `serve webhook`, 18080, published on all interfaces because GitHub calls it, and it
  consumes the log-capture queue by default.
- `web`: `serve web`, 8002, published on loopback.
- `mcp`: `serve mcp`, 8001, published on loopback.

All four long-running containers use the same image and differ only in `command`. You can also start
one container directly with `docker run`, but you must mount the init.d directory; otherwise the first
boot fails explicitly instead of continuing uninitialized.

When several containers share one database, only one of them should initialize; the rest set
`GHAT_INITDB=skip`.

## Environment variables

`RHOSOCIAL_GHAT_PUBLIC_URL` is the external address used for the absolute action URLs MCP returns, and the
default prefix for the webhook callback URL.

| Variable | Default | Meaning |
|---|---|---|
| `RHOSOCIAL_GHAT_DB_HOST/PORT` | `localhost:5432` (`postgres:5432` in compose) | PostgreSQL coordinates |
| `RHOSOCIAL_GHAT_DB_USER/PASSWORD/NAME` | `root` / `password` / `test_db` | database account and name |
| `RHOSOCIAL_GHAT_DB_SSLMODE` | `prefer` | libpq sslmode |
| `RHOSOCIAL_GHAT_DB_SCHEMA` | `ghat` | the PostgreSQL schema this service owns; selected once at connect time as the session's `search_path` (`<schema>,public`) |
| `RHOSOCIAL_GHAT_POOL_MIN/MAX` | `1` / `10` | pool scoped per database operation; long waits hold none; see [the pool](operations.md#connections-and-webhook-capture) |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET` | empty | **required in `local` mode**: the HMAC secret of the signed browser session. A local deployment without it is refused at startup |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_COOKIE` | `GHAT_SESSION` | the host-only session cookie this process writes and reads |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECURE` | `true` | the session cookie's `Secure` flag; `false` only for plain-HTTP loopback development |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_MAX_AGE` | `28800` | lifetime of one signed session, in seconds |
| `RHOSOCIAL_GHAT_LOCAL_CSRF_COOKIE` | `GHAT_CSRF` | the double-submit cookie of the login form |
| `RHOSOCIAL_GHAT_REST_HOST/PORT` | `0.0.0.0:8000` | REST listener |
| `RHOSOCIAL_GHAT_MCP_HOST/PORT` | `0.0.0.0:8001` | MCP listener |
| `RHOSOCIAL_GHAT_WEBHOOK_HOST/PORT` | `0.0.0.0:18080` | webhook listener |
| *(webhook secret)* | — | **Not an environment variable.** Each repository stores its own secret in `ghat_repo_webhook_secrets`; `repo subscribe` generates one when absent (or takes `--webhook-secret-file`) and pushes it to the hook; `webhook rotate-secret --name owner/repo` is the explicit rotation path. A repository without one is refused with `secret_not_configured` |
| `RHOSOCIAL_GHAT_WEBHOOK_URL` | empty | **the full public webhook URL, including the mapped port**; read once at startup. An empty value makes hook registration fail. DNS `A`, the IPv4 route/port mapping and TLS are the operator's; the service never creates them |
| `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS` | 21600 | a trigger pings the channel only when no delivery arrived within this many seconds; no background timer |
| `RHOSOCIAL_GHAT_PUBLIC_URL` | empty | the deployment's absolute URL: prefix for action URLs, default basis of the MCP resource, certificate hostname source |
| `RHOSOCIAL_GHAT_REST_PUBLIC_URL` | empty | canonical origin of the REST/web surface when it has its own hostname; the add-a-repository hint uses it, falling back to `RHOSOCIAL_GHAT_PUBLIC_URL` |
| `RHOSOCIAL_GHAT_IDENTITY_SYSTEM` | inferred | `agentplane` (JWTs from the central issuer, verified locally) / `local` (the standalone identity: browser login, signed session, opaque local tokens). Unset: an issuer means `agentplane`, anything else `local` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` | empty | the authorization server whose tokens are verified locally; required for `agentplane` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` | `ghat` | the `aud` a token must carry |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_JWKS_URI` | issuer + `/protocol/openid-connect/certs` | where the issuer publishes its signing keys |
| `RHOSOCIAL_GHAT_IDENTITY_RESOURCE` | `<RHOSOCIAL_GHAT_PUBLIC_URL>/mcp` | this surface's RFC 8707 resource identifier; also the basis of the MCP Host/Origin allowlist |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE/KEYFILE` | empty | webhook fullchain and key paths; empty means plain HTTP |
| `RHOSOCIAL_GHAT_DEFAULT_EVENTS` | `workflow_run,workflow_job` | subscribed webhook events |
| `RHOSOCIAL_GHAT_WAIT_MAX_SECONDS` | `300` | ceiling for one `wait_for_run` or `wait_for_job` call (`timeout_seconds` defaults to 45 seconds); reported `p50`/`p90` and `suggested_timeout_seconds` follow it. A `task_wait` timeout is capped by it too |
| `RHOSOCIAL_GHAT_TASK_WEB_URL` | empty | where a browser reaches the task pages, e.g. `https://tracker.example.com`; task URLs are built on it. Empty means the task tools are not offered — a page nobody can open is worse than no task |
| `RHOSOCIAL_GHAT_TASK_TTL_SECONDS` | `900` | how long a task stays actionable; a pending task past it reads `expired` |
| `RHOSOCIAL_GHAT_LOG_CAPTURE` | `1` | whether to capture step logs; `0/false/no/off` reads the merged job text instead |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_WINDOW_MINUTES` | `60` | how long after completion a capture is still attempted. The value is **measured**, not promised by GitHub; a larger value only retrieves more |
| `RHOSOCIAL_GHAT_LOG_LEVEL` | `INFO` | log level; logs go to stdout/stderr |

Every application variable is `<BRAND>_GHAT_<FIELD>` (`<BRAND>` from `APP_BRAND`,
default `RHOSOCIAL`). The container-orchestration variables (`GHAT_INITDB`,
`GHAT_LEGACY`, `GHAT_BOOTSTRAP_*`) are not app settings and keep their spelling.

> **Credentials never reach the logs**: redaction is the ORM's job. SQL parameter lines are
> written only at `DEBUG` (invisible at `INFO`), and unnamed positional parameters render as
> `<N params: types>` rather than their values. So at the production default of `INFO`, PATs
> and webhook secrets do not appear in logs. Raising the level to `DEBUG` does print parameter
> values — that is a deliberate diagnostic switch, not a production default. Each write's SQL
> line carries the model, table and operation, so it is clear which row was written.
| `GHAT_INITDB` | `auto` | whether first boot runs the init.d scripts: `auto` (when tables are missing) / `force` / `skip` |
| `GHAT_INITDB_DIR` | `/docker-entrypoint-init.d` | init.d directory; compose read-only mounts `./docker/init.d` |
| `GHAT_LEGACY` | `0` | `1` equals `GHAT_INITDB=skip` (legacy deployment) |
| `GHAT_BOOTSTRAP_PAT` | empty | fine-grained PAT injected on first boot, read by `20-pat.sh` |
| `GHAT_BOOTSTRAP_PAT_FILE` | empty | read the PAT from a file, so it stays out of `docker inspect` |
| `GHAT_BOOTSTRAP_PAT_NAME` | `default` | credential alias, shown as `pat/<name>` in the CLI |
| `GHAT_BOOTSTRAP_PROBE_REPO` | empty | `owner/repo` used to verify Actions write access |
| `GHAT_IMAGE` | published image | the image compose uses; set to `github-actions-tracker:local` for a local build |
| `GHAT_WEBHOOK_PORT_HOST` | `18080` | host-published webhook port (18080 in the container) |
| `GHAT_MCP_PORT_HOST` | `8001` | host-published MCP port (8001 in the container) |
| `RHOSOCIAL_GHAT_DIRECTORY_SYNC_TOKEN` | empty | shared secret for user-app to POST `/internal/users/status`; empty disables the endpoint |
| `RHOSOCIAL_GHAT_LOGIN_URL` | empty | user-app entry point for an anonymous browser, e.g. `http://<host>:8081/auth/continue`. The tracker appends `next=<url>`; empty keeps anonymous pages anonymous |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_HOSTS` | empty | extra allowed `Host` values, comma-separated, `example.com:*` for a wildcard port. Defaults to the derived resource host plus loopback |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_ORIGINS` | empty | extra allowed `Origin` values. Defaults to the derived resource origin; checked only when a request carries `Origin` |

## Credential shape

REST and MCP accept an **opaque local token** when the identity block selects
`local`, or a **Keycloak-issued JWT** when it selects `agentplane`. A local
deployment installs the standalone identity (`pip install ".[local-identity]"`,
or `rhosocial-user` from its source tree until it is published) and issues tokens
with `rar-user token issue --user <id> --scope ...`. Only its SHA-256 digest is
stored, and every check re-reads the row and the account, so revoking it or
disabling the profile refuses it immediately. The issuing CLI must point at this
deployment's database and schema (the same coordinates as `RHOSOCIAL_GHAT_DB_*`),
because the row it writes is the one this service reads. The local web listener serves its
own login form and writes a host-only signed session cookie; in `agentplane`
mode the web listener reads the user-app's `RHOSOCIAL_ACCESS` cookie and verifies
it locally against the realm's JWKS with the same issuer, audience and key URL.
A signed-in local user holds this deployment's whole scope vocabulary: a
single-user installation has one role. `local` publishes no RFC 9728 document
(`/.well-known/oauth-protected-resource` answers `404`, because there is no
external issuer), and keeps its identity rows in the application's schema. The
`agentplane` mode keeps no identity-store user or role table in the app:
`ghat_users` is only the opaque owner mapping, and publishes metadata that points
at Keycloak. In both modes identity is never an input: the domain owner key is
the opaque `(issuer, kind, subject)`.

A credential's Actions write is measured per repository. `add_pat` probes the
first repository the user registered; `credential pat refresh --name … --probe-repo
owner/repo` records another answer, and `ci_status.trigger_scope` reports
`trigger_allowed` one repository at a time. A failed probe leaves the credential
in place and the capability unknown.

The capture console admits a principal with the `ghat.admin:admin` scope or the
Keycloak realm role `service-admin`. Assign that role to operators in Keycloak;
user-app's local RBAC is authoritative inside user-app, not in this service.
A local deployment's signed-in user already carries `ghat.admin:admin`.

## TLS certificate directory

The image **ships no certificates**; the convention is to mount a directory at `/certs`:

```bash
mkdir -p docker/certs
cp <certificate directory>/fullchain.pem docker/certs/
cp <certificate directory>/privkey.pem  docker/certs/
```

Then point the environment at the in-container paths:

```dotenv
RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE=/certs/fullchain.pem
RHOSOCIAL_GHAT_WEBHOOK_SSL_KEYFILE=/certs/privkey.pem
```

`docker-compose.yml` already mounts `./docker/certs` read-only at `/certs`. After renewal, replace the
host files and restart `web` (`docker compose restart web`). If TLS terminates at a front proxy, set
these two variables to an explicit **empty string**, and `web` serves plain HTTP.
