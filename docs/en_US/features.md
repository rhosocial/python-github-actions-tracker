# Features

## Three object layers, one tool each

There is exactly one path from a failing run to the failing step:

```
get_run(run_id)               → the run and its job roster
get_job(job_id)               → one job with every step (status, conclusion, has_log)
get_job_log(job_id, step=N)   → that step's text
get_job_log(job_id)           → the failed steps of a failed job, or the merged document
get_job_log(job_id, whole_job=true)   → the merged document, explicitly
get_run_failed_logs(run_id)   → the failed steps of every failed job, grouped by text
```

- Steps belong to `get_job` only: `get_run` has no `include_steps` and no failure block.
- `failed_steps_only=true` is a batch convenience, not a second way to decide which
  step failed.
- A failed job read without a scope starts at its failed steps (`scoped_to_failed: true`);
  the scope comes from the step conclusions, not from the text.
- A passing job is not pushed to read logs — `has_log` is still honestly `true`.

## A run explains itself

One commit often has two runs (`test.yml` and `changelog-check.yml`), so `find_runs` /
`recent_runs` / `get_run` all carry four groups of identity. Miss one and a caller
can make the wrong decision:

| Group | Fields | Answers |
|---|---|---|
| Which workflow | `workflow: {name, path}` | tells the two runs on one sha apart |
| Which commit | `commit: {sha, message, author, committed_at}` | `author` wrote the code; `actor` triggered the run |
| Which PR | `pr_number`, `base_ref` | trace a run back to its PR and target branch |
| Where the code came from | `head_repo`, `display_title` | a fork PR's code is not in this repo; the title is GitHub's one-line summary |

`base_ref` is backfilled, not native to a run: GitHub stops returning `base.ref`
with a run once the PR closes, so a run can show `pr_number` with a null `base_ref`.
Reading a single run queries that PR once and writes it back, so it is never fetched
again.

## Two log sources

| Source | Content | Availability |
|---|---|---|
| `GET /actions/jobs/{id}/logs` | a job's merged text | any time within 90 days, stored in `ghat_job_logs` |
| `GET /actions/runs/{id}/logs` | zip: merged file + `<job>/<step no>_<name>.txt` | GitHub serves the split for about an hour after the run finishes |

**The hour is a fetching deadline, not a retention limit.** Text fetched into
`ghat_step_logs` is ordinary data, readable forever.

## Naming a workflow: path, file name or id

A display name is not a reference. `name:` lives in the workflow file, so the same
file can carry a different name on every branch. Use the path or the id. For example,
`vistart/Dockerfiles`' `build_and_deploy.yml` has appeared as "php - Build and Deploy",
"vlmcsd - Build and Deploy" and "ubuntu - Build and Deploy".

`ghat_workflows.workflow_id = 0` means **unresolved**, never "all workflows": a
workflow filter triggers a source-of-truth lookup and writes the id back; if it
cannot be resolved, `workflow_not_found` is raised. Silently dropping the filter
would hand the caller everything while they believed it was filtered.

## Failure

Only `FAILED_CONCLUSIONS` count. `conclusion = null` is GitHub still materializing
metadata, not a failure.

## Webhooks lower latency; they are not the truth

A delivery can be lost and a run is often created outside this service, so every
run-level read asks GitHub again. When GitHub cannot answer, the service reports
that — it never degrades to a cached answer.

`repo subscribe` already does the application-side work: it generates or keeps
the repository's secret and creates or updates the GitHub hook with that secret
and the configured `RHOSOCIAL_GHAT_WEBHOOK_URL` (`--no-hook` opts out). CLI,
REST and the agentplane action take the same path. A GitHub refusal (no
Administration write) leaves the secret pending and shows it once; that is not
an automatic repair.

Health is passive, with no background timer. `trigger_workflow` and `rerun_run`
return a `webhook` block: `fresh` when a delivery arrived within
`RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS` (default 21600, six hours), `pinged`
when the channel was silent and one GitHub ping was sent, `failed` when the ping
did not work. A failure is reported, never repaired. The user chooses
`webhook_register` or `webhook_unregister`; both are explicit MCP actions
requiring `ghat.credentials:write`, neither is a delegated link, and neither
carries a secret. `webhook reconcile` and `webhook ping-all` are operator one-shot
CLI commands, not a watchdog.

## Two identity modes, one domain core

The deployment assembles one identity mode and keeps it: `local` or
`agentplane`. The business core never changes.

| | `local` (standalone) | `agentplane` (console) |
|---|---|---|
| Browser sign-in | `rhosocial.user.identity.web.LocalLoginSurface`: username and password | Keycloak OIDC |
| Browser cookie | host-only signed session cookie, with `session_epoch` | parent-domain `RHOSOCIAL_ACCESS` |
| REST / MCP credential | opaque local token, stored as a hash | short-lived Keycloak JWT, verified locally |
| RFC 9728 metadata | `404` — there is no external issuer to advertise | `200`, pointing at Keycloak |
| Identity tables | in the application's own schema | no identity-store user/role tables; `ghat_users` is only the app's opaque owner mapping, not a copy of the issuer's directory |
| SSO | none across apps | the console's realm |

The mode is a deploy-time choice with no runtime fallback. Identity is never an
input to a domain action; the service keeps an opaque `(issuer, kind, subject)`
owner key, and no shared tables or foreign keys with an identity store.

## A permission is measured, not assumed

A fine-grained PAT's Actions permission is repository-scoped, so a
credential-level `can_write_actions` is not permission on every repository.
Probe results live in `ghat_credential_repository_capabilities`, unique per
`(credential, repository)`. `ci_status.trigger_scope` reports `trigger_allowed`
per repository: true only after a measured Actions write, false after a measured
refusal, and unknown when no row exists — reported false with `capability not
measured for this repository`.

`add_pat` probes the first repository the user registered. A failed probe leaves
the credential in place and the capability unknown. `credential pat refresh
--name … --probe-repo owner/repo` records another repository's answer; before
calling `trigger_workflow`, read the tool's capability report. The tracker
cannot mint or rotate a PAT — GitHub has no API for that — so the PAT arrives
through a delegated link and `update_pat` is a secure hand-off where the user
creates and pastes the new token.

## The automation boundary

Automatic, because the service owns it: the hook and secret on a successful
`repo subscribe`; the passive `webhook` check and the explicit
`webhook_register` / `webhook_unregister` actions; credential probing and
per-repository capability recording; delegated-link lifecycle.

Not automatic, because the operator owns it: the public domain, DNS, TLS
certificates, router/firewall rules, and gateway port forwarding / UPnP / NAT.
The tracker only writes the GitHub hook; it never talks to a gateway and never
creates a DNS record, certificate or port mapping. GitHub's webhook deliveries
are IPv4-only, so the webhook path needs a DNS `A` record and a public IPv4
route; an `AAAA` record may serve IPv6 clients generally but is not the webhook
path. `GHAT_WEBHOOK_URL` must already be the reachable URL, including the real
mapped port. If it is not reachable, `webhook_register` still writes the hook
but cannot make the network work: the passive check reports `failed` until the
operator fixes DNS/NAT/UPnP/firewall.
