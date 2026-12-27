"""Which glossary entries apply to a text (helvetra/backend#171)."""

from types import SimpleNamespace

from app.services.glossary_matching import (
    MAX_TERMS_PER_REQUEST,
    occurs,
    select_terms,
)


def entry(forms, keep=False):
    return SimpleNamespace(forms=forms, keep_untranslated=keep)


class TestOccurs:
    def test_inflected_forms_match(self):
        assert occurs("Gemeinderat", "Die Sitzung des Gemeinderates war lang.")
        assert occurs("consiglio comunale", "I consigli comunali si riuniscono.")
        assert occurs("fee", "The fees are due.")
        assert occurs("town council", "The Town  Council met.")

    def test_whole_words_only(self):
        assert not occurs("rat", "Der Gemeinderat tagt.")
        assert not occurs("Bern", "Bernhard kommt.")
        assert occurs("Bern", "Wir fahren nach Bern.")

    def test_special_characters_are_literal(self):
        assert occurs("C++", "I write C++ code.")
        assert not occurs("a.b", "axb")


class TestSelectTerms:
    def test_needs_source_in_text_and_a_target_form(self):
        entries = [
            entry({"de": "Gemeinderat", "fr": "conseil communal"}),
            entry({"de": "Velo", "it": "bicicletta"}),
        ]
        terms = select_terms(entries, "de", "fr", "Der Gemeinderat und das Velo.")
        assert [(t.source, t.target) for t in terms] == [("Gemeinderat", "conseil communal")]

    def test_kept_terms_apply_in_any_direction(self):
        terms = select_terms(
            [entry({"en": "Helvetra Sync"}, keep=True)],
            "de",
            "fr",
            "Mit Helvetra Sync geht es schneller.",
        )
        assert terms[0].keep and terms[0].target == "Helvetra Sync"

    def test_longest_first_and_bounded(self):
        entries = [
            entry({"en": "council", "de": "Rat"}),
            entry({"en": "town council", "de": "Gemeinderat"}),
        ]
        terms = select_terms(entries, "en", "de", "The town council met.")
        assert terms[0].source == "town council"

        many = [entry({"en": f"word{i}", "de": f"Wort{i}"}) for i in range(200)]
        text = " ".join(f"word{i}" for i in range(200))
        assert len(select_terms(many, "en", "de", text)) == MAX_TERMS_PER_REQUEST

    def test_automatic_detection_looks_at_every_other_language(self):
        entries = [entry({"de": "Krankenkasse", "fr": "caisse maladie", "it": "cassa malati"})]
        terms = select_terms(entries, "auto", "it", "La caisse maladie paie.")
        assert [(t.source, t.target) for t in terms] == [("caisse maladie", "cassa malati")]
