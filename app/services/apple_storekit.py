"""
App Store purchase verification.
Checks that a signed transaction or server notification really comes from the
App Store for this app, and reports what subscription it entitles to.
"""

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.Type import Type
from appstoreserverlibrary.signed_data_verifier import (
    SignedDataVerifier,
    VerificationException,
)
from cachetools import TTLCache
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# The subscriptions sold in the app, and the plan each one unlocks.
APPLE_PRODUCT_TIERS = {
    "ch.helvetra.plus.monthly": "pro",
    "ch.helvetra.plus.yearly": "pro",
}

# Every signature must chain up to this root. The fingerprint is the one Apple
# publishes; the file is refused if it does not match, so a swapped file
# cannot make forged purchases look genuine.
_ROOT_CERTIFICATE = Path(__file__).parent / "apple_roots" / "AppleRootCA-G3.cer"
_ROOT_SHA256 = "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179"

# Verified results are remembered briefly, keyed by a hash of the whole signed
# text: the app sends the same transaction with every request.
_verified: TTLCache = TTLCache(maxsize=2000, ttl=300)
_NOT_VALID = object()

_verifiers: list[SignedDataVerifier] | None = None


@dataclass
class AppleTransaction:
    """What a verified App Store transaction says about a subscription."""

    transaction_id: str
    original_transaction_id: str
    product_id: str
    purchase_date: datetime
    expires_date: datetime | None
    is_upgraded: bool
    environment: str
    tier: str | None
    revoked: bool = False

    def is_active(self, now: datetime | None = None) -> bool:
        """
        Whether the transaction entitles to its plan right now: a known
        product, not refunded or replaced, and not yet expired.
        """
        if self.tier is None or self.revoked or self.is_upgraded:
            return False
        if self.expires_date is None:
            return False
        return self.expires_date > (now or datetime.now(timezone.utc))


@dataclass
class AppleSubscriptionStatus:
    """Subscription status from App Store Server Notification."""

    notification_uuid: str  # used to dedupe replays (helvetra/backend#96)
    notification_type: str
    original_transaction_id: str
    product_id: str
    status: str  # active, expired, in_billing_retry, revoked
    expires_date: datetime | None
    auto_renew_status: bool
    tier: str | None


def _load_root_certificate() -> bytes:
    """Read the bundled root certificate and confirm it is the expected one."""
    data = _ROOT_CERTIFICATE.read_bytes()
    fingerprint = x509.load_der_x509_certificate(data).fingerprint(hashes.SHA256()).hex()
    if fingerprint != _ROOT_SHA256:
        raise RuntimeError("Bundled App Store root certificate does not match its fingerprint")
    return data


def _get_verifiers() -> list[SignedDataVerifier]:
    """
    Build the verifiers for the environments this server accepts. Production
    purchases are always accepted; sandbox ones (TestFlight and test accounts,
    which cost nothing) only when explicitly allowed for testing.
    """
    global _verifiers
    if _verifiers is None:
        root = _load_root_certificate()
        environments = [Environment.PRODUCTION]
        if settings.apple_allow_sandbox_purchases:
            environments.append(Environment.SANDBOX)
        _verifiers = [
            SignedDataVerifier(
                root_certificates=[root],
                # Certificate validity is judged at signing time, without
                # network calls to the issuer during a translation request.
                enable_online_checks=False,
                environment=environment,
                bundle_id=settings.apple_bundle_id,
                app_apple_id=settings.apple_app_apple_id,
            )
            for environment in environments
        ]
    return _verifiers


def _reset_for_tests() -> None:
    """Test-only hook: forget cached verifiers and results."""
    global _verifiers
    _verifiers = None
    _verified.clear()


def _from_milliseconds(value: int | None) -> datetime | None:
    """Convert App Store timestamps (milliseconds since epoch) to a datetime."""
    if not value:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _verify_with_any(method: str, signed: str):
    """
    Run one verification method against each accepted environment and return
    the first decoded result. Raises the last failure if none accepts it.
    """
    failure: VerificationException | None = None
    for verifier in _get_verifiers():
        try:
            return getattr(verifier, method)(signed)
        except VerificationException as error:
            failure = error
    raise failure  # at least one verifier always exists


def _to_transaction(payload) -> AppleTransaction | None:
    """Turn a verified transaction payload into our own description of it."""
    if payload.type != Type.AUTO_RENEWABLE_SUBSCRIPTION:
        return None
    purchase_date = _from_milliseconds(payload.purchaseDate)
    if not payload.originalTransactionId or not payload.productId or purchase_date is None:
        return None
    return AppleTransaction(
        transaction_id=payload.transactionId or "",
        original_transaction_id=payload.originalTransactionId,
        product_id=payload.productId,
        purchase_date=purchase_date,
        expires_date=_from_milliseconds(payload.expiresDate),
        is_upgraded=bool(payload.isUpgraded),
        environment=payload.rawEnvironment or "",
        tier=APPLE_PRODUCT_TIERS.get(payload.productId),
        revoked=payload.revocationDate is not None,
    )


async def verify_transaction(signed_transaction: str) -> AppleTransaction | None:
    """
    Verify a signed App Store transaction and describe it. Returns None unless
    the signature chains to Apple's root and the transaction is for this app,
    in an accepted environment. Whether it is still active is for the caller
    to ask with `is_active()`.
    """
    if not settings.apple_storekit_enabled or not signed_transaction:
        return None

    key = hashlib.sha256(signed_transaction.encode()).hexdigest()
    cached = _verified.get(key)
    if cached is not None:
        return None if cached is _NOT_VALID else cached

    try:
        payload = _verify_with_any("verify_and_decode_transaction", signed_transaction)
        transaction = _to_transaction(payload)
    except VerificationException as error:
        logger.warning("App Store transaction rejected: %s", error.status.name)
        transaction = None
    except Exception:
        logger.exception("Unexpected error verifying App Store transaction")
        transaction = None

    _verified[key] = transaction if transaction is not None else _NOT_VALID
    return transaction


async def active_transaction_from_header(signed_transaction: str | None) -> AppleTransaction | None:
    """Return the verified transaction a request carries, if it is active right now."""
    if not signed_transaction:
        return None
    transaction = await verify_transaction(signed_transaction)
    if transaction is not None and transaction.is_active():
        return transaction
    return None


async def parse_server_notification(signed_payload: str) -> AppleSubscriptionStatus | None:
    """
    Verify an App Store Server Notification (version 2) and report what it
    says about a subscription. Returns None if it cannot be verified.
    """
    if not settings.apple_storekit_enabled:
        return None

    try:
        notification = _verify_with_any("verify_and_decode_notification", signed_payload)
        if not notification.notificationUUID:
            logger.warning("App Store notification without UUID cannot be deduplicated; refused")
            return None
        data = notification.data
        if data is None or not data.signedTransactionInfo:
            logger.warning("App Store notification carries no transaction")
            return None

        transaction = _verify_with_any(
            "verify_and_decode_transaction", data.signedTransactionInfo
        )
        auto_renew_status = True
        if data.signedRenewalInfo:
            renewal = _verify_with_any("verify_and_decode_renewal_info", data.signedRenewalInfo)
            auto_renew_status = renewal.rawAutoRenewStatus != 0
    except VerificationException as error:
        logger.warning("App Store notification rejected: %s", error.status.name)
        return None
    except Exception:
        logger.exception("Unexpected error verifying App Store notification")
        return None

    notification_type = notification.rawNotificationType or ""
    status = "active"
    if notification_type in ("EXPIRED", "REVOKE", "REFUND", "GRACE_PERIOD_EXPIRED"):
        status = "expired"
    elif notification_type == "DID_FAIL_TO_RENEW":
        status = "in_billing_retry"

    logger.info(
        "App Store notification %s/%s for %s",
        notification_type, notification.rawSubtype or "", transaction.productId,
    )
    return AppleSubscriptionStatus(
        notification_uuid=notification.notificationUUID,
        notification_type=notification_type,
        original_transaction_id=transaction.originalTransactionId or "",
        product_id=transaction.productId or "",
        status=status,
        expires_date=_from_milliseconds(transaction.expiresDate),
        auto_renew_status=auto_renew_status,
        tier=APPLE_PRODUCT_TIERS.get(transaction.productId or ""),
    )
