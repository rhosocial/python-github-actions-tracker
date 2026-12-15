# src/rhosocial/github_actions_tracker/adapters/cli/commands/user.py
"""``user`` command: the local identity directory's enable/disable switch."""

from __future__ import annotations

import argparse
import sys
from typing import Any


async def _set(args: argparse.Namespace, container: Any, disabled: bool) -> None:
    directory = getattr(container, "directory", None)
    if directory is None:
        print("Error: local user directory is not configured", file=sys.stderr)
        raise SystemExit(1)
    user = await directory.set_disabled(
        args.issuer,
        args.subject,
        disabled=disabled,
        reason=getattr(args, "reason", None),
    )
    state = "disabled" if user.is_disabled else "active"
    print(f"identity {args.issuer}/{args.subject} is {state} (id={user.id})")


async def _disable(args: argparse.Namespace, container: Any) -> None:
    await _set(args, container, True)


async def _enable(args: argparse.Namespace, container: Any) -> None:
    await _set(args, container, False)


async def run(args: argparse.Namespace, container: Any) -> None:
    if args.user_command == "disable":
        await _disable(args, container)
    elif args.user_command == "enable":
        await _enable(args, container)
    else:  # pragma: no cover - argparse rejects unknown subcommands
        print("Error: expected user disable|enable", file=sys.stderr)
        raise SystemExit(2)
