# REST interface

REST is the programmatic surface for scripts and clients other than MCP and the CLI. See
[MCP interface](mcp.md) and [The CLI](cli.md) for the other two.

## Endpoint, authentication and docs

- Base path: `/api/v1`; the webhook receiver is `/webhooks/github`, called by GitHub, not a user API.
- Authentication follows the deployment's identity mode: in `local` mode every request carries
  `Authorization: Bearer <local token>` (issued by the standalone identity, `rar-user token issue`);
  in `agentplane` (`OAuth`) mode it carries
  `Authorization: Bearer <access token>` -- a Keycloak JWT verified locally by the same verifier the
  MCP listener uses. In `agentplane` mode a refused credential is `401` with a
  `WWW-Authenticate: Bearer` challenge naming the RFC 9728 resource metadata document
  (`/.well-known/oauth-protected-resource`); in `local` mode that document answers `404` and the
  challenge does not name it. A valid token that lacks the route's scope is `403`.
- Generated docs: `GET /docs` serves the interactive OpenAPI page and `GET /openapi.json` the machine
  schema. Parameters and response fields follow that schema.

## Identity modes

The service runs in one of two identity modes; which one is an assembly choice, and the business core
is the same in both. The mode is fixed at deploy time and cannot change; there is no per-request
fallback and no anonymous mode.

| Mode | Who it is for | Where identity comes from |
|---|---|---|
| Standalone identity (`local`, default) | one user, self-hosted, a small team | `LocalLoginSurface` takes a username and password; REST and MCP take an opaque local token, re-checked against `local_tokens` and the account row, so revocation or a bumped `session_epoch` takes effect immediately |
| Console identity (`agentplane`) | a small organisation | a short-lived Keycloak-issued JWT: REST and MCP verify it locally from the issuer's cached JWKS (one shared verifier), the browser reads the parent-domain `RHOSOCIAL_ACCESS` cookie |

- **REST takes the deployment's credential.** In `local` mode a token carries its own scopes, and
  each route checks the scope it needs in the one vocabulary. In `agentplane` mode REST accepts the same
  console JWT as MCP and checks the scope each route needs, in the one vocabulary
  (`ghat.<resource>:<action>`); a verified identity scopes user-owned answers, and the controller only
  ever receives the resolved user id -- never the identity as an argument.
- **Only `agentplane` publishes RFC 9728 metadata.** There the `/.well-known/oauth-protected-resource`
  document answers `200` and points at Keycloak. `local` has no external issuer to advertise: the same
  path answers `404`, and a `401` challenge does not name `resource_metadata`.
- **MCP takes either.** With `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` set, a tool call is admitted by the scope its grant
  carries; see [Permissions](mcp.md#permissions-scopes).
- **The browser pages take the session cookie.** In `local` mode the web listener serves
  `rhosocial.user.identity.web.LocalLoginSurface` and verifies the host-only signed cookie against the
  account on every request. In `agentplane` mode it verifies the user app's `RHOSOCIAL_ACCESS` cookie
  against the same issuer, locally, with no call to it on the request path.
- **The two modes keep different tables.** `local` stores its identity rows (`users`, `user_infos`,
  `password_auths`, `local_tokens`) in the application's own schema, and has no cross-app SSO.
  `agentplane` keeps no identity-store user or role table: `ghat_users` is the app's opaque
  `(issuer, subject)` owner mapping, not a copy of Keycloak's directory.
- **Identity is never an input.** The domain owner key is opaque -- `(issuer, kind, subject)` -- and
  the application shares no tables or foreign keys with an identity store.
- Registrations, the task pages and the identity tombstone all rest on a
  signed-in person, which both modes now have.

## Response conventions

- Timestamps are UTC ISO-8601 with an explicit `+00:00` offset.
- Lists return a bare array; pagination uses `per_page` and `page`.
- Errors return `{"error": "<code>", "message": "<text>", "details": {...}}`; the HTTP status matches
  the `code`.
- Created: `201`; trigger and re-run: `202`; delete: `204`; not ready: `503`.

## Endpoints

### Repositories

| Method and path | Input | Output |
|---|---|---|
| `GET /repositories` | none | repository array: `id`, `full_name`, `owner`, `name`, `is_private`, `default_branch`, `subscribed_at` |
| `POST /repositories` | JSON: `full_name`, `token_name` | `201` with the repository object |
| `DELETE /repositories/{repo_id}` | path `repo_id` | `204` |

`token_name` accepts the CLI name (`work`) and the `kind/name` form other surfaces show (`pat/work`).

`POST /repositories` takes the same path as `repo subscribe`: it registers the repository's webhook
secret and creates or updates the GitHub hook with that secret and `GHAT_WEBHOOK_URL`. The response is
the repository object; when GitHub refuses the hook, the secret stays pending and the CLI is where
it is shown once. There is no `--no-hook` on this route — a caller that wants the secret without the
GitHub write uses the CLI.

### Workflows

| Method and path | Input | Output |
|---|---|---|
| `GET /workflows` | query `repository` | workflow array: `id`, `workflow_id`, `name`, `path`, `state` |
| `GET /workflows/{workflow_id}` | query `repository` | one workflow |
| `POST /workflows/{workflow_id}/trigger` | JSON: `repository`, `ref`, `inputs`, `commit_sha`, `if_absent` | `202`: `run_id`, `status`, `message`, `html_url`, `conclusion`, `attempt`, `dispatched` |

`workflow_id` is the numeric id. With `if_absent=true`, an already existing run of that workflow at the
target commit is returned with `dispatched=false`.

### Runs

| Method and path | Input | Output |
|---|---|---|
| `GET /runs` | query `repository`; optional `workflow`, `branch`, `status`, `per_page` (1–100, default 30), `page` (default 1) | run array |
| `GET /runs/{run_id}` | query `repository`, `attempt` | one run |
| `GET /runs/{run_id}/failed-logs` | query `repository` | `run_id`, `jobs_failed`, `groups[]`, `steps_without_logs`, `jobs_without_failed_steps` |
| `POST /runs/{run_id}/rerun` | query `repository`, `failed_only` | `202`: `attempt`, `previous_attempt`, `advanced`, `reran_jobs[]` |
| `POST /runs/{run_id}/refresh` | query `repository` | `created`, `changed`, `jobs_synced`, `steps_synced`, `html_url` |
| `GET /latest-run` | query `repository`; optional `branch`, `workflow` | the newest run, or `null` |
| `GET /pull-request-runs` | query `repository`, `number` | run array; an empty array is valid |

Omitting `branch` from `latest-run` means “the newest run of this repository”, not “the newest on the
default branch”. `refresh` always reads GitHub and is the repair path for a missed webhook.

### Jobs

| Method and path | Input | Output |
|---|---|---|
| `GET /runs/{run_id}/jobs` | query `repository` | job array, each with steps and log presence |
| `GET /jobs/{job_id}` | query `repository` | one job |
| `GET /jobs/{job_id}/logs` | query `repository`; optional `tail`, `step`, `failed_steps_only` | log response: `content`, `sections[]`, `reason`, `line_count` |

REST returns the complete log text and does not cut it to a model context window; the caller decides how
to window it. A step whose log was not captured returns a `reason` and never substitutes another step's
text.

### Tokens

| Method and path | Input | Output |
|---|---|---|
| `GET /tokens` | none | token metadata array (no plaintext) |
| `POST /tokens` | JSON: `name`, `token` | `201` with token metadata |
| `POST /tokens/{name}/verify` | path `name` | probe result: account, permissions and reach |
| `PATCH /tokens/{name}` | JSON: `token`, `expires_at` | rotated metadata; id and bindings preserved |
| `DELETE /tokens/{name}` | path `name` | `204` |

### Capture queue

| Method and path | Input | Output |
|---|---|---|
| `GET /capture/queue` | query `state` (optional), `limit` (1–200, default 50), `offset` | `items[]`, `total`, `limit`, `offset`, `state` |
| `POST /capture/queue/{job_id}/requeue` | path `job_id` | `204`; attempts and lease cleared |
| `POST /capture/queue/{job_id}/drop` | path `job_id` | `204`; a leased worker is asked to stop at its next heartbeat |

A row carries the target (`kind`, `run_id`, `job_id`), the local `repository_id`, the lifecycle
(`state`, `attempts`, `last_reason`), the lease (`lease_owner`, `lease_expires`, `heartbeat_at`),
`cancel_requested`, `deadline` and the timestamps — never a log body and never a credential. A row the
action does not apply to answers `404` rather than pretending it changed. These three routes are the
operator's; the MCP tool `capture_status` is the read-only view of the same objects, and
`GET /capture/queue` is where a retry after `dropped` is deliberate.

### Users

| Method and path | Input | Output |
|---|---|---|
| `POST /users/delete` | JSON: `issuer`, `subject`, optional `reason` | `tombstoned`, `user_removed`, `registrations_removed`, `credentials_removed` |

Erases one person's registrations and stored credentials and records a tombstone, so the same identity
is refused if it signs in again. The tombstone is written before anything is removed, which makes the
call idempotent: a retry after a partial failure finishes the erasure and reports what it found.
Repository rows stay — they are global. The route exists only where a user directory is configured, and
is operator-only.

### Probes and metrics

| Method and path | Meaning |
|---|---|
| `GET /livez` | process alive, zero I/O |
| `GET /readyz`, `/healthz`, `/health` | one database round trip; `503` means this instance cannot serve |
| `GET /metrics` | Prometheus text counters |

Probes need no credential and borrow no controller connection (`/livez` is zero-I/O; `/readyz` brings its own short query).

## Browser pages

The browser pages are not part of the JSON API and do not accept the REST bearer: they run on the
web listener (`RHOSOCIAL_GHAT_WEB_PORT`, default 8002), read the session cookie, and protect writes
with CSRF.

| Page | Path | Who may open it |
|---|---|---|
| Task | `/admin/tasks/{uuid}` | the subject the task belongs to |
| Task inbox | `/admin/tasks` | the signed-in subject |
| Self-service management | `/admin/manage` | the signed-in subject |
| Capture console | `/admin/capture` | a principal with `ghat.admin:admin`, or the Keycloak realm role `service-admin` |

**Task page.** One task, one action. It shows the agent's intent verbatim — labelled as provided by
the assistant and unverified — the target as read-only context, the form the action needs and a
decline button. The person cannot change what is done or to whom: the target comes from the task,
and the fields are the action's own input. The form is posted in place, with the controls disabled
while it is in flight, and the outcome appears under the form; the page does not navigate afterwards.
A terminal task accepts no further submission, and a second submission reads the state it reached
instead of running the action again. A `<noscript>` fallback submits the same form without
JavaScript. The evidence for a sensitive action comes from the identity mode — the JWT's `auth_time`
and `acr` in console mode, a re-entered password in standalone mode — never from the form.

**Task inbox and self-service.** `/admin/tasks` lists the subject's pending tasks and the ones that
expired within the last 24 hours; completed history is not in it. `/admin/manage` is the same work
without a task: the PAT list with add, rotate and remove, repository register and unregister, and the
webhook state. Each form there still does one thing to one target.

**Capture console.** The queue in a browser: the same rows `GET /capture/queue` serves, with one form per
row to requeue or drop. It is mounted under `/admin`, so a reverse proxy can keep it on an internal
network while the task pages stay reachable.

Pages are served in `en`, `zh_CN`, `ar`, `fr`, `ru` and `es`, and the language switcher sits in the top
bar with the current language selected. `zh-TW` and other Chinese tags resolve to `zh_CN`; an unrelated
language falls back to `en`. Arabic pages are rendered `dir="rtl"`.

## Settings that shape these surfaces

| Variable | Default | Meaning |
|---|---|---|
| `RHOSOCIAL_GHAT_WEB_HOST/PORT` | `0.0.0.0:8002` | the browser listener: task pages, inbox, management page and `/admin/capture` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` | empty | issuer whose tokens MCP and the web listener verify locally, e.g. `https://auth.example.com/realms/rhosocial`. Empty keeps the standalone (`local`) mode |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` | empty | expected audience, e.g. `ghat`. The web listener falls back to `RHOSOCIAL_GHAT_IDENTITY_RESOURCE` |
| `RHOSOCIAL_GHAT_LOGIN_URL` | empty | where an anonymous browser is sent, e.g. `https://<host>:8081/auth/continue`; the tracker appends `next=<url>`. Empty keeps anonymous pages anonymous |
| `RHOSOCIAL_GHAT_TASK_WEB_URL` | empty | the browser address task URLs point at, e.g. `https://ci.example.com`. Empty means MCP offers no task tools: a page nobody can open is worse than no task |
| `RHOSOCIAL_GHAT_TASK_TTL_SECONDS` | `900` | how long a task stays actionable; past it the task reads `expired` |
| `RHOSOCIAL_GHAT_DIRECTORY_SYNC_TOKEN` | empty | shared secret for the user app's `POST /internal/users/status`; empty disables that endpoint |
| `RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED` | `0` | whether this process consumes the capture queue. Exactly one process of a deployment should |

## Examples

```bash
curl -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" \
  "https://tracker.example.com:8000/api/v1/runs?repository=owner/repo&branch=main&per_page=10"

curl -X POST -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" -H "Content-Type: application/json" \
  -d '{"repository":"owner/repo","ref":"main"}' \
  "https://tracker.example.com:8000/api/v1/workflows/12345/trigger"

curl -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" \
  "https://tracker.example.com:8000/api/v1/capture/queue?state=dropped&limit=20"
```

Error shape:

```json
{
  "error": "not_found",
  "message": "Repository 'owner/repo' is not tracked",
  "details": {}
}
```

REST uses the HTTP-oriented code set (`not_found`, `forbidden`, `conflict`, `validation_error`,
`upstream_unavailable`, …). MCP refines the same failures into the operational codes on
[MCP interface](mcp.md#error-envelope), because a model branches on the next step rather than on the
status.

## Differences from MCP

- REST returns the complete log; MCP windows it for a model's context and adds `hint`.
- REST has no `hint` field; callers branch on `error`, `reason` and `next_offset`.
- REST identifies a workflow by numeric id; MCP also accepts a display name, file name and full path.
- MCP carries the queue as a read-only `capture_status` tool; REST is where a row is requeued or dropped.
- MCP offers the task tools and the two resources; REST exposes neither — a task page is opened in a
  browser, not called with a bearer.
