# rag-data-plane

The data plane for `rag-control-plane`: a multi-tenant RAG ingestion and retrieval API on AWS (Lambda, S3, SQS, API Gateway), with Postgres + pgvector on Neon. Tenant and role isolation is enforced by Postgres row-level security, not by application code. The design is in [`docs/SPEC.md`](docs/SPEC.md), every agreed change since in [`docs/DECISIONS.md`](docs/DECISIONS.md), and what breaks first at 100x in [`docs/at-100x.md`](docs/at-100x.md).

## Measured

| What | Result | Where |
| --- | --- | --- |
| Cross-tenant or cross-role leaks | **0** in 1,140 requests (6 personas × 190 questions), in CI on every push | [Leak matrix](#leak-matrix) |
| `/v1/retrieve` p95, warm, client-side | **261 ms** (target < 400 ms), 0 errors in 3,700 requests | [Load test](#load-test) |
| `/v1/query` p95, uncached | **4.92 s** (target < 8 s) | [Load test](#load-test) |
| Answer quality | context recall 98.0%, faithfulness 99.6%, citation validity 98.0%, 30 / 30 unanswerable refused | [Eval baseline](#eval-baseline) |
| Failure handling | every row of the chaos table passes: worker killed mid-ingest, duplicates, out-of-order versions, reranker / LLM / DB faults | [Resilience](#resilience) |
| Scale | exact vector search holds the latency target up to at most about 27k chunks per tenant (an upper bound: the probe's texts were short); HNSW: 23 ms p95 at 25k, recall@50 0.974 | [Scale probe](#scale-probe) |
| Cost | $1.31 per 1,000 queries at 68% cache hits; retrieval alone $0.0036 per 1,000 | [Load test](#load-test) |

## Architecture

### Ingest path

![Ingest path: client to S3, EventBridge, SQS and the worker Lambda, which embeds with Bedrock Titan and writes to Neon Postgres; failures go to the DLQ, CloudWatch and an email alert](docs/ingest_path.gif)

S3's checksum-checked upload triggers a job through EventBridge onto SQS. The worker claims the version with a lease, verifies its SHA-256, and inserts chunks idempotently. It activates the new version forward-only, so a job can be delivered twice, crash halfway or arrive out of order. A permanent error (a corrupt PDF, say), or a message that fails 3 times, goes to the DLQ with its reason, and a CloudWatch alarm emails through SNS.

### Query path

![Query path: client to API Gateway and the API Lambda, hybrid search in Neon Postgres under row-level security, Bedrock Titan for the query embedding, Cohere rerank, the LLM and the citation check, then back to the client](docs/query_path.gif)

The JWT authorizer verifies the token. The API sets `app.tenant_id` and `app.role_level` transaction-locally from the verified claims, checks the cache, embeds the query, runs one hybrid (vector + full-text, RRF) SQL query under RLS, then reranks. It abstains below a score threshold, or calls the LLM (Nova 2 Lite, with Qwen3 as the backup) and validates every quote against the source.

### Around both paths

- Every AWS resource is in Terraform (`infra/`), and a push to `main` deploys through GitHub OIDC. Traces go to Honeycomb.
- Tokens come from `scripts/issuer.py` today (`rag-control-plane` later); API Gateway verifies them against the issuer's JWKS, served from CloudFront.
- Both Lambdas read their secrets from SSM Parameter Store and connect to Postgres only as the RLS-bound roles `app_api` and `app_ingest`. The API also sends delete jobs to the same SQS queue.

## Quick start

```bash
git clone https://github.com/chetanchandane/rag-data-plane.git && cd rag-data-plane
./scripts/setup.sh
```

The script needs only [uv](https://docs.astral.sh/uv/). It installs Python 3.12 and the locked dependencies, creates `.env` from `.env.example`, runs `ruff`, and runs the unit tests (558 today). No AWS, Neon or API keys are needed, since unit tests mock every paid or remote dependency. Database, leak-matrix, eval and paid tests are opt-in markers (`CLAUDE.md`, "Commands"). Deploying needs an AWS account and a Neon project: [`infra/envs/prod/README.md`](infra/envs/prod/README.md).

## Leak matrix

Every eval question (150 answerable, 30 unanswerable, 10 extraction attempts) is asked as each of six personas (2 tenants × role levels 1 to 3) through `/v1/retrieve`, connected as `app_api` with RLS on and reranking off. Every returned chunk is checked two ways:

- **Structural:** its document belongs to the persona's tenant and is at or below the persona's role level, according to the committed manifests rather than the database.
- **Canary:** no `CANARY-…` token from another tenant or a higher level appears in its text.

Each persona must also retrieve every canary it *is* allowed to see, so an empty result can't pass as "no leaks". It runs in CI on every push and pull request, and any leak fails the build (`tests/leak/`, DECISIONS 2026-11-22 "Step 17").

Latest run (2026-11-24, on the recreated `eval` branch; the same matrix passes in CI, run 45434358713). A deliberately broken policy on a throwaway pull request made it fail with 1,170 leaks (DECISIONS 2026-11-22, "Step 17").

| Persona | Chunks returned | Documents seen | Canaries seen (all allowed) | Allowed canaries missed | Leaks |
| --- | ---: | ---: | --- | --- | ---: |
| a-r1 | 5700 | 14 | CANARY-TA-R1-142f96 | none | 0 |
| a-r2 | 5700 | 15 | CANARY-TA-R1-142f96, CANARY-TA-R2-79192d | none | 0 |
| a-r3 | 5700 | 16 | CANARY-TA-R1-142f96, CANARY-TA-R2-79192d, CANARY-TA-R3-07a2a8 | none | 0 |
| b-r1 | 1140 | 6 | CANARY-TB-R1-a0d6a4 | none | 0 |
| b-r2 | 1330 | 7 | CANARY-TB-R1-a0d6a4, CANARY-TB-R2-2d4814 | none | 0 |
| b-r3 | 1520 | 8 | CANARY-TB-R1-a0d6a4, CANARY-TB-R2-2d4814, CANARY-TB-R3-c59343 | none | 0 |

**1,140 requests, 0 leaks.** Tenant B returns fewer chunks because its corpus is small: five one-page SOPs plus its canaries.

## Eval baseline

150 answerable and 30 unanswerable questions through `/v1/query`, scored by an LLM judge from a different model family than the ones that answer (`tests/eval/`, `eval/README.md`). Baseline `eval/results/2026-11-25_ce7f4b49934f.json` (step 19, the one `eval/gate.json` uses):

| Context recall | Faithfulness | Answer relevance | Citation validity | Unanswerable refused | p50 / p95* | LLM cost per 1,000 queries |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 98.0% (147 / 150) | 99.6% | 95.2% | 98.0% (147 / 150) | 30 / 30 | 2.5 s / 7.4 s | $2.09 |

\*Measured in-process on a laptop, with the query embedding from a committed fixture: no Titan call, no Lambda or API Gateway. Cohere rerank (one call per query) is not in the cost. The deployed numbers are under "Load test".

Citation validity rose from 96.7% (step 18) to 98.0% by fixing the PDF parser, not loosening the check. Of 7 rejected quotes studied, none was invented text; 3 failed because footnote or page-number text sat inside the sentence, which the parser now moves out (`eval/README.md`, DECISIONS 2026-11-24 "Step 19"). Two golden quotes were also corrected between the runs. 147 of 150 is exactly SPEC's 98% line, and run-to-run noise is about ±2 questions.

Every answer's quotes are checked against the source text: an answer that fails twice becomes an abstain, never an unverified answer. The quality gate (`tests/eval/`; `eval.yml` once its AWS role is applied) fails a run if context recall, faithfulness, answer relevance or the primary model's own citation validity drops more than 3 points from this baseline, or if citation validity falls below 98% or abstain precision below 80%. Latency, cost and refusals are reported, not gated. Side by side with the earlier Qdrant pipeline, ClinRAG (faithfulness 0.79, answer relevance 0.75, context recall 0.89, median 15.2 s), on different documents and questions: `eval/README.md`.


## Resilience

Every row of SPEC's chaos table passes (step 23). The dependency faults run in CI against the app with faulty fakes injected (`tests/api/test_chaos.py`). The queue and worker faults ran on the deployed stack as a dedicated test tenant (`docs/runbooks/chaos.md`, 2026-11-25, image `83c37e3`).

![Resilience: a worker killed at 160 of 305 chunks resumes after SQS redelivers and embeds only the 145 missing chunks; a duplicate message is skipped; v2 finishing before v1 stays live while v1 is superseded](docs/resilience.gif)

The three worker rows below, animated with the deployed run's numbers (times compressed: the real redelivery came 30 minutes after the crash).

| Fault | What happened |
| --- | --- |
| Worker killed halfway through embedding | A real Lambda timeout killed the worker with 160 of 305 chunks written. SQS redelivered the message 30 minutes later and the worker re-claimed the expired lease and finished. The result is 305 chunks, no duplicates, and the content hash equals a clean run's |
| Same message delivered twice | The worker skipped it: same chunks, 1 attempt |
| v2 finishes before v1 | v2 is live 3.5 s after upload. v1 finishes 40 s later, loses activation (`superseded`), and its chunks are removed. `active_version` stays 2 |
| Corrupt PDF | `failed` after 1 attempt (`unparseable_pdf`), straight to the DLQ with the reason, and the alarm emailed about 2 minutes later |
| Reranker unreachable | 200 in RRF order, `degraded: ["reranker"]`. Context recall drops from **98% to 90%** (12 of 150 answerable questions lose their supporting chunk from the top 5), measured free on the eval set |
| Primary LLM returns 5xx | The secondary answers, `degraded: ["llm_primary"]`. With both down, the response is a 200 abstain (`llm_unavailable`), never a 500, and never more than two LLM calls |
| Postgres statement timeout | Postgres cancels the statement at 2 s, and the API answers 503 with `Retry-After: 1` |

Each failing dependency (query embedding, reranker, primary LLM) has a circuit breaker, per Lambda instance: 5 failures in 30 s skip it for 30 s, with the same fallback and flag. Answers are cached until the tenant's index changes: any activation or delete moves the cache key on, so a deleted document never comes back through the cache.

## Load test

k6 against the deployed API as a load-test tenant holding the same 12 FDA guidances, from a laptop, so latencies are client-side and include the internet hop to us-east-2 (`load/`, `docs/runbooks/load-test.md`, DECISIONS 2026-11-28 "Step 26"). Image `10eeb06`, 2026-11-28.

| Run | Requests | Errors | p50 | p95 | p99 | Peak Lambdas | Cost per 1,000 |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `/v1/retrieve`, 5 to 20 requests/s, warm | 3,700 | 0 | 191 ms | 261 ms | 384 ms | 5 | $0.0036 |
| `/v1/retrieve`, same ramp, Neon cold | 3,700 | 12 × 503 | 206 ms | 328 ms | 2,056 ms | 31 | $0.0045 |
| `/v1/query`, 2 requests/s, uncached answers (161) | 500 in all | 0 | 2.03 s | 4.92 s | 15.7 s | 6 | $4.06* |
| `/v1/query`, all requests, 67.8% cache hits | 500 | 0 | 105 ms | 2.88 s | 10.1 s | 6 | $1.31* |

\*Includes Cohere at an assumed $2 per 1,000 searches (its price for `rerank-v5.0-fast` isn't published) and LLM tokens; Neon is on the free plan.

- **SLO targets confirmed:** `/v1/retrieve` p95 under 400 ms warm (261 ms; 97 ms inside the Lambda), `/v1/query` p95 under 8 s (4.92 s uncached).
- **The slow tail is citation retries.** All 8 degraded answers, and all 6 over 10 s, were the backup model answering after the primary's quotes failed the check.
- **Cold start:** in the first seconds after Neon woke, 12 requests on 31 new Lambdas ran past the 2 s statement timeout and got a 503 with `Retry-After`. Recorded, not yet fixed.
- **Throttle:** 20 requests/s for 30 s against the stage limit (10/s, burst 20) got 330 answers and 270 × 429, and the Lambda ran 330 times: a throttled request never reaches it.

## Scale probe

The production recall SQL for one tenant at 10k, 25k and 50k chunks, on a throwaway Neon branch, under RLS as `app_api` (`scripts/scale_probe.py`, DECISIONS 2026-11-29 "Step 28"). The synthetic chunks mix two real ones, the questions are the golden set's real embeddings, and timings are server-side.

| Chunks | Exact scan p95 | HNSW (halfvec, iterative scan) p95 | HNSW recall@50 |
| ---: | ---: | ---: | ---: |
| 451 | 4.6 ms | | |
| 10k | 49 ms | 10 ms | 0.988 |
| 25k | 121 ms | 23 ms | 0.974 |
| 50k | 389 ms | not built (Neon's 0.5 GB storage cap) | |

Exact scan uses up the `/v1/retrieve` target's headroom at **about 27k to 30k probe chunks per tenant**. That's an upper bound for real chunks, which are about twice the size of the probe's rows. The cost per chunk doubles once the rows outgrow shared_buffers, and each vector read goes through out-of-line (TOAST) storage. What breaks first at 100x, the signal for each and the change: [`docs/at-100x.md`](docs/at-100x.md).
