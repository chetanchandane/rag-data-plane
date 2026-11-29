# The SLO dashboard (step 27): one page answering "are we inside the SLOs, and if not, where".
# Four rows of three widgets, 8 columns wide each (the grid is 24 wide). Free: CloudWatch
# includes 3 dashboards. The two Logs Insights widgets are billed per GB scanned when viewed
# (fractions of a cent at this volume).
#
# Latency numbers are measured inside the Lambda (EMF, step 25): the SLO targets include the
# client's internet hop, about 115 ms at the median from the laptop (step 26).

locals {
  api_stage_dims = ["ApiId", var.api_id, "Stage", var.api_stage]
  period         = 300

  # Shared by every metric widget.
  metric_defaults = {
    region = var.region
    period = local.period
    view   = "timeSeries"
  }

  # The alarm status widget lists every alarm this module owns.
  all_alarm_arns = concat(
    [aws_cloudwatch_metric_alarm.api_availability.arn],
    [for a in aws_cloudwatch_metric_alarm.latency_p95 : a.arn],
    [
      aws_cloudwatch_metric_alarm.freshness_p95.arn,
      aws_cloudwatch_metric_alarm.worker_errors.arn,
      aws_cloudwatch_metric_alarm.dlq_not_empty.arn,
    ],
  )

  widgets = [
    # --- Row 1: latency -------------------------------------------------------------------
    {
      type = "metric", x = 0, y = 0, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "/v1/retrieve latency (ms, in the Lambda, 2xx)"
        metrics = [
          for p in ["p50", "p95", "p99"] : ["ragdp", "Latency", "Route", "retrieve", { stat = p, label = p }]
        ]
        annotations = { horizontal = [{ label = "SLO p95 < ${local.retrieve_p95_ms} ms", value = local.retrieve_p95_ms }] }
        yAxis       = { left = { min = 0 } }
      })
    },
    {
      type = "metric", x = 8, y = 0, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "/v1/query latency (ms, in the Lambda, 2xx, uncached)"
        metrics = [
          for p in ["p50", "p95", "p99"] : ["ragdp", "Latency", "Route", "query", { stat = p, label = p }]
        ]
        annotations = { horizontal = [{ label = "SLO p95 < ${local.query_p95_ms} ms", value = local.query_p95_ms }] }
        yAxis       = { left = { min = 0 } }
      })
    },
    {
      # Cold starts happen before Mangum, so Latency leaves them out (DECISIONS 2026-11-25).
      # InitDuration exists only in Lambda's REPORT log lines, not as a metric.
      type = "log", x = 16, y = 0, width = 8, height = 6
      properties = {
        title  = "API cold starts (count, p95 init ms)"
        region = var.region
        view   = "timeSeries"
        query  = "SOURCE '/aws/lambda/${var.api_function_name}' | filter @type = \"REPORT\" and ispresent(@initDuration) | stats count(*) as cold_starts, pct(@initDuration, 95) as init_p95_ms by bin(5m)"
      }
    },

    # --- Row 2: availability and the edge ---------------------------------------------------
    {
      type = "metric", x = 0, y = 6, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "5xx rate (%)"
        metrics = [
          [{ expression = "100 * FILL(gw5xx, 0) / gwcount", id = "gwpct", label = "API Gateway, all routes" }],
          [{ expression = "100 * f_retrieve", id = "pct_retrieve", label = "EMF Fault, retrieve" }],
          [{ expression = "100 * f_query", id = "pct_query", label = "EMF Fault, query" }],
          concat(["AWS/ApiGateway", "Count"], local.api_stage_dims, [{ id = "gwcount", stat = "Sum", visible = false }]),
          concat(["AWS/ApiGateway", "5xx"], local.api_stage_dims, [{ id = "gw5xx", stat = "Sum", visible = false }]),
          ["ragdp", "Fault", "Route", "retrieve", { id = "f_retrieve", stat = "Average", visible = false }],
          ["ragdp", "Fault", "Route", "query", { id = "f_query", stat = "Average", visible = false }],
        ]
        annotations = {
          horizontal = [
            { label = "Budget 0.5%", value = 0.5 },
            { label = "Alarm ${local.burn_rate_error_pct}% (14.4x burn)", value = local.burn_rate_error_pct },
          ]
        }
        yAxis = { left = { min = 0 } }
      })
    },
    {
      type = "metric", x = 8, y = 6, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "API Gateway requests (per 5 min)"
        stat  = "Sum"
        metrics = [
          concat(["AWS/ApiGateway", "Count"], local.api_stage_dims, [{ label = "all" }]),
          concat(["AWS/ApiGateway", "4xx"], local.api_stage_dims, [{ label = "4xx (401, 429, ...)" }]),
          concat(["AWS/ApiGateway", "5xx"], local.api_stage_dims, [{ label = "5xx" }]),
        ]
      })
    },
    {
      # API Gateway's 4xx metric doesn't separate a throttle from a 401; the access log does.
      type = "log", x = 16, y = 6, width = 8, height = 6
      properties = {
        title  = "Throttled at the stage (429 per minute)"
        region = var.region
        view   = "timeSeries"
        query  = "SOURCE '${var.api_access_log_group}' | filter status = \"429\" | stats count(*) as throttled by bin(1m)"
      }
    },

    # --- Row 3: ingestion ------------------------------------------------------------------
    {
      type = "metric", x = 0, y = 12, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title  = "Ingestion freshness (s, upload to indexed, <= 20 pages)"
        period = 900
        metrics = [
          for p in ["p50", "p95", "Maximum"] : ["ragdp", "IngestFreshness", { stat = p, label = p }]
        ]
        annotations = { horizontal = [{ label = "SLO p95 <= ${local.freshness_p95_s} s", value = local.freshness_p95_s }] }
        yAxis       = { left = { min = 0 } }
      })
    },
    {
      type = "metric", x = 8, y = 12, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "Ingest DLQ depth"
        metrics = [
          ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", var.dlq_name, { stat = "Maximum", label = "messages" }],
        ]
        yAxis = { left = { min = 0 } }
      })
    },
    {
      type = "metric", x = 16, y = 12, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "Worker invocations and errors (per 5 min)"
        stat  = "Sum"
        metrics = [
          ["AWS/Lambda", "Invocations", "FunctionName", var.worker_function_name, { label = "invocations" }],
          ["AWS/Lambda", "Errors", "FunctionName", var.worker_function_name, { label = "errors (SQS retries)" }],
        ]
      })
    },

    # --- Row 4: capacity, query quality, alarms -------------------------------------------------
    {
      type = "metric", x = 0, y = 18, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "Lambda concurrency (max) and throttles"
        metrics = [
          ["AWS/Lambda", "ConcurrentExecutions", "FunctionName", var.api_function_name, { stat = "Maximum", label = "api concurrency" }],
          ["AWS/Lambda", "ConcurrentExecutions", "FunctionName", var.worker_function_name, { stat = "Maximum", label = "worker concurrency (cap 2)" }],
          ["AWS/Lambda", "Throttles", "FunctionName", var.api_function_name, { stat = "Sum", label = "api throttles" }],
          ["AWS/Lambda", "Throttles", "FunctionName", var.worker_function_name, { stat = "Sum", label = "worker throttles" }],
        ]
        yAxis = { left = { min = 0 } }
      })
    },
    {
      type = "metric", x = 8, y = 18, width = 8, height = 6
      properties = merge(local.metric_defaults, {
        title = "/v1/query cache hits and degraded answers (%)"
        metrics = [
          [{ expression = "100 * hit", id = "hit_pct", label = "cache hit (every 2xx)" }],
          [{ expression = "100 * deg", id = "deg_pct", label = "degraded (uncached 2xx)" }],
          ["ragdp", "CacheHit", "Route", "query", { id = "hit", stat = "Average", visible = false }],
          ["ragdp", "Degraded", "Route", "query", { id = "deg", stat = "Average", visible = false }],
        ]
        yAxis = { left = { min = 0, max = 100 } }
      })
    },
    {
      type = "alarm", x = 16, y = 18, width = 8, height = 6
      properties = {
        title  = "Alarms"
        alarms = local.all_alarm_arns
      }
    },
  ]
}

resource "aws_cloudwatch_dashboard" "slo" {
  dashboard_name = "${var.name_prefix}-slo"
  dashboard_body = jsonencode({ widgets = local.widgets })
}
