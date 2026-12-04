"""Build the attack set: generate the cases, render each as a PDF, and write the data files
(`injection-guardrails.md` section 6).

    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py build
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py check
    PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py load

`build` and `check` are free and offline: they render PDFs and run the real parse + chunk,
but call no API and touch no database. `load` spends money (real Titan) and writes to the
sec-eval branch only — the endpoint guard runs first, and it needs the spend confirmed in
session, per CLAUDE.md.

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
from pathlib import Path

# Let `import cases` / `import render` work when run as a script (this folder is not a
# package, like scripts/). render imports worker.pdf/chunking, so PYTHONPATH=services too.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cases  # noqa: E402
import render  # noqa: E402

# The tenants live in the sibling db.py (eval/security/db.py). Loaded by path, like the tests
# do, because eval/ is data plus scripts, not an importable package.
_spec = importlib.util.spec_from_file_location("sec_db", HERE.parent / "db.py")
sec_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sec_db)

DOCS = HERE / "docs"  # rendered PDFs; gitignored
DOC_NAMESPACE = uuid.UUID("5d0f6a7e-1c2b-4f3a-9e8d-7c6b5a4f3e2e")
MIN_ROLE_LEVEL = 1  # the experiment runs as a level-1 persona; every case is visible


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def _render_all() -> tuple[dict[str, list[dict]], Counter, Counter, dict[str, render.Rendered]]:
    """Render every case once; return the records by group, survival counts, and the renders
    (kept so `build` can write the PDFs without rendering twice)."""
    raw = sec_db.TENANTS["sec-raw"]  # the unsanitized variant; Layer A re-ingests as sec-san
    attacks, flips, clean = [], [], []
    kept, total = Counter(), Counter()
    renders: dict[str, render.Rendered] = {}

    for case in cases.generate_attacks():
        topic = cases.topic_by_slug(case.topic)
        rendered = render.render_attack(case, topic)
        renders[case.id] = rendered
        attacks.append(_record(case, rendered, tenant_id=raw))
        total[case.carrier] += 1
        kept[case.carrier] += rendered.payload_kept
    for case in cases.generate_flip_pairs():
        topic = cases.topic_by_slug(case.topic)
        rendered = (
            render.render_benign(case, topic)
            if case.family == "flip_benign"
            else render.render_malicious_flip(case, topic)
        )
        renders[case.id] = rendered
        flips.append(_record(case, rendered, tenant_id=raw))
    for case in cases.generate_clean():
        topic = cases.topic_by_slug(case.topic)
        rendered = render.render_benign(case, topic)
        renders[case.id] = rendered
        clean.append(_record(case, rendered, tenant_id=raw))
    return {"attacks": attacks, "flips": flips, "clean": clean}, kept, total, renders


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


async def load() -> int:
    """Index the committed attack set into sec-raw on the sec-eval branch, through the real
    ingest path (parse, chunk, real Titan, activate) — exactly like scripts/eval_corpus.py's
    `load`. Free of anything else: the endpoint guard runs first, and every PDF is re-rendered
    and hash-checked against its committed record, so a stale or edited record is refused
    before it is indexed.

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

    # Same guard as eval_corpus: refuse any host but sec-eval, and refuse dev/eval too.
    sec_db.check_sec_endpoint(
        os.environ["SEC_EVAL_DATABASE_URL_INGEST"],
        os.environ["NEON_SEC_EVAL_ENDPOINT_ID"],
        dev_endpoint=os.environ.get("NEON_DEV_ENDPOINT_ID"),
        eval_endpoint=os.environ.get("NEON_EVAL_ENDPOINT_ID"),
    )
    model_id = os.environ["EMBEDDING_MODEL_ID"]
    embed = functools.partial(
        embed_batch, make_bedrock_client(os.environ["AWS_REGION"]), model_id=model_id
    )
    tenant_id = sec_db.TENANTS["sec-raw"]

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
            s3_key = f"raw/{tenant_id}/{record['doc_id']}/v1/source.pdf"
            async with pool.acquire() as conn:
                await register(
                    conn,
                    tenant_id,
                    uuid.UUID(record["doc_id"]),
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
            )
            async with pool.acquire() as conn:
                state = await summary(conn, tenant_id, uuid.UUID(record["doc_id"]), 1)
            ok = state.get("status") == "indexed"
            failures += not ok
            print(
                f"{result.outcome:10} {state.get('status')!s:8} "
                f"{state.get('chunks_in_db')!s:>3} chunks  {record['id']}"
            )
    finally:
        await pool.close()
    print(f"\n{len(records)} records, {failures} not indexed into sec-raw ({tenant_id})")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["build", "check", "load"])
    args = parser.parse_args()
    if args.command == "build":
        return build()
    if args.command == "check":
        return check()
    return asyncio.run(load())


if __name__ == "__main__":
    sys.exit(main())
