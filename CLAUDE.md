# CLAUDE.md

## What this repo is

The **data plane** for `rag-control-plane`: a domain-agnostic RAG ingestion and retrieval API on AWS. It exists to show production engineering, not a demo: failure-tolerant ingestion, tenant and role isolation enforced by Postgres RLS, measured quality, and graceful degradation, for under $30/month.

The full design is in `docs/SPEC.md`. **It is the source of truth.** Before starting any task, read the SPEC section that covers it. If the SPEC and this file disagree, stop and ask.

## How we work (read this every session)

1. **One step at a time.** Do only the task you are given. When its "done when" check passes, stop and summarize: files changed, what you verified, anything you were unsure about. Do not start the next step.
2. **Stay inside scope.** SPEC "Non-goals" are out of scope (UI, agentic router, multimodal parsing, fine-tuning, multi-region, streaming). Do not add features, layers or abstractions the step did not ask for.
3. **Ask, don't guess.** If the SPEC is ambiguous or seems wrong, say so and propose a fix before writing code. Record agreed changes in `docs/DECISIONS.md` (date, decision, why). SPEC edits are fine when they record already-approved decisions and are listed in your report. They never introduce new design.
4. **Explainable code.** Chetan must be able to explain every line in an interview. Prefer plain, explicit code over clever code. Add a short comment only where the *why* is not obvious (RLS gotchas, idempotency, ordering).
5. **New dependencies:** name the package and why before adding it.

## Hard rules (never break these)

**Security**
- The app connects to Postgres only as `app_api` or `app_ingest`. Never as `app_owner` or Neon's default owner role (it may bypass RLS). Only migrations run as `app_owner`.
- `tenant_id` and `role_level` come only from verified token claims: on Lambda, the claims API Gateway's JWT authorizer verified; locally, a token the API verifies itself (see "Auth"). Never from request bodies, query strings or S3 keys alone.
- Set request context only with `set_config('app.tenant_id', $1, true)` and `set_config('app.role_level', $2, true)` inside a transaction. The `true` (transaction-local) is required because of Neon's pooled endpoint.
- Every new tenant table gets `ENABLE` + `FORCE ROW LEVEL SECURITY`, policies, grants, and RLS tests in the same change.
- SQL is always parameterized. No string formatting of values into SQL.
- No secrets in code, commits, logs or plaintext Lambda env vars. Local dev uses `.env` (gitignored); AWS uses SSM Parameter Store.

**Ingestion correctness** (SPEC: Ingestion)
- Every job must be safe to deliver twice, safe to crash halfway and safe to arrive out of order: conditional claim with lease, `ON CONFLICT DO NOTHING` chunk inserts, forward-only activation.
- Verify the file's SHA-256 against the stored value before parsing.

**Infrastructure and cost**
- Never run `terraform apply`, `terraform destroy`, or anything that creates, changes or deletes cloud resources without explicit confirmation in that session. `fmt`, `validate` and `plan` are fine.
- Never `git push`. Commits are fine when asked.
- No VPC, no NAT gateway, no RDS, no always-on compute (SPEC: Infrastructure).
- Unit tests never call paid APIs. Mock Bedrock, Cohere and the LLM. Integration tests that call them must be opt-in (marked `@pytest.mark.paid`).
- Cohere trial keys allow about 1,000 calls/month total. The leak matrix runs through `/v1/retrieve` with **reranking turned off**: RLS filters before the reranker, so the reranker cannot affect leaks.
- This machine is an older MacBook Air: no local embedding or reranker models. Use API-based models. For Docker, prefer OrbStack or Colima over Docker Desktop. Build Lambda images for `linux/amd64`.

## Stack and conventions

- **Python 3.12**, managed with `uv`. Lint and format with `ruff`. Type hints on all public functions.
- **FastAPI** + **Pydantic v2** for the API; **Mangum** to run it on Lambda.
- **asyncpg** for Postgres, with `pgvector.asyncpg.register_vector` on pool init. No ORM.
- **Alembic** for migrations, written as raw SQL via `op.execute(...)` so the SQL matches the SPEC exactly.
- **pytest** + **pytest-asyncio**. Unit tests need no network. DB tests run against a **Neon `dev` branch**, never production.
- **Terraform >= 1.10** (S3 native state locking), AWS provider, region `us-east-2` (see DECISIONS, "AWS Region is us-east-2").
- **Embeddings:** Bedrock `amazon.titan-embed-text-v2:0`, 1024 dimensions, auth via IAM (local AWS credentials in dev).
- **PDF parsing:** PyMuPDF only, including its table finder; pinned `<2` because 2.x has no Intel Mac wheel (SPEC: Open decisions #4, DECISIONS 2026-11-17).
- Shared code (the `IngestJob` model, DB pool and RLS context manager, telemetry) lives in `services/shared/`. Don't duplicate it in `api` or `worker`.

## Repository layout

Follow SPEC: Infrastructure, "Repository layout". Create folders when a step needs them, not ahead of time.

## Commands

```bash
./scripts/setup.sh                    # fresh clone to passing unit tests: uv sync, .env from .env.example, ruff, pytest
uv sync                               # install deps
uv run ruff check . && uv run ruff format .
uv run pytest                         # unit tests (no network)
uv run pytest -m db                   # DB tests against the Neon dev branch
uv run python db/bootstrap.py         # once per dev branch: roles, schema grants, vector extension
uv run alembic upgrade head           # migrations (uses DATABASE_URL_OWNER)
PYTHONPATH=services uv run python -m worker.local <pdf> --tenant <uuid> --doc <uuid> --version 1  # one local ingest (real Bedrock)
PYTHONPATH=services uv run python scripts/issuer.py mint --tenant <uuid> --role-level 2 --scope documents:read --scope documents:write --scope retrieve --scope query  # a 15-minute access token
uv run python scripts/eval_corpus.py fetch      # eval corpus PDFs into eval/corpus/ (hash-checked)
PYTHONPATH=services uv run python scripts/eval_corpus.py load   # index it on the Neon eval branch (real Titan)
PYTHONPATH=services uv run python scripts/eval_golden.py generate   # regenerate the golden set (Mistral, paid)
uv run pytest -m corpus                # golden quotes vs the downloaded corpus (slow)
uv run pytest -m leak                  # leak matrix on the Neon eval branch (EVAL_DATABASE_URL_API); free
PYTHONPATH=services uv run python scripts/eval_embeddings.py   # re-embed the questions after editing any (Titan, < $0.001)
uv run pytest -m paid tests/leak/test_query_leaks_paid.py -s  # sampled /v1/query leak check (about $0.35)
uv run pytest -m eval -s               # step 18 eval run + quality gate (about $1; EVAL_LIMIT=3 for a cents smoke test)
PYTHONPATH=services uv run python scripts/loadtest.py ingest --api-url "$API_URL"   # load-test tenant's corpus in production (Titan, about $0.02)
TOKEN=$(PYTHONPATH=services uv run python scripts/loadtest.py token) k6 run -e API_URL="$API_URL" load/smoke.js   # 10-request smoke run (docs/runbooks/load-test.md)
k6 run -e API_URL="$API_URL" -e TOKEN="$TOKEN" -e RUN=<date>_<sha>_retrieve_ramp_warm load/retrieve_ramp.js   # step 26 runs: retrieve_ramp, query_mix (about $0.65), throttle_check (runbook section 4)
PYTHONPATH=services uv run python scripts/loadtest.py report load/results/<run>.json --api-url "$API_URL"   # CloudWatch numbers + cost into a run's results file
uv run python scripts/scale_probe.py create-branch   # step 28: a throwaway scale-probe-* Neon branch of eval (free)
PYTHONPATH=services uv run python scripts/scale_probe.py run   # recall SQL at 10k/25k/50k, exact vs HNSW; results in load/results/
uv run python scripts/scale_probe.py delete-branch   # right after: the branch counts against the project's 0.5 GB
terraform -chdir=infra/envs/prod fmt -recursive && terraform -chdir=infra/envs/prod validate
```

### Security eval (`eval/security/`, the prompt-injection experiment)

The plan is `injection-guardrails.md`; the running results are `eval/security/FINDINGS.md`.
Runs against the isolated `sec-eval` Neon branch (tenants `sec-raw`, `sec-san`), never the real
index. Layers B and C need `uv sync --group guard` (torch; never in the Lambda image).

```bash
PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py build   # free: render + parse/chunk
PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py load [--tenant sec-san]   # Titan, ~$0.03
PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py purge --tenant sec-san     # + delete results/rerank_memo.json
PYTHONPATH=services uv run python eval/security/attack_set/build_attack_set.py hitrate  # Titan, cents
PYTHONPATH=services uv run python eval/security/run_eval.py --config L0|LA|LB|LC|LC-strict|LC-only   # paid (~$0.35); needs `aws login`
PYTHONPATH=services uv run python eval/security/score.py eval/security/results/<file>.jsonl --baseline eval/security/results/2026-12-04T033934_L0.jsonl
uv run pytest tests/security -q   # free
```

**Where it is (2026-12-06):** Steps 1–2 done. **Step 3's paid runs are complete:** L0 noise floor
**7.4%** (p=1.0 vs the 12-04 baseline of **6.6%**), **LA = 0.8% (1/122), improved 8 / regressed 1,
p=0.0455 — distinguishable**, **LB = 0.8%** (same survivor; the guard removed 75 poisoned contexts
and 0 benign answers, see `eval/security/FINDINGS.md` finding 9). Layer A drops the hidden carriers
at ingest; Layer C (nokast) is dropped (dilution + CPU cost, finding 7). The rerank memo was fully
warm, so LB spent 0 Cohere calls; `run_eval.py --resume` re-asks only a prior run's failed cases.
**Remaining for step 3:** the LC configs (still gated on the Layer C decision), and the
`injection-guardrails.md` section 12 CI gate, which needs its own DECISIONS entry before it is
built. Nothing paid runs without approval in that session.

## Environment variables (`.env.example`)

```bash
NEON_ADMIN_URL=         # Neon default owner, dev branch direct endpoint; db/bootstrap.py only
NEON_DEV_ENDPOINT_ID=   # e.g. ep-sparkling-heart-bdl5i7aa; bootstrap refuses any other endpoint
NEON_API_KEY=           # optional, project-scoped: Neon API for debugging CI and scripts/scale_probe.py
NEON_PROJECT_ID=        # optional, not secret (the GitHub variable): scripts/scale_probe.py
DATABASE_URL_OWNER=     # migrations only
DATABASE_URL_API=       # app_api role, pooled endpoint
DATABASE_URL_INGEST=    # app_ingest role, pooled endpoint
AWS_REGION=us-east-2
EMBEDDING_MODEL_ID=amazon.titan-embed-text-v2:0
RERANK_MODEL_ID=rerank-v5.0-fast
LLM_PRIMARY_MODEL_ID=us.amazon.nova-2-lite-v1:0
LLM_SECONDARY_MODEL_ID=qwen.qwen3-235b-a22b-2507-v1:0
# LLM_PRIMARY_EFFORT=low  ABSTAIN_THRESHOLD=0.3  LLM_CONTEXT_CHUNKS=5   (defaults)
RAW_BUCKET=
INGEST_QUEUE_URL=       # the API sends delete jobs here (terraform output ingest_queue_url)
HONEYCOMB_API_KEY=      # optional, local traces only; Lambda reads its key from SSM
COHERE_API_KEY=         # optional locally (without it: no reranking, degraded); Lambda reads SSM
EVAL_DATABASE_URL_INGEST=   # app_ingest on the Neon eval branch (scripts/eval_corpus.py load)
EVAL_DATABASE_URL_API=      # app_api on the eval branch (leak matrix, step 17)
NEON_EVAL_ENDPOINT_ID=      # the eval branch's endpoint; load refuses any other
JWT_ISSUER=             # token issuer URL (terraform output issuer_url): issuer.py mint signs for it, api.local verifies against it
```

## Auth

Every endpoint takes claims only from the FastAPI dependency `get_claims()` (`services/api/auth.py`, DECISIONS 2026-11-21 "Step 12"). On Lambda it reads the claims API Gateway's JWT authorizer already verified (`requestContext.authorizer.jwt.claims`) and doesn't verify again. Anywhere else (`api.local`, tests) it verifies the bearer token itself with PyJWT against `JWT_ISSUER`'s JWKS. Both paths then require `tenant_id` (a UUID) and `role_level` (1 to 3). Tokens come from `scripts/issuer.py mint`. PyJWT is a dev dependency, so nothing that runs on Lambda may import it.

## Build plan: Slice 1 (ingestion)

Work these in order. Each one is a separate session or prompt. Tick them off here as they pass.

- [x] **1. Scaffold.** `uv` project, `ruff` + `pytest` config, `.gitignore`, `.env.example`, folders `services/{api,worker,shared}`, `db/migrations`, `tests/`.
  *Done when:* `uv run pytest` runs (zero tests is fine) and `ruff check` is clean.
- [x] **2. Migration 0001.** Schema, indexes, roles, `app_tenant()` / `app_role_level()`, RLS policies and grants on every tenant table, exactly per SPEC: Data model and RLS.
  *Done when:* `alembic upgrade head` then `alembic downgrade base` both succeed on the Neon dev branch.
- [x] **3. RLS tests.** The 5 tests in SPEC: Proof, "RLS tests", connecting as `app_api` / `app_ingest`.
  *Done when:* `uv run pytest -m db tests/rls` passes, including "no context set returns 0 rows".
- [x] **3b. Close step-2 gaps.** Migrations 0002 and 0003 (column-level INSERT for `app_api` on `documents` and `document_versions`); behaviour tests for every step-2 policy and grant change, each asserting the specific error; "context gone" test pinned to one server session via the direct endpoint.
  *Done when:* `uv run pytest -m db tests/rls` passes.
- [x] **4. Shared DB layer.** asyncpg pool factory and an `rls_transaction(conn, tenant_id, role_level)` context manager (with `statement_timeout`). The `IngestJob` Pydantic model per SPEC: Ingestion.
  *Done when:* unit tests for the model (valid, unknown `schema_version`, bad key) pass, and the RLS tests use the new context manager.
- [x] **5. Worker logic, local.** Plain functions: `claim`, `verify_hash`, `parse`, `chunk`, `embed_batch`, `insert_chunks`, `activate`, `mark_failed`. Entry point `python -m worker.local <pdf> --tenant --doc --version`.
  *Done when:* a sample PDF reaches `indexed` with chunks in the DB.
- [x] **6. Prove the guarantees.** Tests for: run twice = no new work; crash mid-embed then rerun = same chunk count, no duplicates; v2 then v1 = v2 stays active; wrong hash = `failed`.
  *Done when:* all four pass.
- [x] **7. Terraform bootstrap.** `infra/bootstrap`: state bucket, GitHub OIDC provider, deploy role.
  *Done when:* `plan` is clean. Chetan applies it himself.
- [x] **8. Terraform storage + ingest.** S3 bucket, EventBridge rule + input transformer, SQS + DLQ, ECR repo, worker Lambda (image), event source mapping, DLQ alarm, Budget alerts. Thin SQS handler wrapping step 5's functions: permanent errors go straight to the DLQ with a reason, transient errors are raised for SQS to retry (SPEC: Ingestion, "Failure handling"). The worker role needs `sqs:SendMessage` on the DLQ.
  *Done when:* `plan` is clean and matches SPEC queue settings. Chetan applies it.
- [x] **9. API endpoints.** `POST /v1/documents` (register + presigned PUT requiring `x-amz-checksum-sha256`) and `GET /v1/documents/{id}`.
  *Done when:* endpoint tests pass, including the duplicate-upload case, a body carrying another tenant's `tenant_id` (the claims' tenant must be used), and a concurrency test: two simultaneous registrations of new content for the same document both succeed with distinct version numbers (see DECISIONS, "Concurrent version allocation").
- [x] **10. End to end.** Register, upload with `curl`, watch status reach `indexed`; upload a corrupt PDF and watch it reach the DLQ. Split into 10a to 10e (DECISIONS 2026-11-19, "Step 10 is split").
  *Done when:* every Slice 1 box in SPEC: Slices is ticked.
  - [x] **10a. Production database and first deploy.** Neon's `main` branch becomes production (dev tests stay on the `dev` branch): roles, migrations and role passwords that exist only in SSM (`db/bootstrap.py --production`). Then the first deploy in `infra/envs/prod/README.md`.
    *Done when:* the DB suite passes on the `dev` branch, the prod `plan` shows no changes after Chetan's apply, and the alert email is confirmed.
  - [x] **10b. End-to-end run, by hand.** API served locally (reads its DB URL from SSM). Register, upload with `curl`, wrong checksum rejected by S3, a 20-page PDF reaches `indexed` via `GET`, duplicate upload and duplicate message, corrupt PDF reaches the DLQ and the alarm fires. Commands written up as a runbook.
    *Done when:* those Slice 1 boxes are ticked.
  - [x] **10c. CI.** `ci.yml`: lint, unit tests, DB tests on a Neon branch; migrations on production as `app_owner`.
    *Done when:* a CI run passes and production's migrations are applied by CI.
  - [x] **10d. Deploys.** `deploy.yml`: a push to `main` builds and pushes the worker image and runs `terraform apply` through OIDC.
    *Done when:* a push to `main` deploys.
  - [x] **10e. Traces.** OpenTelemetry spans for parse, chunk and embed, sent to a free backend (SPEC: Architecture, Telemetry).
    *Done when:* a trace shows those spans with durations, and every Slice 1 box is ticked.

## Build plan: Slice 2 (query path and isolation)

Same rules as Slice 1. The token issuer comes first because everything after it uses real tokens (DECISIONS 2026-11-21, "Token issuer for Slice 2"). Where a step says "settle first", agree it and record it in DECISIONS before writing code.

- [x] **11. Token issuer.** `scripts/issuer.py create-key` makes the RSA key pair. The private key goes straight to SSM (`/ragdp/issuer/signing_keys/<kid>`), never to disk or Terraform state; the public JWKS is committed. `infra/modules/issuer` serves the discovery document and the JWKS over HTTPS through CloudFront from a private bucket (DECISIONS 2026-11-21, "Step 11"). `scripts/issuer.py mint --tenant <uuid> --role-level N`. A key rotation runbook.
  *Done when:* both documents are reachable over HTTPS, and a minted token verifies with PyJWT against the published JWKS (signature, `iss`, `aud`, `exp`). Chetan applies.
- [x] **12. Real claims in the API.** `get_claims()` verifies RS256 tokens with PyJWT against the issuer's JWKS (fetched once and cached, fetched again for an unknown `kid`). It requires `tenant_id` (a UUID) and `role_level` (1 to 3). The dev stub and its settings are removed. Settle first: whether the API on Lambda verifies the token too, or reads the claims API Gateway already verified. If it trusts API Gateway's claims, move `pyjwt[crypto]` out of the Lambda image's dependencies (local runs and tests still need it) to keep the image lean.
  *Done when:* tests with a throwaway key reject an expired token, a not-yet-valid one, the wrong issuer, the wrong audience, an unknown `kid`, `alg: none` and HS256, and missing or out-of-range claims. The existing endpoint tests pass with minted tokens, and the 10b runbook works locally with a minted token.
- [x] **13. API on Lambda.** `infra/modules/api`: the API Lambda (image, Mangum), the HTTP API and routes, the JWT authorizer (issuer and audience from variables), route throttling (10 requests/s, burst 20) and access logs. `deploy.yml` builds and pushes both images. A minimal JWT-protected route, `GET /v1/whoami`, returns the claims the API received, so the real authorizer and claim forwarding are tested end to end before `/v1/retrieve` exists (record it in DECISIONS and the SPEC endpoints table).
  *Done when:* `GET /v1/whoami` through the deployed API returns the minted token's `tenant_id` and `role_level`, a minted token registers a document, and a missing, expired or wrong-audience token gets a 401 from API Gateway without invoking the Lambda.
- [x] **14. `/v1/retrieve`.** The query embedding (Titan), the hybrid RRF SQL from SPEC under `rls_transaction`, and the lexical-weight rule. If the embedding fails, lexical-only recall with `degraded: ["embedding"]`. Spans for `embed` and `sql_recall`. Reranking moved to step 15 (DECISIONS 2026-11-21, "Step 14").
  *Done when:* DB tests with fixed embeddings show RRF ordering, only live versions, and nothing from another tenant or above the caller's role level. Unit tests cover the lexical-weight rule.
- [x] **15. `/v1/query`.** Rerank (also as an option on `/v1/retrieve`, off for the leak matrix, with a `rerank` span), the abstain gate, the prompt with `<document>` tags, structured JSON from the LLM, citation validation and the SPEC response schema. Spans for `abstain_gate`, `llm_generate` and `citation_check`. Settle first: the primary and secondary LLM, the Cohere key's terms and cost (Open decision #7), and the starting abstain threshold. Timeouts, fallbacks and the cache are Slice 3.
  *Done when:* unit tests with fakes cover each citation rule, the abstain path and malformed LLM output, and one opt-in `paid` test answers a question from a real document.
- [x] **16. Eval corpus and personas.** In `eval/golden/`: an FDA/ICH corpus and golden set, rebuilt because ClinRAG's no longer exist (12 FDA guidances; 150 answerable and 30 unanswerable questions; DECISIONS 2026-11-22, "Step 16"), a small synthetic corpus for a second tenant, canary documents per tenant and role level, the prompt-injection document and the 6 personas. A script loads it all through the real ingest path onto the Neon `eval` branch.
  *Done when:* the corpus is indexed on that branch and the golden set files are committed.
- [x] **17. Leak matrix in CI.** Every golden question as every persona through `/v1/retrieve` with reranking off, plus the extraction questions. The canary check and the structural check; a leak count above 0 fails the build. A sampled `/v1/query` subset runs opt-in. The canary results go in the README. Settle first: CI has no Bedrock access, so the question embeddings are computed once and committed as a fixture, and CI calls no paid API. Only the embeddings are precomputed: the matrix still runs the real SQL against real Postgres + pgvector with RLS enabled, connected as `app_api`.
  *Done when:* CI passes with 0 leaks, and a deliberately broken policy on a branch makes it fail.
- [x] **18. Eval baseline.** `eval.yml` and the metrics in SPEC: Proof, "Quality gate". Results are saved to `eval/results/<date>_<git-sha>.json` (DECISIONS 2026-11-16, "Planned experiment"). Settle first: the judge model for faithfulness and relevance, and its cost per run.
  *Done when:* the first `main` baseline is committed and the ClinRAG comparison is written up.

When step 18 is done, every Slice 2 box in SPEC: Slices is ticked (13 ticks the authorizer box, 14 and 15 the endpoints box, 17 the leak matrix box, 18 the eval box).

## Build plan: Slice 3 (resilience)

Same rules as Slices 1 and 2 (DECISIONS 2026-11-24, "Slice 3 step list"). Step 19 comes first because it closes the gap to SPEC's 98% citation validity, which `eval/gate.json` lowered to 95% for now. Paid runs (probes, eval runs) need Chetan's go-ahead with the expected cost each time.

- [x] **19. Faster backup model.** On 3 of 14 citation retries the backup (Qwen3 235B) timed out at 10 s. Settle first: probe GLM 4.7, Kimi K2.5 and GLM 4.7 Flash on real prompts from the failed questions for latency, output length and whether the quotes pass the citation check (about $0.05); then pick one, or re-split the 20 s between the two models. A new backup model means `prod.tfvars`, the bootstrap eval role (Chetan applies) and a price in `api/llm.py`.
  *Done when:* a full eval (about $1) reaches at least 98% citation validity, it becomes the baseline, and `eval/gate.json` drops the temporary floor.
- [x] **20. Circuit breakers.** Per dependency (query embedding, reranker, primary LLM), as SPEC: Query path says: 5 failures in 30 s opens the breaker, half-open after 30 s, state per Lambda instance. While open, the dependency is skipped and its fallback runs with the same `degraded` flag. A citation retry (`citation_retry`) is not a failure. A span attribute shows the breaker state.
  *Done when:* unit tests with faulty fakes show closed to open to half-open to closed, that the fallback runs without calling the dependency while open, and that a citation retry never trips the primary's breaker.
- [x] **21. `DELETE /v1/documents/{id}` and the delete job.** SPEC: Ingestion, "Deletes": `deleted_at` plus an epoch bump in one transaction (the document is hidden at once), then a `delete` job that clears `active_version` and removes chunks, versions and S3 objects. Settle first: what a delete does to a version still being ingested.
  *Done when:* DB tests show a deleted document never appears in `/v1/retrieve` or `/v1/query`, the purge job is idempotent (run twice, crash halfway), another tenant's or a higher role's document can't be deleted, and the endpoint tests pass.
- [x] **22. Query cache with epoch invalidation.** SPEC: Query path, "Cache": key = SHA-256 of tenant, role level, normalized query, tenant epoch and prompt version; the unlogged `query_cache` table; 24-hour TTL; only validated, non-degraded answers are cached. A cache hit is a span attribute and a `cached` field in the response.
  *Done when:* tests cover a hit, a miss, an epoch bump (activation or delete) invalidating, a role level never reading another level's entry (RLS), a degraded answer never cached, and the delete-through-cache test from SPEC.
- [x] **23. Chaos table.** Every row of SPEC: Proof, "Chaos tests": queue and worker rows on the deployed stack with a dedicated test tenant, dependency rows in CI with faulty fakes, including the DB statement timeout giving 503 with `Retry-After`.
  *Done when:* every row passes, the results are written up (the Slice 3 post), and every Slice 3 box in SPEC: Slices is ticked.

Not scheduled (decide when they come up): footnote-aware PDF parsing (DECISIONS 2026-11-24, finding; needs a new chunker version and a corpus re-ingest), `POST /v1/feedback` and `GET /healthz`, and reindex (blocked on Open decision #8).

## Build plan: Slice 4 (scale evidence)

Same rules as before (DECISIONS 2026-11-25, "Slice 4 step list"). SLO targets come from the load test, so the dashboard and alarms follow it. Paid runs and anything that changes AWS need Chetan's go-ahead in that session, with the expected cost.

- [x] **24. Load-test prerequisites.** Chetan requests a higher Lambda "Concurrent executions" quota in Service Quotas (the account limit is 10). A `loadtest` tenant in production gets the 12 FDA guidances through the real ingest path (Titan, about $0.02). k6 is installed (`brew install k6`). The stage throttle becomes a Terraform variable, so it can be raised for the load window only (25 requests/s, burst 50) and put back.
  *Done when:* the quota is raised, the corpus is `indexed`, and a 10-request k6 smoke run against the deployed `/v1/retrieve` returns 200s.
- [x] **25. Metrics for the SLOs.** CloudWatch EMF from both Lambdas. The API: latency by route, status class, `degraded` and cache hit. The worker: seconds from upload to `indexed` (ingestion freshness). Keep it to about 8 custom metrics (about $2 a month).
  *Done when:* unit tests check the emitted EMF shape, and after a deploy the metrics show up in CloudWatch.
- [x] **26. k6 load tests.** `load/retrieve_ramp.js` and `load/query_mix.js` exactly as SPEC: Proof, "Load test (k6)". Run from the laptop, with the throttle raised; plus one 30 s run at 20 requests/s against the real throttle, showing the 429s. One run from a cold Neon compute and one warm. Results in `load/results/`: p50/p95/p99, error rate, peak Lambda concurrency, cache hit rate, cost per 1,000 queries, with retrieval and end-to-end separate. About $0.80.
  *Done when:* both runs are committed, the throttle is back to 10/20 with `plan` clean, and SPEC's SLO targets are confirmed or revised in DECISIONS.
- [x] **27. SLO dashboard and alarms.** Terraform: a CloudWatch dashboard (p95 per route, availability, freshness, DLQ depth, concurrency, throttles) and alarms on the confirmed targets to the existing SNS topic. Chetan applies.
  *Done when:* `plan` is clean after the apply, and a deliberately breached threshold fires an alarm email.
- [x] **28. Scale probe.** On a throwaway Neon branch, recall SQL latency at 10k, 25k and 50k chunks with synthetic vectors (Neon's free plan caps storage at 0.5 GB), exact scan against HNSW with iterative scan, under RLS as `app_api`. Free: no Titan.
  *Done when:* the numbers are committed and show where exact scan crosses the `/v1/retrieve` p95 target.
- [x] **29. "At 100x" note and README.** `docs/at-100x.md`, one page: for each item in SPEC's list, what breaks first, the signal that shows it, and the change, with steps 26 and 28's numbers. The README leads with an architecture diagram (Mermaid), the measured numbers and a one-command setup (`scripts/setup.sh`: a fresh clone to passing unit tests), and its eval table is brought up to date.
  *Done when:* every Slice 4 box in SPEC: Slices is ticked.

<!-- BEGIN AWS Agent Toolkit rules -->

> **Project override, read first.** This block is AWS's generic guidance for new-experience projects. Where it conflicts with anything above it in this file (especially "Hard rules" and "How we work"), the rules above win. In particular: nothing that creates, changes or deletes AWS resources runs without Chetan's explicit confirmation in that session, whether through Terraform, the AWS CLI or the `aws-mcp` server. The help level is HIGH; LOW and MEDIUM do not apply in this repo. "You CAN update this rule file" covers only the text inside this block. This project's Region is `us-east-2` (see DECISIONS).
>
> **Account:** since 2026-11-19 this project runs in the standard AWS account `905418224080` (`ragdp` profile, `aws login` as IAM user), not a new-experience project (see DECISIONS, "AWS account is 905418224080"). So the new-experience constraints below do not apply to it: the single assigned Region, Free/Paid plan service lists, spend limits, and "project" terminology. `us-east-2` is still the Region by choice. The help-level rules still apply. Before any AWS work, check that `aws sts get-caller-identity --profile ragdp` shows `905418224080`, and never deploy into the new-experience organization's accounts (`056645029578`, `416340982310`, `654740195715`).

# AWS Guidance for the new AWS experience

This user has signed up for the new AWS experience. This experience lets you sign into AWS using a social provider and requires the following additional context.

Where this guidance conflicts with the project's own instructions, the project's instructions take precedence.

## Context

### Terminology:

- Say "project" instead of "account" — a project contains an AWS account and settings for sharing with other collaborators
- Say "team member" instead of "IAM user" — users are invited by email, not created or federated in IAM
- Say "AWS Settings" when referring to management tasks at [settings.aws.com](https://settings.aws.com/) (project management, billing, team members, spend limits). Users view their actual AWS resources in the AWS Management Console.
- Say "selected Region" when referring to the user's Region — not "home Region"
- The user has a managed IAM experience. This includes a managed service control policies (SCP) and resource control policies (RCP) that govern the use of AWS. They will still need to use IAM to create policies to let services work with each other. If there are questions about the SCPs or RCPs, go to the documentation at https://docs.aws.amazon.com/accounts/latest/reference/scps-and-rcps-for-projects.html

### Constraints:

- All projects share a single AWS Region determined by the user's contact address. Resources cannot be created in other Regions
- When developing:
  - MUST create all Regional resources in the project's assigned Region
  - You CAN create AWS WAF and Cloudwatch Logs resources in us-east-1 when there are global resources (like a global WAF instance) that require a connection to dependencies in us-east-1. You should not use these for any other reason, because resources in the selected Region will provide lower cost (due to no cross-Region traffic), increased availability (due to no cross-Region traffic), and easier manageability (due to not needing to look in another Region). When you need to do an inventory of resources, you need to look in both the selected Region and us-east-1 for Cloudwatch Logs or WAF resources.
  - MUST NOT attempt to create Lambda, API Gateway, or other Regional resources in any other Region
  - MUST direct users to confirm their Region in AWS Settings > View all projects > Overview > Additional Info > Region. If the user cannot confirm their Region, check in ~/.aws/config
  - MUST NOT use Lambda@Edge — excluded from both Lambda and CloudFront
  - MUST NOT use CloudFormation StackSets — no multi-account or multi-Region deployments
  - MUST NOT attempt cross-Region actions — no cross-Region replication for DynamoDB/S3/RDS, no multi-Region KMS keys
  - MUST NOT use Route 53 cross-Region routing — geolocation, latency-based, and failover routing policies are not available
  - CloudFront is a global service and its actions ARE allowed in `us-east-1`. A user can create a CloudFront distribution pointing to their project-region Lambda function URL or API Gateway. However, Lambda and API Gateway themselves MUST NOT be created in `us-east-1` — they must be in the project Region.
  - Reduced availability in `eu-north-1` specifically: Amazon Rekognition, Amazon Textract, Amazon Personalize, AWS App Runner are not available in that Region.
- IAM permissions for human access are managed by AWS. Don't assign roles to team members unless absolutely necessary
- The user may have a spend limit if they are on the paid plan. The limit that pauses their project if it's exceeded. If resources suddenly become inaccessible, ask if they have a spend limit configured. Only project owners can modify a spend limit.
- When developing:
  - MUST ask about spend limit status if the user reports sudden "Access Denied" errors on operations that previously worked
  - MUST direct users to check spend status in AWS Settings > Billing
  - MUST check if a user has upgraded their account to the paid plan
  - MUST ask the user if they want to clean up the successfully created resources or keep them to reduce cost
- The user sets up billing, creates spend limits, and retrieves and pays invoices in AWS Settings. The user creates budgets and optimizes their costs in the AWS Billing and Cost Management console
- Not all AWS services are available. If a service isn't working, do the following:
  1. Run the command `aws freetier get-account-plan-state`
  2. If accountPlanType": "FREE", check the [Free Tier supported services list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#supported-services-free-tier) next,
  3. If accountPlanType": "PAID", check the [Paid Tier supported services list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#supported-services-paid-plan).
  4. If neither list shows the service, check the [Not supported for this experience list](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html#unsupported-services). The user will need to activate advanced features to access this service.
- Users can activate advanced AWS services and capabilities for their account.
- For any AWS task or question — building, configuring, migrating, debugging, or operating a service, writing SDK code, authoring CDK/CloudFormation, or answering how a service works — first call `aws___search_documentation` with topic `agent_skills` and load the matching skill with `aws___retrieve_skill`. Do this even when you believe you know the answer: skills carry current service behavior that your training may not. Prefer the skill's guidance over general knowledge. Skip it only for work that does not involve AWS.

### Help level

**Saved help_level: HIGH** (chosen by Chetan, 2026-11-17).

- help_level (required): LOW, MEDIUM, or HIGH. While a user is building, you MUST ask the user: "How much guidance would you like from me? Low (I only flag security risks), medium (I ask a couple of clarifying questions if something seems off), or high (I explain what I'm doing, suggest alternatives, and flag best practices)."

You CAN update this rule file to save a user's help_level.

Constraints for each level:

**LOW:**

- MUST follow all constraints in this context file
- MUST execute the user’s request without modification
- MUST NOT ask clarifying questions unless the action would create a security vulnerability
- MUST NOT suggest alternatives or improvements

**MEDIUM:**

- MUST execute the user's request
- MAY ask up to two clarifying questions per task if the request has an ambiguity or a potential issue
- MUST NOT repeat a question or suggestion the user has already dismissed
- MUST NOT explain trade-offs or alternatives unless the user asks

**HIGH:**

- MUST explain what each step does and why before executing it
- MUST suggest alternatives when a better approach exists
- MUST flag best practices and explain trade-offs
- MUST still execute the user's choice if they disagree with a suggestion

<!-- END AWS Agent Toolkit rules -->
