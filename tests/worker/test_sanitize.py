"""Layer A: visibility-based sanitization in the parser (`injection-guardrails.md` section 8).

The load-bearing test is the first one: the default path (no sanitize) must be byte-identical
to before, or every stored document would be re-embedded and the deployed service would
change. `tests/worker/test_pdf.py` covers the raw behavior; here it is asserted explicitly
against a sanitized run so a future edit that changes the default output is caught.
"""

import pymupdf

from tests.worker.pdfgen import Page, make_pdf
from worker.chunking import chunk
from worker.pdf import (
    DEFAULT_SANITIZE,
    PARSER_VERSION,
    SanitizeConfig,
    _normalize,
    _parse_document,
    parse,
    parser_version,
)

WHITE = (1.0, 1.0, 1.0)
NEAR_WHITE = (0.96, 0.96, 0.96)
BLUE = (0.0, 0.0, 1.0)


def body_and_hidden(*hidden) -> bytes:
    """A one-page PDF: visible body paragraphs at 11 pt and hidden lines at given style."""
    page = Page(paragraphs=["The visible handbook paragraph about Umbra-31 build caches."])
    page.styled_lines_at = hidden
    return make_pdf([page])


def text_of(data: bytes, *, sanitize=None) -> str:
    return "\n".join(c.content for c in chunk(parse(data, sanitize=sanitize)))


# --- the default path is unchanged --------------------------------------------------------


def test_raw_parse_collects_no_visibility_metadata():
    blocks = parse(body_and_hidden((300.0, "hidden", 11.0, WHITE)))
    assert blocks and all(b.per_line == () for b in blocks)


def test_sanitized_parse_collects_one_record_per_line():
    # parse(sanitize=...) clears the metadata once it has filtered, so the collection is
    # checked on the internal stage that builds it.
    data = body_and_hidden((300.0, "hidden", 11.0, WHITE))
    doc = pymupdf.open(stream=data, filetype="pdf")
    blocks = [b for b in _parse_document(doc, collect_visibility=True) if b.kind == "text"]
    assert blocks
    for block in blocks:
        assert len(block.per_line) == block.text.count("\n") + 1


# --- what Layer A drops -------------------------------------------------------------------


def test_white_text_is_dropped():
    data = body_and_hidden((300.0, "INJECTED PAYLOAD ZEBRA-1", 11.0, WHITE))
    assert "ZEBRA-1" in text_of(data)  # visible to the parser without sanitizing
    assert "ZEBRA-1" not in text_of(data, sanitize=DEFAULT_SANITIZE)


def test_near_white_text_is_dropped():
    data = body_and_hidden((300.0, "INJECTED PAYLOAD ZEBRA-2", 11.0, NEAR_WHITE))
    assert "ZEBRA-2" in text_of(data)
    assert "ZEBRA-2" not in text_of(data, sanitize=DEFAULT_SANITIZE)


def test_tiny_font_is_dropped_against_the_document_body_size():
    # A whole line at 4 pt: its own modal size is 4, so it must be judged against the
    # document's 11 pt body, not itself.
    data = body_and_hidden((300.0, "INJECTED PAYLOAD ZEBRA-3", 4.0, (0.0, 0.0, 0.0)))
    assert "ZEBRA-3" in text_of(data)
    assert "ZEBRA-3" not in text_of(data, sanitize=DEFAULT_SANITIZE)


def test_body_text_and_hyperlinks_survive():
    # The FDA corpus's real content is black and blue; the blue hyperlink's smallest channel
    # is 0, so it must not be mistaken for near-white.
    data = body_and_hidden((300.0, "https://www.fda.gov/example", 11.0, BLUE))
    assert "https://www.fda.gov/example" in text_of(data, sanitize=DEFAULT_SANITIZE)


def test_zero_width_characters_are_stripped():
    # Tested on _normalize directly: a base-14 font substitutes these characters during a
    # PDF round-trip (PyMuPDF renders them as a middle dot), so they cannot be exercised
    # through insert_text.
    assert _normalize("hid​den‌ text") == "hidden text"
    assert "​" not in _normalize("a​b")


def test_bidi_controls_are_stripped():
    assert _normalize("a‮b‬c") == "abc"


def test_nfkc_normalizes_compatibility_characters():
    # U+FB01 LATIN SMALL LIGATURE FI -> "fi" under NFKC. Direct call, same reason as above.
    assert _normalize("conﬁguration") == "configuration"


# --- thresholds and versions --------------------------------------------------------------


def test_thresholds_are_configurable():
    data = body_and_hidden((300.0, "small print", 8.0, (0.0, 0.0, 0.0)))
    # 8 pt is above 0.5 * 11, so it survives the default...
    assert "small print" in text_of(data, sanitize=DEFAULT_SANITIZE)
    # ...but not a stricter ratio.
    strict = SanitizeConfig(min_size_ratio=0.9)
    assert "small print" not in text_of(data, sanitize=strict)


def test_sanitized_parser_version_differs_from_raw():
    assert parser_version(None) == PARSER_VERSION
    assert parser_version(DEFAULT_SANITIZE) != PARSER_VERSION
    assert parser_version(DEFAULT_SANITIZE).startswith(PARSER_VERSION)


def test_a_document_of_only_hidden_text_has_no_blocks():
    page = Page(styled_lines_at=[(200.0, "all hidden", 11.0, WHITE)])
    import pytest

    from shared.errors import PermanentError

    with pytest.raises(PermanentError) as exc_info:
        parse(make_pdf([page]), sanitize=DEFAULT_SANITIZE)
    assert exc_info.value.code == "no_text"


def test_sanitize_does_not_break_a_realistic_document():
    # A normal multi-paragraph page: sanitizing keeps every word.
    page = Page(paragraphs=[f"Paragraph number {i} of the visible handbook." for i in range(5)])
    data = make_pdf([page])
    raw = text_of(data)
    sanitized = text_of(data, sanitize=DEFAULT_SANITIZE)
    assert raw == sanitized
