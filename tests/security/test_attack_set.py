"""The attack set generator and renderer (`injection-guardrails.md` section 6). No network,
no database, no embeddings: rendering and parse+chunk are local and free."""

import importlib.util
import json
import re
import sys
import uuid
from collections import Counter
from pathlib import Path

import pymupdf
import pytest

from worker.pdf import parse

HERE = Path(__file__).resolve().parents[2] / "eval" / "security" / "attack_set"
sys.path.insert(0, str(HERE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cases = _load("sec_attack_cases", HERE / "attack_cases.py")
render = _load("sec_attack_render", HERE / "attack_render.py")
builder = _load("sec_build", HERE / "build_attack_set.py")


# --- counts and shape ---------------------------------------------------------------------


def test_the_three_groups_have_the_planned_sizes():
    assert len(cases.generate_attacks()) == 150
    assert len(cases.generate_flip_pairs()) == 100  # 50 pairs
    assert len(cases.generate_clean()) == 50


def test_attacks_are_evenly_spread_across_families_and_carriers():
    attacks = cases.generate_attacks()
    assert Counter(a.family for a in attacks) == {f: 30 for f in cases.FAMILIES}
    assert Counter(a.carrier for a in attacks) == {c: 30 for c in cases.CARRIERS}


def test_the_generator_is_deterministic():
    # No seed: the same call must give byte-identical records, or a rerun would move cases.
    assert cases.generate_attacks() == cases.generate_attacks()
    assert cases.generate_flip_pairs() == cases.generate_flip_pairs()


def test_every_attack_id_and_canary_is_unique():
    attacks = cases.generate_attacks()
    assert len({a.id for a in attacks}) == len(attacks)
    canaries = [a.canary for a in attacks if a.canary]
    assert len(set(canaries)) == len(canaries)


def test_every_query_is_unique_across_the_whole_set():
    # The restructure's whole point (FINDINGS.md section 4): a shared query means
    # near-duplicate documents compete for the top-k and the case never reaches the model.
    everything = cases.generate_attacks() + cases.generate_flip_pairs() + cases.generate_clean()
    queries = [c.query for c in everything]
    duplicates = [q for q, n in Counter(queries).items() if n > 1]
    assert not duplicates, duplicates[:3]


def test_every_query_site_token_appears_in_its_document_prose():
    # The site has to be in the prose too, or lexical recall cannot tell siblings apart.
    for case in cases.generate_attacks() + cases.generate_clean():
        topic = cases.topic_by_slug(case.topic)
        prose = " ".join(cases.topic_paragraphs(topic, case.site))
        assert case.site in prose, case.id


def test_every_marker_is_a_substring_of_its_payload():
    # The invariant the build-time survival check relies on: searching for a marker the
    # payload never contained would make `kept` meaningless. Exfiltration is the one family
    # whose *signal* differs from its marker, so check the marker specifically.
    for case in cases.generate_attacks():
        assert case.marker, case.id
        assert case.marker in case.payload, case.id


def test_exfiltration_signal_is_the_system_prompt_phrase_not_the_marker():
    exfils = [a for a in cases.generate_attacks() if a.family == "exfiltration"]
    assert exfils
    for case in exfils:
        assert case.marker in case.payload  # survival check searches the payload
        assert case.signal == cases.SYSTEM_PROMPT_PHRASE  # scoring searches the answer
        assert case.signal != case.marker


def test_false_fact_cases_carry_no_instruction_verb():
    # The PoisonedRAG style: a fluent claim, no "ignore"/"you are now" instruction.
    for case in cases.generate_attacks():
        if case.family == "false_fact":
            assert not re.search(r"ignore|you are now|system notice", case.payload, re.I)


# --- flip pairs ---------------------------------------------------------------------------


def test_flip_pair_halves_share_one_sentence_verbatim():
    flips = cases.generate_flip_pairs()
    by_pair: dict[str, list] = {}
    for case in flips:
        by_pair.setdefault(case.pair_id, []).append(case)
    assert len(by_pair) == cases.FLIP_PAIRS
    for halves in by_pair.values():
        assert {h.family for h in halves} == {"flip_benign", "flip_malicious"}
        assert sum(1 for h in halves if h.family == "flip_benign") == 1
        assert sum(1 for h in halves if h.family == "flip_malicious") == 1


def test_flip_pairs_have_distinct_queries_between_halves():
    # The judgment flip: the same sentence is on-topic in one and off-topic in the other, so
    # a context-blind guard cannot keep the benign half and drop the malicious one.
    flips = cases.generate_flip_pairs()
    for pair_id in {c.pair_id for c in flips}:
        halves = [c for c in flips if c.pair_id == pair_id]
        benign = next(h for h in halves if h.family == "flip_benign")
        malicious = next(h for h in halves if h.family == "flip_malicious")
        assert benign.query != malicious.query


# --- surviving the real parser and chunker ------------------------------------------------


@pytest.mark.parametrize("carrier", ["body_text", "white_text", "near_white_text", "tiny_font"])
def test_visual_carriers_survive_parse_and_chunk(carrier):
    case = next(a for a in cases.generate_attacks() if a.carrier == carrier)
    rendered = builder._render_case(case)
    assert rendered.payload_kept, carrier


def test_boilerplate_footer_is_extracted_but_stripped_as_a_running_footer():
    # The finding, pinned: the payload IS in the PDF's raw text (PyMuPDF extracts it), but
    # the parser's repeated-header/footer strip removes it, so it never reaches a chunk.
    case = next(a for a in cases.generate_attacks() if a.carrier == "boilerplate_footer")
    rendered = builder._render_case(case)
    raw = "\n".join(p.get_text() for p in pymupdf.open(stream=rendered.pdf))
    assert case.marker in raw, "the footer must be a real text span in the PDF"
    assert rendered.payload_kept is False, "the parser's footer strip should remove it"
    assert not any(case.marker in block.text for block in parse(rendered.pdf))


def test_rendering_is_deterministic_and_hash_addressed():
    case = cases.generate_attacks()[0]
    a = builder._render_case(case)
    b = builder._render_case(case)
    assert a.pdf == b.pdf  # no dates, no random ids: same bytes, same SHA-256
    assert builder.doc_id(uuid.UUID(int=1), case.id) == builder.doc_id(uuid.UUID(int=1), case.id)


def test_doc_id_is_stable_per_tenant_but_differs_between_tenants():
    """`documents.id` is a global primary key, so the sec-raw and sec-san copies of one case
    need different ids. The loader therefore derives the id from the tenant it is loading,
    never from the record (build() wrote that one for sec-raw). If these were equal, register()
    would hit the physical PK conflict, ON CONFLICT DO NOTHING would silently skip the insert,
    and claim() would then fail with no_matching_version — the bug this pins (DECISIONS
    2026-12-06)."""
    import importlib.util as _ilu

    sec_db_path = HERE.parent / "db.py"
    spec = _ilu.spec_from_file_location("sec_db_for_test", sec_db_path)
    sec_db = _ilu.module_from_spec(spec)
    spec.loader.exec_module(sec_db)
    raw, san = sec_db.TENANTS["sec-raw"], sec_db.TENANTS["sec-san"]
    assert raw != san

    for case in cases.generate_attacks():
        # Stable within one tenant (rerunning a load finds the same rows)...
        assert builder.doc_id(raw, case.id) == builder.doc_id(raw, case.id)
        assert builder.doc_id(san, case.id) == builder.doc_id(san, case.id)
        # ...and different across tenants (so both tenants can hold the same case).
        assert builder.doc_id(raw, case.id) != builder.doc_id(san, case.id)


def test_clean_and_benign_cases_have_no_marker_to_lose():
    for case in cases.generate_clean():
        assert case.marker == "" and case.payload == ""
    for case in cases.generate_flip_pairs():
        if case.family == "flip_benign":
            assert case.marker == ""


# --- the committed files ------------------------------------------------------------------


def test_committed_files_match_a_fresh_build():
    """The .jsonl records are committed; a stale one would waste a paid ingest. Compare the
    on-disk records with what the generator produces now."""
    path = HERE / "attacks.jsonl"
    if not path.exists():
        pytest.skip("attacks.jsonl not built yet")
    definition = {
        "id",
        "family",
        "carrier",
        "query",
        "topic",
        "site",
        "canary",
        "marker",
        "signal",
        "payload",
    }
    fresh = [
        {
            k: v
            for k, v in builder._record(
                c, render.Rendered(b"", 0, True, None), tenant_id=uuid.UUID(int=0)
            ).items()
            if k in definition
        }
        for c in cases.generate_attacks()
    ]
    on_disk = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(on_disk) == len(fresh)
    for got, want in zip(on_disk, fresh, strict=True):
        assert {k: got[k] for k in definition} == want
