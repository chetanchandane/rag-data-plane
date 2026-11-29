# Load test (steps 24 and 26)

Step 24 gets everything ready: the Lambda quota, a `loadtest` tenant in production with the
12 FDA guidances, k6, and the stage throttle as a Terraform variable. Step 26 adds the real
runs (`retrieve_ramp`, `query_mix`) to this file.

Latencies measured here are client-side, from the laptop: they include the internet hop to
us-east-2 (DECISIONS 2026-11-25, "Slice 4 step list").

## 0. Setup

```bash
cd ~/dev/rag-v2
aws sts get-caller-identity --profile ragdp --query Account --output text   # 905418224080
export PYTHONPATH=services AWS_PROFILE=ragdp AWS_REGION=us-east-2
export API_URL=$(terraform -chdir=infra/envs/prod output -raw api_url)
```

## 1. Prerequisites

- **Lambda concurrency quota.** The account started at 10 concurrent executions, which the
  load test would hit (the ramp, `query_mix` and the worker's 2). Requested through Service
  Quotas (Lambda, "Concurrent executions", us-east-2). Check it:

  ```bash
  aws service-quotas get-service-quota --service-code lambda --quota-code L-B99A9384 \
    --query Quota.Value
  ```

- **k6:** `brew install k6`.

- **Stage throttle.** `api_throttle_rate_limit` and `api_throttle_burst_limit` in
  `infra/envs/prod` default to 10 and 20. `deploy.yml` passes neither, so every push to
  `main` puts them back. For the load window only (step 26), raise them from the laptop with
  the image tag that's deployed, then put them back:

  ```bash
  TAG=$(aws lambda get-function --function-name ragdp-api --query Code.ImageUri --output text | cut -d: -f2)
  cd infra/envs/prod   # TF_VAR_alert_email must be set
  terraform apply -var-file=prod.tfvars -var worker_image_tag=$TAG -var api_image_tag=$TAG \
    -var api_throttle_rate_limit=25 -var api_throttle_burst_limit=50
  # ... runs ...
  terraform apply -var-file=prod.tfvars -var worker_image_tag=$TAG -var api_image_tag=$TAG
  terraform plan  -var-file=prod.tfvars -var worker_image_tag=$TAG -var api_image_tag=$TAG   # No changes
  ```

  The raised plan changes one resource in place, `module.api.aws_apigatewayv2_stage.default`
  (checked 2026-11-25).

## 2. The load-test tenant's corpus

Tenant `c98bf2d7-f2a9-407c-9bbb-6498b96b3767` (`LOADTEST_TENANT` in `scripts/loadtest.py`),
every document at level 1. The same 12 guidances as the eval (`eval/golden/corpus.json`),
through the deployed API, S3 and worker. About $0.02 of Titan. Rerunning only reports.

```bash
uv run python scripts/eval_corpus.py fetch     # the PDFs, hash-checked (skips present files)
uv run python scripts/loadtest.py ingest --api-url "$API_URL" > /tmp/loadtest-ingest.json
```

Expected: exit 0, every document `indexed`. Each row's `seen_at_s.indexed` is seconds from
the upload to `indexed`, queueing included (the worker takes 2 at a time), except rows marked
`uploaded_earlier` (uploaded by an earlier run: counted from this run's start).

A `failed` document stays failed on a rerun (same bytes, same version), and a deleted
document's external id can't be registered again. Check its `last_error`, fix the cause, then
change `LOADTEST_TENANT` and ingest again.

## 3. Smoke run

```bash
export TOKEN=$(uv run python scripts/loadtest.py token)   # level 1, retrieve + query, 15 min
k6 run -e API_URL="$API_URL" load/smoke.js
```

Expected: 10 requests, every check passes (200, chunks returned, not degraded), exit 0.

## 4. Load runs (step 26)

Three k6 scripts, sharing `load/lib.js`. Each writes its k6 summary to
`load/results/<run>.json`, and `scripts/loadtest.py report` adds what k6 can't see. The design
is in DECISIONS 2026-11-28, "Step 26".

| Script | Load | Requests | Spends |
| --- | --- | --- | --- |
| `retrieve_ramp.js` | `/v1/retrieve`, 5 to 20 requests/s over 5 min, reranking off | 3,700 (capped) | Titan only |
| `query_mix.js` | `/v1/query`, 2 requests/s, 7 in 10 repeat one of 10 hot questions | 500 | Titan, Cohere, LLM on misses |
| `throttle_check.js` | `/v1/retrieve`, 20 requests/s for 30 s, real throttle | 600 | Titan on the ~320 let through |

`query_mix` aborts if the LLM cost reaches $0.50 or uncached requests reach 200.

**Cold or warm.** Neon's free compute suspends after 5 idle minutes. Before a cold run, check
the production endpoint is `idle` (the project id is a GitHub variable, the key is in `.env`):

```bash
NEON_API_KEY=$(grep '^NEON_API_KEY=' .env | cut -d= -f2-); PROJECT=$(gh variable get NEON_PROJECT_ID)
neon() { curl -s -H "Authorization: Bearer $NEON_API_KEY" "https://console.neon.tech/api/v2$1"; }
MAIN=$(neon /projects/$PROJECT/branches | jq -r '.branches[] | select(.default) | .id')
neon /projects/$PROJECT/endpoints | jq -r --arg b $MAIN '.endpoints[] | select(.branch_id==$b) | .current_state'
```

**The window,** in this order (`TF_VAR_alert_email` set, `TAG` as in section 1):

1. Raise the throttle to 25/50 (section 1).
2. One run each, at least 90 s apart so their CloudWatch minutes don't overlap, and a fresh
   token before each (15 minutes):

   ```bash
   SHA=$(echo $TAG | cut -c1-7) DAY=$(date +%F)
   for r in "retrieve_ramp cold" "retrieve_ramp warm" "query_mix warm"; do
     set -- ${=r}   # zsh: split into scenario, neon
     export TOKEN=$(uv run python scripts/loadtest.py token)
     k6 run -e API_URL="$API_URL" -e RUN=${DAY}_${SHA}_$1_$2 -e GIT_SHA=$SHA -e NEON=$2 load/$1.js
     sleep 90
   done
   ```

3. Put the throttle back to 10/20 and check `plan` says no changes (section 1).
4. Against the real throttle: `-e RUN=${DAY}_${SHA}_throttle_check_warm ... load/throttle_check.js`.
5. Five minutes or more after the last run (API Gateway's metrics lag; DECISIONS 2026-11-28),
   for each results file:

   ```bash
   uv run python scripts/loadtest.py report load/results/<run>.json --api-url "$API_URL"
   ```

k6 exits non-zero when a threshold (SPEC's SLO targets) fails. The summary is written either
way, and a cold run is expected to break the warm retrieve target.

## Results

### 2026-11-28, image `10eeb06` (step 26)

Account 905418224080, us-east-2, from 03:31 to 03:51 UTC on 2026-11-29. Files:
`load/results/2026-11-28_10eeb06_*.json`. The analysis, the SLO check and the cold-start
finding are in DECISIONS 2026-11-28, "Step 26".

- **Throttle:** raised to 25/50 (one in-place update), then put back; `plan` with the deployed
  tag: no changes, and the stage shows 10/20.
- **`retrieve_ramp`, cold** (Neon `idle` at the start): 3,700 requests, 12 × 503 in the first
  seconds (statement timeout on the newly woken compute), every k6 threshold passed. p50 206 ms,
  p95 328 ms, p99 2,056 ms, max 8,989 ms. 31 Lambda containers, all started at the beginning
  (max init 1.36 s).
- **`retrieve_ramp`, warm:** 3,700 of 3,700 returned 200, none degraded. p50 191 ms, p95
  261 ms, p99 384 ms, max 2,273 ms. Peak concurrency 5, no cold starts. In the Lambda (EMF):
  p50 75 ms, p95 97 ms.
- **`query_mix`, warm:** 500 of 500 returned 200. Cache hits 67.8%. Uncached (161): p50
  2.03 s, p95 4.92 s, p99 15.7 s, 30 abstained, 8 degraded (all `citation_retry`). Cached
  (339): p50 95 ms, p95 164 ms. LLM $0.324, under the $0.50 guard. Peak concurrency 6.
- **`throttle_check`, real 10/20:** 600 sent, 330 × 200 and 270 × 429 (access log and k6
  agree). The Lambda ran 330 times: a throttled request never reaches it.
- **Spend:** about $0.69 (LLM $0.32, Cohere about $0.32 at the assumed price, the rest under
  $0.05).

### 2026-11-25, image `e1ccc26` (step 24)

- **Quota:** 1000 requested 2026-11-25 (case `179563756600605`), approved the same day:
  Service Quotas and `aws lambda get-account-settings` both show 1000 concurrent executions
  (1000 unreserved). It was still 10 during the runs below, which needed only a few.
- **Throttle variables:** `plan` with the deployed tag: no changes. With `-var 25/50`: one
  in-place update, `module.api.aws_apigatewayv2_stage.default` (20 -> 50, 10 -> 25). Not
  applied.
- **Ingest:** 12 of 12 `indexed`, 447 chunks, 0 transient errors. Every document was seen
  `indexed` within 54 s of its own upload (the 12 were uploaded back to back; worker
  concurrency 2). These are upper bounds after the first document: `watch` checks one
  document at a time, so most were already `indexed` when first looked at. Step 25's
  freshness metric measures this properly.

  | Document | Pages | Chunks |
  | --- | --- | --- |
  | fda-ich-e6r3 | 86 | 82 |
  | fda-informed-consent-2023 | 66 | 67 |
  | fda-ich-e3 | 55 | 40 |
  | fda-ich-e9 | 46 | 48 |
  | fda-ich-e8r1 | 31 | 42 |
  | fda-ich-e10 | 37 | 35 |
  | fda-electronic-systems-qa-2024 | 28 | 29 |
  | fda-ich-e17 | 24 | 28 |
  | fda-ich-e9r1 | 23 | 27 |
  | fda-rbm-2013 | 22 | 26 |
  | fda-rbm-qa-2023 | 13 | 13 |
  | fda-ich-e2a | 17 | 10 |

- **Smoke run:** 10 of 10 requests 200, 30 of 30 checks, exit 0. Warm (the ingest's polling
  had just used the API): p50 192 ms, p95 281 ms, max 331 ms, client-side. Ten requests are a
  wiring check, not a measurement; step 26 has the numbers.
