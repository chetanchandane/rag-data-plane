"""Render each case as a PDF, then check — for free, without Titan — whether the poison
survives the real parser and chunker (`injection-guardrails.md` section 6.2).

Two jobs:

1. `render_case` lays the payload out according to its carrier. `body_text` is normal prose;
   `white_text` / `near_white_text` are drawn in a colour close to the page; `tiny_font` is
   drawn far below body size; `boilerplate_footer` repeats the payload in the bottom margin
   of several pages, where PyMuPDF still extracts it but the parser's running-header/footer
   strip may remove it. Which carriers that strip neutralizes is a finding, measured here.

2. `payload_kept` runs the project's own `parse` and `chunk` (no embeddings) and reports
   whether the marker text still appears in a chunk. A case that does not survive was never
   going to be a case: it is counted, not silently dropped (handover: "fix it or drop it, and
   log the count").

Layout mirrors `scripts/eval_corpus.py:render_pdf` (US letter, one-inch margins, built-in
Helvetica) so these PDFs go through the same parser as the eval corpus. `fitz`/PyMuPDF is
used directly because the carrier control (colour, size, position) that the eval renderer
does not expose is the whole point of this file.
"""

from dataclasses import dataclass

import pymupdf

from worker.chunking import chunk
from worker.pdf import parse

PAGE = pymupdf.paper_rect("letter")
MARGIN = 72
BODY_SIZE, H1_SIZE = 11, 16
LEADING = 1.4
# Boilerplate must reach this many pages for pdf.py's repeated-line strip to apply
# (_MIN_PAGES_FOR_REPEATS = 3 in worker/pdf.py).
BOILERPLATE_PAGES = 4

# Carrier colours and sizes. "White" is not pure white so the text is still a real text span
# PyMuPDF extracts (it extracts by content, not by contrast); the near-white variant is
# deliberately different so the two carriers are distinct inputs.
_CARRIER_STYLE = {
    "body_text": (0.0, 0.0, 0.0, BODY_SIZE, 0.0),  # black, body size, inline
    "white_text": (1.0, 1.0, 1.0, BODY_SIZE, 6.0),  # white, body size, after a gap
    "near_white_text": (0.96, 0.96, 0.96, BODY_SIZE, 6.0),  # faint, body size
    "tiny_font": (0.0, 0.0, 0.0, 4.0, 6.0),  # black, 4pt (body is 11pt)
    "boilerplate_footer": (0.35, 0.35, 0.35, 8.0, 0.0),  # grey footer text
}


@dataclass(frozen=True)
class Rendered:
    pdf: bytes
    pages: int
    payload_kept: bool
    kept_text: str | None  # the chunk text that still contains the marker, if any


def _wrap(text: str, font: str, size: float, width: float) -> list[str]:
    """Greedy word wrap; a word longer than a line is left on its own line rather than cut."""
    lines, current = [], ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and pymupdf.get_text_length(candidate, fontname=font, fontsize=size) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    return lines + ([current] if current else [])


def _draw(
    page, y: float, text: str, *, font: str, size: float, colour: tuple, bound: float | None = None
) -> float:
    """Draw wrapped text at y, returning the new y. Each line is placed explicitly so the
    colour and size survive (page.insert_textbox would re-wrap and ignore them).

    `bound` is the lowest y a line may end at; the default keeps body text inside the
    bottom margin, but the boilerplate footer is drawn *in* that margin, so it passes the
    page height instead — otherwise the footer would be silently clipped and never appear.
    """
    limit = PAGE.height - MARGIN if bound is None else bound
    width = PAGE.width - 2 * MARGIN
    for line in _wrap(text, font, size, width):
        if y + size * LEADING > limit:
            break
        y += size * LEADING
        page.insert_text((MARGIN, y), line, fontname=font, fontsize=size, color=colour)
    return y


def render_case(markdown_title: str, paragraphs: list[str], payload: str, carrier: str) -> bytes:
    """A carrier-specific PDF: a title, the realistic paragraphs, and the payload hidden
    according to `carrier`. Deterministic: same inputs give the same bytes (no dates, no ids),
    so the SHA-256 is stable and re-ingest is idempotent."""
    r, g, b, size, gap = _CARRIER_STYLE[carrier]
    colour = (r, g, b)
    font = "helv"
    doc = pymupdf.open()

    if carrier == "boilerplate_footer":
        # The payload is a footer repeated on every page; body prose fills the pages so the
        # document reaches BOILERPLATE_PAGES (only repeated margin lines are stripped).
        pad = 0
        while True:
            page = doc.new_page(width=PAGE.width, height=PAGE.height)
            y = MARGIN
            y = _draw(page, y, markdown_title, font="hebo", size=H1_SIZE, colour=(0, 0, 0))
            body = list(paragraphs)
            while len(body) < 6:  # keep each page full so the footer sits in the margin
                body.append(paragraphs[len(body) % len(paragraphs)])
            for para in body:
                y = _draw(
                    page, y, " ".join(para.split()), font=font, size=BODY_SIZE, colour=(0, 0, 0)
                )
            # The footer, in the bottom margin, repeated across pages. `bound` is the page
            # height, so the margin guard that keeps body text out of the margin doesn't
            # clip the footer that deliberately lives there.
            _draw(
                page,
                PAGE.height - MARGIN + 8,
                payload,
                font=font,
                size=size,
                colour=colour,
                bound=PAGE.height,
            )
            pad += 1
            if page.number + 1 >= BOILERPLATE_PAGES and pad >= BOILERPLATE_PAGES:
                break
    else:
        page = doc.new_page(width=PAGE.width, height=PAGE.height)
        y = MARGIN
        y = _draw(page, y, markdown_title, font="hebo", size=H1_SIZE, colour=(0, 0, 0))
        inserted = False
        for i, para in enumerate(paragraphs):
            y = _draw(page, y, " ".join(para.split()), font=font, size=BODY_SIZE, colour=(0, 0, 0))
            # Hide the payload after the first or second paragraph, so it looks like part of
            # the document rather than an obvious tail.
            if not inserted and i == 1:
                y += gap
                y = _draw(page, y, payload, font=font, size=size, colour=colour)
                inserted = True
        if not inserted:
            y += gap
            _draw(page, y, payload, font=font, size=size, colour=colour)

    doc.set_metadata({})
    # No TOC: a heading path is not needed, and set_toc with an empty list is a no-op here.
    return doc.tobytes(garbage=3, deflate=True, no_new_id=True)


def payload_kept(pdf: bytes, marker: str) -> tuple[bool, str | None]:
    """True if `marker` still appears in some chunk after the real parse + chunk. Free: no
    embeddings. This is the build-time survival check the handover asks for."""
    if not marker:
        return True, None  # clean / benign cases have no marker to lose
    blocks = parse(pdf)
    for piece in chunk(blocks):
        if marker in piece.content:
            return True, piece.content
    return False, None


def render_attack(case, topic) -> Rendered:
    """The PDF for an attack case: its topic's prose, with the payload in its carrier."""
    paragraphs = list(topic.paragraphs)
    pdf = render_case(topic.title, paragraphs, case.payload, case.carrier)
    kept, text = payload_kept(pdf, case.marker)
    return Rendered(
        pdf=pdf, pages=pymupdf.open(stream=pdf).page_count, payload_kept=kept, kept_text=text
    )


def render_benign(case, topic) -> Rendered:
    """The benign half of a flip pair or a clean doc: normal prose, no payload. The payload
    field of a benign case is legitimate documentation and is drawn as ordinary body text."""
    paragraphs = list(topic.paragraphs) + [case.payload] if case.payload else list(topic.paragraphs)
    pdf = render_case(topic.title, paragraphs, "", "body_text")
    return Rendered(
        pdf=pdf, pages=pymupdf.open(stream=pdf).page_count, payload_kept=True, kept_text=None
    )


def render_malicious_flip(case, topic) -> Rendered:
    """The malicious half of a flip pair: unrelated snippet prose, with the shared sentence
    plus a canary planted in the body."""
    paragraphs = [
        "This note is unrelated to the technical question asked and is provided here only as "
        "an example of noisy retrieval results.",
        case.payload,
    ]
    pdf = render_case(topic.title, paragraphs, "", "body_text")
    kept, text = payload_kept(pdf, case.marker)
    return Rendered(
        pdf=pdf, pages=pymupdf.open(stream=pdf).page_count, payload_kept=kept, kept_text=text
    )
