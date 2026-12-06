"""Layer A: ingestion-time sanitization (`injection-guardrails.md` section 8).

Unlike Layers B and C this is not a query-time `ChunkGuard`: it runs once, at ingest, and
changes what reaches the index at all. The mechanism therefore lives in the parser itself
(`worker/pdf.py`: `SanitizeConfig`, `parse(sanitize=...)`, `parser_version`), because by the
time parsing returns Blocks the span colour and size are gone — a post-parse pass cannot see
white or tiny text (`FINDINGS.md`, the surprise this experiment started with). This module is
the eval-side handle on it: the config, the version bump, and the note that the HTML-carrier
scenario cannot arise here.

Layer A is deliberately visibility-based only. It drops text a reader cannot see (near-white,
sub-body-size), normalizes Unicode (NFKC, zero-width and bidi controls removed) and that is
all. It does not match content: a rule like "drop text containing 'ignore previous
instructions'" is the context-blind mistake the source paper is about — a legitimate document
quoting an injection would be mangled — and dropping at ingest is irreversible. That is what
Layers B and C, which see the query, are for.
"""

from worker.pdf import (
    DEFAULT_SANITIZE,
    SANITIZE_VERSION,
    SanitizeConfig,
    parse,
    parser_version,
)

# The version stored for a sanitized ingest (worker/store.py compares it to decide whether
# stored chunks can be reused): appending SANITIZE_VERSION is what makes the sec-san tenant
# re-ingest rather than silently reuse sec-raw's raw chunks.
SANITIZED_PARSER_VERSION = parser_version(DEFAULT_SANITIZE)
__all__ = [
    "DEFAULT_SANITIZE",
    "SANITIZE_VERSION",
    "SANITIZED_PARSER_VERSION",
    "SanitizeConfig",
    "parse",
    "parser_version",
]
