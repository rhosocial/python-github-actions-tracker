# REST interface

REST is the programmatic surface for scripts and clients other than MCP and the CLI. See
[MCP interface](mcp.md) and [The CLI](cli.md) for the other two.

## Endpoint, authentication and docs

- Base path: `/api/v1`; the webhook receiver is `/webhooks/github`, called by GitHub, not a user API.
- Authentication: with `GHAT_API_KEY` set, every request carries `Authorization: Bearer <key>`.
- Generated docs: `GET /docs` serves the interactive OpenAPI page and `GET /openapi.json` the machine
  schema. Parameters and response fields follow that schema.

## Identity modes

The service runs in one of three identity modes. The mode is a deployment choice
(`GHAT_IDENTITY_MODE`), selected once and never per request; the business core is the same in all
three.

| Mode | Who it is for | Where identity comes from |
|---|---|---|
| Static bearer (default) | one user, self-hosted, a small team | `GHAT_API_KEY`: REST, MCP and the CLI all act as the operator |
| Agentplane | a small organisation | a Keycloak-issued JWT: MCP verifies it locally from the issuer's JWKS, and the browser reads the user app's session cookie |
| Local | a deployment running the bundled rhosocial-user application | that application's opaque session (`RHOSOCIAL_SESSION`) and access tokens, verified against its own database |

- **The mode is explicit.** `GHAT_IDENTITY_MODE` must name the system: an OAuth issuer
  without an explicit mode is refused at startup, and with no issuer the default is
  `static`. A mode that contradicts the environment -- `local` with an issuer, or
  `agentplane` without one -- is refused too.
- **REST follows the mode.** In `local` mode it accepts the identity application's opaque access
  token (`Authorization: Bearer`) and its session cookie. The static operator key is ignored
  there, never used as a fallback; `static` and `agentplane` deployments keep the key exactly as
  before.
- **MCP follows the mode.** In `agentplane` mode a tool call is admitted by the scope its grant
  carries (see [Permissions](mcp.md#permissions-scopes)); in `local` mode scopes come from the
  access-token row.
- **The browser pages take the session cookie.** The web listener (`GHAT_WEB_PORT`, default 8002)
  verifies it locally -- the issuer's JWKS in `agentplane`, the identity database in `local` --
  with no call to an issuer on the request path. Without a session every visitor is anonymous and
  the console refuses everyone.
- A static-bearer deployment needs no user directory. Registrations, the delegated confirmation
  pages and the identity tombstone belong to the modes with a signed-in person.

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

Probes need no API key and borrow no controller connection (`/livez` is zero-I/O; `/readyz` brings its own short query).

## Browser pages

Two page groups are not part of the JSON API and do not accept the REST bearer: they run on the web
listener (`GHAT_WEB_PORT`, default 8002), read the session cookie, and protect writes with CSRF.

| Page | Path | Who may open it |
|---|---|---|
| Delegated confirmation | `/auth/delegated/{token}` | the subject the link was issued to |
| Capture console | `/admin/capture` | a principal with `ghat.admin:admin`, or the Keycloak realm role `service-admin` |

**Delegated confirmation.** The page shows the purpose, the reason labels in the viewer's language and
the expiry, then submits in place: the form is posted with `fetch`, the controls are disabled while it
is in flight, and the outcome appears under the form. Nothing navigates afterwards — the link was
redeemed by that POST, so a redirect or a reload would reopen a consumed URL and report “this link has
expired” for an operation that already succeeded. The only navigation the page performs is a step-up
redirect the server asks for. When the request prefers JSON (`Accept: application/json`), the answer is
`state`, `decision`, `error_code`, `error_message`, `purpose`, `redirect`, `csrf_token`, `note` and,
when the target returned one, `result`. A second submission reads the state the link reached; it does
not decide or execute again.

**Capture console.** The queue in a browser: the same rows `GET /capture/queue` serves, with one form per
row to requeue or drop. It is mounted under `/admin`, so a reverse proxy can keep it on an internal
network while the confirmation pages stay reachable.

Pages are served in `en`, `zh_CN`, `ar`, `fr`, `ru` and `es`, and the language switcher sits in the top
bar with the current language selected. `zh-TW` and other Chinese tags resolve to `zh_CN`; an unrelated
language falls back to `en`. Arabic pages are rendered `dir="rtl"`.

## Settings that shape these surfaces

| Variable | Default | Meaning |
|---|---|---|
| `GHAT_WEB_HOST/PORT` | `0.0.0.0:8002` | the browser listener: delegated pages and `/admin/capture` |
| `GHAT_IDENTITY_MODE` | `static` | `static`, `agentplane` or `local`, selected once per deployment. Empty means `static` when no issuer is set; an issuer without an explicit mode is a startup error |
| `GHAT_OAUTH_ISSUER` | empty | the Keycloak issuer in `agentplane` mode, e.g. `https://auth.example.com/realms/rhosocial`. Required there, refused in the other modes |
| `GHAT_OAUTH_AUDIENCE` | empty | expected audience, e.g. `ghat`. The web listener falls back to `GHAT_RESOURCE_URL` |
| `GHAT_IDENTITY_SESSION_COOKIE` | `RHOSOCIAL_SESSION` | the browser cookie the local identity application writes |
| `GHAT_IDENTITY_CONNECTION` | empty | a named connection FQN for the local identity database |
| `GHAT_IDENTITY_DB_HOST/PORT/NAME/USER/PASSWORD/SCHEMA` | the app database, `public` schema | coordinates of the local identity database, each falling back to `GHAT_DB_*` |
| `GHAT_LOGIN_URL` | empty | where an anonymous browser is sent, e.g. `https://<host>:8081/auth/continue`; the tracker appends `next=<url>`. Empty keeps anonymous pages anonymous |
| `GHAT_DELEGATED_WEB_URL` | empty | the browser address delegated links point at, e.g. `https://ci.example.com`. Empty means MCP offers no delegated tools: a link nobody can open is worse than no link |
| `GHAT_STEP_UP_URL` | empty | where a step-up check sends the browser; defaults to `GHAT_LOGIN_URL` with `/auth/continue` replaced by `/auth/step-up` |
| `GHAT_DELEGATED_STEP_UP_MAX_AGE` | `300` | how old the token's `auth_time` may be for a sensitive decision |
| `GHAT_DELEGATED_STEP_UP_ACR` | empty | required `acr` when set, e.g. an MFA context |
| `GHAT_DIRECTORY_SYNC_TOKEN` | empty | shared secret for the user app's `POST /internal/users/status`; empty disables that endpoint |
| `GHAT_CAPTURE_WORKER_ENABLED` | `0` | whether this process consumes the capture queue. Exactly one process of a deployment should |

## Examples

```bash
curl -H "Authorization: Bearer $GHAT_API_KEY" \
  "https://tracker.example.com:8000/api/v1/runs?repository=owner/repo&branch=main&per_page=10"

curl -X POST -H "Authorization: Bearer $GHAT_API_KEY" -H "Content-Type: application/json" \
  -d '{"repository":"owner/repo","ref":"main"}' \
  "https://tracker.example.com:8000/api/v1/workflows/12345/trigger"

curl -H "Authorization: Bearer $GHAT_API_KEY" \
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
- MCP offers the delegated tools and the two resources; REST exposes neither — a link is opened in a
  browser, not called with a bearer.
