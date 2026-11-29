# SLO dashboard and alarms (step 27)

The design, and why each threshold has the value it has: DECISIONS 2026-11-29, "Step 27".
The metrics behind them: `docs/runbooks/metrics.md`.

## What exists

Dashboard `ragdp-slo` (`terraform -chdir=infra/envs/prod output -raw slo_dashboard_url`):

| Row | Widgets |
| --- | --- |
| Latency | `/v1/retrieve` p50/p95/p99 with the 400 ms line; `/v1/query` the same with 8 s; API cold starts (Logs Insights, `REPORT` lines) |
| Availability | 5xx rate (API Gateway and EMF `Fault` per route) with the budget and alarm lines; requests, 4xx, 5xx; 429s per minute (access log) |
| Ingestion | freshness p50/p95/max with the 120 s line; DLQ depth; worker invocations and errors |
| Capacity and quality | Lambda concurrency and throttles; `/v1/query` cache hits and degraded answers; alarm status |

Alarms, all to SNS topic `ragdp-alerts` on ALARM and on OK:

| Alarm | Fires when |
| --- | --- |
| `ragdp-api-availability-burn` | API Gateway 5xx / Count > 7.2% in 2 of 3 five-minute periods with at least 10 requests; in a quieter period, 3 or more 5xx |
| `ragdp-retrieve-p95` | EMF `Latency{retrieve}` p95 > 400 ms for 3 five-minute periods in a row, each with at least 20 requests |
| `ragdp-query-p95` | EMF `Latency{query}` p95 > 8,000 ms, the same |
| `ragdp-ingest-freshness-p95` | EMF `IngestFreshness` p95 > 120 s in a 15-minute period |
| `ragdp-worker-errors` | worker Lambda `Errors` >= 1 in 2 of 4 fifteen-minute periods |
| `ragdp-ingest-dlq-not-empty` | any message in the DLQ (Slice 1) |

Missing data is "not breaching" everywhere: an idle hour breaks no SLO.

## Applying

The deploy role needs permission for dashboards first (`infra/bootstrap`, statement
`Dashboards`). Apply bootstrap, then prod. A push to `main` before the bootstrap apply would
fail the deploy on `PutDashboard`.

```bash
cd ~/dev/rag-v2
aws sts get-caller-identity --profile ragdp --query Account --output text   # 905418224080
export AWS_PROFILE=ragdp   # and TF_VAR_alert_email
terraform -chdir=infra/bootstrap apply
TAG=$(aws lambda get-function --function-name ragdp-api --query Code.ImageUri --output text | cut -d: -f2)
terraform -chdir=infra/envs/prod apply -var-file=prod.tfvars -var worker_image_tag=$TAG -var api_image_tag=$TAG
terraform -chdir=infra/envs/prod plan  -var-file=prod.tfvars -var worker_image_tag=$TAG -var api_image_tag=$TAG   # No changes
```

## Proving an alarm fires

One data point of 600 s in `ragdp / IngestFreshness` breaks the 120 s threshold. That runs the
alarm's own evaluation and its SNS action without changing code or infrastructure. The 15-minute
period then passes with no data, and the alarm returns to OK.

```bash
aws sts get-caller-identity --profile ragdp --query Account --output text   # 905418224080
export AWS_PROFILE=ragdp AWS_REGION=us-east-2
aws cloudwatch put-metric-data --namespace ragdp --metric-name IngestFreshness \
  --unit Seconds --value 600
# a few minutes later
aws cloudwatch describe-alarms --alarm-names ragdp-ingest-freshness-p95 \
  --query 'MetricAlarms[0].[StateValue, StateReason]' --output text
aws cloudwatch describe-alarm-history --alarm-name ragdp-ingest-freshness-p95 \
  --history-item-type Action --max-records 5 --query 'AlarmHistoryItems[].[Timestamp, HistorySummary]' --output text
```

Expected: `ALARM` within about a minute, an email titled `ALARM: "ragdp-ingest-freshness-p95"`,
and an `OK` email about **45 minutes** later, not 15. When data stops, CloudWatch looks back over
an "evaluation range" longer than the alarm's one period, and a real breaching point inside it
outranks `notBreaching` (AWS: "Configuring how CloudWatch alarms treat missing data"). Measured
below: the point counted for its own 15-minute period and two more. The fake point stays in the
metric's history: note its time when reading freshness later.

## Results

**2026-11-29**, account 905418224080, us-east-2, images `3abebaa`:

- Bootstrap apply: 1 changed (the deploy role's `Dashboards` statement). Prod apply: 6 added
  (5 alarms, the dashboard). `plan` afterwards: no changes in either stack.
- `get-dashboard` returns all 12 widgets. The two Logs Insights queries, run over the previous
  3 days, matched step 26: 31 cold starts in the 03:30 UTC bin (the cold ramp's peak
  concurrency), and 246 + 24 = 270 429s (`throttle_check`).
- **Breach test:** one `IngestFreshness` point of 600 s sent at **17:51:09 UTC** (CloudWatch put
  it in the 17:37 to 17:52 period).

  | Time (UTC) | Event |
  | --- | --- |
  | 17:50:20 | alarm created, `INSUFFICIENT_DATA` |
  | 17:51:09 | `put-metric-data`, 600 s |
  | 17:52:01 | `INSUFFICIENT_DATA` to `ALARM` ("1 datapoint [600.0] was greater than the threshold (120.0)"); SNS action succeeded |
  | 18:37:01 | `ALARM` to `OK` ("no datapoints were received for 1 period and 1 missing datapoint was treated as [NonBreaching]"); SNS action succeeded |

  The ALARM email arrived (confirmed by Chetan). The OK email wasn't checked; CloudWatch
  records its SNS action as successful.
