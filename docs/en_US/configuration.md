# Configuration

Every setting comes from an environment variable; the service has no config file.
The time zone is fixed to UTC: every connection scope runs
`SET TIME ZONE 'UTC'`, because the columns are `timestamptz` and the returned
values follow the session time zone, which is the server's setting.

Every application variable is `<BRAND>_GHAT_<FIELD>`: `<BRAND>` comes from `APP_BRAND` (default
`RHOSOCIAL`), so `APP_BRAND=ACME` yields `ACME_GHAT_*`.

| Variable | Default | Meaning |
|---|---|---|
| `RHOSOCIAL_GHAT_DB_HOST/PORT` | `localhost:5432` (in compose: `postgres:5432`) | PostgreSQL coordinates |
| `RHOSOCIAL_GHAT_DB_USER/PASSWORD/NAME` | `root` / `password` / `test_db` | database account |
| `RHOSOCIAL_GHAT_DB_SSLMODE` | `prefer` | libpq sslmode |
| `RHOSOCIAL_GHAT_DB_SCHEMA` | `ghat` | the PostgreSQL schema this service owns; selected once at connect time as the session's `search_path` (`<schema>,public`) |
| `RHOSOCIAL_GHAT_POOL_MIN/MAX` | `1` / `10` | pool; scoped **per database operation** — a controller wraps each SQL statement in `async with self.connection()`. `wait_for_run` holds no connection while waiting on GitHub; only concurrent SQL needs a slot |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET` | empty | **required in `local` mode**: the HMAC secret of the signed browser session |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_COOKIE` | `GHAT_SESSION` | host-only session cookie name |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECURE` | `true` | the session cookie's `Secure` flag |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_MAX_AGE` | `28800` | signed-session lifetime, seconds |
| `RHOSOCIAL_GHAT_LOCAL_CSRF_COOKIE` | `GHAT_CSRF` | the login form's double-submit cookie |
| `RHOSOCIAL_GHAT_AUTH_CACHE_TTL_SECONDS` | `30` | lifetime of the auth snapshot. `0` disables the cache and falls back to the per-request lookup (a rollback switch); see the [probes section of operations](operations.md#probes) |
| `RHOSOCIAL_GHAT_AUTH_CACHE_MAX_ENTRIES` | `50000` | cap on repositories in the snapshot; exceeding it is reported, not silently dropped |
| `RHOSOCIAL_GHAT_AUTH_CACHE_REFRESH_BACKOFF_SECONDS` | `5` | how long a failed refresh waits before another request may retry |
| `RHOSOCIAL_GHAT_WEBHOOK_MAX_BODY_BYTES` | `26214400` | max delivery body (25 MB); larger is refused |
| `RHOSOCIAL_GHAT_WEBHOOK_READ_TIMEOUT_SECONDS` | `10` | timeout for reading one delivery body; overtime is refused |
| `RHOSOCIAL_GHAT_PAT_NAME` | `default` | default credential alias |
| `RHOSOCIAL_GHAT_REST_HOST/PORT` | `0.0.0.0:8000` | REST listener |
| `RHOSOCIAL_GHAT_MCP_HOST/PORT` | `0.0.0.0:8001` | MCP listener |
| `RHOSOCIAL_GHAT_WEBHOOK_HOST/PORT` | `0.0.0.0:18080` | webhook listener |
| *(webhook secret)* | — | **Not an environment variable.** Each repository
  has its own secret in `ghat_repo_webhook_secrets`; `repo subscribe` generates one when the
  repository has none (or accepts `--webhook-secret-file`) and pushes it to the hook.
  `webhook rotate-secret --name owner/repo` is the explicit rotation path. A repository without
  one is refused with `secret_not_configured`. |
| `RHOSOCIAL_GHAT_WEBHOOK_URL` | empty | **the full public webhook URL**, including the mapped port, e.g. `https://tracker.example.com:18080/webhooks/github`. Read once at startup; an empty value makes hook registration fail. The operator owns the DNS `A` record, the IPv4 route/port mapping and the TLS certificate; the service never creates them |
| `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS` | 21600 | a trigger probes the channel with one ping only when no delivery arrived within this many seconds; no background timer |
| `RHOSOCIAL_GHAT_PUBLIC_URL` | empty | the deployment's own absolute URL: prefix for absolute action URLs, the default basis of the MCP resource, and the hostname the webhook certificate is checked against |
| `RHOSOCIAL_GHAT_REST_PUBLIC_URL` | empty | the REST/web surface's canonical origin when MCP and REST are published under different hostnames. The "add a repository" hint uses it; it falls back to `RHOSOCIAL_GHAT_PUBLIC_URL` |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE/KEYFILE` | empty | webhook TLS; empty means plain HTTP |
| `RHOSOCIAL_GHAT_REST_SSL_CERTFILE/KEYFILE` | empty | REST TLS; empty means plain HTTP |
| `RHOSOCIAL_GHAT_MCP_SSL_CERTFILE/KEYFILE` | empty | MCP TLS; empty means plain HTTP |
| `RHOSOCIAL_GHAT_WEB_ASSET_BASE_URL` | empty | base URL the shared webui stylesheets (`tokens.css`, `base.css`) are linked from; empty serves them from this process at `/static/webui`. The local mount stays either way |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_HOSTNAME` | empty | hostname the certificate is checked against; empty derives it from `RHOSOCIAL_GHAT_PUBLIC_URL` / `RHOSOCIAL_GHAT_WEBHOOK_URL`, and skips the check when there is neither |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CAFILE` | empty | extra trust anchor, for a private CA. Also the workaround for a chain that ends in a cross-signed root the machine's store does not carry: point it at the same fullchain and the served root joins the anchors |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CRLFILE` | empty | revocation list to consult (local, no network) |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_EXPIRY_WARN_DAYS` | `30` | how near expiry is worth a warning |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CHECK_OCSP` | `0` | `1` asks the responder about revocation, bounded and soft-fail |
| `RHOSOCIAL_GHAT_IDENTITY_SYSTEM` | inferred | `agentplane` (JWTs from the central issuer, verified locally: the MCP listener, the REST listener's `Authorization: Bearer` and the Web session cookie) or `local` (the standalone identity: its own login form, a signed session cookie, and opaque local tokens). Unset follows what the deployment configured: an issuer means `agentplane`, anything else `local`. One deployment selects one system |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` | empty | the authorization server whose tokens this service verifies (cached JWKS, never a call back to the issuer on the request path). Required when the system is `agentplane` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` | `ghat` | the `aud` a token must carry |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_JWKS_URI` | issuer + `/protocol/openid-connect/certs` | where the issuer publishes its signing keys |
| `RHOSOCIAL_GHAT_IDENTITY_RESOURCE` | `<RHOSOCIAL_GHAT_PUBLIC_URL>/mcp` | this surface's RFC 8707 resource identifier, e.g. `https://tracker-mcp.example.com:8001/mcp`. **Required when MCP is public**: it derives the Host/Origin allowlist the SDK enforces |
| `RHOSOCIAL_GHAT_ACCESS_COOKIE` | `RHOSOCIAL_ACCESS` | the browser session cookie the web listener reads, as the user-facing app sets it. Change it only when the deployment renames the cookie the whole stack shares |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_HOSTS` | empty | extra `Host` values (comma-separated, `example.com:*` for a wildcard port). Defaults to the resource's host plus loopback |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_ORIGINS` | empty | extra `Origin` values. Defaults to the resource's origin; only checked when a request carries an `Origin` |
| `RHOSOCIAL_GHAT_DEFAULT_EVENTS` | `workflow_run,workflow_job` | subscribed events |
| `RHOSOCIAL_GHAT_WAIT_MAX_SECONDS` | `300` | ceiling for one `wait_for_run` or `wait_for_job` call; also the cap on `task_wait`'s `timeout_seconds` |
| `RHOSOCIAL_GHAT_TASK_WEB_URL` | empty | where a browser reaches the task pages; task URLs are built on it. Empty means the task tools are not offered |
| `RHOSOCIAL_GHAT_TASK_TTL_SECONDS` | `900` | how long a task stays actionable; past it a pending task reads `expired` |
| `RHOSOCIAL_GHAT_LOG_CAPTURE` | `1` | capture step logs at all; `0` falls back to merged job logs |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_WINDOW_MINUTES` | `60` | how long after completion a capture is still attempted (measured: GitHub stops the split between 56 and 70 minutes) |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_RETRIES` | `6` | attempts while the archive is still filling |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_RETRY_DELAY_SECONDS` | `60` | seconds between them. These four are the **read path** budget; the capture queue has its own, see the `RHOSOCIAL_GHAT_CAPTURE_*` rows below |
| `RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED` | `0` | start the capture queue's consumer in this process. Off by default: the webhook is always a producer, and exactly one process of a deployment should consume |
| `RHOSOCIAL_GHAT_CAPTURE_WORKERS` | `1` | capture loops (concurrent downloads) per consuming process |
| `RHOSOCIAL_GHAT_CAPTURE_FRESHNESS_SECONDS` | `900` | a target captured this recently is not queued again |
| `RHOSOCIAL_GHAT_CAPTURE_MAX_ATTEMPTS` | `3` | claims of one queue row before it is dropped |
| `RHOSOCIAL_GHAT_CAPTURE_TIMEOUT_SECONDS` | `120` | wall-clock budget of one download |
| `RHOSOCIAL_GHAT_CAPTURE_HEARTBEAT_SECONDS` | `15` | lease renewal and cancellation-check interval |
| `RHOSOCIAL_GHAT_CAPTURE_RETENTION_DAYS` | `7` | finished queue rows older than this are deleted by the worker's retention sweep |
| `RHOSOCIAL_GHAT_CAPTURE_WEBHOOK_RETRIES` | `3` | retries inside one archive download |
| `RHOSOCIAL_GHAT_CAPTURE_WEBHOOK_RETRY_DELAY_SECONDS` | `5` | seconds between those retries |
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
| `RHOSOCIAL_GHAT_BUILD_REVISION` | empty | written by the image build; reported by `/livez`, `/readyz` and `ci_status` |
| `RHOSOCIAL_GHAT_BUILD_NUMBER` | empty | the publishing workflow's run number |
| `RHOSOCIAL_GHAT_BUILD_BUILT_AT` | empty | build timestamp, ISO 8601 UTC |

**Identity mode is a deploy-time choice.** `RHOSOCIAL_GHAT_IDENTITY_SYSTEM` selects `local` or
`agentplane` once, at assembly; the two are mutually exclusive, and there is no per-request fallback
or anonymous mode. `local` requires `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET`; `agentplane` requires an
issuer. An identity is never an input to a domain action, and the application keeps no shared
tables or foreign keys with the identity store — only an opaque `(issuer, kind, subject)` key.

**Webhook reachability is not a setting the service can satisfy by itself.** `GHAT_WEBHOOK_URL`
must be the public URL the operator has already made reachable (DNS `A`, IPv4 route, mapped port,
TLS). GitHub delivers webhook events over IPv4; an `AAAA` record may serve other IPv6 clients but
is not the webhook path. If the URL is not reachable, `webhook_register` still writes the GitHub
hook, and the passive check reports `failed` until the operator fixes NAT/DNS. `webhook reconcile`
and `webhook ping-all` are one-shot operator commands; there is no watchdog.


