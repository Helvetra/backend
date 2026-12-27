"""
Glossary matching.
Picks the glossary entries that concern one text: entries whose term occurs
in the text in the source language, in any common inflected form or with a
small typo, and that have a form in the target language, plus terms to keep
as written (helvetra/backend#171).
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
    # How the term is written in the text, when it differs from the glossary
    # (a typo or variant spelling), so the model knows what it refers to.
    found: str | None = None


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


_WORD = re.compile(r"\w+")


def _edit_distance(a: str, b: str, limit: int) -> int:
    """
    Levenshtein distance between two short strings, giving up above `limit`.
    Only cells within `limit` of the diagonal are computed, which is all a
    distance up to `limit` can use.
    """
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    big = limit + 1
    previous = [j if j <= limit else big for j in range(len(b) + 1)]
    for i in range(1, len(a) + 1):
        low, high = max(1, i - limit), min(len(b), i + limit)
        current = [big] * (len(b) + 1)
        current[0] = i if i <= limit else big
        char_a = a[i - 1]
        for j in range(low, high + 1):
            current[j] = min(
                previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != b[j - 1])
            )
        if min(current[low - 1:high + 1]) > limit:
            return big
        previous = current
    return min(previous[-1], big)


def _typo_budget(term: str) -> int:
    """How many typed characters may differ: none for short terms, one or two for longer ones."""
    letters = len(term.replace(" ", ""))
    if letters < 6:
        return 0
    return 1 if letters < 12 else 2


class _TextWords:
    """The words of a text, indexed by their first two letters, for typo-tolerant lookups."""

    def __init__(self, text: str):
        self.text = text
        self.words = [(m.group(0).lower(), m.start(), m.end()) for m in _WORD.finditer(text)]
        self.by_prefix: dict[str, list[int]] = {}
        for index, (word, _, _) in enumerate(self.words):
            self.by_prefix.setdefault(word[:2], []).append(index)

    def find_close(self, term: str) -> str | None:
        """
        Find the term written with a small typo ("cou de pompe" for "coup de
        pompe") and return it as it appears in the text. The first or last word
        must start with the same two letters as in the term.
        """
        budget = _typo_budget(term)
        term_words = _WORD.findall(term.lower())
        if budget == 0 or not term_words:
            return None
        n = len(term_words)
        wanted = " ".join(term_words)
        starts = set(self.by_prefix.get(term_words[0][:2], []))
        starts |= {i - (n - 1) for i in self.by_prefix.get(term_words[-1][:2], [])}
        first, last = term_words[0][0], term_words[-1][0]
        for start in sorted(i for i in starts if 0 <= i <= len(self.words) - n):
            window = self.words[start:start + n]
            # Cheap checks before the edit distance: same first letter at
            # one end, and a length within the budget.
            if window[0][0][0] != first and window[-1][0][0] != last:
                continue
            length = sum(len(w) for w, _, _ in window) + n - 1
            if abs(length - len(wanted)) > budget:
                continue
            candidate = " ".join(w for w, _, _ in window)
            if candidate != wanted and _edit_distance(candidate, wanted, budget) <= budget:
                return self.text[window[0][1]:window[-1][2]]
        return None


def select_terms(entries, source_lang: str, target_lang: str, text: str) -> list[AppliedTerm]:
    """
    The entries that apply to this text and language pair, longest terms
    first (so "town council" wins over "council"), within the per-request
    bounds. `entries` are objects with `forms` and `keep_untranslated`.
    """
    candidates: list[AppliedTerm] = []
    seen: set[str] = set()
    lowered = text.lower()
    words = _TextWords(text)

    def found(term: str) -> bool:
        # A cheap substring check first: with thousands of entries, most
        # cannot occur and never need the pattern.
        return term[:4].lower() in lowered and occurs(term, text)

    for entry in entries:
        if entry.keep_untranslated:
            term = next(iter(entry.forms.values()), "")
            if term and found(term):
                candidates.append(AppliedTerm(term, term, True))
            elif term and (variant := words.find_close(term)):
                candidates.append(AppliedTerm(term, term, True, variant))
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
            continue
        # Not written exactly: accept a small typo in a longer term.
        for form in sources:
            if form and (variant := words.find_close(form)):
                candidates.append(AppliedTerm(form, target, False, variant))
                break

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
