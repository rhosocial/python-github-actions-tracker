# python-github-actions-tracker

[![CI](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Image build](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/images.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/images.yml)
[![Docker Pulls](https://img.shields.io/docker/pulls/vistart/github-actions-tracker)](https://hub.docker.com/r/vistart/github-actions-tracker)
[![Docker Image Size](https://img.shields.io/docker/image-size/vistart/github-actions-tracker/latest)](https://hub.docker.com/r/vistart/github-actions-tracker/tags)
[![Python](https://img.shields.io/badge/python-3.15-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-en_US_%2F_zh__CN-green.svg)](https://rhosocial.github.io/python-github-actions-tracker/)

**A self-hosted service that answers "what happened in CI" — over MCP, REST and a CLI.**

It reads GitHub Actions runs, jobs, steps and logs; it does not poll in the
background, does not keep a central token pool, and never treats a cached run as
the truth when GitHub can still answer.

English | [简体中文](README.zh-CN.md)

---

## What you get

| | |
|---|---|
| **Ask once, in any protocol** | `ci_status`, `find_runs`, `get_run`, `get_job`, `get_job_log`, `search_job_log`, `get_run_failed_logs`, `wait_for_run`, `trigger_workflow` — over MCP (Streamable HTTP), REST and a CLI. One flow, three shapes; a model or a script uses the same answers. |
| **A delegated write states its reason** | `delegated_request` and `request_repo_management` act through a one-time browser link, so both require `reason_codes` from a closed, service-owned vocabulary. Empty, unknown or free-text reasons are refused with `delegation.reason_required` / `delegation.reason_unknown`; a selection that does not fit adds `delegation.reason_duplicate` / `delegation.reason_cardinality`. The list is read at call time from `delegated_purposes`, because a vocabulary can change. |
| **Three layers, one step each** | `get_run` names the job that failed, `get_job` names the step, `get_job_log` returns its text. No call answers two layers, so no caller has to know which one it is looking at. A failed job read without a scope starts at its failed steps; `whole_job=true` asks for everything. |
| **One failure in twelve jobs, one group** | `get_run_failed_logs` groups a run's failed-step texts by byte equality: one copy plus the jobs that printed it. Same cause or twelve? One call, and no judgement about meaning. |
| **Step-level logs, kept** | GitHub splits a run into per-step files for about an hour; after that the same endpoint returns one merged document. The service captures the split while it exists, stores it as ordinary rows, and reads it forever. Missed capture is reported honestly — never replaced by another step's text. |
| **Windows that address, not interpret** | `tail`, an explicit line range, or your own regex. `search_job_log` shows context for the *last* matches by default, because a log ends with its conclusion; every position is still reported. No guessing at test summaries or teardown output, because a general tracker cannot know what any project prints. |
| **Trigger and wait, without burning minutes** | `trigger_workflow` dispatches on request; `if_absent=true` answers "this commit already ran" without starting a second run. `rerun_run(failed_only=true)` repeats only the jobs that broke, after a local check that there *are* failed jobs. `wait_for_run` is a bounded long poll whose timeout comes from the workflow's own history. |
| **PostgreSQL, and it says so** | Log tables are partitioned by month so old data is one `DROP TABLE`; a trigram index accelerates searching them (`pg_trgm`, ~1× the log text in disk); the schema is the service's own renderer; the test suite runs against a real server. |
| **A budget from real time, not the queue** | Every run read carries `timings`: the jobs' span, the queue, and the span of the jobs that passed — the numbers a wait is sized from, so a queue behind other repositories does not inflate the p50/p90. `db usage` and `ci_status.storage` report what the database actually holds. |
| **One image, two registries** | `images.yml` publishes the same multi-arch build to Aliyun (`vistart_public/github-actions-tracker`) and Docker Hub (`vistart/github-actions-tracker`), tagged `latest`. Each destination has its own secrets, so either can be absent. It runs only when asked for, and `build.revision` — not a tag — says which build is running. |
| **Metrics in the standard format** | `GET /metrics` on the REST listener answers with the Prometheus text format: webhook deliveries, GitHub calls by status code, tool calls by outcome, connection-pool gauges via `ci_status.health`. Process-local counters; sum across instances in the scraper. |

## Why you would use it

Three different things, and the third is the easiest to underestimate.

- **Context**: a 4,000-line job log becomes `grep` and a few lines of context; a
  12-job matrix becomes a 12-line roster. Some of that log does not fit in a
  context window at all, so the choice is not cheaper but possible.
- **Time**: `wait_for_run` is one bounded call instead of a polling loop;
  `cancel_run` and `if_absent=true` stop minutes you would otherwise spend, and
  `trigger_workflow` returns p50/p90 so you can decide what to wait for.
- **Wrong conclusions**: `attempt`/`is_latest` separates a capacity blip from a
  broken backend; `has_log` plus `reason` separates "no output" from "nothing was
  captured"; `ci_status.health.alerts` reports its own silent degradation as an
  executable list.

For the long version — including an operator's measured session and what we saw
using the service on itself — see [What it saves](docs/en_US/value.md).

## The advantage of a local cache

Once a log is stored, reading it is a local query — and a local query is cheap,
repeatable, and parallel:

- **Filters are local.** `find_runs` narrows by commit, pull request, branch,
  workflow file or status against stored rows; `recent_runs` answers for sixteen
  repositories in one call. None of that spends GitHub quota.
- **The text is local too.** Windows, `grep` and search run against one stored
  document, so partial reads are the normal case rather than an exception.
- **The pattern is yours.** Failure, error, warning, or a test conclusion — the
  service returns the lines a caller's pattern matched and their line numbers.
  Switch test frameworks and one string changes; the tracker does not need to
  relearn what your output means.
- **The database carries the load.** A read is one query, not a poll: no
  background jobs, no queue, and PostgreSQL's parallel reads and cascades
  absorb whatever the filter admits.

## Use it from your coding agent

The MCP endpoint is `http://127.0.0.1:8001/mcp` (Streamable HTTP). One line
per agent — the full configuration reference, including the shared-file shapes
and what each agent's approval gate does, is
[MCP interface](docs/en_US/mcp.md):

```bash
claude mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp   # Claude Code
codex mcp add github-actions-tracker --url http://127.0.0.1:8001/mcp               # Codex (TOML)
opencode:  "mcp": { "github-actions-tracker": { "type": "remote", "url": "…", "oauth": false } }   # opencode.json
cmd mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp      # Command Code
```

In `local` mode the MCP endpoint wants an opaque local token: issue one with
`rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read` (the raw value
is printed once, the database only keeps its hash) and add
`--header "Authorization: Bearer <token>"` (Claude Code, Command Code),
`bearer_token_env_var` (Codex) or an `Authorization` header with `oauth: false`
(OpenCode). In `agentplane` mode the client runs its own OAuth flow instead.

Every application setting is `<BRAND>_GHAT_<FIELD>`, with `<BRAND>` from `APP_BRAND`
(default `RHOSOCIAL`).

Two tools issue a link instead of acting: `delegated_request` (bind a first PAT with purpose
`add_pat`, or replace a stored one with `update_pat`) and `request_repo_management` (register or
unregister access to one named repository, purpose `manage_repos`). All three purposes take `reason_codes`, and a
request without them is refused rather than issued with a blank reason. The codes come from a closed
vocabulary the service owns — a free-text sentence is not a code and is rejected with
`delegation.reason_unknown`; an empty selection is `delegation.reason_required`; a selection that
does not fit the purpose's cardinality is `delegation.reason_cardinality`, and the same code given
twice is `delegation.reason_duplicate`. `add_pat` never overwrites: an alias that already exists is
refused, and a credential the user owns goes through `update_pat` instead.

Read that vocabulary with the `delegated_purposes` tool before issuing a link. It answers for every
registered purpose, or for one when you pass `purpose`; `locale` picks the label language (`en` by
default, with `zh_CN`, `ar`, `fr`, `ru` and `es` available, and `zh-TW` resolved to `zh_CN`). Each
answer carries the purpose's codes with their labels and risk, its cardinality
(`exactly_one` / `one_or_more`, with `reason_max_selected`), and `reason_version`.

The vocabulary is data rather than part of a tool's input schema: codes can be
added or retired without a schema change, and a link keeps the labels it was
issued with. So read it at call time — a list memorised into a prompt goes stale
silently, and then every request fails with `delegation.reason_unknown`.

A link is presented through MCP **URL elicitation** when the client supports it:
the answer carries `display_origin` (scheme and host) and `purpose_label`, and the
host is asked to open the URL with the link's uuid as the elicitation id. The
`accept` / `decline` / `cancel` result says only whether the person agreed to
open it; the decision itself still happens on the page, and `delegated_wait`
reports `completed`, `declined`, `cancelled` or `expired`, notifying the
conversation that was actually shown the link when the out-of-band interaction
ends. Clients without URL elicitation receive the URL and show it themselves.

Presenting a link needs a transport that can carry a server-initiated request,
and the default MCP endpoint does not have one: it is stateless Streamable HTTP
(protocol revision 2026-07-28), a single exchange with no session and no way
back. So **by default the tool returns the URL**, even when the client
advertises the capability. A deployment that wants the host to present the link
sets `RHOSOCIAL_GHAT_MCP_BACKCHANNEL=1`, which serves the stateful 2025-era transport
(`initialize` → `2025-11-25`, `Mcp-Session-Id`, a GET stream) instead. That mode
changes the deployment shape:

- sessions live in the process, so run one worker or route a client to the
  worker that holds its session (another worker answers `404`);
- a proxy must not buffer either SSE stream, and its read timeout must cover the
  longest wait;
- `RHOSOCIAL_GHAT_MCP_SESSION_IDLE_TIMEOUT` (default 1800 s) must outlast
  `delegated_wait` (`RHOSOCIAL_GHAT_WAIT_MAX_SECONDS`, default 300 s), or the session —
  and with it the back channel — is discarded mid-call; startup warns when it
  is too short;
- the delegated tools still need `RHOSOCIAL_GHAT_DELEGATED_WEB_URL`, or the switch has
  nothing to carry (startup warns).

Either way, show the origin, never open the link automatically, and never
replace the decision with an elicitation form: the approval window, execution
count, parameter digest and audit trail live on the server side and do not
travel back through the client. `accept` is not an approval.

The confirmation page itself confirms in place. Opening the link and
submitting the form happen on one page: the form is posted with `fetch`, the
controls are disabled while it is in flight, and the outcome appears under the
form. Nothing navigates afterwards — the link was redeemed by that POST, so a
redirect or reload would reopen a consumed URL and report "this link has
expired" for an operation that already succeeded. The only navigation the page
performs is a step-up redirect the server asks for. A second submission reads
the state the link reached (it does not decide or execute again), and a result
payload is still handed out exactly once.

## Where the details live

Read it online (no checkout needed): <https://rhosocial.github.io/python-github-actions-tracker/> · [简体中文](https://rhosocial.github.io/python-github-actions-tracker/zh_CN/)

- [Documentation (English)](docs/en_US/README.md) — deployment, the API, the
  CLI, development
- [文档（简体中文）](docs/zh_CN/README.md)

## License

[Apache License 2.0](LICENSE).
