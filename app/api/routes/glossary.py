"""
Glossary endpoints.
Let a signed-in user manage their personal glossary (helvetra/backend#170).
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, get_current_user_from_api_key
from app.core.database import get_db
from app.models.user import User
from app.schemas.glossary import (
    GlossaryEntryIn,
    GlossaryEntryOut,
    GlossaryImportOut,
    GlossaryListOut,
)
from app.services import glossary

# HTTP status per error code.
_STATUS = {
    "GLOSSARY_LIMIT_REACHED": status.HTTP_403_FORBIDDEN,
    "GLOSSARY_DUPLICATE": status.HTTP_409_CONFLICT,
    "GLOSSARY_ENTRY_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "GLOSSARY_IMPORT_TOO_LARGE": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
}


def _http_error(error: glossary.GlossaryError) -> HTTPException:
    """Turn a glossary error into the structured error clients expect."""
    return HTTPException(
        status_code=_STATUS.get(error.code, status.HTTP_400_BAD_REQUEST),
        detail={"code": error.code, "message": error.message},
    )


def _out(entry) -> GlossaryEntryOut:
    return GlossaryEntryOut(
        id=entry.id,
        forms=entry.forms,
        keep_untranslated=entry.keep_untranslated,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def build_router(user_dependency) -> APIRouter:
    """
    The glossary endpoints, for the website and app (signed-in users) and for
    the public API (API keys); `user_dependency` resolves the account.
    """
    router = APIRouter(prefix="/glossary")

    @router.get("", response_model=GlossaryListOut, summary="List glossary entries")
    async def list_glossary(
        q: str | None = Query(default=None, max_length=100),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> GlossaryListOut:
        """
        List the account's glossary entries, oldest first, with the plan's limit.
        `q` filters by the text of any form. There is one glossary per account,
        shared by the website, the app and the API.
        """
        entries, total = await glossary.list_entries(db, user.id, q, offset, limit)
        max_entries = await glossary.entry_limit(db, user.id)
        stored = total if not q else await glossary.count_entries(db, user.id)
        return GlossaryListOut(
            entries=[_out(e) for e in entries],
            total=total,
            max_entries=max_entries,
            applied_entries=min(stored, max_entries),
        )

    @router.post(
        "",
        response_model=GlossaryEntryOut,
        status_code=status.HTTP_201_CREATED,
        summary="Add a glossary entry",
    )
    async def create_glossary_entry(
        body: GlossaryEntryIn,
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> GlossaryEntryOut:
        """
        Add a term in two or more languages; it applies in every direction
        between them. Alternatively send one form with `keep_untranslated`
        to keep a name as written. Errors: GLOSSARY_INVALID_ENTRY (400),
        GLOSSARY_DUPLICATE (409), GLOSSARY_LIMIT_REACHED (403).
        """
        try:
            entry = await glossary.create_entry(db, user.id, body.forms, body.keep_untranslated)
        except glossary.GlossaryError as error:
            raise _http_error(error) from None
        await db.commit()
        return _out(entry)

    @router.put("/{entry_id}", response_model=GlossaryEntryOut, summary="Replace a glossary entry")
    async def update_glossary_entry(
        entry_id: UUID,
        body: GlossaryEntryIn,
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> GlossaryEntryOut:
        """Replace an entry's forms and its keep setting."""
        try:
            entry = await glossary.update_entry(
                db, user.id, entry_id, body.forms, body.keep_untranslated
            )
        except glossary.GlossaryError as error:
            raise _http_error(error) from None
        await db.commit()
        return _out(entry)

    @router.delete(
        "/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a glossary entry"
    )
    async def delete_glossary_entry(
        entry_id: UUID,
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> Response:
        """Remove an entry."""
        try:
            await glossary.delete_entry(db, user.id, entry_id)
        except glossary.GlossaryError as error:
            raise _http_error(error) from None
        await db.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.delete("", status_code=status.HTTP_204_NO_CONTENT, summary="Delete the whole glossary")
    async def delete_glossary(
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> Response:
        """Remove every entry."""
        await glossary.delete_all(db, user.id)
        await db.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get(
        "/export",
        summary="Export the glossary as CSV",
        responses={200: {"content": {"text/csv": {}}}},
    )
    async def export_glossary(
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> Response:
        """
        The whole glossary as CSV: a `keep` column, then one column per
        language code. The same format is accepted by the import.
        """
        return Response(
            content=await glossary.export_csv(db, user.id),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="helvetra-glossary.csv"'},
        )

    @router.post(
        "/import",
        response_model=GlossaryImportOut,
        summary="Import glossary entries from CSV",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "text/csv": {
                        "schema": {"type": "string"},
                        "example": "de,fr,it\nGemeinderat,conseil communal,consiglio comunale\n",
                    }
                },
            }
        },
    )
    async def import_glossary(
        request: Request,
        user: User = Depends(user_dependency),
        db: AsyncSession = Depends(get_db),
    ) -> GlossaryImportOut:
        """
        Add entries from CSV sent as the request body (UTF-8, at most 2 MB).
        The first row names the languages by code; an optional `keep` column
        marks terms kept as written. Existing terms and invalid rows are
        skipped and reported.
        """
        raw = await request.body()
        if len(raw) > glossary.MAX_IMPORT_BYTES:
            raise _http_error(
                glossary.GlossaryError("GLOSSARY_IMPORT_TOO_LARGE", "The file is larger than 2 MB.")
            )
        try:
            result = await glossary.import_csv(db, user.id, raw.decode("utf-8", errors="replace"))
        except glossary.GlossaryError as error:
            raise _http_error(error) from None
        await db.commit()
        return GlossaryImportOut(
            created=result.created, skipped=result.skipped, problems=result.problems
        )

    return router


async def _api_key_user(auth=Depends(get_current_user_from_api_key)) -> User:
    """The account behind an API key (helvetra/backend#173)."""
    return auth[0]


router = build_router(get_current_user)
public_router = build_router(_api_key_user)
