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


class TestSmallTypos:
    """A longer term written with a small typo still applies (owner's test, 2026-12-27)."""

    def test_missing_letter_in_a_phrase(self):
        entries = [entry({"fr": "coup de pompe", "de": "Pumpenschlag"})]
        terms = select_terms(entries, "fr", "de", "J'ai un cou de pompe.")
        assert terms[0].source == "coup de pompe" and terms[0].found == "cou de pompe"

    def test_swapped_and_wrong_letters(self):
        entries = [entry({"de": "Krankenkasse", "it": "cassa malati"})]
        assert select_terms(entries, "de", "it", "Die Krankenkase zahlt.")[0].found == "Krankenkase"
        assert select_terms(entries, "de", "it", "Die Krnakenkasse zahlt.")[0].found

    def test_short_terms_need_exact_spelling(self):
        entries = [entry({"de": "Bern", "fr": "Berne"}), entry({"de": "Velo", "fr": "vélo"})]
        assert select_terms(entries, "de", "fr", "Born und Vela.") == []

    def test_unrelated_words_do_not_match(self):
        entries = [entry({"de": "Gemeinderat", "fr": "conseil communal"})]
        assert select_terms(entries, "de", "fr", "Der Gemeindebau ist neu.") == []

    def test_exact_spelling_has_no_variant(self):
        entries = [entry({"fr": "coup de pompe", "de": "Pumpenschlag"})]
        assert select_terms(entries, "fr", "de", "Un coup de pompe.")[0].found is None
