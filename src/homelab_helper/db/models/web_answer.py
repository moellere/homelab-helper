"""WebAnswer — one person's Approve or Deny, given on a web page (Phase 16.2).

The web process only writes this row. It runs nothing: the approval listener,
where the credentials live, reads the row, records the answer on
``TrustHistory`` and hands an approved proposal to the executor. One answer
per proposal; the first one stands.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from homelab_helper.db.base import Base, now, uuid7


class WebAnswer(Base):
    __tablename__ = "web_answer"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid7)
    proposal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("proposal_log.id"), unique=True)
    approved: Mapped[bool] = mapped_column(Boolean)
    responder: Mapped[str] = mapped_column(String(255))
    """The signed-in person's name at the identity provider."""
    subject: Mapped[str] = mapped_column(String(255))
    """Their stable id (the token's ``sub``)."""
    answered_at: Mapped[datetime] = mapped_column(default=now)
    settled_at: Mapped[datetime | None] = mapped_column()
    """When the listener acted on it; ``None`` while it waits."""
    outcome: Mapped[str | None] = mapped_column(String(255))
    """What the listener did with it, in a line."""


__all__ = ["WebAnswer"]
