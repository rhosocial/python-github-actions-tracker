# Deployment

## Shape one: web + mcp, external PostgreSQL

```bash
cp docker/stack.env.example docker/stack.env
mkdir -p docker/certs && cp <fullchain.pem> <privkey.pem> docker/certs/
docker compose --env-file docker/stack.env up -d
curl -k https://127.0.0.1:18080/readyz
```

`docker-compose.yml` defines one one-shot service and one service per listener:
`init` (once, runs `./docker/init.d` and exits), `rest` (`serve rest`, 8000),
`webhook` (`serve webhook`, 18080), `web` (`serve web`, 8002) and `mcp`
(`serve mcp`, 8001). Every listener starts only after `init` succeeded.

## Shape two: bundled `vistart/postgres-exts:18`

```bash
docker compose -f docker-compose.yml -f docker-compose.bundled.yml --env-file docker/stack.env up -d
```

One database volume; `down` keeps it, `down -v` deletes it.

## First boot (`init.d`)

Table structure and PATs are **operational data**, not code baked into the image. The
image ships a generic runner; the real init scripts live in `docker/init.d/`, mounted
read-only at `/docker-entrypoint-init.d` — the same mechanism as the MySQL image's
`/docker-entrypoint-initdb.d`.

| Script | Role |
|---|---|
| `docker/init.d/10-schema.sh` | prints the schema's named queries (`rhosocial-github-actions-tracker-db schema --commands`) and applies each through the backend CLI: idempotent |
| `docker/init.d/20-pat.sh` | when a PAT is configured, runs `credential pat ensure`: adds the credential or rotates it in place |

"First" is decided by database state, not the container filesystem. The runner first
calls `rhosocial-github-actions-tracker-db is-initialized`: if every `ghat_*` table exists
it skips the scripts, otherwise it runs them in filename order. Container recreation and
image upgrades never re-initialise. **Any script failing fails `init`**, and `web` and
`mcp` do not start against an uninitialised database.

`20-pat.sh` reads these from `docker/stack.env`:

```dotenv
GHAT_BOOTSTRAP_PAT=github_pat_xxx
GHAT_BOOTSTRAP_PAT_NAME=work
GHAT_BOOTSTRAP_PROBE_REPO=owner/repo
```

`credential pat ensure` is idempotent: absent credentials are added; existing ones rotate
in place, keeping their id and every repository binding (no re-subscribe). Both paths ask
GitHub to verify the token first — a bad token fails startup and is never written. With
`GHAT_BOOTSTRAP_PROBE_REPO` set, it also probes that repository's Actions write access and
records `can_write_actions`, the prerequisite for triggering CI. Required scopes are
`Actions: Read and write` and `Metadata: Read`, plus `Administration: Read and write` if
the CLI should create webhooks for you.

To keep the token out of `docker inspect`, use the file form: place the token in a
directory, mount that directory into `init`, and set `GHAT_BOOTSTRAP_PAT_FILE` — for
example `/run/secrets/github-actions-tracker-pat`. Both scripts and CLI accept
`--token-file` and `--token-stdin`, so the token never appears in process arguments.

> **Mount a directory, never a single file.** On Docker Desktop's Hyper-V backend, a
> single-file bind mount whose host path is unreachable puts the container into a state
> where it cannot be removed: `docker rm -f`, `docker compose down` and `docker start`
> all block, and only restarting the engine clears it. A directory mount has no such
> failure mode. This repo's local override mounts a directory:
>
> ```yaml
> volumes:
>   - ./docker/secrets:/run/secrets:ro      # the directory, not ./docker/secrets/github-actions-tracker-pat
> ```

### Re-running initialisation

After first boot the scripts do not run again. If you changed a script, or configured the
PAT only after the first boot, run:

```bash
docker compose run --rm -e GHAT_INITDB=force init
```

You can also drop your own `*.sh` scripts into `docker/init.d/`; they run in filename
order and any failure stops the sequence. They are deployment data and are not packed
into the image.

Manual mode (without init.d):

```bash
docker compose exec web rhosocial-github-actions-tracker credential pat add \
  --name work --token <PAT> --probe-repo owner/repo
docker compose exec web rhosocial-github-actions-tracker credential pat list
docker compose exec web rhosocial-github-actions-tracker credential pat show --name work --probe-repo owner/repo
```

Startup order is guaranteed by `depends_on`; the database does not have to sit
next to the application.

## Four decisions before you deploy

The skill `ops-deploy-image` walks through these one question at a time and runs a script
for each; the short version is here.

### 1. Where PostgreSQL comes from

Two shapes, and the second is where the extension question gets answered:

- **Self-hosted**, an image that already exists on Docker Hub:
  `vistart/postgres-exts:18` (build recipes:
  <https://github.com/vistart/Dockerfiles/tree/postgres>). **Mainland China users**
  should use the Alibaba Cloud mirror instead:
  `registry.cn-shanghai.aliyuncs.com/vistart_public/postgres-exts:18` — the same
  image under the same digest. Pair it with `docker-compose.bundled.yml`, which
  reads `${GHAT_DB_IMAGE:-vistart/postgres-exts:18}`, so swapping registries is
  one line in `stack.env` rather than an edit to the compose file.
- **Yours or a cloud provider's** — a server you run, or Supabase and friends. Both work;
  what differs is whether `pg_trgm` is available to you. The log tables' trigram index
  needs it, and most managed services have it, but only a check proves it.

Either way, the service asks PostgreSQL 16 or newer, `pg_trgm`, and `plpgsql`. A managed
instance that will not let you `CREATE DATABASE` is fine: create the database by hand and
the schema still arrives on first boot.

### 2. Is the database connection over a public network?

`RHOSOCIAL_GHAT_DB_SSLMODE=prefer` (the default) encrypts when the server offers it and does
not prove the server is who it claims. That is fine on a private link. Across the internet
— any managed database, anything in another datacentre — use `verify-full` with the CA
bundle and a host that is a *name* the certificate is issued for. An IP address cannot be
verified this way; say so honestly rather than shipping a configuration that looks
verified and is not.

Three things measured against a real managed instance, worth knowing before you try:

- **A provider's pooler often uses its own CA.** Supabase's pooler presents a certificate
  from `Supabase Intermediate 2021 CA`, so `verify-full` with a public trust store —
  including the machine's own — cannot verify it. The choices are the provider's CA bundle
  (`verify-full` + `sslrootcert`) or `require` (encrypted, server unauthenticated), and the
  second is what `prefer` degrades into anyway.
- **On Windows, libpq's `verify-full` without a CA file looks for
  `~/postgresql/root.crt`** and fails on a file nobody created. `sslrootcert=system` is
  the fix if you want the OS store.
- **A pooler terminates TLS.** The server can report `pg_stat_ssl.ssl = false` while the
  session is encrypted: the pooler handled TLS on the client side and reconnected to the
  database in the clear. `verify-full` is then verifying *the pooler's* certificate, which
  is the honest boundary of what the setting proves.

### 3. The webhook listener's certificate, and the token that will use it

GitHub's webhook settings require an **HTTPS** callback URL. It can be switched to HTTP in
the repository's settings, and doing so sends every delivery — secret header included —
in the clear, so: mount a certificate for the public name and keep HTTPS on. The service
checks the pair before it binds it and **warns without blocking** (see below); a
self-signed pair is acceptable for a listener only GitHub can reach, and not acceptable if
a human will open the URL in a browser.

The GitHub **fine-grained PAT is the operator's to create**; nothing here can mint one.
Create at <https://github.com/settings/personal-access-tokens/new> (fine-grained), and see
<https://github.com/settings/tokens?type=beta> for tokens you already own. Per tracked
repository, select:

| Permission | Why |
|---|---|
| Actions: Read | runs, jobs, logs |
| Actions: Write | trigger, re-run, cancel |
| Contents: Read | resolving a ref's head when `commit_sha` is not passed |
| Administration: Read and write, repository hooks | needed to create or update the webhook from `repo subscribe`, `webhook_register` or `webhook reconcile` |
| Metadata: Read | automatic and required |

The webhook secret is per repository and **not** an environment variable. On a successful
`repo subscribe`, the service generates or keeps that secret and creates or updates the GitHub hook
with it and `GHAT_WEBHOOK_URL` in the same command (`--no-hook` opts out). CLI, REST and the
agentplane action take the same path. If GitHub refuses the hook because the credential lacks
Administration write, the secret stays pending and is printed once; the operator pastes it into
GitHub. That is a refusal, not an automatic repair.

Actions write is measured **per repository**. `ci_status.trigger_scope` reports `trigger_allowed`
one repository at a time; unknown is treated as false and says so. `add_pat` probes the first
repository the user registered, and `credential pat refresh --probe-repo owner/repo` records an
answer for another. A failed probe does not remove the credential.

Inject it from a file (`GHAT_BOOTSTRAP_PAT_FILE`, mounted read-only) so the token
never reaches `docker inspect` or a process list, then verify it with the skill's
`check_pat.py`: reads are observed, Actions *write* stays unproven — proving it means
spending CI minutes, and a check that reports success without evidence is worse
than an honest gap.

### 4. Who can reach the MCP listener

- **Every deployment authenticates.** `local` mode requires
  `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET`; a browser signs in through
  `rhosocial.user.identity.web.LocalLoginSurface` on the web listener, and MCP/REST callers present
  an opaque local token. `agentplane` mode accepts the console JWT instead, verified locally against
  the issuer's cached JWKS, and reads the parent-domain `RHOSOCIAL_ACCESS` cookie. The two modes are
  mutually exclusive and fixed at assembly; there is no open endpoint and no anonymous fallback in
  either mode. Identity is never an input, and the app shares no identity tables with the issuer.
- **Public, or shared inside an organisation**: put TLS in front of port 8001
  the same way the webhook listener has it. A caller that can reach the MCP endpoint
  can call `trigger_workflow` and spend **your** CI minutes, so the credential is not
  optional.

## Automation boundary

**The tracker owns (automatic):**

- On `repo subscribe`, the repository's webhook secret plus the GitHub hook created or updated with
  that secret and `GHAT_WEBHOOK_URL` (`--no-hook` opts out). A GitHub refusal leaves the secret
  pending and shows it once.
- The passive `fresh` / `pinged` / `failed` check on `trigger_workflow` and `rerun_run`, and the
  explicit MCP actions `webhook_register` / `webhook_unregister`.
- Credential probing, per-repository capability recording, and delegated-link lifecycle.
- `webhook reconcile` / `webhook ping-all` when an operator runs them — one-shot commands, not a
  watchdog or scheduled task.

**The operator owns (the tracker does not do it):**

- The public domain, DNS records, TLS certificates, router/firewall configuration, and gateway
  port forwarding / UPnP / NAT. The tracker never talks to a gateway and never creates a DNS
  record, certificate or port mapping.
- GitHub delivers webhook events over IPv4, so the webhook path needs a DNS `A` record for a public
  IPv4 address and a public IPv4 port route. `AAAA` may serve IPv6 clients generally, but it is not
  the GitHub webhook path.
- `GHAT_WEBHOOK_URL` must already be the reachable URL, including the real mapped port. If it is
  not, `webhook_register` still writes the GitHub hook, but it cannot make the network reachable:
  the passive check reports `failed` until the operator fixes DNS/NAT/UPnP/firewall.

## TLS

TLS material lives outside the image: mount a directory at `/certs` and point
`RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE` / `_KEYFILE` at the two files inside it. GitHub
requires an HTTPS callback for webhooks.

Each listener terminates TLS on its own name, so a deployment that gives REST
and MCP hostnames of their own can encrypt them too — they carry a credential and
one of them can trigger CI, which plain HTTP does not suit. The three pairs are
`RHOSOCIAL_GHAT_WEBHOOK_SSL_*`, `RHOSOCIAL_GHAT_REST_SSL_*` and `RHOSOCIAL_GHAT_MCP_SSL_*`; the certificate
file is the same one in all three slots in the common case, because a
multi-name certificate covers every hostname the deployment publishes.

Give `certfile` the **full chain** (leaf first, then intermediates): a client
should not have to fetch the middle itself.

### A public MCP hostname is allowlisted by name

`GHAT_RESOURCE_URL` is the URL this MCP server is published as. It feeds two
things: the allowlist the SDK enforces on `Host` and `Origin` (a DNS-rebinding
guard, and loopback-only until someone fills it), and the OAuth `resource`
identifier when a verifier is configured. Without it, a public MCP deployment
answers **`421 Invalid Host header`** on every request while `/readyz` stays
green — a failure that logs on neither side. `RHOSOCIAL_GHAT_MCP_ALLOWED_HOSTS` and
`RHOSOCIAL_GHAT_MCP_ALLOWED_ORIGINS` override the derivation for reverse proxies and
multi-entry deployments.

### GitHub delivers webhooks over IPv4

GitHub's webhook deliveries are IPv4-only. The webhook name therefore needs a DNS
`A` record pointing at a public IPv4 address, and the deployment needs a public
IPv4 route to the webhook port. An `AAAA` record may serve IPv6 clients in
general, but it is **not** the GitHub webhook path; do not plan the hook around
it. The webhook container keeps a dual-stack listener, so the same port answers
both families; the route GitHub uses is still IPv4.

This decides the DNS and the router, not the code. A pure-AAAA webhook hostname
is a hook that cannot be delivered to, and a hook that cannot be delivered to
looks like a broken service. The public URL must carry the actual mapped port,
because the receiver listens on the port the operator published, not necessarily
on 443.

### The certificate is checked before a boot binds it

`cert` (and every startup) reads the pair and reports what it found. All
of it is **advisory**: nothing here stops a boot, because a check that can is
worth less than the reason it would have given.

| code | what it means | what to do |
|---|---|---|
| `cert_unreadable` | the file is missing, empty, or unreadable | uvicorn will fail to bind; fix the path first |
| `cert_not_a_certificate` | neither PEM nor DER — often a key or a CSR in that slot | point at the certificate |
| `key_unreadable` / `key_not_a_key` | the key file is absent or unparseable; an *encrypted* key says so by name | decrypt it as part of the deployment |
| `key_mismatch` | the key and the certificate carry different public keys | the commonest accident: a renewed certificate with the old key |
| `cert_expired` / `cert_not_yet_valid` | outside the validity window (`not_yet_valid` names the clock) | renew, or check the machine's time |
| `cert_expiring` | within `RHOSOCIAL_GHAT_WEBHOOK_SSL_EXPIRY_WARN_DAYS` (default 30) | renew on your schedule |
| `cert_hostname_mismatch` | the names the certificate covers do not include the configured host | issue for the host, or set `RHOSOCIAL_GHAT_WEBHOOK_SSL_HOSTNAME` |
| `cert_chain_unverified` | no path to a trusted root — the wording separates self-signed from a missing intermediate | serve the full chain. The check builds it out of the intermediates in the file, so a chain ending in a *cross-signed* root verifies against the parent the machine already trusts; setting `RHOSOCIAL_GHAT_WEBHOOK_SSL_CAFILE` is the workaround for a deployment that cannot wait for that, at the cost of trusting the served root as its own anchor |
| `cert_revoked` / `cert_revocation_unknown` | a responder said revoked / could not be reached | reissue; `unknown` never blocks |
| `cert_weak_algorithm` | RSA under 2048, ECC under 256, or a SHA-1 signature | renew; this one is a note, not a warning |

Hostname checking needs a hostname: `RHOSOCIAL_GHAT_WEBHOOK_SSL_HOSTNAME` first, then
the host in `RHOSOCIAL_GHAT_PUBLIC_URL`, then `RHOSOCIAL_GHAT_WEBHOOK_URL`. With none
of the three, the check is skipped rather than guessing one.

Revocation is off by default — it is the only check that touches the network
from the startup path. `RHOSOCIAL_GHAT_WEBHOOK_SSL_CRLFILE` reads a local list;
`RHOSOCIAL_GHAT_WEBHOOK_SSL_CHECK_OCSP=1` asks the certificate's responder with a
3-second bound and soft-fails.

```bash
rhosocial-github-actions-tracker cert             # human-readable
rhosocial-github-actions-tracker cert --json      # for a rotation script
```

The exit code is `0` when nothing was found and `2` when something was — which
is what a cron job or an on-call rotation branches on, and says nothing about
the service.

## Metrics

`GET /metrics` on the REST listener answers with the Prometheus text format:
counters only, counted on the request path, and no database read.

The families, and what each answers: how many webhook deliveries arrived and
were stored, how many run rows were written, every outbound GitHub call by
operation and status code, every tool call by tool and outcome, and how long
each took. A wildcard path (`/runs/{id}`) is a label shape, not a repository
name, so the series stay aggregatable.

Three facts about the shape:

* **process-local, summed by the scraper.** Counters restart at zero on every
  boot, which is what makes them free to increment; `rate()` handles it, and
  `sum()` across instances is the deployment-wide view.
* **no gauges here.** A gauge describes shared state, and the shared state is the
  database: `ci_status.storage` (size, rows, partitions) and `ci_status.health`
  (pool) read it for whoever asks. A scrape should not pay for a read.
* **probes and `/metrics` itself are not counted.** Counting the scraper would
  turn monitoring into load, and counting a probe would read as traffic.

```yaml
scrape_configs:
  - job_name: github-actions-tracker
    static_configs:
      - targets: ["tracker-web:8000"]
```

The service keeps to its own schema. `RHOSOCIAL_GHAT_DB_SCHEMA` (default `ghat`) is applied as a libpq startup option,
`-c search_path=<schema>,public`, so every query, DDL statement and partition plan resolves there without
naming it; `public` stays second so extension objects remain reachable. `db init` creates the schema when it is
not `public`. A database that still keeps its tables in `public` sets `RHOSOCIAL_GHAT_DB_SCHEMA=public`.
