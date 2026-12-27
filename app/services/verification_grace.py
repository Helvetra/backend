"""
Grace period for email verification.
A new account gets the full free plan for 48 hours. After that, until the
address is verified, it translates with the limits of a visitor without an
account. This keeps throwaway accounts from collecting free plans while
giving real people time to click the link (helvetra/backend#149).
"""

from datetime import datetime, timedelta, timezone

from app.models.user import User

GRACE_PERIOD = timedelta(hours=48)

# When the grace period was introduced. Accounts created earlier get their
# 48 hours from this moment, so nobody is limited without warning.
GRACE_INTRODUCED_AT = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)

# Limits while verification is overdue: those of a visitor without account.
UNVERIFIED_MAX_CHARS_PER_REQUEST = 400
UNVERIFIED_WEEKLY_LIMIT = 1_000


def verification_deadline(user: User) -> datetime | None:
    """When the account's grace period ends, or None once the address is verified."""
    if user.email_verified:
        return None
    created = user.created_at
    if not isinstance(created, datetime):  # not yet saved
        created = GRACE_INTRODUCED_AT
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(created, GRACE_INTRODUCED_AT) + GRACE_PERIOD


def verification_overdue(user: User, now: datetime | None = None) -> bool:
    """Whether the account is past its grace period and still unverified."""
    deadline = verification_deadline(user)
    return deadline is not None and (now or datetime.now(timezone.utc)) >= deadline


# The message for each interface language, for clients that show the
# server's text as is (the iOS app).
VERIFICATION_REQUIRED_MESSAGES = {
    "en": (
        "Please verify your email address to keep your Basic plan. Until then you can "
        "translate up to {limit} characters at a time and {weekly} per week. "
        "We sent you a link; you can request a new one in your account."
    ),
    "de": (
        "Bitte verifizieren Sie Ihre E-Mail-Adresse, um Ihren Basic-Plan zu behalten. Bis "
        "dahin können Sie bis zu {limit} Zeichen pro Übersetzung und {weekly} pro Woche "
        "übersetzen. Wir haben Ihnen einen Link geschickt; einen neuen erhalten Sie in "
        "Ihrem Konto."
    ),
    "fr": (
        "Veuillez vérifier votre adresse e-mail pour garder votre forfait Basic. "
        "D'ici là, vous pouvez traduire jusqu'à {limit} caractères à la fois et {weekly} "
        "par semaine. Nous vous avons envoyé un lien ; vous pouvez en demander un "
        "nouveau dans votre compte."
    ),
    "it": (
        "Verifica il tuo indirizzo e-mail per mantenere il piano Basic. Fino ad allora "
        "puoi tradurre al massimo {limit} caratteri alla volta e {weekly} a settimana. "
        "Ti abbiamo inviato un link; puoi richiederne uno nuovo nel tuo account."
    ),
}


def verification_required_message(accept_language: str) -> str:
    """Pick the verification message in the client's preferred language."""
    lang = "en"
    for part in accept_language.split(","):
        candidate = part.split(";")[0].strip().lower()[:2]
        if candidate in VERIFICATION_REQUIRED_MESSAGES:
            lang = candidate
            break
    sep = "," if lang == "en" else "'"
    weekly = f"{UNVERIFIED_WEEKLY_LIMIT:,}".replace(",", sep)
    return VERIFICATION_REQUIRED_MESSAGES[lang].format(
        limit=UNVERIFIED_MAX_CHARS_PER_REQUEST, weekly=weekly
    )
