"""
App Store purchases are honoured only when they are genuinely signed by the
App Store for this app and still active, and a purchase is metered and
rate-limited like an account (helvetra/backend#94).

The tests build their own certificate chain with the same shape as Apple's
(root, intermediate, leaf, with Apple's marker extensions) and install its
root in place of Apple's, so the real verification code runs end to end.
"""

import base64
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from app.main import app
from app.services import apple_storekit
from app.services.subscription import bind_apple_purchase
from app.services.usage_tracker import UsageResult, anonymous_usage_tracker

LEAF_MARKER = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
INTERMEDIATE_MARKER = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")
BUNDLE_ID = "ch.helvetra.app"


def _certificate(subject, issuer_name, public_key, signing_key, *, ca, marker=None):
    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_name)]))
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=not ca, key_cert_sign=ca, crl_sign=ca,
                content_commitment=False, key_encipherment=False, data_encipherment=False,
                key_agreement=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
            critical=False,
        )
    )
    if marker is not None:
        builder = builder.add_extension(x509.UnrecognizedExtension(marker, b"\x05\x00"), False)
    return builder.sign(signing_key, hashes.SHA256())


class Chain:
    """A root, intermediate and leaf shaped like the App Store's signing chain."""

    def __init__(self, name: str = "Test"):
        self.root_key = ec.generate_private_key(ec.SECP256R1())
        self.intermediate_key = ec.generate_private_key(ec.SECP256R1())
        self.leaf_key = ec.generate_private_key(ec.SECP256R1())
        self.root = _certificate(
            f"{name} Root", f"{name} Root", self.root_key.public_key(), self.root_key, ca=True
        )
        self.intermediate = _certificate(
            f"{name} Intermediate", f"{name} Root", self.intermediate_key.public_key(),
            self.root_key, ca=True, marker=INTERMEDIATE_MARKER,
        )
        self.leaf = _certificate(
            f"{name} Leaf", f"{name} Intermediate", self.leaf_key.public_key(),
            self.intermediate_key, ca=False, marker=LEAF_MARKER,
        )

    @property
    def root_der(self) -> bytes:
        return self.root.public_bytes(serialization.Encoding.DER)

    def sign(self, **overrides) -> str:
        """Sign a transaction the way the App Store does, with the chain in the header."""
        now_ms = int(time.time() * 1000)
        payload = {
            "transactionId": "2000000000000001",
            "originalTransactionId": "2000000000000001",
            "bundleId": BUNDLE_ID,
            "productId": "ch.helvetra.plus.yearly",
            "purchaseDate": now_ms - 86_400_000,
            "expiresDate": now_ms + 30 * 86_400_000,
            "type": "Auto-Renewable Subscription",
            "inAppOwnershipType": "PURCHASED",
            "environment": "Production",
            "signedDate": now_ms,
        }
        payload.update(overrides)
        payload = {k: v for k, v in payload.items() if v is not None}
        x5c = [
            base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode()
            for c in (self.leaf, self.intermediate, self.root)
        ]
        return jwt.encode(payload, self.leaf_key, algorithm="ES256", headers={"x5c": x5c})


@pytest.fixture(scope="module")
def chain() -> Chain:
    return Chain()


@pytest.fixture
def store(chain):
    """Turn purchase verification on, trusting the test chain's root."""
    with (
        patch.object(apple_storekit, "_load_root_certificate", return_value=chain.root_der),
        patch.object(apple_storekit.settings, "apple_storekit_enabled", True),
        patch.object(apple_storekit.settings, "apple_allow_sandbox_purchases", False),
        patch.object(apple_storekit.settings, "apple_bundle_id", BUNDLE_ID),
    ):
        apple_storekit._reset_for_tests()
        yield chain
    apple_storekit._reset_for_tests()


class TestVerification:
    """Only a transaction really signed for this app is accepted."""

    def test_bundled_root_certificate_matches_its_fingerprint(self):
        assert len(apple_storekit._load_root_certificate()) > 0

    async def test_genuine_active_purchase_is_accepted(self, store):
        transaction = await apple_storekit.verify_transaction(store.sign())
        assert transaction is not None
        assert transaction.tier == "pro"
        assert transaction.original_transaction_id == "2000000000000001"
        assert transaction.is_active() is True

    async def test_monthly_product_is_known(self, store):
        transaction = await apple_storekit.verify_transaction(
            store.sign(productId="ch.helvetra.plus.monthly")
        )
        assert transaction.tier == "pro" and transaction.is_active()

    async def test_signature_from_another_authority_is_rejected(self, store):
        forged = Chain("Attacker").sign()
        assert await apple_storekit.verify_transaction(forged) is None

    async def test_tampered_payload_is_rejected(self, store):
        header, payload, signature = store.sign().split(".")
        other_payload = store.sign(expiresDate=int(time.time() * 1000) + 10**12).split(".")[1]
        assert await apple_storekit.verify_transaction(
            f"{header}.{other_payload}.{signature}"
        ) is None

    async def test_unsigned_or_locally_signed_transaction_is_rejected(self, store):
        local = jwt.encode({"bundleId": BUNDLE_ID, "environment": "Xcode"}, "k" * 32, "HS256")
        assert await apple_storekit.verify_transaction(local) is None
        assert await apple_storekit.verify_transaction("not-a-transaction") is None

    async def test_other_apps_purchase_is_rejected(self, store):
        assert await apple_storekit.verify_transaction(store.sign(bundleId="com.other.app")) is None

    async def test_sandbox_purchase_is_rejected_unless_allowed(self, store):
        sandbox = store.sign(environment="Sandbox")
        assert await apple_storekit.verify_transaction(sandbox) is None

        with patch.object(apple_storekit.settings, "apple_allow_sandbox_purchases", True):
            apple_storekit._reset_for_tests()
            transaction = await apple_storekit.verify_transaction(sandbox)
        assert transaction is not None and transaction.environment == "Sandbox"

    async def test_expired_purchase_is_not_active(self, store):
        expired = store.sign(expiresDate=int(time.time() * 1000) - 1000)
        transaction = await apple_storekit.verify_transaction(expired)
        assert transaction is not None and transaction.is_active() is False

    async def test_purchase_without_expiry_is_not_active(self, store):
        transaction = await apple_storekit.verify_transaction(store.sign(expiresDate=None))
        assert transaction is not None and transaction.is_active() is False

    async def test_refunded_purchase_is_not_active(self, store):
        refunded = store.sign(revocationDate=int(time.time() * 1000) - 1000)
        transaction = await apple_storekit.verify_transaction(refunded)
        assert transaction is not None and transaction.is_active() is False

    async def test_unknown_product_unlocks_nothing(self, store):
        transaction = await apple_storekit.verify_transaction(
            store.sign(productId="ch.helvetra.something.else")
        )
        assert transaction is not None and transaction.is_active() is False

    async def test_one_time_purchase_type_is_rejected(self, store):
        assert await apple_storekit.verify_transaction(store.sign(type="Consumable")) is None

    async def test_nothing_is_accepted_while_switched_off(self, store):
        with patch.object(apple_storekit.settings, "apple_storekit_enabled", False):
            assert await apple_storekit.verify_transaction(store.sign()) is None

    async def test_shared_prefix_does_not_reuse_a_cached_result(self, store):
        genuine = store.sign()
        assert await apple_storekit.verify_transaction(genuine) is not None
        # Same first 64 characters as a genuine transaction, garbage after.
        assert await apple_storekit.verify_transaction(genuine[:64] + "garbage") is None


def completion(content: str) -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


def usage(allowed: bool, used: int = 0) -> UsageResult:
    return UsageResult(
        allowed=allowed, characters_used=used, characters_limit=500_000,
        characters_remaining=max(0, 500_000 - used), reset_at=9999999999,
    )


class TestPurchaseWithoutAccount:
    """A subscriber without an account gets the plan, metered per purchase."""

    def test_long_text_is_translated_and_counted_on_the_purchase(
        self, store, httpx_mock: HTTPXMock
    ):
        httpx_mock.add_response(json=completion("Bonjour"))
        text = "Hello there. " * 100  # 1,300 characters: over the free limit of 500
        with patch.object(
            anonymous_usage_tracker, "check_and_record_purchase_usage",
            new_callable=AsyncMock, return_value=usage(True, len(text)),
        ) as counted:
            response = TestClient(app).post(
                "/api/v1/translate",
                json={"text": text, "source_lang": "en", "target_lang": "fr"},
                headers={"X-Client": "helvetra-ios", "X-StoreKit-JWS": store.sign()},
            )

        assert response.status_code == 200
        counted.assert_awaited_once_with("2000000000000001", len(text))

    def test_used_up_purchase_is_refused_without_model_call(self, store, httpx_mock: HTTPXMock):
        with patch.object(
            anonymous_usage_tracker, "check_and_record_purchase_usage",
            new_callable=AsyncMock, return_value=usage(False, 500_000),
        ):
            response = TestClient(app).post(
                "/api/v1/translate",
                json={"text": "Hello", "source_lang": "en", "target_lang": "fr"},
                headers={"X-StoreKit-JWS": store.sign()},
            )

        assert response.status_code == 429
        assert response.json()["error"]["code"] == "USAGE_LIMIT_EXCEEDED"
        assert httpx_mock.get_requests() == []

    def test_forged_purchase_gets_free_limits(self, store, httpx_mock: HTTPXMock):
        response = TestClient(app).post(
            "/api/v1/translate",
            json={"text": "Hello there. " * 100, "source_lang": "en", "target_lang": "fr"},
            headers={"X-Client": "helvetra-ios", "X-StoreKit-JWS": Chain("Attacker").sign()},
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "TEXT_TOO_LONG"
        assert httpx_mock.get_requests() == []

    def test_purchase_is_rate_limited_per_purchase_not_skipped(self, store, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=completion("Bonjour"))
        allowed = SimpleNamespace(allowed=True, remaining=59, reset_at=9999999999, retry_after=0)
        with (
            patch(
                "app.core.middleware.rate_limiter.check_rate_limit",
                new_callable=AsyncMock, return_value=allowed,
            ) as limiter,
            patch.object(
                anonymous_usage_tracker, "check_and_record_purchase_usage",
                new_callable=AsyncMock, return_value=usage(True, 5),
            ),
        ):
            TestClient(app).post(
                "/api/v1/translate",
                json={"text": "Hello", "source_lang": "en", "target_lang": "fr"},
                headers={"X-StoreKit-JWS": store.sign()},
            )

        assert limiter.await_args.args[0] == "purchase:2000000000000001"


class TestOnePurchaseOneAccount:
    """A purchase can be attached to a single account."""

    async def test_purchase_held_by_another_account_is_not_attached(self):
        db = AsyncMock()
        held = MagicMock()
        held.first.return_value = (object(),)
        db.execute.return_value = held
        transaction = SimpleNamespace(original_transaction_id="2000000000000001", tier="pro")

        assert await bind_apple_purchase(db, uuid4(), transaction) is False
        db.flush.assert_not_awaited()
