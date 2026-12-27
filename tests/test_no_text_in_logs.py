"""Translations are never stored, so user text must not reach the logs (helvetra/backend#163)."""

import logging

import pytest

from app.services.audit_log import mask_email
from app.services.translation import TranslationValidationError, _validate_output

SECRET = "MyVerySecretSentence"


def test_suspicious_output_logs_lengths_only(caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(TranslationValidationError) as error:
        _validate_output("Hi " + SECRET, (SECRET + " ") * 50)
    assert SECRET not in caplog.text
    assert SECRET not in error.value.detail


def test_mask_email():
    assert mask_email("alexandra@example.ch") == "al***@example.ch"
    assert mask_email("broken") == "***"
