# python-github-actions-tracker

[![Test and lint](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Publish docs](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

A self-hosted service that lets a coding agent or a script inspect, trigger and
wait for GitHub Actions CI. GitHub remains the source of truth; the service
keeps a local history of runs, jobs and logs, so repeated reads do not spend API
quota and logs stay searchable after GitHub's retention window.

English | [简体中文](README.zh-CN.md)

## Two deployment modes: standalone and console

This is a RhoSocial domain application. Like every domain application in this
set, it runs in exactly one of two modes, chosen when the deployment is
assembled:

| | **Standalone** (`local`) | **Console** (`agentplane`) |
|---|---|---|
| Who it is for | one person, a small fixed team, an offline or edge deployment | an organization with Keycloak, user_app and console |
| Sign-in | username and password on the application's own login surface | Keycloak OIDC |
| Browser session | host-only signed cookie, revoked by `session_epoch` | parent-domain `RHOSOCIAL_ACCESS` cookie |
| REST and MCP credential | opaque local token, stored as a hash | short-lived JWT, verified locally with cached JWKS |
| RFC 9728 metadata | `404` (there is no issuer to discover) | `200`, naming Keycloak |
| Users, roles and groups | this deployment's own schema | console / user_app; the tracker stores no user or role tables |
| Cross-application SSO | none | shared with the other domain applications |

The configuration value is `local` or `agentplane`; **standalone** and
**console** name the two deployment shapes. One codebase implements both, but
the mode is fixed at startup and is never selected per request. Switching modes
means a new deployment with a different identity schema, not an in-place
upgrade.

Choose **standalone** when one person or a small fixed group runs the tracker
and no external identity provider is wanted. Choose **console** when the tracker
is one application in an organization that already runs Keycloak and the
console: sign-in, users and roles come from that system.

Both modes expose the same delegated links: binding or rotating a PAT, and
registering or removing a repository. The only difference is the sign-in behind
the page — the application's own username/password login in standalone,
Keycloak in console. The link's subject binding, session check, CSRF token and
step-up requirement are identical. An operator can also perform the same steps
directly with the CLI (`credential pat add`, `repo subscribe`) without issuing
a link.

## What it does

| You want to... | Use |
|---|---|
| see the latest CI of a repository | `list_repos`, `find_runs`, `get_run` |
| find the job and step that failed | `get_run` gives the job roster; `get_job` gives its steps |
| read one failed step, or search a whole job log | `get_job_log`, `search_job_log` |
| trigger a workflow, or re-run only its failed jobs | `trigger_workflow`, `rerun_run` |
| wait for completion without a polling loop | `wait_for_run`, bounded and sized from the workflow's own history |
| keep a searchable history | PostgreSQL storage; runs, jobs and logs are ordinary rows |
| let an agent do this | MCP over Streamable HTTP |
| use it from a script or a terminal | REST and the CLI |
| confirm a sensitive change in a browser | the one-time delegated confirmation page |

The same operations are exposed through MCP, REST and the CLI; the Web surface
carries the confirmation pages. A protocol adapter only translates.

## How it works

- **GitHub is authoritative for run state.** A question about a run, its jobs or
  a log goes back to GitHub; the local database is history, not a substitute
  answer. Reads backfill what a missed webhook would have pushed.
- **Webhooks lower latency; they are not required for correctness.** A
  subscription registers the repository's secret and creates or updates the
  GitHub hook with the configured public webhook URL. A trigger checks the
  channel passively and reports `fresh` / `pinged` / `failed`; it never repairs
  the hook behind your back. `webhook_register` and `webhook_unregister` are
  explicit choices.
- **A write permission is measured per repository.** A PAT's Actions permission
  is repository-scoped. The service stores the probe result per
  `(credential, repository)` and reports `trigger_allowed` one repository at a
  time. "Unknown" is not treated as permission.
- **Sensitive changes go through the browser.** Binding or rotating a PAT, or
  registering a repository, produces a one-time link. The link is bound to one
  subject; the page also checks the browser session and a CSRF token, and may
  require a recent sign-in (step-up). Secrets are typed on the page and never
  travel through MCP.

## Quick start

Requirements: Python 3.10+ and PostgreSQL for persistence.

```bash
# 1. create the database and the service schema (the database must exist first)
rhosocial-github-actions-tracker-db init

# 2. start an MCP listener
rhosocial-github-actions-tracker serve mcp --host 127.0.0.1 --port 8001
```

Set the database coordinates (`RHOSOCIAL_GHAT_DB_*`) and the identity block
before starting. In standalone mode the local session secret is required; in
console mode the issuer, audience and JWKS coordinates are. The
[installation page](docs/en_US/installation.md) has the full matrix; the
published container images already contain the runtime.

## Connect an agent

Point an MCP client at `http://127.0.0.1:8001/mcp`:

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

In standalone mode the endpoint expects a local token: issue one with
`rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read` and
send it as `Authorization: Bearer <token>`. Add `ghat.credentials:write` when
the agent should issue PAT links, and `ghat.repos:write` for repository
registration; the read scopes alone cannot issue a delegated link. In console
mode the client signs in through Keycloak and keeps no token in its
configuration.

Start with `ci_status` to see what the caller may do, then `find_runs` and
`get_run`. Do not ask a person for a PAT in chat: `delegated_request` gives them
a one-time page to type it.

## Webhooks and the network boundary

Subscribing a repository creates or updates its hook automatically, using the
operator-configured `RHOSOCIAL_GHAT_WEBHOOK_URL` — the complete public URL,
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

## Documentation

Read online: <https://rhosocial.github.io/python-github-actions-tracker/> ·
[简体中文](https://rhosocial.github.io/python-github-actions-tracker/zh_CN/)

- [Features](docs/en_US/features.md), [MCP](docs/en_US/mcp.md),
  [REST](docs/en_US/rest.md), [CLI](docs/en_US/cli.md),
  [Logs](docs/en_US/logs.md)
- [Installation](docs/en_US/installation.md),
  [Configuration](docs/en_US/configuration.md),
  [Deployment](docs/en_US/deployment.md), [Operations](docs/en_US/operations.md)
- The shared developer guide for domain applications is in
  `python-agentplane`:
  [docs/domain-app-developer-guide.md](https://github.com/rhosocial/python-agentplane/blob/main/docs/domain-app-developer-guide.md).

## License

[Apache License 2.0](LICENSE).
