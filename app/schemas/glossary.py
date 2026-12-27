"""
Glossary request and response schemas.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class GlossaryEntryIn(BaseModel):
    """An entry as the client sends it."""

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "forms": {
                        "de": "Gemeinderat",
                        "fr": "conseil communal",
                        "it": "consiglio comunale",
                    }
                },
                {"forms": {"en": "Helvetra Sync"}, "keep_untranslated": True},
            ]
        }
    }

    forms: dict[str, str] = Field(
        ...,
        max_length=20,
        description=(
            "The term per language code, e.g. {'de': 'Gemeinderat', 'fr': 'conseil communal'}"
        ),
    )
    keep_untranslated: bool = Field(
        default=False, description="Keep the term as written in every language (one form only)"
    )


class GlossaryEntryOut(BaseModel):
    """A stored entry."""

    id: UUID
    forms: dict[str, str]
    keep_untranslated: bool
    created_at: datetime
    updated_at: datetime


class GlossaryListOut(BaseModel):
    """A page of entries with the plan's limit."""

    entries: list[GlossaryEntryOut]
    total: int
    max_entries: int = Field(description="Entries the plan allows")
    applied_entries: int = Field(
        description="Entries used in translations: all of them, up to the plan's limit"
    )


class GlossaryImportOut(BaseModel):
    """What an import did."""

    created: int
    skipped: int
    problems: list[str]
