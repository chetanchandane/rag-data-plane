variable "name_prefix" {
  type = string
}

variable "dlq_name" {
  type = string
}

variable "alert_email" {
  description = "Where alarms and budget alerts go."
  type        = string
}

# Step 27: the SLO alarms and dashboard read these.
variable "region" {
  type = string
}

variable "api_id" {
  description = "HTTP API id: the ApiId dimension of API Gateway's stage metrics."
  type        = string
}

variable "api_stage" {
  description = "Stage name: the Stage dimension ($default)."
  type        = string
}

variable "api_function_name" {
  type = string
}

variable "worker_function_name" {
  type = string
}

variable "api_access_log_group" {
  description = "API Gateway access log group (the dashboard's 429 widget)."
  type        = string
}
