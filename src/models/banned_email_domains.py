"""Email domain rules for registration: blocked/allow lists."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from models import Base
from utils.datetime_utils import utc_now

KIND_BLOCKED = "blocked"
KIND_ALLOWED = "allowed"


class EmailDomainModel(Base):
    """Domain entry for one of the email domain modes."""

    __tablename__ = "email_domains"

    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    kind: Mapped[str] = mapped_column(
        String(16), primary_key=True, default=KIND_BLOCKED, server_default=KIND_BLOCKED
    )
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utc_now,
        server_default=func.now(),
        nullable=False,
    )


# Backward-compatible name used by schemas/imports and external code.
BannedEmailDomainModel = EmailDomainModel


class BannedEmailDomainsMngr:
    """CRUD for email domain rules and domain checks."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    @staticmethod
    def _domain_of(email: str) -> str:
        return email.rsplit("@", 1)[-1].strip().lower().rstrip(".")

    @staticmethod
    def _candidate_domains(domain: str) -> list[str]:
        labels = [label for label in domain.split(".") if label]
        return [".".join(labels[index:]) for index in range(len(labels))]

    async def _has(self, domain: str, kind: str) -> bool:
        if not domain:
            return False
        row = await self.s.scalar(
            select(EmailDomainModel.domain).where(
                EmailDomainModel.domain == domain,
                EmailDomainModel.kind == kind,
            )
        )
        return row is not None

    async def is_blocked(self, email: str) -> bool:
        return await self._has(self._domain_of(email), KIND_BLOCKED)

    async def is_banned(self, email: str) -> bool:
        """Legacy alias for blocked-domain check."""
        return await self.is_blocked(email)

    async def is_allowed(self, email: str) -> bool:
        """Allow exact domain and its subdomains on label boundaries."""
        domain = self._domain_of(email)
        if not domain:
            return False
        for candidate in self._candidate_domains(domain):
            if await self._has(candidate, KIND_ALLOWED):
                return True
        return False

    async def list_all(self, kind: str = KIND_BLOCKED) -> list[EmailDomainModel]:
        rows = await self.s.scalars(
            select(EmailDomainModel)
            .where(EmailDomainModel.kind == kind)
            .order_by(EmailDomainModel.domain)
        )
        return list(rows)

    async def add(
        self,
        domain: str,
        reason: str | None = None,
        *,
        kind: str = KIND_BLOCKED,
    ) -> EmailDomainModel:
        domain = domain.strip().lower().rstrip(".")
        row = await self.s.scalar(
            select(EmailDomainModel).where(
                EmailDomainModel.domain == domain,
                EmailDomainModel.kind == kind,
            )
        )
        if row is None:
            row = EmailDomainModel(domain=domain, kind=kind, reason=reason)
            self.s.add(row)
        else:
            row.reason = reason
        await self.s.flush()
        return row

    async def remove(self, domain: str, *, kind: str = KIND_BLOCKED) -> bool:
        domain = domain.strip().lower().rstrip(".")
        row = await self.s.scalar(
            select(EmailDomainModel).where(
                EmailDomainModel.domain == domain,
                EmailDomainModel.kind == kind,
            )
        )
        if row is None:
            return False
        await self.s.delete(row)
        await self.s.flush()
        return True


EmailDomainsMngr = BannedEmailDomainsMngr

__all__ = [
    "EmailDomainModel",
    "BannedEmailDomainModel",
    "BannedEmailDomainsMngr",
    "EmailDomainsMngr",
    "KIND_BLOCKED",
    "KIND_ALLOWED",
]
