"""
Personal glossaries.
Validates, stores and lists a user's terms, enforces the per-plan entry
limit, and converts the glossary to and from CSV (helvetra/backend#170).
"""

import csv
import io
import uuid
from dataclasses import dataclass, field

from cachetools import TTLCache
from sqlalchemy import String, cast, delete, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.glossary import GlossaryEntry
from app.models.subscription import SubscriptionTier
from app.schemas.translate import SUPPORTED_LANGUAGE_CODES, SUPPORTED_LANGUAGES
from app.services.api_key import has_active_b2b_subscription
from app.services.subscription import get_or_create_subscription

# Entries per plan. Entries beyond the limit (after a downgrade) are kept
# but not applied.
BASIC_ENTRY_LIMIT = 5
PAID_ENTRY_LIMIT = 10_000

MAX_FORM_LENGTH = 200
MAX_IMPORT_BYTES = 2_000_000
LANGUAGE_ORDER = [lang["code"] for lang in SUPPORTED_LANGUAGES]


# The entries used for translation, per user, kept briefly so a typing user
# does not reload a large glossary on every request. Any change to a user's
# glossary drops their cached copy.
_applied_cache: TTLCache = TTLCache(maxsize=2000, ttl=120)


def _forget(user_id: uuid.UUID) -> None:
    """Drop the cached entries of a user after their glossary changed."""
    _applied_cache.pop(user_id, None)


async def applicable_entries(db: AsyncSession, user_id: uuid.UUID) -> list[GlossaryEntry]:
    """
    The entries used when translating: the oldest ones, up to the plan's
    limit. After a downgrade the rest stay stored but are not applied.
    """
    cached = _applied_cache.get(user_id)
    if cached is not None:
        return cached
    limit = await entry_limit(db, user_id)
    rows = await db.execute(
        select(GlossaryEntry)
        .where(GlossaryEntry.user_id == user_id)
        .order_by(GlossaryEntry.created_at, GlossaryEntry.id)
        .limit(limit)
    )
    entries = list(rows.scalars().all())
    _applied_cache[user_id] = entries
    return entries


class GlossaryError(Exception):
    """A glossary request that cannot be carried out, with a code for clients."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


async def entry_limit(db: AsyncSession, user_id: uuid.UUID) -> int:
    """How many entries the user's plan allows."""
    subscription = await get_or_create_subscription(db, user_id)
    if subscription.tier != SubscriptionTier.FREE:
        return PAID_ENTRY_LIMIT
    if await has_active_b2b_subscription(db, user_id):
        return PAID_ENTRY_LIMIT
    return BASIC_ENTRY_LIMIT


def clean_forms(forms: dict[str, str], keep_untranslated: bool) -> dict[str, str]:
    """
    Normalise and validate an entry's forms: supported language codes,
    trimmed text of bounded length, two or more languages for a translated
    term, exactly one for a term kept as written.
    """
    cleaned: dict[str, str] = {}
    for code, text in forms.items():
        code = code.strip().lower()
        text = " ".join(str(text).split())
        if not text:
            continue
        if code not in SUPPORTED_LANGUAGE_CODES:
            raise GlossaryError("UNSUPPORTED_LANGUAGE", f"'{code}' is not a supported language.")
        if len(text) > MAX_FORM_LENGTH:
            raise GlossaryError(
                "GLOSSARY_TERM_TOO_LONG", f"Terms can be at most {MAX_FORM_LENGTH} characters."
            )
        cleaned[code] = text
    if keep_untranslated and len(cleaned) != 1:
        raise GlossaryError(
            "GLOSSARY_INVALID_ENTRY", "A term kept as written has exactly one form."
        )
    if not keep_untranslated and len(cleaned) < 2:
        raise GlossaryError("GLOSSARY_INVALID_ENTRY", "Give the term in at least two languages.")
    return cleaned


async def _find_duplicate(
    db: AsyncSession, user_id: uuid.UUID, forms: dict[str, str], ignore_id: uuid.UUID | None
) -> GlossaryEntry | None:
    """Return an entry that already holds one of these forms in the same language."""
    conditions = [
        func.lower(GlossaryEntry.forms[code].astext) == text.lower() for code, text in forms.items()
    ]
    query = select(GlossaryEntry).where(GlossaryEntry.user_id == user_id, or_(*conditions))
    if ignore_id is not None:
        query = query.where(GlossaryEntry.id != ignore_id)
    return (await db.execute(query.limit(1))).scalar_one_or_none()


async def count_entries(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Number of entries the user has stored."""
    result = await db.execute(
        select(func.count()).select_from(GlossaryEntry).where(GlossaryEntry.user_id == user_id)
    )
    return int(result.scalar_one())


async def create_entry(
    db: AsyncSession, user_id: uuid.UUID, forms: dict[str, str], keep_untranslated: bool
) -> GlossaryEntry:
    """Add an entry, within the plan's limit and without duplicating a term."""
    _forget(user_id)
    cleaned = clean_forms(forms, keep_untranslated)
    limit = await entry_limit(db, user_id)
    if await count_entries(db, user_id) >= limit:
        raise GlossaryError(
            "GLOSSARY_LIMIT_REACHED", f"Your plan allows {limit:,} glossary entries."
        )
    if await _find_duplicate(db, user_id, cleaned, None):
        raise GlossaryError("GLOSSARY_DUPLICATE", "One of these terms is already in your glossary.")
    entry = GlossaryEntry(user_id=user_id, forms=cleaned, keep_untranslated=keep_untranslated)
    db.add(entry)
    await db.flush()
    await db.refresh(entry)
    return entry


async def get_entry(db: AsyncSession, user_id: uuid.UUID, entry_id: uuid.UUID) -> GlossaryEntry:
    """Return one of the user's entries; other users' entries are not found."""
    entry = (
        await db.execute(
            select(GlossaryEntry).where(
                GlossaryEntry.id == entry_id, GlossaryEntry.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise GlossaryError("GLOSSARY_ENTRY_NOT_FOUND", "This glossary entry does not exist.")
    return entry


async def update_entry(
    db: AsyncSession,
    user_id: uuid.UUID,
    entry_id: uuid.UUID,
    forms: dict[str, str],
    keep_untranslated: bool,
) -> GlossaryEntry:
    """Replace an entry's forms."""
    _forget(user_id)
    entry = await get_entry(db, user_id, entry_id)
    cleaned = clean_forms(forms, keep_untranslated)
    if await _find_duplicate(db, user_id, cleaned, entry.id):
        raise GlossaryError("GLOSSARY_DUPLICATE", "One of these terms is already in your glossary.")
    entry.forms = cleaned
    entry.keep_untranslated = keep_untranslated
    await db.flush()
    await db.refresh(entry)
    return entry


async def delete_entry(db: AsyncSession, user_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    """Remove one entry."""
    _forget(user_id)
    await db.delete(await get_entry(db, user_id, entry_id))
    await db.flush()


async def delete_all(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Remove every entry of the user; return how many there were."""
    _forget(user_id)
    result = await db.execute(delete(GlossaryEntry).where(GlossaryEntry.user_id == user_id))
    return result.rowcount or 0


async def list_entries(
    db: AsyncSession, user_id: uuid.UUID, search: str | None, offset: int, limit: int
) -> tuple[list[GlossaryEntry], int]:
    """A page of the user's entries, oldest first, optionally filtered by text."""
    query = select(GlossaryEntry).where(GlossaryEntry.user_id == user_id)
    if search and search.strip():
        # Search the written forms only, not the language codes they are
        # stored under, and treat % and _ as plain characters.
        needle = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        every_form = literal_column("'$.*'::jsonpath")
        all_forms = func.jsonb_path_query_array(GlossaryEntry.forms, every_form)
        values = cast(all_forms, String)
        query = query.where(values.ilike(f"%{needle}%", escape="\\"))
    total = int((await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one())
    rows = await db.execute(
        query.order_by(GlossaryEntry.created_at, GlossaryEntry.id).offset(offset).limit(limit)
    )
    return list(rows.scalars().all()), total


async def export_csv(db: AsyncSession, user_id: uuid.UUID) -> str:
    """The whole glossary as CSV: a keep column, then one column per language."""
    rows = await db.execute(
        select(GlossaryEntry)
        .where(GlossaryEntry.user_id == user_id)
        .order_by(GlossaryEntry.created_at, GlossaryEntry.id)
    )
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["keep", *LANGUAGE_ORDER])
    for entry in rows.scalars():
        writer.writerow(
            [
                "yes" if entry.keep_untranslated else "",
                *(entry.forms.get(c, "") for c in LANGUAGE_ORDER),
            ]
        )
    return out.getvalue()


# Values meaning "yes" in the keep column, in the four interface languages.
_YES = {"yes", "y", "true", "1", "x", "ja", "j", "oui", "si", "sì"}


@dataclass
class ImportResult:
    """What an import did."""

    created: int = 0
    skipped: int = 0
    problems: list[str] = field(default_factory=list)


async def import_csv(db: AsyncSession, user_id: uuid.UUID, text: str) -> ImportResult:
    """
    Add entries from CSV with language codes as column names and an optional
    keep column. Invalid or duplicate rows are skipped and reported; import
    stops at the plan's limit.
    """
    _forget(user_id)
    if len(text.encode()) > MAX_IMPORT_BYTES:
        raise GlossaryError("GLOSSARY_IMPORT_TOO_LARGE", "The file is larger than 2 MB.")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    columns = [c.strip().lower() for c in (reader.fieldnames or [])]
    if not set(columns) & SUPPORTED_LANGUAGE_CODES:
        raise GlossaryError(
            "GLOSSARY_IMPORT_INVALID",
            "The first row must name the languages, for example: de,fr,it",
        )
    result = ImportResult()
    room = await entry_limit(db, user_id) - await count_entries(db, user_id)
    for line, row in enumerate(reader, start=2):
        values = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
        keep = values.pop("keep", "").strip().lower() in {
            "yes",
            "y",
            "true",
            "1",
            "ja",
            "oui",
            "si",
            "sì",
            "x",
        }
        forms = {k: v for k, v in values.items() if k in SUPPORTED_LANGUAGE_CODES}
        if not any(v.strip() for v in forms.values()):
            continue
        if room <= 0:
            result.skipped += 1
            if len(result.problems) < 20:
                result.problems.append(f"Row {line}: glossary limit reached")
            continue
        try:
            cleaned = clean_forms(forms, keep)
            if await _find_duplicate(db, user_id, cleaned, None):
                raise GlossaryError("GLOSSARY_DUPLICATE", "already in your glossary")
        except GlossaryError as error:
            result.skipped += 1
            if len(result.problems) < 20:
                result.problems.append(f"Row {line}: {error.message}")
            continue
        db.add(GlossaryEntry(user_id=user_id, forms=cleaned, keep_untranslated=keep))
        await db.flush()
        result.created += 1
        room -= 1
    return result
