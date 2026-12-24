# Configuration

Every setting comes from an environment variable; the service has no config file.
The time zone is fixed to UTC: every connection scope runs
`SET TIME ZONE 'UTC'`, because the columns are `timestamptz` and the returned
values follow the session time zone, which is the server's setting.

| Variable | Default | Meaning |
|---|---|---|
| `GHAT_DB_HOST/PORT` | `localhost:5432` (in compose: `postgres:5432`) | PostgreSQL coordinates |
| `GHAT_DB_USER/PASSWORD/NAME` | `root` / `password` / `test_db` | database account |
| `GHAT_DB_SSLMODE` | `prefer` | libpq sslmode |
| `GHAT_DB_SCHEMA` | `ghat` | the PostgreSQL schema this service owns; selected once at connect time as the session's `search_path` (`<schema>,public`) |
| `GHAT_POOL_MIN/MAX` | `1` / `10` | pool; scoped **per database operation** — a controller wraps each SQL statement in `async with self.connection()`. `wait_for_run` holds no connection while waiting on GitHub; only concurrent SQL needs a slot |
| `GHAT_API_KEY` | empty | static operator Bearer for REST / MCP; empty means no auth (warns at startup). **Not consulted under `GHAT_IDENTITY_SYSTEM=agentplane`** |
| `GHAT_AUTH_CACHE_TTL_SECONDS` | `30` | lifetime of the auth snapshot. `0` disables the cache and falls back to the per-request lookup (a rollback switch); see the [probes section of operations](operations.md#probes) |
| `GHAT_AUTH_CACHE_MAX_ENTRIES` | `50000` | cap on repositories in the snapshot; exceeding it is reported, not silently dropped |
| `GHAT_AUTH_CACHE_REFRESH_BACKOFF_SECONDS` | `5` | how long a failed refresh waits before another request may retry |
| `GHAT_WEBHOOK_MAX_BODY_BYTES` | `26214400` | max delivery body (25 MB); larger is refused |
| `GHAT_WEBHOOK_READ_TIMEOUT_SECONDS` | `10` | timeout for reading one delivery body; overtime is refused |
| `GHAT_PAT_NAME` | `default` | default credential alias |
| `GHAT_REST_HOST/PORT` | `0.0.0.0:8000` | REST listener |
| `GHAT_MCP_HOST/PORT` | `0.0.0.0:8001` | MCP listener |
| `GHAT_WEBHOOK_HOST/PORT` | `0.0.0.0:18080` | webhook listener |
| *(webhook secret)* | — | **Not an environment variable.** Each repository
  has its own secret in `ghat_repo_webhook_secrets`; create or rotate one with
  `webhook rotate-secret --name owner/repo`, which also pushes it to the hook.
  A repository without one is refused with `secret_not_configured`. |
| `GHAT_WEBHOOK_URL` | empty | default callback URL |
| `GHAT_PUBLIC_URL` | empty | the deployment's own absolute URL: prefix for absolute action URLs, the default basis of the MCP resource, and the hostname the webhook certificate is checked against |
| `GHAT_WEBHOOK_SSL_CERTFILE/KEYFILE` | empty | webhook TLS; empty means plain HTTP |
| `GHAT_REST_SSL_CERTFILE/KEYFILE` | empty | REST TLS; empty means plain HTTP |
| `GHAT_MCP_SSL_CERTFILE/KEYFILE` | empty | MCP TLS; empty means plain HTTP |
| `GHAT_WEB_ASSET_BASE_URL` | empty | base URL the shared webui stylesheets (`tokens.css`, `base.css`) are linked from; empty serves them from this process at `/static/webui`. The local mount stays either way |
| `GHAT_WEBHOOK_SSL_HOSTNAME` | empty | hostname the certificate is checked against; empty derives it from `GHAT_PUBLIC_BASE_URL` / `GHAT_WEBHOOK_URL`, and skips the check when there is neither |
| `GHAT_WEBHOOK_SSL_CAFILE` | empty | extra trust anchor, for a private CA. Also the workaround for a chain that ends in a cross-signed root the machine's store does not carry: point it at the same fullchain and the served root joins the anchors |
| `GHAT_WEBHOOK_SSL_CRLFILE` | empty | revocation list to consult (local, no network) |
| `GHAT_WEBHOOK_SSL_EXPIRY_WARN_DAYS` | `30` | how near expiry is worth a warning |
| `GHAT_WEBHOOK_SSL_CHECK_OCSP` | `0` | `1` asks the responder about revocation, bounded and soft-fail |
| `GHAT_IDENTITY_SYSTEM` | inferred | `agentplane` (JWTs from the central issuer, verified locally) or `local` (the static operator key). Unset follows what the deployment configured: an issuer means `agentplane`, anything else `local`; `local` with no key is the unauthenticated development fallback. One deployment selects one system |
| `GHAT_IDENTITY_OAUTH_ISSUER` | empty | the authorization server whose tokens this service verifies (cached JWKS, never a call back to the issuer on the request path). Required when the system is `agentplane` |
| `GHAT_IDENTITY_OAUTH_AUDIENCE` | `ghat` | the `aud` a token must carry |
| `GHAT_IDENTITY_OAUTH_JWKS_URI` | issuer + `/protocol/openid-connect/certs` | where the issuer publishes its signing keys |
| `GHAT_IDENTITY_RESOURCE` | `<GHAT_PUBLIC_URL>/mcp` | this surface's RFC 8707 resource identifier, e.g. `https://tracker-mcp.example.com:8001/mcp`. **Required when MCP is public**: it derives the Host/Origin allowlist the SDK enforces |
| `GHAT_ACCESS_COOKIE` | `RHOSOCIAL_ACCESS` | the browser session cookie the web listener reads, as the user-facing app sets it. Change it only when the deployment renames the cookie the whole stack shares |
| `GHAT_MCP_ALLOWED_HOSTS` | empty | extra `Host` values (comma-separated, `example.com:*` for a wildcard port). Defaults to the resource's host plus loopback |
| `GHAT_MCP_ALLOWED_ORIGINS` | empty | extra `Origin` values. Defaults to the resource's origin; only checked when a request carries an `Origin` |
| `GHAT_DEFAULT_EVENTS` | `workflow_run,workflow_job` | subscribed events |
| `GHAT_WAIT_MAX_SECONDS` | `300` | ceiling for one `wait_for_run` or `wait_for_job` call |
| `GHAT_LOG_CAPTURE` | `1` | capture step logs at all; `0` falls back to merged job logs |
| `GHAT_LOG_CAPTURE_WINDOW_MINUTES` | `60` | how long after completion a capture is still attempted (measured: GitHub stops the split between 56 and 70 minutes) |
| `GHAT_LOG_CAPTURE_RETRIES` | `6` | attempts while the archive is still filling |
| `GHAT_LOG_CAPTURE_RETRY_DELAY_SECONDS` | `60` | seconds between them. These four are the **read path** budget; the capture queue has its own, see the `GHAT_CAPTURE_*` rows below |
| `GHAT_CAPTURE_WORKER_ENABLED` | `0` | start the capture queue's consumer in this process. Off by default: the webhook is always a producer, and exactly one process of a deployment should consume |
| `GHAT_CAPTURE_WORKERS` | `1` | capture loops (concurrent downloads) per consuming process |
| `GHAT_CAPTURE_FRESHNESS_SECONDS` | `900` | a target captured this recently is not queued again |
| `GHAT_CAPTURE_MAX_ATTEMPTS` | `3` | claims of one queue row before it is dropped |
| `GHAT_CAPTURE_TIMEOUT_SECONDS` | `120` | wall-clock budget of one download |
| `GHAT_CAPTURE_HEARTBEAT_SECONDS` | `15` | lease renewal and cancellation-check interval |
| `GHAT_CAPTURE_RETENTION_DAYS` | `7` | finished queue rows older than this are deleted by the worker's retention sweep |
| `GHAT_CAPTURE_WEBHOOK_RETRIES` | `3` | retries inside one archive download |
| `GHAT_CAPTURE_WEBHOOK_RETRY_DELAY_SECONDS` | `5` | seconds between those retries |
| `GHAT_INITDB` | `auto` | `auto` / `force` / `skip` |
| `GHAT_INITDB_DIR` | `/docker-entrypoint-init.d` | where the init scripts live |
| `GHAT_LEGACY` | `0` | `1` = `GHAT_INITDB=skip` |
| `GHAT_BOOTSTRAP_PAT` | empty | PAT injected on first boot |
| `GHAT_BOOTSTRAP_PAT_FILE` | empty | read the PAT from a file, so it never appears in `docker inspect` |
| `GHAT_BOOTSTRAP_PAT_NAME` | `default` | credential alias |
| `GHAT_BOOTSTRAP_PROBE_REPO` | empty | `owner/repo` used to verify Actions write access |
| `GHAT_IMAGE` | published image | the image compose uses |
| `GHAT_WEBHOOK_PORT_HOST` | `18080` | host-published webhook port |
| `GHAT_MCP_PORT_HOST` | `8001` | host-published MCP port |
| `GHAT_BUILD_REVISION` | empty | written by the image build; reported by `/livez`, `/readyz` and `ci_status` |
| `GHAT_BUILD_NUMBER` | empty | the publishing workflow's run number |
| `GHAT_BUILD_BUILT_AT` | empty | build timestamp, ISO 8601 UTC |

### Deprecated identity names

One release keeps these spellings working, mapped onto the canonical block above
in one place (`config.IdentitySettings`). A canonical name holding a non-empty
value wins; a blank canonical value counts as unset, so a deployment that only
exports the old spelling keeps running.

| deprecated | replaced by |
|---|---|
| `GHAT_OAUTH_ISSUER` | `GHAT_IDENTITY_OAUTH_ISSUER` |
| `GHAT_OAUTH_AUDIENCE` | `GHAT_IDENTITY_OAUTH_AUDIENCE` |
| `GHAT_RESOURCE_URL` | `GHAT_IDENTITY_RESOURCE` |
| `GHAT_PUBLIC_BASE_URL` | `GHAT_PUBLIC_URL` |

`GHAT_MCP_ALLOWED_HOSTS` / `GHAT_MCP_ALLOWED_ORIGINS` are **not** aliases: they
stay as explicit overrides of the transport allowlist.

