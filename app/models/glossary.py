"""
Glossary model.
A user's personal terminology: how a term is to be translated into each
language, or that it stays untranslated.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class GlossaryEntry(Base):
    """One term with its form per language, or a term kept as written."""

    __tablename__ = "glossary_entries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Language code -> the term in that language, e.g. {"de": "Gemeinderat",
    # "fr": "conseil communal"}. A kept term has exactly one form.
    forms: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False)
    keep_untranslated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_glossary_entries_user_created", "user_id", "created_at"),)
