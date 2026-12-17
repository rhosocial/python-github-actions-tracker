# src/rhosocial/github_actions_tracker/adapters/cli/commands/delegated.py
"""``delegated`` command: inspect and revoke live delegated links.

The Web console is the normal surface; this is the operator's recovery path
when a link must be withdrawn, audited, or its crashed uses cleaned up. It talks
to the link table directly, so it works without the MCP or Web processes.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def _store(container: Any) -> Any:
    from ....controllers.delegated import DatabaseDelegatedLinkStore

    database = getattr(container, "database", None)
    if database is None:
        print("Error: the database is not configured", file=sys.stderr)
        raise SystemExit(1)
    # These operations read and write columns only; a usage registry is not
    # needed to revoke, inspect uses, or fail stale rows.
    return DatabaseDelegatedLinkStore(database=database, usages=())


async def _revoke(args: argparse.Namespace, container: Any) -> None:
    changed = await _store(container).revoke(args.token)
    if changed:
        print(f"revoked {args.token}")
    else:
        print(f"not revoked (unknown or already revoked): {args.token}", file=sys.stderr)
        raise SystemExit(1)


async def _uses(args: argparse.Namespace, container: Any) -> None:
    uses = await _store(container).uses(args.token)
    rows = [
        {
            "use_id": use.use_id,
            "subject": use.subject,
            "action": use.action,
            "state": use.state,
            "params_digest": use.params_digest,
            "created_at": use.created_at.isoformat(),
            "finished_at": use.finished_at.isoformat() if use.finished_at else None,
            "error_code": use.error_code,
            "error_message": use.error_message,
        }
        for use in uses
    ]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for row in rows:
        print(
            f"{row['use_id']} {row['created_at']} {row['subject']} "
            f"{row['action']} {row['state']} {row['params_digest'][:12]}"
        )


async def _fail_stale(args: argparse.Namespace, container: Any) -> None:
    affected = await _store(container).fail_stale_uses(
        args.token, older_than_seconds=args.older_than
    )
    print(f"failed {affected} stale use(s) for {args.token}")


async def run(args: argparse.Namespace, container: Any) -> None:
    if args.delegated_command == "revoke":
        await _revoke(args, container)
    elif args.delegated_command == "uses":
        await _uses(args, container)
    elif args.delegated_command == "fail-stale":
        await _fail_stale(args, container)
    else:  # pragma: no cover - argparse rejects unknown subcommands
        print("Error: expected delegated revoke|uses|fail-stale", file=sys.stderr)
        raise SystemExit(2)
