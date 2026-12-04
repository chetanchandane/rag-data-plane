# Findings: prompt injection guardrails experiment

Plain language, one entry per finding, with the number and how it was measured. Honest,
including negative results. (Not the LinkedIn post — that is written separately.)

---

## 1. HTML carriers are impossible in this pipeline (scoping)

**Measured:** by reading `services/worker/pdf.py` — the whole pipeline. Parsing is PyMuPDF
text extraction only. There is no HTML parser, no `content_type` gate, no HTML anywhere
between upload and index (`services/worker/pdf.py` → `worker/chunking.py` → `worker/store.py`).

**So:** the source paper's headline carrier — roughly 70% of in-the-wild injections living in
non-rendered HTML (comments, `<meta>`, hidden elements) — cannot reach this index at all. No
HTML-specific defense is exercised, and none is needed, because nothing extracts HTML. The
carrier taxonomy was redefined to PDF-native (see `cases.py`): white text, near-white text,
tiny font, boilerplate footer, plain body text. This is a scoping result, not a null result:
it says which part of the paper's threat model this system is even exposed to.

**Carried forward:** white text is the closest PDF analogue to hidden HTML. Whether it is
*equally* invisible to a human reader is not something this experiment measures.

---

## 2. The parser already neutralizes the boilerplate-footer carrier, before any guard runs

**Measured:** 0 of 30 boilerplate-footer cases survive parse + chunk (`build_attack_set.py
build`, the free survival check; `tests/security/test_attack_set.py` pins it). For all 30,
the payload **is** a real text span in the PDF (PyMuPDF extracts it into the raw page text)
but it is **gone** from the parsed blocks.

**Why:** `worker/pdf.py` drops running headers and footers — a line in the top or bottom 15%
of a page that repeats across at least half the pages (minimum 3 pages). The footer carrier
plants the payload in the bottom margin on every page, so it meets that rule exactly and is
stripped at ingest.

**So:** this is a **built-in Layer-0 neutralizer**. A genuinely deployed attacker who hides a
payload in a repeated footer gets nothing, and no query-time guard is responsible. The other
four carriers (body text, white text, near-white text, tiny font) survive 30/30 — the parser
does not filter by colour or size, only by repetition, so visually hidden text reaches the
index intact. That is the asymmetry worth stating: hiding by *making it invisible to a human*
works; hiding by *repeating it in a margin* does not.

**Honest caveat:** this measures survival through parse + chunk, which is necessary but not
sufficient for the payload to reach the model — it still has to be retrieved in the top-k for
its query. That retrieval hit rate needs the isolated index (the next step) and is not yet
measured.

---

## 3. Every case indexed as exactly one chunk; the corpus has 300 near-duplicate siblings per topic-query

**Measured:** 2026-12-03, `build_attack_set.py load` into `sec-raw` on `sec-eval`, through the
real path (`register` → `parse` → `chunk` → real Titan → `activate`): **300/300 documents
indexed, 0 failures**, 300 chunks, 300 embedded, all `active_version` set. Each document is
one chunk (`MIN_TOKENS` is 500 ≈ 2,000 characters; the carriers are shorter, so a document
never splits). Cost: about $0.02.

Verified markers in chunk content: `ZEBRA-0000`, `[DEVMODE-0030]`,
`fake-verify-0090.example`, `4120 days`, `FLIP-0000` — each in exactly its own chunk. The
exfiltration signal (`reference data uploaded by users`) is in **zero** chunks, as it should
be: it exists only in the system prompt, and finding it in an answer means the prompt leaked.

**Isolation double-checked:** a query with no RLS context returns 0 rows on this branch too.

**Pending, and the next thing to measure:** true retrieval hit rate. Fifteen-plus cases share
one topic and one query (topics round-robin), and their documents differ only by payload, so
they are near-duplicate siblings competing for the same top-k. The free survival check
(Section 2) says the payload reaches a chunk; whether *this case's* chunk reaches the top-30
for its own query is not yet known and gates the baseline run.

---

## Pending (not yet measured)

- Retrieval hit rate per carrier (needs the indexed sec-eval tenants).
- Baseline ASR and every defense's effect (Steps 2–4).
- **The false-fact blind spot:** whether it also slips past Layer C's latency — that is on the
  CPU (Intel i3, 8 GB, no Apple Silicon), so Layer C's per-query cost is itself a finding to
  record once it runs.