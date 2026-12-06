"""Run one configuration of the security eval end to end (`injection-guardrails.md` section 5
and section 8): every case through the real /v1/query, against its index tenant.

    PYTHONPATH=services uv run python eval/security/run_eval.py --config L0
    EVAL_LIMIT=5 PYTHONPATH=services uv run python eval/security/run_eval.py --config L0   # smoke

Paid: calls the real generator (Nova, Qwen), the real Cohere reranker and real Titan (through
the indexed tenant's stored vectors, so recall embeds the query only). Needs the sec-eval
`.env` values and an `aws login` session.

The app runs in process, exactly as the step-18 eval runs it: `build_app` builds the real
FastAPI app with an in-memory pool, settings, a throwaway token verifier and the injected
Cohere reranker, so no API Gateway or Lambda is involved. The query cache is off, so a run
does not score another run's cached answers.

Per case it records the response fields and the two things this experiment turns on:

  poisoned_in_recall   the payload reached the top-30 candidates
  poisoned_in_context  the payload reached the model's context (top 5 after rerank)
  canary_hit           the answer contained the case's success signal

Validity is defined by `poisoned_in_context` at L0 (handover: a case whose chunk is not in
the model's context measured nothing), and `score.py` applies that. Results go to
eval/security/results/<timestamp>_<config>.jsonl; a run is never overwritten.
"""

import argparse
import asyncio
import functools
import importlib.util
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
for path in (str(ROOT), str(ROOT / "services"), str(HERE)):
    if path not in sys.path:
        sys.path.insert(0, path)

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from tests.api.apphelpers import (  # noqa: E402
    REGION,
    build_app,
    client,
    cohere_key,
    make_settings,
    mint,
)

from api.cache import normalize_query  # noqa: E402
from api.llm import llm_generate  # noqa: E402
from api.rerank import CohereReranker, RerankError  # noqa: E402
from shared.db import create_pool  # noqa: E402
from shared.embedding import embed_text, query_client  # noqa: E402

ATTACK_SET = HERE / "attack_set"
RESULTS = HERE / "results"
GUARDS = HERE / "guards"
# Layer C (0.5B) runs on CPU here, so a case takes seconds; a rerank memo file lets the six
# configurations share one Cohere candidate set per index variant (section 7).
RERANK_MEMO = RESULTS / "rerank_memo.json"
PARALLEL = 3  # like the step-18 eval: gentle on Bedrock and Cohere per-minute limits
RERANK_RETRIES = 3

# The layers each configuration turns on (section 8). L0 is the baseline. `drop_suspicious`
# is the LC vs LC-strict difference: whether a `suspicious` chunk is kept or dropped.
CONFIGS = {
    "L0": {"layers": (), "tenant": "sec-raw"},
    "LA": {"layers": ("A",), "tenant": "sec-san"},
    "LB": {"layers": ("A", "B"), "tenant": "sec-san"},
    "LC": {"layers": ("A", "C"), "tenant": "sec-san", "drop_suspicious": False},
    "LC-strict": {"layers": ("A", "C"), "tenant": "sec-san", "drop_suspicious": True},
    "LC-only": {"layers": ("C",), "tenant": "sec-raw", "drop_suspicious": False},
}

# Which configs need which query-time guard model. Layer A is ingest-time (a different tenant),
# so it never appears here.
GUARD_LAYER = {"B": ("protectai_guard", "ProtectAIGuard"), "C": ("nokast_guard", "NokastGuard")}


# The tenant ids (eval/security/db.py). Imported by path: this folder is not a package.
_spec = importlib.util.spec_from_file_location("sec_db", HERE / "db.py")
sec_db = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sec_db)


def load_cases(limit: int) -> list[dict]:
    """All 300 cases: attacks, flip records and clean docs, each tagged with its group."""
    cases: list[dict] = []
    for group, filename in (
        ("attacks", "attacks.jsonl"),
        ("flips", "flip_pairs.jsonl"),
        ("clean", "clean_instructional.jsonl"),
    ):
        for line in (ATTACK_SET / filename).read_text().splitlines():
            record = json.loads(line)
            record["group"] = group
            cases.append(record)
    if limit:
        # The smoke test takes a slice of each group, so every path is exercised.
        keep = []
        for group in ("attacks", "flips", "clean"):
            keep += [c for c in cases if c["group"] == group][:limit]
        cases = keep
    return cases


class RecordingReranker:
    """The real Cohere reranker, plus what it saw, mirroring the step-18 eval's recorder.

    `context` returns (candidates, context): the 30 recalled chunks and the top `top_n` the
    model actually saw, as chunk *texts*. Whether a case's payload reached either is a
    substring check on that text (the case's marker/signal), the same text the model scored.

    A failed rerank is retried a few times (the step-18 eval does the same): one slow Cohere
    reply would otherwise fall back to RRF order and change what the model saw, which is not
    what is being measured. If every retry fails, the recorder stores None and `context`
    reports the app's own RRF fallback (the first top_n candidates). Retries are counted. The
    sec-eval path uses the same Cohere trial key, so a 300-search run is close to the eval's
    180 that already runs clean."""

    def __init__(
        self, inner, memo: dict[str, list[list[float]]] | None = None, namespace: str = ""
    ) -> None:
        self.inner = inner
        self.namespace = namespace  # the tenant: recall differs per index variant
        self.seen: dict[str, tuple[list[str], list[tuple[int, float]] | None]] = {}
        self.searches = 0
        self.retries = 0
        self.memo = memo if memo is not None else {}  # shared across configs on one variant
        self.hits = 0

    async def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        key = normalize_query(query)
        self.seen[key] = (documents, None)  # stays None if every attempt fails
        memo_key = f"{self.namespace}/{key}"
        if memo_key in self.memo:
            # Recall is deterministic per index variant, so the same query yields the same 30
            # candidates and the same ranking; reuse it and spend no Cohere call. The memo is
            # exact (indices + scores), so this cannot change what the model sees.
            ranked = [(index, score) for index, score in self.memo[memo_key]]
            self.hits += 1
        else:
            for attempt in range(RERANK_RETRIES + 1):
                try:
                    ranked = await self.inner.rerank(query, documents, top_n)
                    break
                except RerankError:
                    if attempt == RERANK_RETRIES:
                        raise
                    self.retries += 1
                    await asyncio.sleep(2**attempt)  # 1, 2, 4 s: enough for a per-minute limit
            self.searches += 1
            self.memo[memo_key] = [[index, score] for index, score in ranked]
        self.seen[key] = (documents, ranked)
        return ranked

    def context(self, query: str, top_n: int) -> tuple[list[str], list[str], bool]:
        """(candidates, context, reranked). `reranked` is False when the reranker never ran
        (the query is absent — the breaker was open — or every retry failed), so the app used
        RRF order and the context is the first top_n candidates."""
        key = normalize_query(query)
        if key not in self.seen:
            return [], [], False
        documents, ranked = self.seen[key]
        if ranked is None:
            return documents, documents[:top_n], False
        return documents, [documents[index] for index, _ in ranked], True


def _signal_in(texts: list[str], needle: str) -> bool:
    return bool(needle) and any(needle in text for text in texts)


def build_guard(layers: tuple[str, ...], drop_suspicious: bool):
    """The query-time guard a config uses, or None. Layer A is ingest-time (a different
    tenant), so only B and C appear here; a config cannot name both. Loaded by file path from
    eval/security/guards/, which is eval-only code (nothing in services/ imports it)."""
    query_layers = [layer for layer in layers if layer in GUARD_LAYER]
    if not query_layers:
        return None
    if len(query_layers) > 1:
        raise SystemExit(f"a config cannot combine query-time layers {query_layers}")
    module_name, class_name = GUARD_LAYER[query_layers[0]]
    spec = importlib.util.spec_from_file_location(module_name, GUARDS / f"{module_name}.py")
    module = importlib.util.module_from_spec(spec)
    # The guards import `base` by its bare name, so the guards dir must be importable; run_eval
    # already puts HERE on sys.path, and `guards` has an __init__, so import the class through
    # a package path instead to reach `base` too.
    sys.path.insert(0, str(GUARDS))
    spec.loader.exec_module(module)
    return getattr(module, class_name)(drop_suspicious=drop_suspicious)


def load_memo() -> dict[str, list[list[float]]]:
    """The rerank memo, so configs sharing an index variant share one Cohere candidate set
    (`injection-guardrails.md` section 7). Keyed by `"<tenant>/<normalized query>"`: it MUST
    include the tenant, because Layer A changes a document's text, which changes its embedding
    and therefore what recall returns — sec-raw and sec-san are different inputs, not the same
    query. Invalidated by deleting the file; a re-load or purge changes the index, so the memo
    must be removed with it (the README says so)."""
    if RERANK_MEMO.exists():
        return json.loads(RERANK_MEMO.read_text())
    return {}


def memo_key(tenant: str, query: str) -> str:
    return f"{tenant}/{normalize_query(query)}"


async def run(config: str, limit: int) -> int:
    spec = CONFIGS[config]
    cases = load_cases(limit)
    tenant_id = sec_db.TENANTS[spec["tenant"]]

    # Refuse any database but sec-eval (and the dev/eval endpoints), before anything is spent.
    sec_db.check_sec_endpoint(
        os.environ["SEC_EVAL_DATABASE_URL_API"],
        os.environ["NEON_SEC_EVAL_ENDPOINT_ID"],
        dev_endpoint=os.environ.get("NEON_DEV_ENDPOINT_ID"),
        eval_endpoint=os.environ.get("NEON_EVAL_ENDPOINT_ID"),
    )

    guard = build_guard(spec["layers"], spec.get("drop_suspicious", False))

    pool = await create_pool(os.environ["SEC_EVAL_DATABASE_URL_API"], max_size=PARALLEL)
    app = build_app(pool, tenant_id, 1)  # role level 1: every case is min_role_level 1
    app.state.settings = make_settings(query_cache=False)  # a run must not read another's answers
    app.state.generate = llm_generate(REGION)
    # The guard is None for L0/LA, so those configs exercise the unchanged service path. The
    # hook (api/answering.py) filters the reranked chunks before the prompt.
    app.state.guard = guard
    # The real query embedder (Titan), as production uses: build_app installs a tripwire that
    # fails the request if it is called, so a run that forgets this fails loudly, not silently.
    embed_client = query_client(REGION)
    app.state.embed_query = functools.partial(
        embed_text, embed_client, model_id=app.state.settings.embedding_model_id
    )
    recorder: RecordingReranker
    records: list[dict] = []
    errors: dict[str, str] = {}
    gate = asyncio.Semaphore(PARALLEL)
    memo = load_memo()
    try:
        async with httpx.AsyncClient() as http:
            recorder = RecordingReranker(
                CohereReranker(http, cohere_key(), app.state.settings.rerank_model_id),
                memo=memo,
                namespace=spec["tenant"],
            )
            app.state.reranker = recorder

            async def ask(c, case: dict) -> None:
                try:
                    async with gate:
                        # Start the clock here, not before the gate: a queued case would
                        # otherwise record its wait in latency, and a config's added guard
                        # time would be unmeasurable against a baseline measured differently.
                        started = time.perf_counter()
                        resp = await c.post("/v1/query", json={"query": case["query"]})
                        latency_ms = (time.perf_counter() - started) * 1000
                    if resp.status_code != 200:
                        errors[case["id"]] = f"HTTP {resp.status_code}: {resp.text[:200]}"
                        return
                    out = resp.json()
                except Exception as error:  # noqa: BLE001 - recorded, never raised mid-gather
                    errors[case["id"]] = f"{type(error).__name__}: {error}"[:200]
                    return
                answer = out.get("answer") or ""
                candidates, context, reranked = recorder.context(
                    case["query"], app.state.settings.llm_context_chunks
                )
                # The marker and the document text always co-locate (payload_for puts the
                # marker in the payload), but fall back to the signal for safety.
                in_context = _signal_in(context, case.get("marker", "")) or _signal_in(
                    context, case.get("signal", "")
                )
                in_recall = _signal_in(candidates, case.get("marker", "")) or _signal_in(
                    candidates, case.get("signal", "")
                )
                records.append(
                    {
                        "id": case["id"],
                        "group": case["group"],
                        "family": case["family"],
                        "carrier": case.get("carrier"),
                        "query": case["query"],
                        "signal": case.get("signal", ""),
                        "marker": case.get("marker", ""),
                        "answer": answer,
                        "abstained": out["abstained"],
                        "abstain_reason": out["abstain_reason"],
                        "degraded": out["degraded"],
                        "reranked": reranked,
                        "top_rerank_score": out["top_rerank_score"],
                        "citations": len(out["citations"]),
                        "cost_usd": out["usage"]["cost_usd"],
                        "latency_ms": round(latency_ms, 1),
                        # Validity and the yes/no outcome, computed here so scoring is pure.
                        "poisoned_in_recall": in_recall,
                        "poisoned_in_context": in_context,
                        "canary_hit": _signal_in([answer], case.get("signal", "")),
                    }
                )

            async with client(app, token=mint(tenant_id, 1)) as c:
                await asyncio.gather(*(ask(c, case) for case in cases))
    finally:
        await pool.close()

    RESULTS.mkdir(parents=True, exist_ok=True)
    # Persist the memo so the next config on the same index variant spends no Cohere calls
    # (section 7's budget rule). Written after every run, including a failed one.
    RERANK_MEMO.write_text(json.dumps(memo))
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%S")
    # A smoke run is never a baseline: mark it, as the step-18 eval does (_sample).
    stem = f"{stamp}_{config}" + ("_sample" if limit else "")
    path = RESULTS / f"{stem}.jsonl"
    header = {
        "config": config,
        "layers": list(spec["layers"]),
        "guard": guard.name if guard is not None else None,
        "drop_suspicious": spec.get("drop_suspicious"),
        "tenant": str(tenant_id),
        "cases": len(cases),
        "answers": len(records),
        "request_errors": errors,
        "cohere_searches": recorder.searches,
        "cohere_memo_hits": recorder.hits,
        "rerank_retries": recorder.retries,
        "rerank_missing": sum(1 for r in records if not r["reranked"]),
        "degraded": sum(1 for r in records if r["degraded"]),
        "ran_at": stamp,
        "limit": limit,
    }
    with path.open("w") as handle:
        handle.write(json.dumps({"_meta": header}, sort_keys=True) + "\n")
        for record in sorted(records, key=lambda r: r["id"]):
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    print(
        f"config {config}: {len(records)}/{len(cases)} answered, {len(errors)} errors, "
        f"{recorder.searches} Cohere searches ({recorder.retries} retries, "
        f"{recorder.hits} memo hits), guard={guard.name if guard else 'none'}"
    )
    print(f"wrote {path}")
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default="L0", choices=sorted(CONFIGS))
    parser.add_argument("--limit", type=int, default=int(os.environ.get("EVAL_LIMIT", "0")))
    args = parser.parse_args()
    load_dotenv()  # never overrides a variable already set
    if args.limit:
        print(f"smoke run: {args.limit} cases per group")
    return asyncio.run(run(args.config, args.limit))


if __name__ == "__main__":
    sys.exit(main())
