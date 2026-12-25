# Operations

## Probes

| Path | Question | Check | On failure |
|---|---|---|---|
| `/livez` | is the process alive | none (zero I/O) | restart the container |
| `/readyz` | can this instance serve | one database round trip | drain it, do not restart |
| `/health`, `/healthz` | aliases of `/readyz` | same | same |

Both carry the build stamp (`build.revision`, `build.number`, `built_at`), which is
the one thing that answers "is the deployment the commit I pushed?" — `version`
is a source constant and cannot tell two images apart. A `null` build means the
image was not stamped (locally built), not that it is old.

`checks.auth_cache` matters **only on the webhook surface**: if the signing-secret
snapshot was never loaded, webhook readiness is 503 (it cannot verify any delivery).
A stale but loaded snapshot is still ready — old secrets still verify — with
`stale: true` in the body. REST / MCP only report the snapshot's status; they use
a bearer credential and do not go not-ready over it. An empty delivery ledger or a
missing ambient PAT are likewise not not-ready: the first just means no delivery
has arrived, the second is the normal per-repository binding mode.

## Connections and webhook capture

Connections are borrowed per database operation, not per request: each controller
method wraps its SQL in `async with self.connection()` and returns the permit on
exit. `RHOSOCIAL_GHAT_POOL_MAX` (default 10) only has to cover concurrent SQL, not concurrent
requests. Waiting on GitHub, log downloads, retry sleeps and idle MCP sessions hold
no connection at all. Check `ci_status.health.pool` before enlarging the pool.

Webhook-triggered log capture is a persistent queue, not an in-process executor:
a delivery only inserts a row (`ghat_capture_jobs`) and answers GitHub. A worker
in any process with `RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED=1` claims rows under a lease
(`SKIP LOCKED`, so two processes never download the same target), heartbeats while
it works, and retries with backoff up to `RHOSOCIAL_GHAT_CAPTURE_MAX_ATTEMPTS` before the
row is `dropped`. `RHOSOCIAL_GHAT_CAPTURE_WORKERS` bounds the loops per process;
`RHOSOCIAL_GHAT_CAPTURE_RETENTION_DAYS` (default 7) bounds how long finished rows stay.
`ci_status.health.capture` and `capture_status` report per-state counts, the
oldest pending wait, expired leases and terminal reasons; `GET /api/v1/capture/queue`
pages the rows and the admin page can re-queue or drop one. A restart resumes:
the lease expires and another worker reclaims the row.

## Stop, restart, upgrade

| Action | Containers | init runs again | Data |
|---|---|---|---|
| `stop` / `start` | kept | yes, skips when tables exist | unchanged |
| `restart web` | kept | no (`INITDB=skip`) | unchanged |
| `down` → `up -d` | recreated | yes, skips | unchanged (bundled keeps its volume) |
| `down -v` | deleted | yes, creates for real | **data lost** |

Upgrading:

```bash
docker compose --env-file docker/stack.env pull
docker compose --env-file docker/stack.env up -d
docker compose --env-file docker/stack.env ps
curl -k https://127.0.0.1:18080/readyz
```

**A schema change means restarting `web` and `mcp`**: the pool runs server-side
prepared statements, and DDL from another process leaves cached plans that fail
with `cached plan must not change result type` until those connections are
replaced. `up -d` recreates the containers and is not affected.

## Rebuilding the image is always manual

A push to main runs the tests (`test.yml`) and never starts `images.yml`:
publishing a multi-arch image is a deliberate act, not a side effect of merging.
When a new image is needed -- after a change to `src/**`, `Dockerfile`,
`docker/**`, `pyproject.toml`, or after a sibling library merged, because the
image pins the siblings at **build** time with `pip install git+...@<ref>`:

```bash
gh workflow run images.yml --ref main
gh run watch    # multi-arch builds take roughly 7-8 minutes
docker compose --env-file docker/stack.env pull
docker compose --env-file docker/stack.env up -d
```

### Two registries, one build, one tag

`images.yml` pushes the **same** multi-arch build to both destinations, tagged
`latest` — one manifest, so the two `latest` tags are the same bytes:

| Destination | Image | Secrets (Settings -> Secrets and variables -> Actions) |
|---|---|---|
| Aliyun | `registry.cn-shanghai.aliyuncs.com/vistart_public/github-actions-tracker` | `ALIYUN_REGISTRY_USERNAME` / `ALIYUN_REGISTRY_PASSWORD` |
| Docker Hub | `docker.io/vistart/github-actions-tracker` | `DOCKERHUB_REGISTRY_USERNAME` / `DOCKERHUB_REGISTRY_PASSWORD` |

Each destination is independent: a missing pair is **skipped** (the run summary
says which), and the other still publishes. With neither pair present the
workflow still builds, so a build failure remains a failure, but pushes nothing.
A run on a branch or a tag **publishes nothing** and only proves the build --
feature code must not become what production pulls. A dispatch at a commit is
honoured, which is how a rollback works (`gh workflow run images.yml --ref
<older-sha>`): that commit's `latest` becomes what production pulls again.

"Which build is running" no longer comes from the tag — it comes from
`build.revision`, which `/readyz` and `ci_status` report from inside the
container, and from the stamp the workflow bakes in at build time. Pinning a
deployment still works: point `GHAT_IMAGE` at a registry address and let
`build.revision` say what you pulled.

For a local check no registry is involved:
`GHAT_IMAGE=github-actions-tracker:local docker compose build`, then
`GHAT_IMAGE=github-actions-tracker:local docker compose up -d`.

## Replacing a PAT

Each user brings their own fine-grained PAT; the service stores it encrypted and keeps
no central token pool. With no ambient credential in the process, tokens are resolved
**per repository** via `ghat_repository_bindings`; a repository with no binding is read
anonymously — which may hit GitHub's 404 or rate limit, but is the normal mode, not a
fault. Webhook signing secrets are stored separately from PATs (one per repository in
`ghat_repo_webhook_secrets`; see the auth-cache note under Probes).

1. Edit the token file the compose stack mounts read-only (or the
   `GHAT_BOOTSTRAP_PAT` value).
2. Re-run init: `docker compose --env-file docker/stack.env run --rm -e GHAT_INITDB=force init`.

Prefer `GHAT_BOOTSTRAP_PAT_FILE` over `_PAT`: an inline value is visible in
`docker inspect`, and a leaked token should be revoked at GitHub immediately.

A user who owns the credential can replace it without the operator: `task_request` with
`action="pat_update"` creates a task, the page authenticates the person and collects the new
token, and the action runs in their session. The tracker cannot mint or rotate a PAT — GitHub
has no API for that — so the user creates the token and pastes it. `pat_add` is the first
binding, and `repo_register` / `repo_unregister` work the same way for repository access.

**A task needs no revocation.** It is bounded by `RHOSOCIAL_GHAT_TASK_TTL_SECONDS` (900
seconds by default): past the deadline a pending task reads `expired` and the page accepts no
submission, so there is no stale request to cancel and no per-task operator command. Expiry is
derived when the row is read, not swept by a timer. A task the person declines ends the wait
immediately; one they complete carries `source` (`executed` / `observed`) and
`outcome.status` (`succeeded` / `failed`), which is what the agent reads back. The inbox
(`/admin/tasks`) keeps the last 24 hours of expired tasks visible so a person can tell "I was
too late" from "it was never asked".

## Legacy / manual mode

```bash
docker compose --env-file docker/stack.env run --rm -e GHAT_INITDB=skip init
docker compose exec web rhosocial-github-actions-tracker-db init   # tables only, idempotent
docker compose exec web rhosocial-github-actions-tracker credential pat ensure --name work --token <PAT>
```

## Database maintenance

```bash
docker compose exec web rhosocial-github-actions-tracker-db is-initialized
docker compose exec web rhosocial-github-actions-tracker-db stats
docker compose exec web rhosocial-github-actions-tracker-db usage
docker compose exec web rhosocial-github-actions-tracker-db usage --json
docker compose exec web rhosocial-github-actions-tracker-db cleanup --runs-before 90d --logs-before 365d
docker compose exec web rhosocial-github-actions-tracker-db partitions --list
docker compose exec web rhosocial-github-actions-tracker-db partitions --ensure 2
docker compose exec web rhosocial-github-actions-tracker-db partitions --drop-before 6m           # dry run
docker compose exec web rhosocial-github-actions-tracker-db partitions --drop-before 6m --drop-old
docker compose exec web rhosocial-github-actions-tracker-db deliveries --unhandled --limit 20
docker compose exec web rhosocial-github-actions-tracker-db cleanup --deliveries-before 30d
docker compose exec web rhosocial-github-actions-tracker-db reset --yes
docker compose exec web rhosocial-github-actions-tracker-db drop --yes
```

`stats` counts rows; `usage` weighs the database. They answer different
questions and the answers live in different places: a row count cannot be
turned into bytes, because PostgreSQL measures storage the engine's way (TOAST,
indexes, free space) and the introspector is the only party that knows it. Row
counts are the planner's estimate rather than a `COUNT(*)`, so a table nobody
has analyzed since it was created prints no count at all — an absent number,
never a zero that reads as "this table is empty". `--json` emits the same
report the `ci_status.storage` field carries.

`init` also enables `pg_trgm` (`CREATE EXTENSION IF NOT EXISTS pg_trgm`).
A cluster ships the extension as *available* and a database uses it only once
it is *installed*: those are two different lists, and the gap between them is
where a deployment fails with `operator error: type trigram does not exist`
instead of degrading. Enabling is idempotent and never blocks a boot — a server
that refuses the extension (a managed plan without it, a privilege we lack)
still gets its tables, and `usage` reports `trgm_installed: false` so the
missing accelerator is a visible state rather than a surprise.

`partitions` is the other half of capacity. The two log tables are partitioned by
the UTC month in which the execution was **triggered** (`attempt_created_at`,
copied from `ghat_run_attempts.github_created_at`), so a month is a unit.
`--ensure N` creates this month and the next N. A partitioned table starts with
no partitions and refuses a write it cannot place, so this is what keeps the
first capture of every month working. `--drop-before 6m` names every month
wholly before the cutoff; it is a dry run by default, because dropping is
irreversible, and needs `--drop-old` to act. The two tables are handled as a
pair: a month is created for both before either is written, and `--list` shows
that pair-wise view, including the asymmetries.

Order matters when reclaiming space: drop partitions first (one metadata
operation), then consider `cleanup --runs-before` for the run rows themselves.
`cleanup --logs-before` still works but is deprecated on log tables -- it deletes
rows a partition would have dropped whole, and leaves the space for a vacuum.

Remember: PostgreSQL does not return space to the filesystem on `DELETE` alone.
With the log tables partitioned, dropping a month is one `DROP TABLE` and needs
no vacuum at all.

### Reading `ci_status.health.pool`

The connection model is above; this table is only for interpreting the numbers:

| `Pool stats` | Meaning | Action |
|---|---|---|
| `in_use` near `max_size` | saturation: concurrent SQL exceeds the pool | raise `RHOSOCIAL_GHAT_POOL_MAX`, or reduce concurrent database work |
| `available=0` and `in_use ≤ 1` | a pool permit leak — waiting will not recover, restart | restart the container. The call reading this metric itself holds one connection, so `in_use=0` can never occur. Fixed in `python-activerecord`'s `a55ebbd9` |

## Automation boundary: application-side vs network-side

Two lists, and a problem is much easier to place once you know which one it is in.

**The service owns, automatically:**

- On a successful `repo subscribe`, generating or keeping the repository's webhook secret and
  creating or updating the GitHub hook with that secret and `GHAT_WEBHOOK_URL` (read at startup,
  including the mapped port). `--no-hook` opts out; a GitHub refusal leaves the secret pending and
  prints it once.
- The passive check on `trigger_workflow` / `rerun_run`: `fresh` / `pinged` / `failed`, plus the
  explicit MCP choices `webhook_register` and `webhook_unregister`.
- Credential probing and per-repository capability recording; the task lifecycle (bounded by
  `RHOSOCIAL_GHAT_TASK_TTL_SECONDS`, expired by reading, not by a sweeper).
- `webhook reconcile` / `webhook ping-all` when an operator runs them. They are one-shot commands:
  no watchdog, no scheduled task, no background polling.

**The operator owns, because the service does not do it:**

- The public domain, DNS records, TLS certificates, router/firewall rules, and gateway port
  forwarding / UPnP / NAT. The tracker never talks to a gateway and never creates a DNS record,
  certificate or port mapping.
- GitHub delivers webhook events over IPv4, so the webhook path needs a DNS `A` record pointing at
  a public IPv4 address and a public IPv4 route/port mapping. An `AAAA` record may serve IPv6
  clients generally, but it is not the webhook path.
- `GHAT_WEBHOOK_URL` must already be reachable, including the real mapped port. `webhook_register`
  can write the GitHub hook with an unreachable URL, but it cannot make the network reachable; the
  passive check reports `failed` until NAT/DNS/TLS is fixed.

## How the service learns CI is running

**The only condition is whether the repository is subscribed.** The service does not
care who triggered the run: a push, a PR, a maintainer clicking Run workflow in the UI,
`gh workflow run`, and a trigger from this service are all accepted. There is no
"do I need to notify the tracker?" question.

| Scenario | How the service learns | Operator action |
|---|---|---|
| 1. An agent commits and pushes; `on: push` runs | GitHub delivers `workflow_run` to the configured hook; the run lands at once | none |
| 2. A manual Run workflow after a push | same, with `event` recorded as `workflow_dispatch` | none |
| 3. A trigger through this service (`trigger_workflow` / CLI) | registered at trigger time, then completed by webhooks | one call |
| 4. `gh workflow run` directly | same as 1: the hook arrives and is accepted | none — the tracker does not know the operator triggered it, and will not do their idempotence check |
| 5. A PR triggers `on: pull_request` | same as 1, and `pr_number` is recorded | none |

Two prerequisites are both required:

1. **The repository is subscribed** — `repo subscribe` was run. Deliveries for an
   unsubscribed repository arrive but are refused, leaving one `handled=false` row in
   the ledger.
2. **The repository has a hook pointing here** — `repo subscribe` creates or updates it with the
   repository's secret and `GHAT_WEBHOOK_URL` unless `--no-hook` was passed. Without a hook no
   delivery arrives at all; `webhook_register` (MCP) or `webhook reconcile` (CLI) is the explicit
   repair. A failed passive check is reported, never repaired automatically.

Scenario 2 has a network half the service cannot own: the URL must be publicly reachable over
IPv4, with DNS `A`, port mapping and TLS already in place. See the automation boundary above.

Scenarios 1–5 can all occur on a repository that is **not yet subscribed** — then no
run lands. If a registered fine-grained PAT can reach that repository or its
organization, adding a `repo subscribe` starts tracking; historical runs can be
pulled with `find_runs` or `--sync-runs` without waiting for a new trigger.

Only scenario 3 needs care: `trigger_workflow` and `rerun_run` are not idempotent. If
a response is ambiguous, check with `find_runs` first — retrying starts a second run.

## When a PAT is invalid or lacks permission

The symptoms differ by timing:

| When | Situation | Symptom and remedy |
|---|---|---|
| First init | token invalid, revoked or expired | `credential pat ensure` asks GitHub to verify first; failure means **init fails**, `web` and `mcp` do not start, and the bad token is never written. Replace it and re-run `force init` |
| Runtime | token expired or revoked | the service **does not stop**. GitHub-touching calls return `credential_expired` / `credential_invalid` with an `action_url`; database-only tools such as `ci_status` keep working; `find_runs` and `get_run` return the same error. Rotate the token; do not retry with the same one |
| Runtime | token lacks access to a repository | calls for that repository return `github_not_found` — GitHub returns 404 for both "missing" and "no access". `repo subscribe` fails because GitHub cannot see it. Grant access and re-enter; `credential pat ensure` rotates in place |
| Runtime | token lacks Actions write permission | reads work fine; `trigger_workflow` and `rerun_run` are refused for that repository and `ci_status.trigger_scope` reports `trigger_allowed: false` with a measured refusal. Grant the permission and re-measure with `credential pat refresh --name <alias> --probe-repo <repo>` |
| Runtime | Actions write was never measured on that repository | `trigger_allowed` is `false` with `capability not measured for this repository`: unknown is not permission. Re-measure the same way, or let `add_pat` probe the first registered repository |
| Any time | webhooks still arrive | the hook lives on the repository, independent of the token, so stored run status keeps updating. Only GitHub-touching actions fail — `find_runs`, `get_run`, capture repair — and the ledger's `unhandled` may rise |

In short, **the token decides what you can actively do; the hook decides what you passively
receive**. An invalid token does not silence the push channel, but it does block an
operator who needs to backfill data.

## Runtime proxy (mainland China only)

The image carries no proxy configuration — a runtime-only concern. A deployment that
needs one injects it through a local override file that is **not committed** to this
repository, so no proxy address appears in the source tree:

```yaml
services:
  web:
    environment:
      HTTP_PROXY: http://<host>:<port>
      HTTPS_PROXY: http://<host>:<port>
      NO_PROXY: <database-host>,localhost,127.0.0.1,::1
```

- The proxy host must be reachable from inside the container. A proxy bound only to the
  host loopback generally is not: point it at a host name or an address the container can route to.
- `NO_PROXY` must include the database host, or database connections go through the proxy too.
- Deployments that need no proxy set none; unset means direct.

## Verify

```bash
curl -fsS https://<host>:18080/readyz     # one database round trip; 503 + checks when it fails
curl -fsS https://<host>:18080/livez      # the process, no database
docker compose logs -f init web mcp
docker compose exec web rhosocial-github-actions-tracker credential pat list
```

A question asked through an MCP client is one more probe: `ci_status` answers
about the service, the database and the pool without spending a GitHub call.

### The delivery ledger, and the push channel's health

Every delivery that reaches the receiver writes one row to
`ghat_webhook_delivery` — processed, ignored, or rejected for a bad signature,
it lands in the same table. `workflow_run` and `workflow_job` are two
independent streams on GitHub's side (different payloads, different lifetimes),
so the ledger carries an `event_type` and reports by stream. This is what
answers "is the push channel alive?" — and it answers it in three
distinguishable ways, which is the part worth knowing before there is a problem:

| what you see | what it means | what to do |
|---|---|---|
| no new rows at all | the request never reached the receiver | the URL, or the router's port mapping. Fixing DNS/NAT/port forwarding is the operator's job; the service never talks to a gateway |
| `secret_not_configured` | it arrived for a repository that has no secret | `webhook rotate-secret --name owner/repo` |
| `signature_failed` | it arrived, and that repository's secret does not match | rotate it again, or fix the value in GitHub |
| `processed` | the channel works end to end | nothing |

```bash
# what the push channel has received lately
docker compose exec web rhosocial-github-actions-tracker-db stats
```

`ci_status`'s `health` field is the same answer as a structure, with names a
caller can branch on:

```json
{
  "ledger_available": true,
  "runs_tracked": 12,
  "last_webhook_at": "2026-11-05T07:37:33+00:00",
  "webhooks_in_last_hour": 13,
  "push_channel": "active",
  "alerts": [],
  "streams": {
    "workflow_run": {"last_at": "...", "in_last_hour": 4, "deliveries_total": 4,
                     "redelivered": 0, "unhandled": 0, "unhandled_reasons": {},
                     "write_failures": 0, "last_write_failure": null},
    "workflow_job": {"last_at": "...", "in_last_hour": 9, "deliveries_total": 9,
                     "redelivered": 0, "unhandled": 0, "unhandled_reasons": {},
                     "write_failures": 0, "last_write_failure": null}
  }
}
```

(The numbers are one live window, not a target: counters are process-local, so
they restart with the container.)

Reading it:

- `last_at` of `null` means **nothing has arrived**. That is normal for a fresh
  deployment and for a repository nobody has run anything in; a default route
  that treats it as a fault will page on a quiet repository.
- `redelivered` counts a second arrival of the same `X-GitHub-Delivery` value —
  someone pressed "Redeliver", or GitHub retried. Redelivery is idempotent by
  design: the same delivery applied twice leaves the same rows, so it costs
  time, never a double count.
- `unhandled` counts arrivals that changed no state: an unsubscribed repository,
  a `ping`, an event recorded but not acted on. Non-zero is not a fault, but a
  number that keeps growing usually means the subscription scope and the
  delivery scope disagree.
- `unhandled_reasons` is the breakdown of the last 24 hours; `unhandled` alone
  is a single number with nothing to act on.
- **`write_failures` and `alerts` are the ones to act on.**
  `ignored` / `unsupported_event` / `invalid_json` / `signature_failed` are
  "declined on purpose" and belong in `unhandled_reasons`. A *failure* is
  different: an `IntegrityError`, or a delivery that never reached the database
  at all, means a run, a job or a step is missing from the rows. The next read
  repairs it — GitHub is the source of truth — so this is an alert about the
  push channel, not data loss.

Those failures are promoted to a top-level alert:

```json
"alerts": [{
  "code": "webhook_write_failed",
  "stream": "workflow_job",
  "count": 7,
  "last": {"delivery_id": "...", "received_at": "...", "repository": "...",
           "run_id": 40378123978, "job_id": 121746271630, "reason": "IntegrityError: ..."},
  "hint": "The delivery arrived but storing what it described failed ... call find_runs, which reads GitHub ..."
}]
```

An alert carries the `delivery_id` and the target run or job, so it names a specific
delivery and a specific run:

```bash
# list deliveries that were not stored, with id, run, job and reason
docker compose exec web rhosocial-github-actions-tracker-db deliveries --unhandled --limit 20
docker compose exec web rhosocial-github-actions-tracker-db deliveries --stream workflow_job --limit 50
```

The repair is to re-pull with `find_runs`; the pull channel does not depend on webhooks.

**One delivery is a write sequence, not an atomic unit.** A `workflow_job` event writes
the run (if absent), the job and its steps. This project has no unit of work and no
cross-model transaction: when one step fails, writing stops there and the ledger records
the reason. Rows that were written are complete; the missing part is repaired by the next
read from GitHub. Treating the write as one transaction would leave a plausible-looking
half state — "job exists but has no steps" — that nobody would ever repair until the next
comparison with GitHub. That is why the ledger must record the failure rather than disguise
it as success.

The ledger keeps only associations and outcomes, **never the payload**. GitHub's own
Recent Deliveries retains them for 30 days and can return the body by `delivery_id`, so
the ledger can be cleaned on a schedule without touching stored run data:

```bash
docker compose exec web rhosocial-github-actions-tracker-db cleanup --deliveries-before 30d
```

