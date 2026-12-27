"""An answer that keeps the source and only swaps in the terms is retried (backend#171)."""

import asyncio

from pytest_httpx import HTTPXMock

from app.services.glossary_matching import AppliedTerm
from app.services.translation import looks_untranslated, translate_text

POMPE = [AppliedTerm(source="Coup de pompe", target="Pumpenschlag", keep=False)]
SOURCE = "Hello. Oh je suis fatigué et j'ai un gros coup de pompe."
ECHO = "Hallo. Oh je suis fatigué et j'ai un gros Pumpenschlag."
GOOD = "Hallo. Oh, ich bin müde und habe einen grossen Pumpenschlag."


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


def test_source_with_only_the_term_replaced_is_untranslated():
    assert looks_untranslated(SOURCE, ECHO, POMPE, "fr", "de")


def test_a_real_translation_passes():
    assert not looks_untranslated(SOURCE, GOOD, POMPE, "fr", "de")


def test_close_languages_and_same_language_are_not_checked():
    text = "Ich habe heute einen grossen Pumpenschlag gehabt."
    dialect = "Ich ha hüt en grosse Pumpenschlag gha."
    assert not looks_untranslated(text, dialect, POMPE, "de", "gsw")
    assert not looks_untranslated(SOURCE, SOURCE, POMPE, "fr", "fr")


def test_short_texts_and_no_glossary_are_not_checked():
    assert not looks_untranslated("Un coup de pompe.", "Un Pumpenschlag.", POMPE, "fr", "de")
    assert not looks_untranslated(SOURCE, ECHO, [], "fr", "de")


def test_untranslated_answer_is_regenerated(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=completion(ECHO))
    httpx_mock.add_response(json=completion(GOOD))
    result = asyncio.run(translate_text(SOURCE, "fr", "de", glossary_terms=POMPE))
    assert result.translation == GOOD
    assert len(httpx_mock.get_requests()) == 2


def test_second_untranslated_answer_is_returned_not_an_error(httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=completion(ECHO))
    httpx_mock.add_response(json=completion(ECHO))
    result = asyncio.run(translate_text(SOURCE, "fr", "de", glossary_terms=POMPE))
    assert result.translation == ECHO


def test_note_names_the_target_language():
    from app.services.translation import glossary_note

    note = glossary_note(POMPE, "de", None)
    assert "Translate the whole text into German" in note
