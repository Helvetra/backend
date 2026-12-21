"""
Text clean-up must stay fast on hostile input. Each pattern here once took
quadratic or cubic time on long runs of whitespace, which blocked the
single-worker service for seconds (helvetra/backend#147).
"""

import time

import pytest

from app.services.translation import (
    _extract_salutation_name,
    neutralize_prompt_tags,
    strip_wrapper_tags,
)

# Generous: a linear pass over 20,000 characters takes well under a
# millisecond; the old patterns needed many seconds at this size.
BUDGET_SECONDS = 0.25
SIZE = 20_000


def elapsed(fn, text: str) -> float:
    start = time.perf_counter()
    fn(text)
    return time.perf_counter() - start


@pytest.mark.parametrize(
    "name,fn,text",
    [
        ("blank lines in model output", strip_wrapper_tags, "a" + "\n" * SIZE + "b"),
        ("blank lines then spaces", strip_wrapper_tags, "a" + "\n \t" * (SIZE // 3) + "b"),
        ("spaces before a missing closing tag", strip_wrapper_tags, "a" + " " * SIZE + "b"),
        ("blank lines in source text", _extract_salutation_name, "a" + "\n" * SIZE + "b"),
        ("greeting followed by spaces", _extract_salutation_name, "Dear" + " " * SIZE + "1"),
        ("angle bracket followed by spaces", neutralize_prompt_tags, "<" + " " * SIZE + "x"),
        ("many open brackets", neutralize_prompt_tags, "< / " * (SIZE // 4)),
    ],
)
def test_cleanup_is_fast_on_hostile_input(name, fn, text):
    assert elapsed(fn, text) < BUDGET_SECONDS, name


class TestBehaviourIsUnchanged:
    """The faster patterns strip exactly what the old ones did."""

    def test_commentary_after_blank_lines_is_removed(self):
        assert strip_wrapper_tags("Bonjour.\n\n\n  (Note: literal translation)") == "Bonjour."

    def test_commentary_with_indent_and_bracket_is_removed(self):
        assert strip_wrapper_tags("Hallo.\n \t* Hinweis: frei übersetzt") == "Hallo."

    def test_parenthetical_that_is_not_commentary_is_kept(self):
        assert strip_wrapper_tags("Hi\n(your friend)") == "Hi\n(your friend)"

    def test_wrapper_tags_with_whitespace_are_removed(self):
        assert strip_wrapper_tags("  <text>\nHallo\n  </text>\n") == "Hallo"

    def test_nested_wrapper_tags_are_removed(self):
        assert strip_wrapper_tags("<text><text>Hallo</text> </text>") == "Hallo"

    def test_salutation_after_blank_lines_is_found(self):
        assert _extract_salutation_name("\n\n  Dear Dr. Müller,\nthanks") == "Müller"

    def test_prompt_tags_with_inner_whitespace_are_removed(self):
        assert neutralize_prompt_tags("a< / context >b<TEXT>c</ text>d") == "abcd"
