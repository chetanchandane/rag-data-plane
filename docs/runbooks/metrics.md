# SLO metrics (step 25)

Both Lambdas print one CloudWatch EMF line per request or indexed document, and CloudWatch
Logs turns those lines into 8 custom metrics in namespace `ragdp`. The design, and why there
are 8, is in DECISIONS 2026-11-25, "Step 25".

| Metric | Dimensions | Unit | Stat to read |
| --- | --- | --- | --- |
| `Latency` | `Route` = retrieve, query | Milliseconds | p50, p95, p99 (2xx; query: not cached) |
| `Fault` | `Route` = retrieve, query, other | None (0/1) | Average = error rate, SampleCount = requests |
| `Degraded` | `Route` = query | None (0/1) | Average (not cached) |
| `CacheHit` | `Route` = query | None (0/1) | Average (every 2xx) |
| `IngestFreshness` | none | Seconds | p95 (documents up to 20 pages) |

## Check after a deploy

Generate one of each, then list them. New metrics can take several minutes to show up in
`list-metrics`.

```bash
cd ~/dev/rag-v2
aws sts get-caller-identity --profile ragdp --query Account --output text   # 905418224080
export PYTHONPATH=services AWS_PROFILE=ragdp AWS_REGION=us-east-2
export API_URL=$(terraform -chdir=infra/envs/prod output -raw api_url)
export TOKEN=$(uv run python scripts/loadtest.py token)

# Latency and Fault for retrieve (10 requests, Titan only)
k6 run -e API_URL="$API_URL" load/smoke.js

# Latency, Fault, Degraded and CacheHit for query: the same question twice, a miss then a
# hit (one Titan embedding, one Cohere rerank, one Nova 2 Lite answer: under $0.01)
for i in 1 2; do
  curl -s "$API_URL/v1/query" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
    -d '{"query": "What should a clinical trial monitoring plan include?"}' | jq '{cached, degraded, abstained}'
done

# IngestFreshness: a 1-page synthetic PDF in a throwaway tenant, then delete it
export CHAOS_API_URL=$API_URL CHAOS_TENANT=$(uuidgen | tr A-Z a-z)
uv run python scripts/chaos.py pdf /tmp/fresh-1.pdf --pages 1
uv run python scripts/chaos.py ingest /tmp/fresh-1.pdf --external-id freshness-check   # note doc_id
uv run python scripts/chaos.py delete --doc <doc_id>

# The metrics, and one statistic each
aws cloudwatch list-metrics --namespace ragdp \
  --query 'Metrics[].[MetricName, join(`,`, Dimensions[].Value)]' --output text | sort
aws cloudwatch get-metric-statistics --namespace ragdp --metric-name Latency \
  --dimensions Name=Route,Value=retrieve --statistics SampleCount --extended-statistics p95 \
  --start-time $(date -u -v-1H +%FT%TZ) --end-time $(date -u +%FT%TZ) --period 3600
```

Expected: exactly 8 metrics in `list-metrics`. The second query prints `"cached": true`.

`chaos.py ingest` prints the doc id on stderr, so don't pipe its output through `tail`. If the
id is lost, registering the same bytes again returns it with `"duplicate": true` and no upload.
Logs Insights can lag a few minutes behind a new log stream: a query run straight after the
smoke run missed all 10 retrieve lines, and the same query a few minutes later found them.

## Logs Insights

The lines are also queryable, including the properties that aren't metrics. Log groups
`/aws/lambda/ragdp-api` and `/aws/lambda/ragdp-worker`:

```
# /v1/retrieve requests that fell back to lexical-only recall
fields @timestamp, status, latency_ms, degraded
| filter Route = "retrieve" and ispresent(degraded) and degraded.0 = "embedding"

# Freshness for every indexed document, large ones too (the metric has <= 20 pages only)
fields @timestamp, @message
| filter @message like /indexed .* s after upload/
```

## Results

**2026-11-26, image `10eeb06`** (the first deploy with metrics, so the first request was a cold
start). Account 905418224080, us-east-2.

- Smoke run: 10 of 10 returned 200 with chunks and not degraded. k6 measured p50 262 ms, p95
  5.13 s and a 9.05 s maximum (the cold start).
- Query twice: `{"cached": false, "degraded": [], "abstained": false}`, then `"cached": true`,
  with 8 citations both times.
- Freshness ingest: a 1-page PDF in a throwaway tenant reached `indexed` 4.6 s after upload
  (client view). The document was then deleted (202).
- `list-metrics`: exactly 8 metrics: `CacheHit/query`, `Degraded/query`, `Fault/other`,
  `Fault/query`, `Fault/retrieve`, `IngestFreshness`, `Latency/query`, `Latency/retrieve`.

| Metric | SampleCount | Value | Matches |
| --- | --- | --- | --- |
| `Latency{retrieve}` | 10 | p50 137 ms, p95 1,460 ms, max 1,523 ms | the 10 smoke requests |
| `Latency{query}` | 1 | 2,965 ms | the miss only; the hit is left out |
| `Fault{retrieve}` | 10 | Average 0 | no 5xx |
| `Fault{query}` | 2 | Average 0 | both queries |
| `Fault{other}` | 8 | Average 0 | 2 registers, 5 status polls, 1 delete (Logs Insights) |
| `CacheHit{query}` | 2 | Average 0.5 | one miss, one hit |
| `Degraded{query}` | 1 | Average 0 | the miss only |
| `IngestFreshness` | 1 | 4.53 s | the client's 4.6 s |

Logs Insights over the same window returned the same counts per `Route`, `status` and
`route_template` (`/v1/documents/{doc_id}`, with no ids).

The metric's 1,523 ms maximum against k6's 9.05 s is the blind spot recorded in DECISIONS: a
cold start's `open_resources` runs before the middleware starts its timer. Step 26 reports
client-side latency from k6.
