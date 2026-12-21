"""
Translation endpoint.
Handles text translation requests between supported languages.
"""

import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_client_ip, get_current_user_optional
from app.api.translation_errors import translate_reserved_or_http_error
from app.core.database import get_db
from app.core.tiers import Tier, TierConfig, get_tier_config
from app.models.user import User
from app.schemas.translate import (
    SUPPORTED_LANGUAGE_CODES,
    PartialTranslateRequest,
    TranslateRequest,
    TranslateResponse,
)
from app.services.apple_storekit import verify_transaction
from app.services.subscription import (
    UsageReservation,
    get_or_create_subscription,
    reserve_usage,
)
from app.services.translation import (
    translate_segment,
    translate_text,
    trim_partial_context,
)
from app.services.usage_tracker import ANONYMOUS_TRIAL_DAYS, anonymous_usage_tracker

logger = logging.getLogger(__name__)
router = APIRouter()


async def get_storekit_tier(request: Request) -> str | None:
    """Check if request has a valid StoreKit subscription and return tier."""
    jws = request.headers.get("X-StoreKit-JWS")
    if not jws:
        return None

    try:
        from datetime import datetime, timezone

        transaction = await verify_transaction(jws)
        if transaction and transaction.tier:
            # Check if subscription is still valid
            if transaction.expires_date:
                now = datetime.now(timezone.utc)
                if transaction.expires_date > now:
                    logger.info(f"StoreKit subscription valid: {transaction.product_id}")
                    return transaction.tier
            else:
                # Non-expiring product - assume valid
                return transaction.tier
        return None
    except Exception as e:
        logger.warning(f"StoreKit verification failed in translate: {e}")
        return None


def get_user_tier(
    user: User | None, subscription_tier: str | None, is_ios_client: bool = False
) -> Tier:
    """Determine the effective tier for a request."""
    # If we have a subscription tier (from DB or StoreKit), use it
    if subscription_tier:
        return Tier(subscription_tier)
    # Anonymous user with no subscription
    if user is None:
        # App requests without an account get the FREE tier limits, not the ANONYMOUS ones
        return Tier.FREE if is_ios_client else Tier.ANONYMOUS
    # Authenticated user with no subscription
    return Tier.FREE


def _is_ios_app(http_request: Request) -> bool:
    """Whether the request comes from the Helvetra iOS app."""
    return http_request.headers.get("X-Client") == "helvetra-ios"


# Text-too-long message for the iOS app, in the app's interface languages.
_IOS_TOO_LONG_MESSAGES = {
    "en": (
        "Up to {limit} characters per translation. Please shorten the text, "
        "or update Helvetra in the App Store: the new version shows a "
        "character counter while you type."
    ),
    "de": (
        "Bis zu {limit} Zeichen pro Übersetzung. Bitte kürzen Sie den Text, "
        "oder aktualisieren Sie Helvetra im App Store: Die neue Version zeigt "
        "beim Tippen einen Zeichenzähler."
    ),
    "fr": (
        "Jusqu'à {limit} caractères par traduction. Veuillez raccourcir le "
        "texte, ou mettez à jour Helvetra dans l'App Store : la nouvelle "
        "version affiche un compteur de caractères pendant la saisie."
    ),
    "it": (
        "Fino a {limit} caratteri per traduzione. Accorcia il testo, oppure "
        "aggiorna Helvetra nell'App Store: la nuova versione mostra un "
        "contatore di caratteri mentre scrivi."
    ),
}


def _ios_too_long_message(http_request: Request, limit: int) -> str:
    """Pick the text-too-long message in the device's preferred language."""
    lang = "en"
    for part in http_request.headers.get("Accept-Language", "").split(","):
        candidate = part.split(";")[0].strip().lower()[:2]
        if candidate in _IOS_TOO_LONG_MESSAGES:
            lang = candidate
            break
    # Swiss thousands separator in German, French and Italian (5'000).
    number = f"{limit:,}" if lang == "en" else f"{limit:,}".replace(",", "'")
    return _IOS_TOO_LONG_MESSAGES[lang].format(limit=number)


def _require_supported_language(code: str) -> None:
    """Reject a language code we do not yet support."""
    if code not in SUPPORTED_LANGUAGE_CODES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "UNSUPPORTED_LANGUAGE",
                "message": (
                    f"'{code}' is not yet supported. "
                    "Interested in this language? Reach out to gruezi@helvetra.ch"
                ),
            },
        )


async def _resolve_tier(
    user: User | None, http_request: Request, db: AsyncSession
) -> Tier:
    """Determine the effective tier for a request (DB subscription or StoreKit)."""
    is_ios_client = http_request.headers.get("X-Client") == "helvetra-ios"

    subscription_tier = None
    if user:
        subscription = await get_or_create_subscription(db, user.id)
        subscription_tier = subscription.tier.value
    else:
        storekit_tier = await get_storekit_tier(http_request)
        if storekit_tier:
            subscription_tier = storekit_tier

    return get_user_tier(user, subscription_tier, is_ios_client)


async def _enforce_limits(
    tier: Tier,
    config: TierConfig,
    length: int,
    http_request: Request,
    user: User | None,
    db: AsyncSession,
    text_length: int | None = None,
) -> UsageReservation | None:
    """
    Enforce the per-request character limit, the monthly quota for signed-in
    users, the free period and weekly limit for anonymous users, the monthly per-IP budget
    for unverified iOS app requests. `length` is the number of
    characters actually translated (full text, or one segment), so partial
    requests are charged only for the segment they retranslate.
    `text_length` is the size of the whole text sent, context included, and
    is what the per-request limit applies to (defaults to `length`).
    """
    if text_length is None:
        text_length = length
    if text_length > config.max_chars_per_request and _is_ios_app(http_request):
        # App version 1.0 shows a server message only when every error field
        # is a string, so this error has no numeric "limit". The message also
        # points to the update, which shows a character counter while typing.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "TEXT_TOO_LONG",
                "message": _ios_too_long_message(
                    http_request, config.max_chars_per_request
                ),
            },
        )
    if text_length > config.max_chars_per_request:
        message = (
            f"Text exceeds {config.max_chars_per_request} character limit. "
            "Create a free account for longer texts."
            if tier == Tier.ANONYMOUS
            else f"Text exceeds {config.max_chars_per_request} character limit for your plan."
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "TEXT_TOO_LONG",
                "message": message,
                "limit": config.max_chars_per_request,
            },
        )

    reservation: UsageReservation | None = None
    if user is not None:
        # The characters are reserved here, before the model is called, under
        # a row lock: requests sent in parallel each see what the others took
        # (helvetra/backend#144). A failed translation gives them back.
        reservation = await reserve_usage(db, user.id, length)
        if not reservation.granted:
            usage = reservation.status
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "USAGE_LIMIT_EXCEEDED",
                    "message": (
                        f"Monthly limit of {usage.characters_limit} characters reached."
                    ),
                    "characters_used": usage.characters_used,
                    "characters_limit": usage.characters_limit,
                },
            )

    if tier == Tier.ANONYMOUS:
        client_ip = get_client_ip(http_request)
        if await anonymous_usage_tracker.anonymous_trial_ended(client_ip):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "SIGNUP_REQUIRED",
                    "message": (
                        "Translating without an account is limited to "
                        f"{ANONYMOUS_TRIAL_DAYS} days. "
                        "Create a free account to keep translating."
                    ),
                },
            )
        usage_result = await anonymous_usage_tracker.check_and_record_usage(
            client_ip, length
        )
        if not usage_result.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "WEEKLY_LIMIT_EXCEEDED",
                    "message": (
                        f"Weekly limit of {usage_result.characters_limit} characters "
                        "reached. Create a free account for more."
                    ),
                    "characters_used": usage_result.characters_used,
                    "characters_limit": usage_result.characters_limit,
                    "reset_at": usage_result.reset_at,
                },
            )

    elif user is None and tier == Tier.FREE:
        # The iOS app's header is not verified, so anyone can send it. Until
        # the app proves itself (helvetra/backend#117), these requests get
        # the free plan's monthly budget, counted per IP.
        client_ip = get_client_ip(http_request)
        usage_result = await anonymous_usage_tracker.check_and_record_ios_usage(
            client_ip, length
        )
        if not usage_result.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "USAGE_LIMIT_EXCEEDED",
                    "message": (
                        f"Monthly limit of {usage_result.characters_limit} characters "
                        "reached. Create a free account for more."
                    ),
                    "characters_used": usage_result.characters_used,
                    "characters_limit": usage_result.characters_limit,
                    "reset_at": usage_result.reset_at,
                },
            )

    return reservation


@router.post("/translate", response_model=TranslateResponse)
async def translate(
    request: TranslateRequest,
    http_request: Request,
    user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> TranslateResponse:
    """
    Translate text from source language to target language.
    Enforces per-request and period character limits based on user tier.
    """
    if request.source_lang != "auto":
        _require_supported_language(request.source_lang)
    _require_supported_language(request.target_lang)

    tier = await _resolve_tier(user, http_request, db)
    config = get_tier_config(tier)
    text_length = len(request.text)
    reservation = await _enforce_limits(tier, config, text_length, http_request, user, db)

    result = await translate_reserved_or_http_error(
        translate_text(
            text=request.text,
            source_lang=request.source_lang,
            target_lang=request.target_lang,
            formality=request.formality,
            dialect=request.dialect,
        ),
        db,
        user.id if user else None,
        reservation,
    )

    response_data = {
        "translation": result.translation,
        "source_lang": result.detected_source_lang or request.source_lang,
        "target_lang": request.target_lang,
    }
    if result.detected_source_lang:
        response_data["detected_source_lang"] = result.detected_source_lang

    return TranslateResponse(
        success=True,
        data=response_data,
        meta={
            "characters": text_length,
            "processing_time_ms": result.processing_time_ms,
        },
    )


# Partial translations are charged by segment, but the model also reads the
# context. These bound that reading per day, so many tiny segments with long
# context cannot run up cost far beyond the plan (helvetra/backend#145).
# Every request counts for at least the minimum, whatever its size.
PARTIAL_INPUT_MIN_PER_REQUEST = 200
PARTIAL_DAILY_INPUT_NO_ACCOUNT = 20_000
PARTIAL_DAILY_INPUT_MIN = 50_000
PARTIAL_DAILY_INPUT_PLAN_FACTOR = 4


async def _enforce_partial_input_budget(
    request: PartialTranslateRequest,
    tier: Tier,
    config: TierConfig,
    http_request: Request,
    user: User | None,
) -> None:
    """Refuse a partial translation once today's model input budget is used up."""
    before, after = trim_partial_context(request.context_before, request.context_after)
    model_input = max(
        len(request.segment) + len(before) + len(after), PARTIAL_INPUT_MIN_PER_REQUEST
    )
    if user is not None:
        identity = f"user:{user.id}"
        limit = max(
            PARTIAL_DAILY_INPUT_MIN, PARTIAL_DAILY_INPUT_PLAN_FACTOR * config.period_limit
        )
    else:
        identity = f"ip:{get_client_ip(http_request)}"
        limit = PARTIAL_DAILY_INPUT_NO_ACCOUNT

    result = await anonymous_usage_tracker.check_and_record_partial_input(
        identity, model_input, limit
    )
    if not result.allowed:
        retry_after = max(1, result.reset_at - int(time.time()))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "RATE_LIMIT_EXCEEDED",
                "message": "Too many requests. Please try again later.",
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


@router.post("/translate/partial", response_model=TranslateResponse)
async def translate_partial(
    request: PartialTranslateRequest,
    http_request: Request,
    user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> TranslateResponse:
    """
    Translate a single segment using the surrounding text as read-only context,
    so a client can retranslate only the sentence being edited without losing
    cross-sentence tone, terminology and references. Only the segment is
    translated, charged, and returned. See helvetra/backend#25.
    """
    if request.source_lang == "auto":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "SOURCE_REQUIRED",
                "message": "Partial translation requires an explicit source language.",
            },
        )
    _require_supported_language(request.source_lang)
    _require_supported_language(request.target_lang)

    tier = await _resolve_tier(user, http_request, db)
    config = get_tier_config(tier)
    # Only the segment is translated and charged, but the context goes to the
    # model too, so segment and context together are held to the same
    # per-request limit as a whole-text translation. See helvetra/backend#130.
    segment_length = len(request.segment)
    text_length = segment_length + len(request.context_before) + len(request.context_after)
    await _enforce_partial_input_budget(request, tier, config, http_request, user)
    reservation = await _enforce_limits(
        tier, config, segment_length, http_request, user, db, text_length=text_length
    )

    result = await translate_reserved_or_http_error(
        translate_segment(
            segment=request.segment,
            source_lang=request.source_lang,
            target_lang=request.target_lang,
            context_before=request.context_before,
            context_after=request.context_after,
            formality=request.formality,
            dialect=request.dialect,
        ),
        db,
        user.id if user else None,
        reservation,
    )

    return TranslateResponse(
        success=True,
        data={
            "translation": result.translation,
            "source_lang": request.source_lang,
            "target_lang": request.target_lang,
        },
        meta={
            "characters": segment_length,
            "processing_time_ms": result.processing_time_ms,
        },
    )
