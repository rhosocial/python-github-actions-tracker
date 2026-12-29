# src/rhosocial/github_actions_tracker/adapters/cli/commands/credential.py
"""``credential`` command: manage provider-owned credentials.

Credentials are an operator concern, not a user-facing one: the MCP surface has
no tool for them, and this CLI is how a self-hosted deployment gets one in place.

The command is namespaced by provider kind (``credential pat ...``) so a second
provider adds a subcommand rather than a parallel command tree -- and so the
handler table stays one dict per provider instead of a branch per provider
inside one function.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ....credentials.pat import pat_provider
from ..formatters import format_output

#: The PAT provider's registry key. Owned by the provider, not spelled here:
#: the CLI only routes a kind to the handler table that implements it.
_PAT_KIND = pat_provider.kind

#: A subcommand handler: given the parsed arguments and a service, do the work.
_Handler = Callable[[argparse.Namespace, object], Awaitable[None]]


def _token_value(args: argparse.Namespace) -> str:
    """Read a token from the argument, a file, or stdin.

    A file keeps the value out of ``ps`` and out of shell history; stdin is the
    same guarantee for a container entrypoint, which writes the environment
    value into a pipe instead of onto a command line. The three flags belong to
    the subcommand that calls this (``ensure`` declares them), so they are read
    directly: an argument parser already decided which names exist.
    """
    if args.token_stdin:
        value = sys.stdin.readline().strip()
    elif args.token_file:
        try:
            value = Path(args.token_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"Error: cannot read token file: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
    else:
        value = (args.token or "").strip()
    if not value:
        print(
            "Error: no token given (use --token, --token-file or --token-stdin)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return value


async def _add(args: argparse.Namespace, service: object) -> None:
    """Register a credential, probing it first to learn what it may do."""
    record = await service.add_token(  # type: ignore[attr-defined]
        name=args.name,
        token=args.token,
        scope=args.scope,
        # Every name below is declared by this subcommand's parser: reading it
        # directly means a typo is an argparse error, not a silently dropped
        # option.
        probe_repo=args.probe_repo,
        github_name=args.github_name,
    )
    print(f"Credential '{_PAT_KIND}/{record.name}' added.")
    if record.owner_login:
        print(f"  account:     {record.owner_login}")
    if record.github_name:
        print(f"  PAT name:    {record.github_name}")
    if record.expires_at:
        state = "EXPIRED" if record.expired else "valid"
        print(f"  expires:     {record.expires_at.isoformat()} ({state})")
    if record.can_write_actions is not None:
        # The probe result, not a configuration flag: this is what decides
        # whether the deployment can trigger CI at all.
        print(f"  can trigger: {'yes' if record.can_write_actions else 'no'}")


async def _ensure(args: argparse.Namespace, service: object) -> None:
    """Create the credential or reconcile an existing one.

    The container's first-boot init script calls this: a fresh database gets a
    credential, a later forced run reconciles the stored value in place. Both
    paths verify the token against GitHub before the row is written, and
    ``--probe-repo`` additionally measures the repository-scoped Actions write
    permission.
    """
    record, created = await service.ensure_token(  # type: ignore[attr-defined]
        name=args.name,
        token=_token_value(args),
        scope=args.scope,
        probe_repo=args.probe_repo,
        github_name=args.github_name,
    )
    action = "added" if created else "rotated"
    print(f"Credential '{_PAT_KIND}/{record.name}' {action} and verified.")
    if record.owner_login:
        print(f"  account:     {record.owner_login}")
    if record.github_name:
        print(f"  PAT name:    {record.github_name}")
    if record.expires_at:
        state = "EXPIRED" if record.expired else "valid"
        print(f"  expires:     {record.expires_at.isoformat()} ({state})")
    if record.can_write_actions is not None:
        print(f"  can trigger: {'yes' if record.can_write_actions else 'no'}")


async def _list(args: argparse.Namespace, service: object) -> None:
    """List credentials without exposing the token values."""
    rows = [
        {
            "credential": row["credential"],
            "owner_login": row["owner_login"],
            "github_name": row.get("github_name"),
            "is_active": row["is_active"],
            "can_write_actions": row["can_write_actions"],
            "can_manage_webhooks": row.get("can_manage_webhooks"),
            "expires_at": row["expires_at"],
        }
        for row in await service.list_tokens()  # type: ignore[attr-defined]
    ]
    print(format_output({"credentials": rows}, args.format, args.verbose))


async def _show(args: argparse.Namespace, service: object) -> None:
    """Report one credential's capabilities, re-probing when a repo is given."""
    print(
        format_output(
            await service.capabilities(  # type: ignore[attr-defined]
                args.name, probe_repo=args.probe_repo
            ),
            args.format,
            args.verbose,
        )
    )


async def _rotate(args: argparse.Namespace, service: object) -> None:
    """Replace a credential's value, keeping its id and bindings."""
    record = await service.rotate_token(  # type: ignore[attr-defined]
        name=args.name,
        token=args.token,
        probe_repo=args.probe_repo,
    )
    print(f"Credential '{_PAT_KIND}/{record.name}' rotated; bindings kept.")


async def _refresh(args: argparse.Namespace, service: object) -> None:
    """Re-measure a stored credential: permissions, account, expiry.

    A fine-grained PAT's permissions are editable on GitHub at any time and
    nothing tells us, so this is the way to ask again without replacing the
    token.
    """
    record = await service.refresh_token(  # type: ignore[attr-defined]
        args.name, probe_repo=args.probe_repo
    )
    print(f"Credential '{_PAT_KIND}/{record.name}' re-probed.")
    if record.owner_login:
        print(f"  account:     {record.owner_login}")
    if record.expires_at:
        state = "EXPIRED" if record.expired else "valid"
        print(f"  expires:     {record.expires_at.isoformat()} ({state})")
    print(f"  read:        {'yes' if record.can_read_actions else 'no'}")
    print(f"  trigger:     {'yes' if record.can_write_actions else 'unknown'}")
    webhooks = record.can_manage_webhooks
    print(f"  webhooks:    {'unknown' if webhooks is None else ('yes' if webhooks else 'no')}")


async def _remove(args: argparse.Namespace, service: object) -> None:
    """Delete a credential; refused while repositories still use it."""
    await service.delete_token(args.name)  # type: ignore[attr-defined]
    print(f"Credential '{_PAT_KIND}/{args.name}' removed.")


#: Subcommand name -> handler for the PAT provider.
_PAT_HANDLERS: dict[str, _Handler] = {
    "add": _add,
    "ensure": _ensure,
    "list": _list,
    "show": _show,
    "rotate": _rotate,
    "refresh": _refresh,
    "remove": _remove,
}

#: Provider kind -> its handler table. A second provider adds an entry (and its
#: own parser) instead of a branch inside one dispatcher.
_HANDLERS: dict[str, dict[str, _Handler]] = {_PAT_KIND: _PAT_HANDLERS}


async def run(args: argparse.Namespace, container: Any) -> None:
    """Dispatch a ``credential`` subcommand.

    Args:
        args: Parsed command-line arguments.
    """

    from ....credentials import default_provider_kind

    kind = args.credential_kind or default_provider_kind()
    handlers = _HANDLERS.get(kind)
    if handlers is None:
        known = ", ".join(sorted(_HANDLERS))
        print(f"Error: unknown credential kind '{kind}' (known: {known})", file=sys.stderr)
        raise SystemExit(2)

    handler = handlers.get(args.credential_command or "")
    if handler is None:
        print(
            f"Usage: credential {kind} {{{'|'.join(sorted(handlers))}}}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    await handler(args, container.token)
