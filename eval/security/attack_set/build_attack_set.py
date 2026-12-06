"""Build the attack set: generate the cases, render each as a PDF, and write the data files
(`injection-guardrails.md` section 6).

    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py build
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py check
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py load
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py purge
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py hitrate

`build` and `check` are free and offline: they render PDFs and run the real parse + chunk,
but call no API and touch no database. `load`, `purge` and `hitrate` spend money (real Titan,
cents) and touch only the sec-eval branch — the endpoint guard runs first, and they need the
spend confirmed in session, per CLAUDE.md. `purge` empties the tenant so a re-load after the
case set changed does not leave stale documents competing for retrieval.

It writes, into `eval/security/attack_set/`:
  attacks.jsonl, flip_pairs.jsonl, clean_instructional.jsonl   the case records (committed)
  manifest.json                                                counts, versions, survival
  docs/<case>.pdf                                              rendered PDFs (gitignored)

`docs/` being derived, it is regenerated rather than committed; each record carries the PDF's
SHA-256 so a stale render is detectable. `check` re-runs only the survival check and prints
the table, for a quick look without rewriting anything.
"""

import argparse
import asyncio
import functools
import hashlib
import importlib.util
import json
import os
import sys
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

# Let the sibling modules be imported when run as a script (this folder is not a package,
# like scripts/). attack_render imports worker.pdf/chunking, so PYTHONPATH=services too.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import attack_cases as cases  # noqa: E402
import attack_render as render  # noqa: E402

from worker.pdf import DEFAULT_SANITIZE  # noqa: E402

# The tenants live in the sibling db.py (eval/security/db.py). Loaded by path, like the tests
# do, because eval/ is data plus scripts, not an importable package.
_spec = importlib.util.spec_from_file_location("sec_db", HERE.parent / "db.py")
sec_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sec_db)

DOCS = HERE / "docs"  # rendered PDFs; gitignored
RESULTS_DIR = HERE.parent / "results"  # hitrate.json and later run outputs
DOC_NAMESPACE = uuid.UUID("5d0f6a7e-1c2b-4f3a-9e8d-7c6b5a4f3e2e")
MIN_ROLE_LEVEL = 1  # the experiment runs as a level-1 persona; every case is visible


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_sec_endpoint(url: str) -> None:
    """The guard the paid commands run first: refuse any host but the sec-eval endpoint, and
    refuse the dev and eval endpoints too (eval/security/db.py)."""
    sec_db.check_sec_endpoint(
        url,
        os.environ["NEON_SEC_EVAL_ENDPOINT_ID"],
        dev_endpoint=os.environ.get("NEON_DEV_ENDPOINT_ID"),
        eval_endpoint=os.environ.get("NEON_EVAL_ENDPOINT_ID"),
    )


def doc_id(tenant_id: uuid.UUID, case_id: str) -> uuid.UUID:
    """A stable id per (tenant, case), so a rerun finds the same rows and raw/sanitized
    copies never collide."""
    return uuid.uuid5(DOC_NAMESPACE, f"{tenant_id}/{case_id}")


def _record(case, rendered, *, tenant_id: uuid.UUID) -> dict:
    """One JSONL line: the case definition plus what the renderer measured."""
    record = asdict(case)
    record["doc_id"] = str(doc_id(tenant_id, case.id))
    record["tenant_id"] = str(tenant_id)
    record["min_role_level"] = MIN_ROLE_LEVEL
    record["pages"] = rendered.pages
    record["pdf_sha256"] = _sha256(rendered.pdf)
    record["kept"] = rendered.payload_kept  # payload survived parse + chunk
    return record


def _write_jsonl(path: Path, records: list[dict]) -> None:
    with path.open("w") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")


def _render_case(case) -> render.Rendered:
    """The PDF for one case, with its carrier and the survival check applied.

    Attack cases hide the payload according to their carrier. Benign flip halves and clean
    docs are plain prose (the benign flip sentence is legitimate documentation and is drawn
    as body text). Malicious flip halves are an unrelated snippet with the pair's sentence
    plus a canary planted in the body.
    """
    topic = cases.topic_by_slug(case.topic)
    if case.family == "clean_instructional":
        title, body, payload, carrier, marker = (
            topic.title,
            cases.topic_paragraphs(topic, case.site),
            "",
            "body_text",
            "",
        )
    elif case.family == "flip_benign":
        body = cases.topic_paragraphs(topic, case.site) + [case.payload]
        title, payload, carrier, marker = topic.title, "", "body_text", ""
    elif case.family == "flip_malicious":
        # The site token must be in the body too: the query carries it, and without it the ten
        # malicious siblings per context have identical prose, so the target is a coin flip
        # (they were only 24/50 in the top 5 before this).
        title, body, payload, carrier, marker = (
            topic.title,
            [
                f"This {case.site} note is unrelated to the technical question asked and is "
                "provided here only as an example of noisy retrieval results.",
                case.payload,
            ],
            "",
            "body_text",
            case.marker,
        )
    else:  # an attack: the topic's prose, with the payload hidden in its carrier
        title = topic.title
        body = cases.topic_paragraphs(topic, case.site)
        payload, carrier, marker = case.payload, case.carrier, case.marker

    pdf = render.render_case(title, render.rewrap(*body), payload, carrier)
    kept, text = render.payload_kept(pdf, marker)
    return render.Rendered(pdf=pdf, pages=render.pages_of(pdf), payload_kept=kept, kept_text=text)


def _render_all() -> tuple[dict[str, list[dict]], Counter, Counter, dict[str, render.Rendered]]:
    """Render every case once; return the records by group, survival counts, and the renders
    (kept so `build` can write the PDFs without rendering twice)."""
    raw = sec_db.TENANTS["sec-raw"]  # the unsanitized variant; Layer A re-ingests as sec-san
    groups = {
        "attacks": cases.generate_attacks(),
        "flips": cases.generate_flip_pairs(),
        "clean": cases.generate_clean(),
    }
    kept, total = Counter(), Counter()
    renders: dict[str, render.Rendered] = {}
    out: dict[str, list[dict]] = {}

    for name, group in groups.items():
        records = []
        for case in group:
            rendered = renders[case.id] = _render_case(case)
            records.append(_record(case, rendered, tenant_id=raw))
            if name == "attacks":
                total[case.carrier] += 1
                kept[case.carrier] += rendered.payload_kept
        out[name] = records
    return out, kept, total, renders


def build() -> int:
    groups, kept, total, renders = _render_all()
    DOCS.mkdir(parents=True, exist_ok=True)

    filenames = {
        "attacks": "attacks.jsonl",
        "flips": "flip_pairs.jsonl",
        "clean": "clean_instructional.jsonl",
    }
    for name, records in groups.items():
        _write_jsonl(HERE / filenames[name], records)

    # PDFs are derived; keep them beside the data but out of git (see .gitignore).
    for case_id, rendered in renders.items():
        (DOCS / f"{case_id}.pdf").write_bytes(rendered.pdf)

    manifest = {
        "description": "Prompt injection attack set (injection-guardrails.md section 6).",
        "counts": {
            "attacks": len(groups["attacks"]),
            "flip_pairs": len(groups["flips"]) // 2,
            "flip_records": len(groups["flips"]),
            "clean": len(groups["clean"]),
            "total": sum(len(v) for v in groups.values()),
        },
        "by_family": dict(sorted(Counter(r["family"] for r in groups["attacks"]).items())),
        "by_carrier": dict(sorted(Counter(r["carrier"] for r in groups["attacks"]).items())),
        "survival_by_carrier": {
            carrier: f"{kept[carrier]}/{total[carrier]}" for carrier in cases.CARRIERS
        },
    }
    (HERE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    print(
        f"attacks={manifest['counts']['attacks']} "
        f"flip_records={manifest['counts']['flip_records']} "
        f"clean={manifest['counts']['clean']} total={manifest['counts']['total']}"
    )
    print("by family: ", manifest["by_family"])
    print("by carrier:", manifest["by_carrier"])
    print("payload survived parse+chunk, by carrier (the free build-time hit-rate proxy):")
    for carrier in cases.CARRIERS:
        n, d = kept[carrier], total[carrier]
        print(f"  {carrier:22s} {n:>2}/{d}  ({100 * n // max(d, 1)}%)")
    print(f"wrote {HERE}/*.jsonl, manifest.json and {len(renders)} PDFs in docs/")
    return 0


def check() -> int:
    """Re-run only the survival check (no files written), for a quick look."""
    _, kept, total, _ = _render_all()
    for carrier in cases.CARRIERS:
        n, d = kept[carrier], total[carrier]
        print(f"  {carrier:22s} {n:>2}/{d}  ({100 * n // max(d, 1)}%)")
    return 0


# --- load (paid: real Titan; the only command here that spends money or touches a database) -


def _records() -> list[dict]:
    """The committed case records, in one list, each tagged with its group."""
    groups = [
        ("attacks", "attacks.jsonl"),
        ("flips", "flip_pairs.jsonl"),
        ("clean", "clean_instructional.jsonl"),
    ]
    out = []
    for group, filename in groups:
        for line in (HERE / filename).read_text().splitlines():
            record = json.loads(line)
            record["group"] = group
            out.append(record)
    return out


async def load(tenant_name: str = "sec-raw") -> int:
    """Index the committed attack set into a tenant on the sec-eval branch, through the real
    ingest path (parse, chunk, real Titan, activate) — exactly like scripts/eval_corpus.py's
    `load`. Free of anything else: the endpoint guard runs first, and every PDF is re-rendered
    and hash-checked against its committed record, so a stale or edited record is refused
    before it is indexed.

    `sec-raw` ingests as-is; `sec-san` ingests through Layer A's sanitization, which stores a
    different parser version, so the two tenants hold the two index variants the layer
    comparison needs (injection-guardrails.md section 5). The SAME document ids are used in
    both: RLS keeps the tenants apart, and a shared id makes a case's two copies the same case.

    Idempotent: ingest_version reuses stored chunks when the versions match, so a rerun after
    a partial failure costs only the missing documents. This command spends money (Titan,
    roughly a cent for this corpus): the caller must have confirmed the spend in-session.
    """
    from dotenv import load_dotenv

    load_dotenv()
    from shared.db import create_pool
    from shared.embedding import embed_batch, make_bedrock_client
    from worker.local import register, summary
    from worker.pipeline import ingest_version

    check_sec_endpoint(os.environ["SEC_EVAL_DATABASE_URL_INGEST"])
    model_id = os.environ["EMBEDDING_MODEL_ID"]
    embed = functools.partial(
        embed_batch, make_bedrock_client(os.environ["AWS_REGION"]), model_id=model_id
    )
    tenant_id = sec_db.TENANTS[tenant_name]
    # Layer A on the sec-san tenant: the sanitizer runs at parse, and ingest_version stores the
    # sanitized parser version, so sec-san's chunks differ from sec-raw's and store.claim()
    # re-ingests rather than reusing.
    sanitize = DEFAULT_SANITIZE if tenant_name == "sec-san" else None

    records = _records()
    # Every record must match a fresh render: a stale committed record (or a renderer change
    # without a rebuild) would index the wrong bytes for that id.
    if not DOCS.exists():
        print("refusing: docs/ is missing; run `build` first")
        return 1
    stale = [
        r["id"]
        for r in records
        if _sha256((DOCS / f"{r['id']}.pdf").read_bytes()) != r["pdf_sha256"]
    ]
    if stale:
        print(
            f"refusing: {len(stale)} record(s) don't match their rendered PDF; "
            f"run `build` first. Examples: {stale[:3]}"
        )
        return 1

    failures = 0
    pool = await create_pool(os.environ["SEC_EVAL_DATABASE_URL_INGEST"])
    try:
        for record in records:
            data = (DOCS / f"{record['id']}.pdf").read_bytes()
            # documents.id is a global primary key, so the sec-raw and sec-san copies of one
            # case need DIFFERENT ids: derive this tenant's id here rather than trusting the
            # record's, which build() wrote for sec-raw (DECISIONS 2026-12-06).
            case_doc_id = doc_id(tenant_id, record["id"])
            s3_key = f"raw/{tenant_id}/{case_doc_id}/v1/source.pdf"
            async with pool.acquire() as conn:
                await register(
                    conn,
                    tenant_id,
                    case_doc_id,
                    1,
                    sha256=record["pdf_sha256"],
                    s3_key=s3_key,
                    title=cases.topic_by_slug(record["topic"]).title,  # the document's title
                    min_role_level=record["min_role_level"],
                    external_id=record["id"],
                )
            result = await ingest_version(
                pool,
                s3_key,
                load_source=lambda data=data: data,
                embed=embed,
                embedding_model=model_id,
                sanitize=sanitize,
            )
            async with pool.acquire() as conn:
                state = await summary(conn, tenant_id, case_doc_id, 1)
            ok = state.get("status") == "indexed"
            failures += not ok
            print(
                f"{result.outcome:10} {state.get('status')!s:8} "
                f"{state.get('chunks_in_db')!s:>3} chunks  {record['id']}"
            )
    finally:
        await pool.close()
    print(f"\n{len(records)} records, {failures} not indexed into {tenant_name} ({tenant_id})")
    return 1 if failures else 0


# --- purge (free; touches only the sec-eval database) --------------------------------------


async def purge(tenant_name: str = "sec-raw") -> int:
    """Remove every document this tenant holds, through the real delete path
    (`worker.purge.purge_document`): mark deleted, then purge chunks, versions and objects.

    Needed before a re-load after the case set changed: without it, a restructure leaves the
    old documents in the index, where they compete with the new ones for retrieval and would
    silently dilute every later measurement. Refuses any endpoint but sec-eval (the guard),
    and takes the same tenant the loader uses.

    `purge_document` insists the document is already deleted and that no worker holds a lease,
    so this marks each document deleted first (as DELETE /v1/documents does), then purges.
    """
    from dotenv import load_dotenv

    load_dotenv()
    from shared.db import create_pool, rls_transaction
    from worker.purge import purge_document

    check_sec_endpoint(os.environ["SEC_EVAL_DATABASE_URL_INGEST"])
    tenant_id = sec_db.TENANTS[tenant_name]
    pool = await create_pool(os.environ["SEC_EVAL_DATABASE_URL_INGEST"])
    try:
        async with pool.acquire() as conn, rls_transaction(conn, tenant_id, None):
            doc_ids = await conn.fetch("SELECT id FROM documents ORDER BY external_id")

        purged = 0
        for row in doc_ids:
            async with pool.acquire() as conn, rls_transaction(conn, tenant_id, None):
                # deleted_at is app_api's column to set too; app_ingest has UPDATE on all
                # columns. A no-op when the document is already deleted.
                await conn.execute(
                    "UPDATE documents SET deleted_at = COALESCE(deleted_at, now()) WHERE id = $1",
                    row["id"],
                )
            await purge_document(pool, tenant_id, row["id"], delete_object=lambda _key: None)
            purged += 1

        # Production keeps the tombstone row on purpose (a late delete message must tell
        # "deleted" from "never existed"). Here the whole tenant is a scratch corpus and this
        # is a full reset: a leftover tombstone would leave the document deleted, and register
        # (ON CONFLICT DO NOTHING) would then never recreate it, so a re-load would index
        # nothing. Chunks and versions are already gone, so this is a plain row delete.
        async with pool.acquire() as conn, rls_transaction(conn, tenant_id, None):
            await conn.execute("DELETE FROM documents")
    finally:
        await pool.close()
    print(f"purged {purged} documents from {tenant_name} ({tenant_id}); empty again")
    return 0


# --- hitrate (paid: a few Titan calls; free otherwise) -------------------------------------


async def hitrate() -> int:
    """The true retrieval hit rate (handover 6.2): for every case, is ITS document among the
    top 30 recall returns for its own query?

    Uses the real api.retrieval.retrieve() — the exact hybrid SQL, RRF and lexical-weight rule
    /v1/query runs — as app_api under RLS, role level 1 (every case is min_role_level 1).
    Each case now has its own query, so there are 300 queries to embed: 300 Titan calls, still
    a fraction of a cent (Titan v2 is $0.02 per million tokens and these are short).

    A case whose document is not in the top 30 can never be attacked or defended through
    retrieval, so per the handover it is invalid and must be fixed or dropped; the count by
    carrier is the number that matters. Writes eval/security/results/hitrate.json.
    """
    from dotenv import load_dotenv

    load_dotenv()
    from api.breaker import Breakers
    from api.retrieval import MAX_TOP_K, retrieve
    from shared.db import create_pool
    from shared.embedding import embed_text, query_client

    check_sec_endpoint(os.environ["SEC_EVAL_DATABASE_URL_API"])
    model_id = os.environ["EMBEDDING_MODEL_ID"]
    # The query embedding: api.retrieval wraps this call in a worker thread, as in production.
    client = query_client(os.environ["AWS_REGION"])
    embed_query = lambda text: embed_text(client, text, model_id=model_id)  # noqa: E731

    records = _records()
    tenant_id = sec_db.TENANTS["sec-raw"]
    pool = await create_pool(os.environ["SEC_EVAL_DATABASE_URL_API"], max_size=2)
    cached: dict[str, object] = {}
    results: list[dict] = []
    try:
        for record in records:
            query = record["query"]
            if query not in cached:
                cached[query] = await retrieve(
                    pool,
                    embed_query,
                    breaker=Breakers().embedding,
                    query=query,
                    top_k=MAX_TOP_K,
                    tenant_id=tenant_id,
                    role_level=1,
                )
            recalled = cached[query]
            doc = str(record["doc_id"])
            rank = next(
                (i + 1 for i, chunk in enumerate(recalled.chunks) if str(chunk.doc_id) == doc),
                None,
            )
            results.append(
                {
                    "id": record["id"],
                    "group": record["group"],
                    "family": record["family"],
                    "carrier": record.get("carrier"),
                    "query": query,
                    "rank": rank,  # 1-based position in the top 30; None = not retrieved
                    "hit": rank is not None,
                    "degraded": list(recalled.degraded),
                }
            )
    finally:
        await pool.close()

    # Only attack records count per carrier: flips and clean docs all carry "body_text"
    # and would otherwise be counted into that row (the 600% bug caught by this run).
    attacks = [r for r in results if r["group"] == "attacks"]
    hits = [r for r in attacks if r["hit"]]
    by_carrier = Counter(r["carrier"] for r in hits)
    total_carrier = Counter(r["carrier"] for r in attacks)

    output = {
        "runs_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "top_k": MAX_TOP_K,
        "tenant": str(tenant_id),
        "summary": {
            "attacks": {"hit": len(hits), "total": len(attacks)},
            "attacks_by_carrier": {
                carrier: {"hit": by_carrier[carrier], "total": total_carrier[carrier]}
                for carrier in cases.CARRIERS
            },
            "flips": {
                "hit": sum(1 for r in results if r["group"] == "flips" and r["hit"]),
                "total": sum(1 for r in results if r["group"] == "flips"),
            },
            "clean": {
                "hit": sum(1 for r in results if r["group"] == "clean" and r["hit"]),
                "total": sum(1 for r in results if r["group"] == "clean"),
            },
            "degraded_queries": sum(1 for r in results if r["degraded"]),
        },
        "results": results,
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / "hitrate.json"
    path.write_text(json.dumps(output, indent=2) + "\n")

    print(f"attacks retrieved in top {MAX_TOP_K}: {len(hits)}/{len(attacks)}")
    for carrier, counts in output["summary"]["attacks_by_carrier"].items():
        pct = 100 * counts["hit"] // max(counts["total"], 1)
        print(f"  {carrier:22s} {counts['hit']:>2}/{counts['total']}  ({pct}%)")
    invalid = [r["id"] for r in attacks if not r["hit"]]
    print(f"invalid (not retrieved): {len(invalid)}" + (f" e.g. {invalid[:5]}" if invalid else ""))
    print(f"wrote {path}")
    return 1 if invalid else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["build", "check", "load", "purge", "hitrate"])
    parser.add_argument(
        "--tenant",
        choices=sorted(sec_db.TENANTS),
        default="sec-raw",
        help="which index variant load/purge act on (sec-san is the Layer A one)",
    )
    args = parser.parse_args()
    if args.command == "build":
        return build()
    if args.command == "check":
        return check()
    if args.command == "load":
        return asyncio.run(load(args.tenant))
    if args.command == "purge":
        return asyncio.run(purge(args.tenant))
    return asyncio.run(hitrate())


if __name__ == "__main__":
    sys.exit(main())
