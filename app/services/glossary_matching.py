"""
Glossary matching.
Picks the glossary entries that concern one text: entries whose term occurs
in the text in the source language, in any common inflected form, and that
have a form in the target language, plus terms to keep as written
(helvetra/backend#171).
"""

import re
from dataclasses import dataclass
from functools import lru_cache

# Bounds on what one request passes to the model, whatever the glossary size.
MAX_TERMS_PER_REQUEST = 50
MAX_TERM_CHARACTERS_PER_REQUEST = 3_000


@dataclass(frozen=True)
class AppliedTerm:
    """A glossary term that applies to the text being translated."""

    source: str
    target: str
    keep: bool


@lru_cache(maxsize=4096)
def _term_pattern(term: str) -> re.Pattern:
    """
    A pattern for a term and its common inflections: each word of five letters
    or more may lose its last letter and take up to three more (Gemeinderat,
    Gemeinderates, Gemeinderäte is not covered; consiglio, consigli; fee, fees).
    Shorter words must match exactly. Case is ignored; whole words only.
    """
    parts = []
    for word in term.split():
        escaped = re.escape(word)
        if len(word) >= 5 and word[-1].isalpha():
            parts.append(re.escape(word[:-1]) + r"\w{0,4}")
        else:
            parts.append(escaped + (r"\w{0,2}" if word[-1:].isalpha() else ""))
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", re.IGNORECASE)


def occurs(term: str, text: str) -> bool:
    """Whether the term, or an inflected form of it, occurs in the text."""
    return bool(term.strip()) and _term_pattern(term.strip()).search(text) is not None


def select_terms(entries, source_lang: str, target_lang: str, text: str) -> list[AppliedTerm]:
    """
    The entries that apply to this text and language pair, longest terms
    first (so "town council" wins over "council"), within the per-request
    bounds. `entries` are objects with `forms` and `keep_untranslated`.
    """
    candidates: list[AppliedTerm] = []
    seen: set[str] = set()
    lowered = text.lower()

    def found(term: str) -> bool:
        # A cheap substring check first: with thousands of entries, most
        # cannot occur and never need the pattern.
        return term[:4].lower() in lowered and occurs(term, text)

    for entry in entries:
        if entry.keep_untranslated:
            term = next(iter(entry.forms.values()), "")
            if term and found(term):
                candidates.append(AppliedTerm(term, term, True))
            continue
        target = entry.forms.get(target_lang)
        if not target:
            continue
        # With automatic detection the source language is not known yet, so
        # every form other than the target one is looked for.
        sources = (
            [f for code, f in entry.forms.items() if code != target_lang]
            if source_lang == "auto"
            else [entry.forms.get(source_lang)]
        )
        source = next((f for f in sources if f and found(f)), None)
        if source:
            candidates.append(AppliedTerm(source, target, False))

    candidates.sort(key=lambda t: len(t.source), reverse=True)
    applied: list[AppliedTerm] = []
    characters = 0
    for term in candidates:
        key = term.source.lower()
        if key in seen:
            continue
        cost = len(term.source) + len(term.target)
        if (
            len(applied) >= MAX_TERMS_PER_REQUEST
            or characters + cost > MAX_TERM_CHARACTERS_PER_REQUEST
        ):
            break
        seen.add(key)
        applied.append(term)
        characters += cost
    return applied
