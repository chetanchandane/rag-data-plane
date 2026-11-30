"""Scale probe (step 28; DECISIONS 2026-11-29, "Step 28"): recall SQL latency at 10k, 25k and
50k chunks, exact scan against HNSW with iterative scan, under RLS as app_api.

    uv run python scripts/scale_probe.py create-branch    # Neon API: a scale-probe-* branch of eval
    PYTHONPATH=services uv run python scripts/scale_probe.py run   # load, measure, write results
    uv run python scripts/scale_probe.py delete-branch    # Neon API: delete it again

Free: no Titan. The probe tenant's chunks are synthetic, made from tenant A's real chunks on
the eval branch: each vector mixes two random real ones plus a little seeded noise,
renormalized, and each text is the first 300 characters of the heavier source's text. The
queries are the committed question embeddings (eval/golden/question_embeddings.json), real
Titan vectors.

Storage is the constraint: the Free plan's 0.5 GB is shared by every branch of the project,
production included, and at the cap every write fails. So the texts are short, the HNSW
index is on embedding::halfvec(1024) (half the size of an fp32 one), it's built only up to
25k chunks and dropped before each load, and `run` refuses to grow past --max-mb.

Timing is server-side: EXPLAIN (ANALYZE, TIMING OFF)'s execution time, so the laptop's
network isn't in it. One warm-up pass, then every question once.
"""

import argparse
import asyncio
import json
import math
import os
import random
import subprocess
import sys
import time
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = ROOT / "load" / "results"
NEON_API = "https://console.neon.tech/api/v2"
BRANCH_PREFIX = "scale-probe-"
PARENT_BRANCH = "eval"

SIZES = (10_000, 25_000, 50_000)
# Above this, exact scan only: 50k rows plus the index would pass the 0.5 GB that every
# branch of the project shares (Chetan, 2026-11-29).
HNSW_MAX_CHUNKS = 25_000
DIMENSIONS = 1024
CHUNKS_PER_DOC = 100
TEXT_CHARS = 300
# Each synthetic vector mixes two random real chunks (weights 0.3 to 0.7) plus a little noise.
# A single real vector plus noise (the first run) made 451 tight islands of near-copies: a
# question's exact top 50 was copies of 1 or 2 chunks, which no real corpus looks like and
# which broke HNSW's recall (DECISIONS 2026-11-29, "Step 28").
MIX_WEIGHTS = (0.3, 0.7)
NOISE_SIGMA = 0.2  # the noise vector's norm, before renormalizing
SEED = 28
WARMUP_QUESTIONS = 20
# The probe's own statement timeout. The API's is 2 s; a statement over that would be a
# finding, so it's recorded instead of cut off.
PROBE_STATEMENT_TIMEOUT_MS = 30_000
# The Free plan's storage cap, shared by every branch, production included; at the cap every
# write fails. 500 MB, not 512: Neon doesn't say whether "0.5 GB" is GB or GiB.
PROJECT_CAP_MB = 500

# The candidate index and its query settings (pgvector 0.8). ef_search is the size of the
# candidate list; its default, 40, is below the dense branch's LIMIT 50, so without iterative
# scan HNSW would return at most 40 rows. relaxed_order lets the scan continue past rows the
# RLS filter drops; the window function re-sorts the 50 it returns.
HNSW_INDEX = "chunks_embedding_hnsw_probe"
HNSW_DDL = (
    f"CREATE INDEX {HNSW_INDEX} ON chunks "
    f"USING hnsw ((embedding::halfvec({DIMENSIONS})) halfvec_cosine_ops)"
)
HNSW_SETTINGS = {"hnsw.ef_search": "100", "hnsw.iterative_scan": "relaxed_order"}
MAINTENANCE_WORK_MEM = "256MB"  # the 25k graph (about 67 MB) fits, so the build stays in memory

# Step 26's warm /v1/retrieve p95 from the laptop, at tenant A's 451 chunks, and SPEC's
# target (DECISIONS 2026-11-28, "Step 26"). The SQL's extra time over that baseline is what
# a bigger tenant adds to it.
STEP26_WARM_P95_MS = 261.0
RETRIEVE_P95_TARGET_MS = 400.0

# The probe tenant, its documents' role levels: a role-1 caller sees 10% of the chunks, a
# role-3 caller all of them.
PROBE_TENANT = uuid.UUID("28282828-5ca1-4e00-8000-000000000028")
DOC_NAMESPACE = uuid.UUID("0e6b1d38-2a8f-4c6e-9d57-5ca1e9b0b028")


def role_level_for_doc(index: int) -> int:
    """10% level 1, 30% level 2, 60% level 3, for any prefix of whole tens of documents."""
    slot = index % 10
    return 1 if slot == 0 else 2 if slot <= 3 else 3


def doc_id_for(index: int) -> uuid.UUID:
    return uuid.uuid5(DOC_NAMESPACE, f"{PROBE_TENANT}/{index}")


# --- the SQL under test ---------------------------------------------------------------------

EXACT_DISTANCE = "c.embedding <=> $1"
HNSW_DISTANCE = f"c.embedding::halfvec({DIMENSIONS}) <=> $1::halfvec({DIMENSIONS})"

# The dense branch alone, copied from HYBRID_SQL (a unit test checks it's a verbatim part of
# it), for recall: which 50 ids each path returns.
DENSE_SQL = """
WITH dense AS (
  SELECT c.id, row_number() OVER (ORDER BY c.embedding <=> $1) AS rnk
  FROM chunks c
  JOIN documents d ON d.id = c.doc_id AND d.active_version = c.version AND d.deleted_at IS NULL
  ORDER BY c.embedding <=> $1
  LIMIT 50
)
SELECT id FROM dense ORDER BY rnk
"""
# The realism check's neighbours: exact cosine similarity of the 50 nearest visible chunks.
NEIGHBOUR_SQL = "SELECT 1 - (c.embedding <=> $1) FROM chunks c ORDER BY c.embedding <=> $1 LIMIT 50"


def hnsw_variant(sql: str) -> str:
    """The same SQL with the dense branch ordered by the halfvec expression the index is on.
    The fp32 `<=>` can't use an index on the cast, so the original stays an exact scan even
    while the index exists."""
    if sql.count(EXACT_DISTANCE) != 2:
        raise ValueError("expected the dense distance exactly twice (window and ORDER BY)")
    return sql.replace(EXACT_DISTANCE, HNSW_DISTANCE)


# --- pure helpers (unit-tested) -------------------------------------------------------------


def synthesize(
    sources: list[tuple[list[float], str]], rng: random.Random
) -> tuple[list[float], str]:
    """A new chunk between two random real ones: w * a + (1 - w) * b, plus noise, normalized.
    The text is the heavier source's."""
    i, j = rng.sample(range(len(sources)), 2)
    w = rng.uniform(*MIX_WEIGHTS)
    (a, text_a), (b, text_b) = sources[i], sources[j]
    mixed = [w * x + (1 - w) * y for x, y in zip(a, b, strict=True)]
    return perturb(mixed, rng), text_a if w >= 0.5 else text_b


def perturb(source: list[float], rng: random.Random, sigma: float = NOISE_SIGMA) -> list[float]:
    """source + sigma * (a random unit-ish Gaussian vector), scaled back to length 1. Titan's
    vectors are normalized, and cosine distance only sees direction anyway."""
    scale = sigma / math.sqrt(len(source))
    v = [x + rng.gauss(0.0, scale) for x in source]
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v]


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile: the smallest value with at least p% of values at or below."""
    if not values:
        raise ValueError("no values")
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def summarize(values: list[float]) -> dict[str, float]:
    return {
        "n": len(values),
        "p50_ms": round(percentile(values, 50), 2),
        "p95_ms": round(percentile(values, 95), 2),
        "max_ms": round(max(values), 2),
    }


def recall(truth: list[Any], got: list[Any]) -> float:
    """Share of the exact top-k that the approximate path also returned."""
    if not truth:
        return 1.0
    return len(set(truth) & set(got)) / len(truth)


def crossing(points: list[tuple[int, float]], baseline_ms: float) -> dict[str, Any]:
    """Where the exact scan's SQL p95 uses up the target's headroom.

    points: (chunks, SQL p95 ms) for the exact scan, baseline first, sizes ascending. The
    projected client p95 at N chunks is step 26's 261 ms plus the SQL's extra time over the
    baseline, so the budget for extra SQL time is 400 - 261 = 139 ms. Adding p95s overstates
    the total a little, which errs on the safe side.

    The crossing is interpolated between the two measured sizes either side of the limit.
    Not a straight line through every point: the cost per chunk doubles once the rows no
    longer fit in shared_buffers (DECISIONS 2026-11-29, "Step 28"), so one line fits no
    range well. If no measured size is over the limit, the last segment is extended, and the
    result says so.
    """
    budget = RETRIEVE_P95_TARGET_MS - STEP26_WARM_P95_MS
    limit_ms = baseline_ms + budget
    segments = [
        {
            "from_chunks": n0,
            "to_chunks": n1,
            "ms_per_1k_chunks": round((ms1 - ms0) / (n1 - n0) * 1000, 2),
        }
        for (n0, ms0), (n1, ms1) in zip(points, points[1:], strict=False)
    ]
    result: dict[str, Any] = {
        "budget_extra_sql_ms": budget,
        "sql_p95_limit_ms": round(limit_ms, 2),
        "segments": segments,
    }
    for (n0, ms0), (n1, ms1) in zip(points, points[1:], strict=False):
        if ms0 <= limit_ms < ms1:
            result["crossing_chunks"] = round(n0 + (limit_ms - ms0) / (ms1 - ms0) * (n1 - n0))
            result["method"] = f"interpolated between measured {n0} and {n1}"
            return result
    (n0, ms0), (n1, ms1) = points[-2], points[-1]
    if ms1 > limit_ms:  # already over at the first measured size after the baseline
        result["crossing_chunks"] = None
        result["method"] = "no measured pair brackets the limit (baseline already over it?)"
    elif ms1 > ms0:
        result["crossing_chunks"] = round(n1 + (limit_ms - ms1) / (ms1 - ms0) * (n1 - n0))
        result["method"] = f"extrapolated past {n1}: no measured size is over the limit"
    else:
        result["crossing_chunks"] = None
        result["method"] = "no crossing: the time doesn't grow"
    return result


def plan_nodes(plan: dict[str, Any]) -> list[str]:
    """Every node in an EXPLAIN (FORMAT JSON) plan as 'Node Type' or 'Node Type on index'."""
    label = plan["Node Type"]
    if "Index Name" in plan:
        label += f" on {plan['Index Name']}"
    nodes = [label]
    for child in plan.get("Plans", []):
        nodes += plan_nodes(child)
    return nodes


def endpoint_id(host: str) -> str:
    return host.split(".", 1)[0].removesuffix("-pooler")


def with_host(url: str, host: str) -> str:
    """The same role, password, database and parameters on another host."""
    parts = urlsplit(url)
    userinfo, _, _ = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=f"{userinfo}@{host}"))


def pooled_host(direct_host: str) -> str:
    """Neon names the pooler '<endpoint>-pooler.<region domain>'."""
    first, _, rest = direct_host.partition(".")
    return f"{first}-pooler.{rest}"


def size_limit_mb(max_mb: int, other_branches_mb: float) -> float:
    """The probe branch may grow to --max-mb, or to what the other branches leave under the
    project's cap, whichever is smaller. Their full logical sizes are counted, though Neon
    charges a child branch only for its changes, so this errs on the safe side."""
    return min(float(max_mb), PROJECT_CAP_MB - other_branches_mb)


def check_probe_branch(branch: dict[str, Any], protected_endpoints: set[str], host: str) -> None:
    """Refuse anything but a scale-probe branch: the probe writes 50k rows and DDL."""
    if not branch["name"].startswith(BRANCH_PREFIX):
        raise SystemExit(f"refusing: branch {branch['name']!r} isn't a {BRANCH_PREFIX}* branch")
    if endpoint_id(host) in protected_endpoints:
        raise SystemExit("refusing: that endpoint belongs to dev, eval or production")


# --- Neon API -------------------------------------------------------------------------------


def neon(method: str, path: str, body: dict | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        NEON_API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {os.environ['NEON_API_KEY']}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def project_id() -> str:
    value = os.environ.get("NEON_PROJECT_ID", "").strip()
    if not value:
        raise SystemExit("NEON_PROJECT_ID is not set (the GitHub variable of the same name)")
    return value


def branches() -> list[dict[str, Any]]:
    return neon("GET", f"/projects/{project_id()}/branches")["branches"]


def probe_branch() -> dict[str, Any]:
    found = [b for b in branches() if b["name"].startswith(BRANCH_PREFIX)]
    if len(found) != 1:
        raise SystemExit(f"expected exactly one {BRANCH_PREFIX}* branch, found {len(found)}")
    return found[0]


def branch_host(branch: dict[str, Any]) -> str:
    endpoints = neon("GET", f"/projects/{project_id()}/branches/{branch['id']}/endpoints")
    hosts = [e["host"] for e in endpoints["endpoints"] if e["type"] == "read_write"]
    if len(hosts) != 1:
        raise SystemExit(f"expected one read-write endpoint on {branch['name']}")
    return hosts[0]


def other_branches_mb() -> float:
    """Logical size of every branch but the probe's, from the Neon API."""
    sizes = [
        b.get("logical_size") or 0 for b in branches() if not b["name"].startswith(BRANCH_PREFIX)
    ]
    return sum(sizes) / 2**20


def protected_endpoints() -> set[str]:
    """Every endpoint of a branch that isn't a probe branch: dev, eval, main (production)."""
    ids = set()
    for b in branches():
        if not b["name"].startswith(BRANCH_PREFIX):
            listing = neon("GET", f"/projects/{project_id()}/branches/{b['id']}/endpoints")
            ids |= {e["id"] for e in listing["endpoints"]}
    return ids


def cmd_create_branch(_: argparse.Namespace) -> int:
    listing = branches()
    if any(b["name"].startswith(BRANCH_PREFIX) for b in listing):
        raise SystemExit(f"a {BRANCH_PREFIX}* branch already exists; delete it first")
    parent = next((b for b in listing if b["name"] == PARENT_BRANCH), None)
    if parent is None:
        raise SystemExit(f"no {PARENT_BRANCH!r} branch to copy")
    # Neon deletes the branch by itself at this time if delete-branch is never run.
    expires = (datetime.now(UTC) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    name = BRANCH_PREFIX + datetime.now(UTC).strftime("%Y%m%d-%H%M")
    created = neon(
        "POST",
        f"/projects/{project_id()}/branches",
        {
            "branch": {"name": name, "parent_id": parent["id"], "expires_at": expires},
            "endpoints": [{"type": "read_write"}],  # the project's defaults: 0.25 to 2 CU
        },
    )
    print(f"created {name} (expires {expires}), endpoint {created['endpoints'][0]['id']}")
    return 0


def cmd_delete_branch(_: argparse.Namespace) -> int:
    branch = probe_branch()
    neon("DELETE", f"/projects/{project_id()}/branches/{branch['id']}")
    print(f"deleted {branch['name']}")
    return 0


# --- run ------------------------------------------------------------------------------------


class Probe:
    def __init__(self, api_url: str, ingest_url: str, owner_url: str, max_mb: int) -> None:
        self.api_url, self.ingest_url, self.owner_url = api_url, ingest_url, owner_url
        self.max_mb = max_mb

    async def open(self) -> None:
        from shared.db import create_pool

        self.api = await create_pool(self.api_url, max_size=1)
        self.ingest = await create_pool(self.ingest_url, max_size=1)

    async def close(self) -> None:
        await self.api.close()
        await self.ingest.close()

    # DDL and ANALYZE need the table owner. app_owner is used for nothing else, and only on
    # the probe branch (DECISIONS 2026-11-29, "Step 28"). psycopg, like the migrations.
    def owner(self, *statements: str) -> float:
        import psycopg

        started = time.monotonic()
        with psycopg.connect(self.owner_url, autocommit=True) as conn:
            conn.execute(
                "SELECT set_config('maintenance_work_mem', %s, false)", (MAINTENANCE_WORK_MEM,)
            )
            for statement in statements:
                conn.execute(statement)
        return time.monotonic() - started

    async def size_mb(self, relation: str | None = None) -> float:
        async with self.api.acquire() as conn:
            if relation is None:
                b = await conn.fetchval("SELECT pg_database_size(current_database())")
            else:
                b = await conn.fetchval("SELECT pg_total_relation_size($1::regclass)", relation)
        return b / 2**20

    async def sources(self, tenant_a: uuid.UUID) -> list[tuple[list[float], str]]:
        from shared.db import rls_transaction

        async with (
            self.ingest.acquire() as conn,
            rls_transaction(conn, tenant_a, None, statement_timeout_ms=30_000),
        ):
            rows = await conn.fetch(
                "SELECT c.embedding, c.content FROM chunks c JOIN documents d ON d.id = c.doc_id"
                " AND d.active_version = c.version AND d.deleted_at IS NULL"
                " ORDER BY c.doc_id, c.chunk_index"
            )
        return [(r["embedding"].to_list(), r["content"][:TEXT_CHARS]) for r in rows]

    async def count_probe_chunks(self) -> int:
        from shared.db import rls_transaction

        async with self.ingest.acquire() as conn, rls_transaction(conn, PROBE_TENANT, None):
            return await conn.fetchval("SELECT count(*) FROM chunks")

    async def load_until(self, target: int, sources: list[tuple[list[float], str]]) -> None:
        """Documents 0..target/100-1, each with 100 chunks, already indexed and active. The
        vectors are seeded per document and every insert is ON CONFLICT DO NOTHING, so the
        next size's load adds only the new documents."""
        from shared.db import WORKER_STATEMENT_TIMEOUT_MS, rls_transaction

        for index in range(target // CHUNKS_PER_DOC):
            doc_id, level = doc_id_for(index), role_level_for_doc(index)
            rng = random.Random(f"{SEED}/{index}")
            rows = []
            for i in range(CHUNKS_PER_DOC):
                vector, text = synthesize(sources, rng)
                rows.append((PROBE_TENANT, doc_id, 1, i, level, 1, 1, None, text, vector))
            async with (
                self.ingest.acquire() as conn,
                rls_transaction(
                    conn, PROBE_TENANT, None, statement_timeout_ms=WORKER_STATEMENT_TIMEOUT_MS
                ),
            ):
                await conn.execute(
                    "INSERT INTO documents (id, tenant_id, external_id, title, min_role_level,"
                    " active_version) VALUES ($1, $2, $3, $4, $5, 1) ON CONFLICT DO NOTHING",
                    doc_id, PROBE_TENANT, f"probe:{index}", f"probe {index}", level,
                )  # fmt: skip
                await conn.execute(
                    "INSERT INTO document_versions (doc_id, version, tenant_id, sha256, s3_key,"
                    " status, chunk_count, indexed_at) VALUES ($1, 1, $2, $3, $4, 'indexed',"
                    " $5, now()) ON CONFLICT DO NOTHING",
                    doc_id, PROBE_TENANT, f"{index:064x}", f"probe/{doc_id}", CHUNKS_PER_DOC,
                )  # fmt: skip
                await conn.executemany(
                    "INSERT INTO chunks (tenant_id, doc_id, version, chunk_index, min_role_level,"
                    " page_start, page_end, section_path, content, embedding)"
                    " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)"
                    " ON CONFLICT (doc_id, version, chunk_index) DO NOTHING",
                    rows,
                )
            if (index + 1) % 50 == 0:
                print(f"  loaded {(index + 1) * CHUNKS_PER_DOC} chunks", flush=True)

    async def explain_ms(
        self, sql: str, args: tuple, tenant: uuid.UUID, role: int, hnsw: bool
    ) -> tuple[float, list[str]]:
        from shared.db import rls_transaction

        async with (
            self.api.acquire() as conn,
            rls_transaction(conn, tenant, role, statement_timeout_ms=PROBE_STATEMENT_TIMEOUT_MS),
        ):
            await self._settings(conn, hnsw)
            raw = await conn.fetchval("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + sql, *args)
        result = (json.loads(raw) if isinstance(raw, str) else raw)[0]
        return result["Execution Time"], plan_nodes(result["Plan"])

    @staticmethod
    async def _settings(conn: Any, hnsw: bool) -> None:
        if hnsw:
            for name, value in HNSW_SETTINGS.items():
                await conn.execute("SELECT set_config($1, $2, true)", name, value)

    async def ids(self, sql: str, args: tuple, role: int, hnsw: bool) -> list[uuid.UUID]:
        from shared.db import rls_transaction

        async with (
            self.api.acquire() as conn,
            rls_transaction(
                conn, PROBE_TENANT, role, statement_timeout_ms=PROBE_STATEMENT_TIMEOUT_MS
            ),
        ):
            await self._settings(conn, hnsw)
            return [r["id"] for r in await conn.fetch(sql, *args)]

    async def neighbours(self, questions: list[dict], tenant: uuid.UUID) -> dict[str, float]:
        """Realism check: the mean cosine of each question's 1st and 50th nearest chunk."""
        from shared.db import rls_transaction

        first, fiftieth = [], []
        for q in questions:
            async with (
                self.api.acquire() as conn,
                rls_transaction(conn, tenant, 3, statement_timeout_ms=PROBE_STATEMENT_TIMEOUT_MS),
            ):
                sims = [r[0] for r in await conn.fetch(NEIGHBOUR_SQL, q["vector"])]
            first.append(sims[0])
            fiftieth.append(sims[-1])
        return {
            "rank1_cosine": round(sum(first) / len(first), 3),
            "rank50_cosine": round(sum(fiftieth) / len(fiftieth), 3),
        }

    async def measure(
        self, questions: list[dict], tenant: uuid.UUID, role: int, hnsw: bool
    ) -> dict[str, Any]:
        """One warm-up pass over the first questions, then each question once."""
        from api.retrieval import HYBRID_SQL

        sql = hnsw_variant(HYBRID_SQL) if hnsw else HYBRID_SQL
        for q in questions[:WARMUP_QUESTIONS]:
            await self.explain_ms(sql, self._args(q), tenant, role, hnsw)
        times, plans = [], set()
        for q in questions:
            ms, nodes = await self.explain_ms(sql, self._args(q), tenant, role, hnsw)
            times.append(ms)
            plans.add(" > ".join(n for n in nodes if "Scan" in n))
        stats = summarize(times)
        stats["over_api_timeout"] = sum(t > 2000 for t in times)
        stats["scans"] = sorted(plans)
        stats["uses_hnsw"] = any(HNSW_INDEX in p for p in plans)
        return stats

    @staticmethod
    def _args(q: dict) -> tuple:
        from api.retrieval import MAX_TOP_K, lexical_weight

        return (q["vector"], q["question"], lexical_weight(q["question"]), MAX_TOP_K)

    async def recall(self, questions: list[dict], role: int) -> dict[str, float]:
        """Two numbers, exact against HNSW for the same question:
        - dense_recall_at_50: the dense branch alone (the index's own quality);
        - result_overlap_at_30: the hybrid SQL's final top 30, what /v1/retrieve returns.
          It's measured on the plan the planner really picks, which for a selective role
          level can be the chunks_acl index instead of HNSW."""
        from api.retrieval import HYBRID_SQL

        dense, final = [], []
        for q in questions:
            vector_only = (q["vector"],)
            truth = await self.ids(DENSE_SQL, vector_only, role, hnsw=False)
            got = await self.ids(hnsw_variant(DENSE_SQL), vector_only, role, hnsw=True)
            dense.append(recall(truth, got))
            truth = await self.ids(HYBRID_SQL, self._args(q), role, hnsw=False)
            got = await self.ids(hnsw_variant(HYBRID_SQL), self._args(q), role, hnsw=True)
            final.append(recall(truth, got))
        return {
            "dense_recall_at_50": round(sum(dense) / len(dense), 4),
            "result_overlap_at_30": round(sum(final) / len(final), 4),
        }


async def run(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(ROOT / "scripts"))
    from eval_corpus import tenants
    from eval_embeddings import all_questions
    from eval_embeddings import load as load_vectors

    branch = probe_branch()
    host = branch_host(branch)
    check_probe_branch(branch, protected_endpoints(), host)
    probe = Probe(
        api_url=with_host(os.environ["EVAL_DATABASE_URL_API"], pooled_host(host)),
        ingest_url=with_host(os.environ["EVAL_DATABASE_URL_INGEST"], pooled_host(host)),
        owner_url=with_host(os.environ["DATABASE_URL_OWNER"], host),
        max_mb=size_limit_mb(args.max_mb, others_mb := other_branches_mb()),
    )
    vectors = load_vectors()
    questions = [{**q, "vector": vectors[q["id"]]} for q in all_questions()]
    tenant_a = tenants()["A"]

    await probe.open()
    try:
        # A fresh branch only: leftover probe rows would read as ~0 bytes per new chunk (and
        # disarm the storage guard), and slow the baseline, since exact scan is a Seq Scan
        # over the whole table.
        if await probe.count_probe_chunks():
            raise SystemExit("the branch already holds probe rows: delete-branch, create-branch")
        async with probe.api.acquire() as conn:
            versions = dict(
                await conn.fetch(
                    "SELECT 'pg', current_setting('server_version') UNION ALL "
                    "SELECT 'vector', extversion FROM pg_extension WHERE extname = 'vector'"
                )
            )
        results: dict[str, Any] = {
            "run": f"{datetime.now(UTC):%Y-%m-%d}_{git_sha()}_scale_probe",
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "neon": {"branch": branch["name"], "parent": PARENT_BRANCH, "compute_cu": "0.25-2",
                     "postgres": versions.get("pg"), "pgvector": versions.get("vector")},
            "storage": {"project_cap_mb": PROJECT_CAP_MB, "other_branches_mb": round(others_mb, 1),
                        "probe_branch_limit_mb": round(probe.max_mb, 1)},
            "method": {
                "timing": "EXPLAIN (ANALYZE, TIMING OFF) execution time, server-side, warm",
                "questions": len(questions), "warmup_questions": WARMUP_QUESTIONS,
                "sql": "api.retrieval.HYBRID_SQL (exact); the same with the dense branch on "
                       f"embedding::halfvec({DIMENSIONS}) (hnsw)",
                "hnsw_index": HNSW_DDL, "hnsw_settings": HNSW_SETTINGS,
                "synthetic_chunks": f"w*a + (1-w)*b of two random tenant-A chunks, w in "
                                    f"{MIX_WEIGHTS}, + Gaussian noise (norm {NOISE_SIGMA}), "
                                    f"renormalized; the heavier one's first {TEXT_CHARS} chars",
                "role_split": "a role-1 caller sees 10% of the probe tenant's chunks",
                "recall": "exact vs HNSW for the same question: the dense top 50, and the "
                          "hybrid's final top 30",
                "hnsw_max_chunks": HNSW_MAX_CHUNKS,
            },
        }  # fmt: skip
        probe.owner(f"DROP INDEX IF EXISTS {HNSW_INDEX}", "ANALYZE chunks")
        sources = await probe.sources(tenant_a)
        base = await probe.measure(questions, tenant_a, 3, hnsw=False)
        results["baseline"] = {
            "tenant": "A",
            "chunks": len(sources),
            "role3_exact": base,
            "neighbours": await probe.neighbours(questions, tenant_a),
        }
        print(f"baseline {len(sources)} chunks: exact p95 {base['p95_ms']} ms", flush=True)

        results["sizes"] = []
        per_chunk_mb = None  # measured on the first load
        for size in SIZES:
            before = await probe.size_mb()
            have = await probe.count_probe_chunks()
            # Guard before each later load: this size's rows plus its index (if it gets one)
            # must fit. A halfvec HNSW entry is under half a probe row, so 0.5 is safe.
            if per_chunk_mb is not None:
                index_share = 0.5 if size <= HNSW_MAX_CHUNKS else 0.0
                projected = (
                    before + (size - have) * per_chunk_mb + size * per_chunk_mb * index_share
                )
                if projected > probe.max_mb:
                    stop = f"{size}: projected {projected:.0f} MB, over --max-mb {probe.max_mb}"
                    results["stopped"] = stop
                    print(stop, flush=True)
                    break
            await probe.load_until(size, sources)
            probe.owner("ANALYZE chunks")
            after = await probe.size_mb()
            per_chunk_mb = (after - before) / max(1, size - have)
            row: dict[str, Any] = {"chunks": size, "db_mb_after_load": round(after, 1)}
            print(f"{size} chunks loaded, branch {after:.0f} MB", flush=True)

            row["neighbours"] = await probe.neighbours(questions, PROBE_TENANT)
            for role in (3, 1):
                row[f"role{role}_exact"] = await probe.measure(questions, PROBE_TENANT, role, False)

            if size > HNSW_MAX_CHUNKS:
                results["sizes"].append(row)
                print(json.dumps(row), flush=True)
                continue
            if after + size * per_chunk_mb * 0.5 > probe.max_mb:
                results["sizes"].append(row)
                results["stopped"] = f"{size}: the index would pass --max-mb {probe.max_mb}"
                print(results["stopped"], flush=True)
                break

            build_s = probe.owner(HNSW_DDL, "ANALYZE chunks")
            row["hnsw_build_s"] = round(build_s, 1)
            row["hnsw_index_mb"] = round(await probe.size_mb(HNSW_INDEX), 1)
            row["db_mb_peak"] = round(await probe.size_mb(), 1)
            for role in (3, 1):
                stats = await probe.measure(questions, PROBE_TENANT, role, True)
                stats |= await probe.recall(questions, role)
                row[f"role{role}_hnsw"] = stats
            probe.owner(f"DROP INDEX {HNSW_INDEX}")
            results["sizes"].append(row)
            print(json.dumps(row), flush=True)

        results["crossing"] = crossing(exact_points(results), base["p95_ms"])
        results["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    finally:
        await probe.close()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{results['run']}.json"
    path.write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {path.relative_to(ROOT)}; crossing: {json.dumps(results['crossing'])}")
    return 0


def exact_points(results: dict[str, Any]) -> list[tuple[int, float]]:
    """(chunks, role-3 exact SQL p95) for the baseline and every measured size."""
    base = results["baseline"]
    return [(base["chunks"], base["role3_exact"]["p95_ms"])] + [
        (r["chunks"], r["role3_exact"]["p95_ms"]) for r in results["sizes"]
    ]


def cmd_crossing(args: argparse.Namespace) -> int:
    results = json.loads(args.results.read_text())
    results["crossing"] = crossing(
        exact_points(results), results["baseline"]["role3_exact"]["p95_ms"]
    )
    args.results.write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results["crossing"]))
    return 0


def git_sha() -> str:
    out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    sha = out.stdout.strip()
    # A run from uncommitted code says so, so its file never points at code that didn't run it.
    dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True)
    return f"{sha}-dirty" if dirty.stdout.strip() else sha


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("create-branch").set_defaults(func=cmd_create_branch)
    sub.add_parser("delete-branch").set_defaults(func=cmd_delete_branch)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--max-mb", type=int, default=360, help="branch size limit (MB)")
    run_parser.set_defaults(func=lambda a: asyncio.run(run(a)))
    recompute = sub.add_parser("crossing", help="recompute a results file's crossing")
    recompute.add_argument("results", type=Path)
    recompute.set_defaults(func=cmd_crossing)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
