# src/rhosocial/github_actions_tracker/adapters/cli/main.py
"""Project-level CLI: the protocol adapter for humans.

This is one of the three protocol faces of the service (REST, MCP, CLI) and is
functionally identical to the REST API and the MCP tools — it parses
arguments, builds the process container, and calls the controllers. It is *not* a
debugging tool; for debugging a single module, run that module directly:

    python -m rhosocial.github_actions_tracker.adapters.cli.github_debug --help
    python -m rhosocial.github_actions_tracker.adapters.cli.db         --help

``orm`` is the one delegation: it forwards to the library's model CLI for
ad-hoc row access, with this deployment's models, backend and connection
pre-filled. See :mod:`adapters.cli.orm`.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from rhosocial.activerecord.backend.impl.postgres.async_support import run_coroutine

from .logging_setup import CliLogging

#: One command: the parsed arguments and the container the entry point built.
Runner = Callable[[argparse.Namespace, Any], Awaitable[None]]


def _runners() -> dict[str, Runner]:
    """The command table, imported after logging is configured.

    The command modules import the controllers, which import the models, and the
    ORM announces every relation it registers at DEBUG. Importing them at module
    scope would print those lines before ``main`` ever sees ``--verbose``, so
    the table is built on first use instead.
    """
    from .commands import (
        cert,
        credential,
        delegated,
        failures,
        jobs,
        latest,
        logs,
        pr,
        refresh,
        repo,
        rerun,
        runs,
        status,
        trigger,
        user,
        webhook,
    )

    return {
        "cert": cert.run,
        "trigger": trigger.run,
        "rerun": rerun.run,
        "status": status.run,
        "jobs": jobs.run,
        "logs": logs.run,
        "failures": failures.run,
        "runs": runs.run,
        "latest": latest.run,
        "refresh": refresh.run,
        "pr": pr.run,
        "credential": credential.run,
        "repo": repo.run,
        "webhook": webhook.run,
        "user": user.run,
        "delegated": delegated.run,
    }


def _run(coro) -> None:
    """Run a coroutine on a loop psycopg accepts on Windows."""
    run_coroutine(coro)


def _run_with_db(
    runner: Runner,
    args: argparse.Namespace,
    *,
    ambient: bool = False,
    ambient_name: str | None = None,
) -> None:
    """Run a command inside a database scope, with a container built for it.

    The REST adapter opens a scope per request and the MCP app opens one per
    call; this CLI has neither, so every DB-touching command opens its own. The
    scope publishes the backend on the ContextVar the models read, so the
    command's controllers all resolve to the same connection.

    The container is built **without** an ambient credential: this CLI creates
    the very credentials and bindings a server later reads, so each repository's
    binding decides which token answers. ``repo discover`` is the exception --
    it asks GitHub which repositories a credential can reach, before any binding
    exists -- so that command starts from the deployment's PAT instead.
    """

    async def body() -> None:
        from ...container import Container
        from ...core.exceptions import GhatError
        from ...database import Database

        database = await Database.create()
        try:
            # No command-wide connection: a command's controllers borrow one per
            # database operation, so `--wait` and log capture do not occupy a
            # permit while they wait for GitHub.
            container = (
                await Container.start(database=database, name=ambient_name)
                if ambient
                else Container.build(database=database)
            )
            try:
                await runner(args, container)
            except GhatError as exc:
                # A command's failure is one sentence on stderr, not a
                # traceback: the operator asked for an answer, not a stack.
                print(f"error: {exc}", file=sys.stderr)
                raise SystemExit(1) from None
        finally:
            await database.close()

    _run(body())


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser.

    Returns:
        Configured ArgumentParser instance.
    """
    parser = argparse.ArgumentParser(
        prog="rhosocial-github-actions-tracker",
        description="GitHub Actions status tracking and automation service",
    )
    parser.add_argument(
        "--format",
        "-f",
        choices=["text", "json"],
        default="text",
        help="Output format",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Verbose output",
    )

    subparsers = parser.add_subparsers(dest="command")

    # trigger
    trigger_parser = subparsers.add_parser("trigger", help="Trigger workflow")
    trigger_parser.add_argument("--repo", "-r", required=True)
    trigger_parser.add_argument("--workflow", "-w", required=True)
    trigger_parser.add_argument("--ref", required=True)
    trigger_parser.add_argument("--input", "-i", action="append", default=[])
    trigger_parser.add_argument("--wait", type=int, default=None)
    trigger_parser.add_argument(
        "--commit-sha",
        default=None,
        help="Commit the --if-absent check uses (default: the ref's head)",
    )
    trigger_parser.add_argument(
        "--if-absent",
        action="store_true",
        help=(
            "Return the run already created for the ref's head commit instead of "
            "dispatching a second one"
        ),
    )

    # cert: what the webhook listener's TLS certificate says
    cert_parser = subparsers.add_parser(
        "cert", help="Check the webhook listener's certificate before a boot does"
    )
    cert_parser.add_argument("--certfile", default=None, help="Certificate to check")
    cert_parser.add_argument("--keyfile", default=None, help="Private key to check")
    cert_parser.add_argument("--hostname", default=None, help="Hostname the certificate covers")
    cert_parser.add_argument("--cafile", default=None, help="Extra trust anchor")
    cert_parser.add_argument("--crlfile", default=None, help="Revocation list to consult")
    cert_parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")

    # rerun: repeat a run, whole or only its failed jobs
    rerun_parser = subparsers.add_parser("rerun", help="Re-run a workflow run")
    rerun_parser.add_argument("--repo", "-r", required=True)
    rerun_parser.add_argument("--run-id", required=True, type=int)
    rerun_parser.add_argument("--wait", type=int, default=None)
    rerun_parser.add_argument(
        "--failed-only",
        action="store_true",
        help=(
            "Re-run only the failed jobs of the latest attempt (GitHub also re-runs "
            "the jobs they depend on). The run must be completed and have at least "
            "one failed job, otherwise nothing is sent to GitHub."
        ),
    )

    # status
    status_parser = subparsers.add_parser("status", help="Get run status")
    status_parser.add_argument("--repo", "-r", required=True)
    status_parser.add_argument("--run-id", required=True, type=int)

    # jobs
    jobs_parser = subparsers.add_parser("jobs", help="List run jobs")
    jobs_parser.add_argument("--repo", "-r", required=True)
    jobs_parser.add_argument("--run-id", required=True, type=int)

    # logs
    logs_parser = subparsers.add_parser("logs", help="Get job logs")
    logs_parser.add_argument("--repo", "-r", required=True)
    logs_parser.add_argument("--job-id", required=True, type=int)
    logs_parser.add_argument("--tail", type=int, default=None)
    logs_parser.add_argument(
        "--step",
        type=int,
        default=None,
        help="Print only this step's captured log (step number from `show`)",
    )
    logs_parser.add_argument(
        "--failed-steps",
        action="store_true",
        help="Print the captured log of every step that did not pass",
    )
    logs_parser.add_argument("--output", "-o", default=None)

    # failures: a run's failed steps, grouped by identical text
    failures_parser = subparsers.add_parser(
        "failures",
        help="Group a run's failed-step logs by identical text",
    )
    failures_parser.add_argument("--repo", "-r", required=True)
    failures_parser.add_argument("--run-id", required=True, type=int)
    failures_parser.add_argument(
        "--tail",
        type=int,
        default=60,
        help="Lines of each group's text to print (default 60; the end is where a failure is)",
    )

    # runs
    runs_parser = subparsers.add_parser("runs", help="List runs")
    runs_parser.add_argument("--repo", "-r", required=True)
    runs_parser.add_argument("--workflow", "-w", default=None)
    runs_parser.add_argument("--branch", "-b", default=None)
    runs_parser.add_argument("--status", "-s", default=None)
    runs_parser.add_argument("--limit", "-n", type=int, default=10)

    # latest
    latest_parser = subparsers.add_parser(
        "latest",
        help="Get the latest CI status of a repository",
    )
    latest_parser.add_argument("--repo", "-r", required=True)
    latest_parser.add_argument(
        "--branch",
        "-b",
        default=None,
        help="Branch to check (default: any branch; the newest run overall)",
    )
    latest_parser.add_argument("--workflow", "-w", default=None)
    latest_parser.add_argument(
        "--wait",
        type=int,
        default=None,
        help="Wait up to N seconds for the run to complete",
    )

    # pr
    pr_parser = subparsers.add_parser(
        "pr",
        help="List the CI runs of a pull request (open pull requests are the supported case)",
    )
    pr_parser.add_argument("--repo", "-r", required=True)
    pr_parser.add_argument("--pr", required=True, type=int)

    # refresh
    refresh_parser = subparsers.add_parser(
        "refresh",
        help="Force a sync of one run from GitHub (recover a missed webhook)",
    )
    refresh_parser.add_argument("--repo", "-r", required=True)
    refresh_parser.add_argument("--run-id", required=True, type=int)

    # credential: namespaced by provider kind, so a second provider adds a
    # subcommand rather than a parallel command tree.
    from ...credentials.pat import pat_provider

    credential_parser = subparsers.add_parser(
        "credential", help="Credential management (operator surface)"
    )
    credential_kinds = credential_parser.add_subparsers(dest="credential_kind")
    pat_parser = credential_kinds.add_parser(pat_provider.kind, help="Fine-grained PAT provider")
    pat_sub = pat_parser.add_subparsers(dest="credential_command")

    pat_add = pat_sub.add_parser("add")
    pat_add.add_argument("--name", required=True)
    pat_add.add_argument("--token", required=True)
    pat_add.add_argument("--scope", default="repo,workflow")
    pat_add.add_argument(
        "--github-name",
        default=None,
        help=(
            "The PAT's own name on GitHub. Display only -- the API never "
            "returns it, so it has to be registered by hand."
        ),
    )
    pat_add.add_argument(
        "--probe-repo",
        default=None,
        help=(
            "Repository used to test Actions write permission, as 'owner/repo'. "
            "The answer is repository-scoped, so without one the capability "
            "stays unknown."
        ),
    )

    pat_sub.add_parser("list")

    # ``ensure`` is the idempotent form the container entrypoint uses: create
    # when absent, rotate when present, always verifying with GitHub first.
    pat_ensure = pat_sub.add_parser("ensure")
    pat_ensure.add_argument("--name", required=True)
    pat_token = pat_ensure.add_mutually_exclusive_group(required=True)
    pat_token.add_argument("--token")
    pat_token.add_argument("--token-file")
    pat_token.add_argument("--token-stdin", action="store_true")
    pat_ensure.add_argument("--scope", default="repo,workflow")
    pat_ensure.add_argument(
        "--github-name",
        default=None,
        help=(
            "The PAT's own name on GitHub. Display only -- the API never "
            "returns it, so it has to be registered by hand."
        ),
    )
    pat_ensure.add_argument(
        "--probe-repo",
        default=None,
        help="Repository used to test Actions write permission, as 'owner/repo'",
    )

    pat_show = pat_sub.add_parser("show")
    pat_show.add_argument("--name", required=True)
    pat_show.add_argument(
        "--probe-repo",
        default=None,
        help="Re-test Actions write permission against this repository, as 'owner/repo'",
    )

    pat_rotate = pat_sub.add_parser("rotate")
    pat_rotate.add_argument("--name", required=True)
    pat_rotate.add_argument("--token", required=True)
    pat_rotate.add_argument(
        "--probe-repo",
        default=None,
        help="Repository used to re-test Actions write permission, as 'owner/repo'",
    )

    pat_refresh = pat_sub.add_parser("refresh")
    pat_refresh.add_argument("--name", required=True)
    pat_refresh.add_argument(
        "--probe-repo",
        default=None,
        help=(
            "Repository used to measure the webhook and Actions permissions, as "
            "'owner/repo'. Both answers are repository-scoped."
        ),
    )

    pat_remove = pat_sub.add_parser("remove")
    pat_remove.add_argument("--name", required=True)

    # repo
    repo_parser = subparsers.add_parser("repo", help="Repository management")
    repo_subparsers = repo_parser.add_subparsers(dest="repo_command")
    repo_subscribe = repo_subparsers.add_parser("subscribe")
    repo_subscribe.add_argument("--name", required=True)
    repo_subscribe.add_argument(
        "--credential",
        default=None,
        help="Bind this credential, as 'kind/name' (omit for anonymous)",
    )
    repo_subscribe.add_argument(
        "--webhook-secret-file",
        default=None,
        help=(
            "A file holding the hook secret you already set on GitHub. Omit to "
            "have one generated; the value is shown once when it is."
        ),
    )
    repo_subscribe.add_argument(
        "--no-hook",
        action="store_true",
        help=(
            "Do not register or update the GitHub hook. By default a successful "
            "subscription registers the hook with GHAT_WEBHOOK_URL and pushes "
            "the repository's secret to it; a refusal leaves the secret pending."
        ),
    )
    repo_subscribe.add_argument(
        "--create-hook",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    repo_unsubscribe = repo_subparsers.add_parser("unsubscribe")
    repo_unsubscribe.add_argument("--name", required=True)
    repo_bind = repo_subparsers.add_parser("bind")
    repo_bind.add_argument("--name", required=True)
    repo_bind.add_argument("--credential", required=True, help="'kind/name'")
    repo_unbind = repo_subparsers.add_parser("unbind")
    repo_unbind.add_argument("--name", required=True)
    repo_subparsers.add_parser("list")
    repo_discover = repo_subparsers.add_parser("discover")
    repo_discover.add_argument(
        "--credential",
        default=None,
        help=(
            "Credential to ask GitHub with, as 'kind/name'. Omit to use the "
            "deployment's ambient PAT; there is no repository to look a "
            "binding up from."
        ),
    )

    # webhook
    webhook_parser = subparsers.add_parser("webhook", help="Webhook management")
    webhook_subparsers = webhook_parser.add_subparsers(dest="webhook_command")
    webhook_create = webhook_subparsers.add_parser("create")
    webhook_create.add_argument("--name", required=True)
    webhook_reconcile = webhook_subparsers.add_parser("reconcile")
    webhook_reconcile.add_argument("--name", default=None)
    webhook_ping_all = webhook_subparsers.add_parser("ping-all")
    webhook_ping_all.add_argument("--name", default=None)
    webhook_delete = webhook_subparsers.add_parser("delete")
    webhook_delete.add_argument("--name", required=True)
    webhook_list = webhook_subparsers.add_parser("list")
    webhook_list.add_argument("--name", required=True)
    webhook_ping = webhook_subparsers.add_parser("ping")
    webhook_ping.add_argument("--name", required=True)
    webhook_status = webhook_subparsers.add_parser("status")
    webhook_status.add_argument("--name", required=True)
    webhook_rotate = webhook_subparsers.add_parser("rotate-secret")
    webhook_rotate.add_argument("--name", required=True)
    webhook_rotate.add_argument(
        "--create-hook",
        action="store_true",
        help="Push the new secret to GitHub; otherwise paste it yourself",
    )

    # user: local identity lifecycle (browser/OAuth deployments)
    user_parser = subparsers.add_parser("user", help="Local identity directory")
    user_sub = user_parser.add_subparsers(dest="user_command")
    for verb, help_text in (
        ("disable", "Refuse this identity until enabled again"),
        ("enable", "Allow this identity again"),
    ):
        user_cmd = user_sub.add_parser(verb, help=help_text)
        user_cmd.add_argument("--issuer", required=True)
        user_cmd.add_argument("--subject", required=True)
        if verb == "disable":
            user_cmd.add_argument("--reason", default=None)

    # delegated: inspect and revoke live delegated links
    delegated_parser = subparsers.add_parser("delegated", help="Inspect or revoke delegated links")
    delegated_sub = delegated_parser.add_subparsers(dest="delegated_command")
    delegated_revoke = delegated_sub.add_parser("revoke")
    delegated_revoke.add_argument("token")
    delegated_uses = delegated_sub.add_parser("uses")
    delegated_uses.add_argument("token")
    delegated_uses.add_argument("--json", action="store_true")
    delegated_stale = delegated_sub.add_parser("fail-stale")
    delegated_stale.add_argument("token")
    delegated_stale.add_argument("--older-than", type=float, default=3600.0)

    # serve
    serve_parser = subparsers.add_parser("serve", help="Start services")
    serve_parser.add_argument(
        "service",
        nargs="+",
        choices=["rest", "web", "mcp", "webhook", "all"],
        help="Service(s) to start: any of rest web mcp webhook, or all",
    )
    serve_parser.add_argument("--host", default=None, help="Bind host (default from config)")
    serve_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default from config: GHAT_*_PORT)",
    )

    # orm: the library's model CLI, forwarded. Declared here so `ghat --help`
    # lists it and says what it is; the arguments themselves are never parsed
    # by this parser (see `main`), because they are the library's own.
    orm_parser = subparsers.add_parser(
        "orm",
        help=(
            "Ad-hoc access to any stored row through the library's model CLI "
            "(dml/dql/set/cte; needs python-activerecord's "
            "feature/activerecord-cli line)"
        ),
    )
    orm_parser.add_argument("orm_arguments", nargs=argparse.REMAINDER)

    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI entry point.

    Args:
        argv: Command-line arguments (defaults to sys.argv).
    """
    arguments = list(sys.argv[1:] if argv is None else argv)

    # `orm` is a passthrough, taken before argparse sees it. Its argument list
    # belongs to the library's CLI, and argparse cannot forward one: REMAINDER
    # stops at a token that starts with "-", so `ghat orm dql list --model X`
    # dies in the outer parser, while re-declaring the library's flags here
    # would drift from them the first time the library adds one. The wrapper's
    # own global flags mean nothing to a forwarded command, so this reads the
    # first argument only.
    if arguments and arguments[0] == "orm":
        from . import orm as orm_command

        raise SystemExit(orm_command.run(arguments[1:]))

    parser = build_parser()
    args = parser.parse_args(arguments)

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    # `serve` is a long-running process, not a one-shot command: its logging
    # policy belongs to the service settings, not to the CLI's quiet default.
    # Applying CliLogging here disabled INFO on the listeners and made them
    # look silent.
    if args.command == "serve":
        from .commands import serve

        serve.run(args)
        return

    # `orm` reaches this point only when the operator wrote something before
    # the word (a global flag) or asked for `--help`; the normal path was taken
    # above, before argparse. Either way the library's CLI opens its own
    # backend from `GHAT_DB_*` and configures the models itself, so it runs
    # outside `_run_with_db` -- the Database/Container scope would hand it a
    # connection it never reads. Its logging policy is its own (`--log-level`),
    # for the same reason `serve` is exempt here.
    if args.command == "orm":
        from . import orm as orm_command

        raise SystemExit(orm_command.run(args.orm_arguments))

    # Configure before importing the controllers: the ORM announces every
    # relation at DEBUG while the modules load, and those lines would otherwise
    # be printed before `--verbose` is known.
    previous_logging = CliLogging.configure(bool(getattr(args, "verbose", False)))
    try:
        # Protocol credentials guard REST/MCP; no CLI command
        # authenticates with it. Local operation is authorised by database
        # access, and each served surface decides for itself whether to warn.

        runner = _runners().get(args.command)
        if runner is None:  # pragma: no cover - argparse rejects unknown commands
            parser.print_help()
            sys.exit(1)
        discovering = args.command == "repo" and getattr(args, "repo_command", None) == "discover"
        if discovering:
            _run_with_db(
                runner,
                args,
                ambient=True,
                ambient_name=getattr(args, "credential", None),
            )
        else:
            _run_with_db(runner, args)
    finally:
        CliLogging.restore(previous_logging)


if __name__ == "__main__":
    main()
