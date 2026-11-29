# SLO alarms (step 27; SPEC: Proof, "SLO targets"; DECISIONS 2026-11-29, "Step 27").
#
# Every alarm emails on ALARM and on OK, like the DLQ alarm. Missing data is "notBreaching"
# everywhere: the API is idle most of the day, and an idle period breaks no SLO.

locals {
  # SPEC's targets. The latency ones are compared with in-Lambda EMF numbers (step 25), which
  # leave out the client's internet hop that the targets include. So a breach here means the
  # SLO is broken for certain; a breach caused only by the network is missed.
  retrieve_p95_ms = 400
  query_p95_ms    = 8000
  freshness_p95_s = 120

  # Availability 99.5% a month: the error budget is 0.5% of requests. A 14.4x burn rate
  # (0.5% x 14.4 = 7.2% of requests failing) would spend the month's budget in about two
  # days (30 / 14.4), which is worth an email. Written out, not computed: 14.4 isn't exact in
  # floating point.
  burn_rate_error_pct = 7.2

  # Below this many requests in 5 minutes the error rate isn't counted: 1 failure out of 1
  # request would read as 100%. In a quieter period, this many 5xx count as a breach
  # instead: at least 30% of requests failing is an outage, not noise.
  availability_min_requests = 10
  availability_min_errors   = 3

  # A p95 means 1 request in 20. With fewer samples in a period it is just the slowest
  # request, so the latency alarms skip such periods.
  latency_min_samples = 20

  alarm_topic = [aws_sns_topic.alerts.arn]
}

# Stage-wide 5xx rate from API Gateway, not from EMF: API Gateway also counts what the Lambda
# can't report itself (a crash, a timeout, a failed cold start; DECISIONS 2026-11-25, "Step
# 25"). Count includes 4xx such as 401 and 429: a rejected request is not an outage.
resource "aws_cloudwatch_metric_alarm" "api_availability" {
  alarm_name        = "${var.name_prefix}-api-availability-burn"
  alarm_description = "API 5xx rate above ${local.burn_rate_error_pct}% (14.4x burn of the 99.5% monthly budget), or ${local.availability_min_errors}+ 5xx in a period under ${local.availability_min_requests} requests, in 2 of 3 five-minute periods. Dashboard ${var.name_prefix}-slo; API Lambda logs."

  comparison_operator = "GreaterThanThreshold"
  threshold           = local.burn_rate_error_pct
  evaluation_periods  = 3
  datapoints_to_alarm = 2 # one bad 5 minutes (step 26's cold-Neon burst) doesn't alert
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_topic
  ok_actions          = local.alarm_topic

  metric_query {
    id          = "error_pct"
    label       = "5xx % (under ${local.availability_min_requests} requests: 100 if ${local.availability_min_errors}+ 5xx, else 0)"
    expression  = "IF(requests >= ${local.availability_min_requests}, 100 * FILL(errors, 0) / requests, IF(FILL(errors, 0) >= ${local.availability_min_errors}, 100, 0))"
    return_data = true
  }

  metric_query {
    id = "requests"
    metric {
      namespace   = "AWS/ApiGateway"
      metric_name = "Count"
      dimensions  = { ApiId = var.api_id, Stage = var.api_stage }
      period      = 300
      stat        = "Sum"
    }
  }

  metric_query {
    id = "errors"
    metric {
      namespace   = "AWS/ApiGateway"
      metric_name = "5xx"
      dimensions  = { ApiId = var.api_id, Stage = var.api_stage }
      period      = 300
      stat        = "Sum"
    }
  }
}

# p95 latency per SLO route (EMF Latency: 2xx only; for query, uncached answers only). Three
# breaching 5-minute periods in a row, and only periods with at least 20 samples count, so
# neither one slow request nor a trickle of them (each paying a Neon wake-up) alerts.
resource "aws_cloudwatch_metric_alarm" "latency_p95" {
  for_each = {
    retrieve = local.retrieve_p95_ms
    query    = local.query_p95_ms
  }

  alarm_name        = "${var.name_prefix}-${each.key}-p95"
  alarm_description = "/v1/${each.key} p95 above ${each.value} ms (in the Lambda) for 15 minutes, periods with ${local.latency_min_samples}+ requests. Dashboard ${var.name_prefix}-slo."

  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_topic
  ok_actions          = local.alarm_topic

  metric_query {
    id          = "gated_p95"
    label       = "p95 ms (0 under ${local.latency_min_samples} samples)"
    expression  = "IF(samples >= ${local.latency_min_samples}, lat_p95, 0)"
    return_data = true
  }

  metric_query {
    id = "lat_p95"
    metric {
      namespace   = "ragdp"
      metric_name = "Latency"
      dimensions  = { Route = each.key }
      period      = 300
      stat        = "p95"
    }
  }

  metric_query {
    id = "samples"
    metric {
      namespace   = "ragdp"
      metric_name = "Latency"
      dimensions  = { Route = each.key }
      period      = 300
      stat        = "SampleCount"
    }
  }
}

# Ingestion freshness: upload to indexed, documents up to 20 pages only (the SLO's
# population, step 25). Uploads come in batches, so one 15-minute window is enough.
resource "aws_cloudwatch_metric_alarm" "freshness_p95" {
  alarm_name        = "${var.name_prefix}-ingest-freshness-p95"
  alarm_description = "p95 upload-to-indexed above ${local.freshness_p95_s} s for documents up to 20 pages. Worker logs: \"indexed ... s after upload\"."

  namespace           = "ragdp"
  metric_name         = "IngestFreshness"
  extended_statistic  = "p95"
  period              = 900
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = local.freshness_p95_s
  # "ignore" would skip windows CloudWatch thinks have too few samples for a p95, which at
  # this volume is nearly all of them, and an alarm in ALARM would stay there through idle
  # hours. A single slow document in a quiet window should alert: it's the only signal.
  evaluate_low_sample_count_percentiles = "evaluate"
  treat_missing_data                    = "notBreaching"
  alarm_actions                         = local.alarm_topic
  ok_actions                            = local.alarm_topic
}

# Worker errors are transient failures raised for SQS to retry (permanent ones go to the DLQ
# without an error). SQS redelivers a message only after its visibility timeout (30 min,
# modules/ingest), so one failing document errors about every 30 to 35 minutes: at t=0,
# ~30 and ~60 min, then the DLQ at ~90. Two of four 15-minute periods with an error catches
# its second failure (~30 min, before the DLQ alarm); one error that then succeeds doesn't.
resource "aws_cloudwatch_metric_alarm" "worker_errors" {
  alarm_name        = "${var.name_prefix}-worker-errors"
  alarm_description = "Worker errors in 2 of the last 4 fifteen-minute periods: retries are failing (Bedrock, Neon?). Worker logs; the DLQ alarm follows if they keep failing."

  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = var.worker_function_name }
  statistic           = "Sum"
  period              = 900
  evaluation_periods  = 4
  datapoints_to_alarm = 2
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_topic
  ok_actions          = local.alarm_topic
}
