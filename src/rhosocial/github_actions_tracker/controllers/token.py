# src/rhosocial/github_actions_tracker/controllers/token.py
"""The operator surface over credentials.

Adding, verifying, rotating, deactivating. Callers may name a credential by its
row id or by its alias, so the resolution lives here; the token itself is never
echoed back to the caller.

Every operation delegates to the provider that owns the credential. This module
normalizes arguments and shapes answers -- it is not a second implementation of
a credential. A second provider kind gets its own branch here rather than a
rewrite of the protocol adapters.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from ..core.exceptions import TokenNotFoundError
from ..models import (
    AsyncCredentialRepositoryCapability,
    AsyncPatCredential,
    AsyncRepository,
)
from ..services.github.protocols import CredentialProbe
from ..views import TokenRecord, as_utc
from .mixins import DatabaseConnectionMixin
from .protocols import ConnectionSource

logger = logging.getLogger(__name__)


class TokenController(DatabaseConnectionMixin):
    """Manage credentials: add, verify, list, rotate, delete.

    Args:
        probe: The GitHub probe used to verify a raw token and to measure a
            stored credential's capabilities.
        database: What to borrow a connection from for each provider call. The
            provider reads and writes credential models directly, so like every
            other controller this one must open a connection scope around them.
            Omitted only where the caller already bound the models (a test under
            ``bound``), in which case :meth:`connection` is a no-op.
    """

    def __init__(self, *, probe: CredentialProbe, database: ConnectionSource | None = None) -> None:
        super().__init__(database=database)
        self._probe = probe

    async def add_token(
        self,
        name: str,
        token: str,
        scope: str = "repo,workflow",
        probe_repo: str | None = None,
        github_name: str | None = None,
    ) -> TokenRecord:
        """Register a credential after probing its capabilities.

        Args:
            name: Operator-facing alias.
            token: The PAT value.
            scope: Informational scope.
            probe_repo: Repository used to test Actions write permission. The
                answer is repository-scoped, so without one ``can_write_actions``
                stays unknown and triggering remains refused.

        Raises:
            ValidationError: The token or its name is empty.
            TokenAlreadyExistsError: The name or the value is already stored.
            TokenInvalidError: GitHub rejected the token.
        """
        async with self.connection():
            record = await self._provider().add(
                token=token,
                name=name,
                client=self._probe,
                scope=scope,
                verify=True,
                probe_repo=probe_repo,
                github_name=github_name,
            )
        await self._remember_probe(record, probe_repo)
        return self._view(record)

    async def add_token_for_user(
        self,
        *,
        user_id: int,
        name: str,
        token: str,
        expires_at: datetime | None = None,
    ) -> TokenRecord:
        """Register a credential owned by one local user.

        The operator path (:meth:`add_token`) leaves ``user_id`` empty and sees
        every row. This path is the browser-confirmed user path: the row is
        owned by the subject the link was issued to, and an alias that already
        exists is refused by the provider rather than silently reassigned.
        """
        async with self.connection():
            record = await self._provider().add(
                token=token,
                name=name,
                client=self._probe,
                expires_at=expires_at,
                verify=True,
            )
            record.user_id = user_id
            await record.save()
        return self._view(record)

    async def ensure_token(
        self,
        name: str,
        token: str,
        scope: str = "repo,workflow",
        probe_repo: str | None = None,
        github_name: str | None = None,
    ) -> tuple[TokenRecord, bool]:
        """Create the credential, or rotate it when the alias already exists.

        This is the idempotent entry point a first-boot init script needs: a
        fresh deployment creates the credential, a forced re-run reconciles the
        supplied token into the existing row. Rotation keeps the id and every
        repository binding, so re-provisioning does not lose subscriptions.

        Returns:
            ``(record, created)``: the stored credential, and whether it was
            created rather than rotated.
        """
        try:
            ref = await self._find_ref(name)
        except TokenNotFoundError:
            record = await self.add_token(
                name=name,
                token=token,
                scope=scope,
                probe_repo=probe_repo,
                github_name=github_name,
            )
            return record, True
        # add_token / _rotate each open their own scope; nested borrows reuse the
        # same connection, so _find_ref above and the rotation below cost one.
        return (
            await self._rotate(ref=ref, token=token, probe_repo=probe_repo),
            False,
        )

    async def list_tokens(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """List credentials without exposing the token values.

        The operator path: it sees every row, including the unowned legacy
        ones. A caller acting for a user uses :meth:`list_tokens_for_user`.
        """
        async with self.connection():
            return await self._provider().list_metadata(limit=limit, offset=offset)

    async def list_tokens_for_user(
        self, user_id: int, limit: int = 100, offset: int = 0
    ) -> list[dict[str, Any]]:
        """List one user's credentials, without exposing the token values.

        Only rows whose ``user_id`` is exactly ``user_id``: an unowned
        credential is the operator's, so it is not another user's to see.
        """
        async with self.connection():
            return await self._provider().list_metadata_for_user(
                user_id, limit=limit, offset=offset
            )

    async def verify_token(self, name: str) -> dict[str, Any]:
        """Probe what a stored credential can do.

        Returns:
            Capability dictionary including ``credential``.
        """
        ref = await self._find_ref(name)
        return await self._capabilities(ref, name, refresh=True)

    async def capabilities(self, name: str, probe_repo: str | None = None) -> dict[str, Any]:
        """Report a stored credential's capabilities.

        Args:
            name: Credential alias.
            probe_repo: Repository used to re-test Actions write permission. The
                answer is repository-scoped, so passing one is what turns an
                unknown capability into a measured one. A successful probe is
                also recorded in the per-repository capability table.
        """
        ref = await self._find_ref(name)
        answer = await self._capabilities(
            ref, name, refresh=probe_repo is not None, probe_repo=probe_repo
        )
        if probe_repo:
            await self._remember_repository_capability(ref, probe_repo, answer)
        return answer

    async def capability_map(
        self, user_id: int | None, repository_names: Sequence[str]
    ) -> dict[str, bool | None]:
        """Per-repository Actions-write answers for the caller's credentials.

        ``True`` means an active credential measured write on that repository;
        ``False`` means it measured a refusal; ``None`` means nobody measured it.
        A missing row is never read as permission. ``user_id`` is ``None`` on the
        operator path, where every active credential is in scope.
        """
        names = list(dict.fromkeys(repository_names))
        answer: dict[str, bool | None] = dict.fromkeys(names)
        async with self.connection():
            if user_id is None:
                credentials = await AsyncPatCredential.active().all()
            else:
                credentials = (
                    await AsyncPatCredential.query()
                    .where(
                        (AsyncPatCredential.c.user_id == user_id)
                        & (AsyncPatCredential.c.is_active == True)  # noqa: E712 - ORM predicate
                    )
                    .all()
                )
            credential_ids = [credential.id for credential in credentials if credential.id]
            if not credential_ids:
                return answer
            for name in names:
                repository = await AsyncRepository.find_by_full_name(name)
                if repository is None or repository.id is None:
                    continue
                measured_false = False
                for credential_id in credential_ids:
                    row = await AsyncCredentialRepositoryCapability.find_for(
                        credential_id, repository.id
                    )
                    if row is None:
                        continue
                    if row.can_write_actions:
                        answer[name] = True
                        break
                    measured_false = True
                else:
                    if measured_false:
                        answer[name] = False
        return answer

    async def _remember_probe(self, record: Any, probe_repo: str | None) -> None:
        """Record a probe a provider just ran, when a repository named it."""
        if not probe_repo or getattr(record, "id", None) is None:
            return
        view = self._view(record)
        await self._remember_repository_capability(
            record.id,
            probe_repo,
            {
                "can_read_actions": view.can_read_actions,
                "can_write_actions": view.can_write_actions,
                "can_manage_webhooks": view.can_manage_webhooks,
                "probed_at": getattr(record, "capabilities_probed_at", None),
            },
        )

    async def _remember_repository_capability(
        self, credential_id: int, repository_name: str, answer: dict[str, Any]
    ) -> None:
        """Store the measured answer for one repository, if it is tracked."""
        async with self.connection():
            repository = await AsyncRepository.find_by_full_name(repository_name)
            if repository is None or repository.id is None:
                return
            await AsyncCredentialRepositoryCapability.record(
                credential_id,
                repository.id,
                can_read_actions=answer.get("can_read_actions"),
                can_write_actions=answer.get("can_write_actions"),
                can_manage_webhooks=answer.get("can_manage_webhooks"),
                probed_at=self._probe_time(answer.get("probed_at")),
            )

    @staticmethod
    def _probe_time(value: Any) -> datetime | None:
        """Parse the ISO probe stamp a capability answer carries."""
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None
        return None

    async def rotate_token(
        self,
        name: str,
        token: str,
        expires_at: Any = None,
        probe_repo: str | None = None,
    ) -> TokenRecord:
        """Replace a credential's value, keeping its id and bindings."""
        return await self._rotate(
            ref=await self._find_ref(name),
            token=token,
            expires_at=expires_at,
            probe_repo=probe_repo,
        )

    async def rotate_token_for_user(
        self,
        name: str,
        token: str,
        *,
        user_id: int,
        expires_at: Any = None,
        probe_repo: str | None = None,
    ) -> TokenRecord:
        """Replace a credential's value only when ``user_id`` owns it.

        The alias lookup and the ownership check are one flow, so another
        user's alias answers exactly like a missing one: this method cannot be
        used to learn which aliases exist. An unowned (operator) credential is
        not a user's either.

        Raises:
            TokenNotFoundError: No credential of that alias belongs to the user.
        """
        async with self.connection():
            record = await self._provider().find_by_name(name)
        if record is None or record.id is None or record.user_id != user_id:
            raise TokenNotFoundError(f"Credential '{name}' not found")
        return await self._rotate(
            ref=record.id,
            token=token,
            expires_at=expires_at,
            probe_repo=probe_repo,
        )

    async def delete_token(self, name: str) -> None:
        """Permanently delete a stored credential.

        Raises:
            TokenInUseError: Repositories still bind to it.
        """
        async with self.connection():
            await self._provider().delete(await self._find_ref(name))

    # -- internals -------------------------------------------------------------

    def _provider(self):
        """The registered provider a caller gets when it names no kind."""
        from ..credentials import default_provider

        return default_provider()

    async def _find_ref(self, name: str) -> int:
        """Resolve a credential alias to its provider id, or raise."""
        async with self.connection():
            record = await self._provider().find_by_name(name)
        if record is None or record.id is None:
            raise TokenNotFoundError(f"Credential '{name}' not found")
        return record.id

    async def _rotate(
        self,
        *,
        ref: int,
        token: str,
        expires_at: Any = None,
        probe_repo: str | None = None,
    ) -> TokenRecord:
        """Rotate a credential, keeping its rows out of the query log."""
        async with self.connection():
            record = await self._provider().rotate(
                ref=ref,
                new_token=token,
                client=self._probe,
                expires_at=expires_at,
                verify=True,
                probe_repo=probe_repo,
            )
        await self._remember_probe(record, probe_repo)
        return self._view(record)

    async def refresh_token(self, name: str, probe_repo: str | None = None) -> TokenRecord:
        """Re-measure a stored credential: permissions, account, expiry.

        A fine-grained PAT's permissions are editable on GitHub at any time and
        nothing notifies us, so a row that is never re-probed answers with what
        was true on the day it was registered. This is the way to ask again.
        """
        ref = await self._find_ref(name)
        async with self.connection():
            record = await self._provider().refresh(ref, client=self._probe, probe_repo=probe_repo)
        await self._remember_probe(record, probe_repo)
        return self._view(record)

    @staticmethod
    def _view(record: Any) -> TokenRecord:
        """A credential row, reduced to what callers may see."""
        return TokenRecord(
            id=record.id or 0,
            name=record.name or "",
            scope=record.scope or "",
            owner_login=record.owner_login,
            github_name=getattr(record, "github_name", None),
            is_active=bool(record.is_active),
            expires_at=as_utc(record.expires_at),
            expired=_is_expired(record.expires_at),
            can_read_actions=record.can_read_actions,
            can_write_actions=record.can_write_actions,
            can_manage_webhooks=record.can_manage_webhooks,
            created_at=as_utc(record.created_at),
            updated_at=as_utc(record.updated_at),
        )

    async def _capabilities(
        self,
        ref: int,
        name: str,
        *,
        refresh: bool = False,
        probe_repo: str | None = None,
    ) -> dict[str, Any]:
        """Measure a credential's capabilities and label the answer."""
        provider = self._provider()
        async with self.connection():
            measured = await provider.capabilities(
                ref, refresh=refresh, client=self._probe, probe_repo=probe_repo
            )
        answer = measured.as_dict()
        answer["credential"] = f"{provider.kind}/{name}"
        return answer


__all__ = ["TokenController"]


def _is_expired(value: Any) -> bool:
    """Whether a recorded expiry has passed, compared in UTC.

    Advisory only: nothing in the service refuses a credential because of it.
    """
    if value is None:
        return False
    moment = as_utc(value) if hasattr(value, "tzinfo") else value
    if moment is None:
        return False
    return moment <= datetime.now(timezone.utc)
