# python-github-actions-tracker

[![Test and lint](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Publish docs](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A self-hosted service that lets a coding agent or a script inspect, trigger and
wait for GitHub Actions CI. GitHub stays the source of truth; the service keeps
a local history of runs, jobs and logs, so repeated reads do not spend API quota
and logs stay searchable after GitHub's retention window.

English | [简体中文](README.zh-CN.md)

## Two ways to run it: standalone and console

This is a RhoSocial domain application. Every domain application in the set runs
in exactly one of two modes, fixed when the deployment is assembled:

| | **Standalone** (`local`) | **Console** (`agentplane`) |
|---|---|---|
| Who it is for | one person, a small fixed team, an offline or edge deployment | an organization with Keycloak, user_app and console |
| Sign-in | username and password on the application's own login page | Keycloak OIDC |
| Browser session | host-only signed cookie, revoked by `session_epoch` | parent-domain `RHOSOCIAL_ACCESS` cookie |
| REST and MCP credential | opaque local token, stored as a hash | short-lived JWT, verified locally with cached JWKS |
| RFC 9728 metadata | `404` (there is no issuer to discover) | `200`, naming Keycloak |
| Users and roles | this deployment's own schema | console / user_app; the tracker stores no user or role tables |
| Cross-application SSO | none | shared with the other domain applications |

The configuration value is `local` or `agentplane`; **standalone** and
**console** name the two deployment shapes. One codebase implements both, but
the mode is fixed at startup and is never selected per request. Switching modes
means a new deployment with a different identity schema, not an in-place
upgrade.

Both modes offer the same delegated links for binding or rotating a PAT and for
registering repository access. The only difference is the login behind the page:
the tracker's own login page in standalone, Keycloak in console. Subject
binding, the browser session check, CSRF and step-up are identical. An operator
can also do the same work directly with the CLI (`credential pat add`,
`repo subscribe`) without issuing a link.

## What it gives you

- **A clear answer to "what failed?"** — `get_run` names the failed job,
  `get_job` names its steps, `get_job_log` returns the text. You do not have to
  read a whole run to find one step.
- **Trigger and wait without a polling loop** — `trigger_workflow` starts a run;
  `wait_for_run` waits for it with a timeout sized from that workflow's own
  history; `rerun_run` can repeat only the failed jobs.
- **A searchable history** — runs, jobs and logs are ordinary rows in
  PostgreSQL. A log remains readable after GitHub's retention window, and
  searching it does not spend API quota.
- **A measured permission, per repository** — a PAT's Actions permission is
  repository-scoped. The service probes it per `(credential, repository)` and
  reports `trigger_allowed` one repository at a time. Unknown is not treated as
  permission.
- **Low-latency notifications, with an honest fallback** — a webhook makes the
  completion event arrive sooner, but a missed delivery only costs latency:
  reads backfill from GitHub. The channel is checked passively when a trigger
  runs; it is never repaired behind your back.
- **The same actions through MCP, REST and the CLI** — the Web surface carries
  the one-time confirmation pages. A protocol adapter only translates.

## Quick start

### Standalone

Use this when one person or a small fixed group runs the tracker and no Keycloak
is wanted.

Requirements: Python 3.10+, PostgreSQL, and the standalone identity package
(`rhosocial-user`, plus the `rar-user` CLI from the user application package).

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e . -e ".[local-identity]"
```

Set the database and the standalone identity:

```bash
export RHOSOCIAL_GHAT_DB_HOST=127.0.0.1
export RHOSOCIAL_GHAT_DB_PORT=5432
export RHOSOCIAL_GHAT_DB_USER=tracker
export RHOSOCIAL_GHAT_DB_PASSWORD=change-me
export RHOSOCIAL_GHAT_DB_NAME=github_actions_tracker
export RHOSOCIAL_GHAT_IDENTITY_SYSTEM=local
export RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET="$(openssl rand -base64 32)"
export RHOSOCIAL_GHAT_LOCAL_SESSION_SECURE=false   # only for loopback HTTP
```

Create the schema, the first account and a local token. The identity CLI must
point at the same database and schema as the tracker:

```bash
rhosocial-github-actions-tracker-db init
rar-user user create --username admin --password 'change-me'
rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read,ghat.credentials:write,ghat.repos:write
```

Start the listeners:

```bash
rhosocial-github-actions-tracker serve all
# or one listener at a time:
#   serve rest      REST API          :8000
#   serve web       login + links     :8002
#   serve mcp       MCP               :8001
#   serve webhook   GitHub callback   :18080
```

Sign in on the tracker's own login page (`serve web`). No Keycloak, no console
and no parent-domain cookie are involved. Delegated links point at
`http://127.0.0.1:8002` unless `RHOSOCIAL_GHAT_DELEGATED_WEB_URL` names the
address browsers should actually use.

### Console

Use this when the tracker is one application in an organization that already
runs Keycloak, user_app and console.

Prerequisites: a Keycloak realm with a client and audience for this tracker,
user_app and console, and a PostgreSQL database.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .
```

```bash
export RHOSOCIAL_GHAT_DB_HOST=127.0.0.1
export RHOSOCIAL_GHAT_DB_PORT=5432
export RHOSOCIAL_GHAT_DB_USER=tracker
export RHOSOCIAL_GHAT_DB_PASSWORD=change-me
export RHOSOCIAL_GHAT_DB_NAME=github_actions_tracker
export RHOSOCIAL_GHAT_IDENTITY_SYSTEM=agentplane
export RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER=https://id.example.com/realms/rhosocial
export RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE=ghat
export RHOSOCIAL_GHAT_IDENTITY_RESOURCE=https://tracker.example.com/mcp
export RHOSOCIAL_GHAT_ACCESS_COOKIE=RHOSOCIAL_ACCESS
export RHOSOCIAL_GHAT_LOGIN_URL=https://user.example.com/auth/login
export RHOSOCIAL_GHAT_WEBHOOK_URL=https://tracker.example.com/webhooks/github
```

```bash
rhosocial-github-actions-tracker-db init
rhosocial-github-actions-tracker serve all
```

`serve all` runs all four listeners (`rest` 8000, `web` 8002, `mcp` 8001,
`webhook` 18080); `serve rest|web|mcp|webhook` runs one of them. Users come
from user_app and console; the tracker stores no local accounts.
Sign in through the organization's login, and verify the Keycloak JWT locally
with the configured issuer and audience.

## Connect a coding agent

Point an MCP client at the listener:

```jsonc
{
  "mcp": {
    "servers": {
      "github-actions-tracker": {
        "type": "remote",
        "url": "https://tracker.example.com/mcp"
      }
    }
  }
}
```

**Standalone** expects a local token. Issue it with the scopes the agent needs
and send it as a bearer header (`oauth: false`):

```jsonc
"headers": { "Authorization": "Bearer <local token>" }
```

Reads need `ghat.status:read` and `ghat.runs:read`; PAT links need
`ghat.credentials:write`; repository registration needs `ghat.repos:write`.

**Console** uses the client's OAuth flow against Keycloak; the configuration
keeps no token. The token must carry the `ghat` audience and the scopes of the
tools the agent should use.

Start with `ci_status` to see what the caller may do, then `find_runs` and
`get_run`. A PAT is never typed into a chat: `delegated_request` gives the
person a one-time page.

## Webhooks: automatic registration, passive health

Subscribing a repository creates or updates its GitHub hook automatically, using
the operator-configured `RHOSOCIAL_GHAT_WEBHOOK_URL` — the complete public URL,
including the mapped port. A trigger then reports the passive channel state:

- `fresh` — a delivery arrived within `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS`
  (default six hours); no extra GitHub call was made;
- `pinged` — the channel had been silent, so one ping was sent;
- `failed` — the ping did not work. Registering or removing the hook remains the
  user's decision.

The service never creates DNS records, certificates or NAT/UPnP/router
mappings, and never talks to a gateway. In an IPv4 internal deployment, choosing
the public address, publishing an `A` record and forwarding the webhook port are
the operator's job. GitHub's webhook deliveries are IPv4; an `AAAA` record may
serve IPv6 clients generally but is not the GitHub path.

`webhook_register` and `webhook_unregister` are explicit MCP actions; there is no
watchdog, no scheduled task and no background polling.

## Documentation

Read online: <https://rhosocial.github.io/python-github-actions-tracker/> ·
[简体中文](https://rhosocial.github.io/python-github-actions-tracker/zh_CN/)

- [Installation](docs/en_US/installation.md),
  [Configuration](docs/en_US/configuration.md),
  [Deployment](docs/en_US/deployment.md), [Operations](docs/en_US/operations.md)
- [Features](docs/en_US/features.md), [MCP](docs/en_US/mcp.md),
  [REST](docs/en_US/rest.md), [CLI](docs/en_US/cli.md),
  [Logs](docs/en_US/logs.md)
- The shared developer guide for domain applications is in
  `python-agentplane`:
  [docs/domain-app-developer-guide.md](https://github.com/rhosocial/python-agentplane/blob/main/docs/domain-app-developer-guide.md).

## License

[Apache License 2.0](LICENSE).
