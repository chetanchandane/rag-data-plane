output "api_url" {
  description = "Base URL of the API (the $default stage), no trailing slash."
  value       = aws_apigatewayv2_api.api.api_endpoint
}

output "api_repository_url" {
  value = aws_ecr_repository.api.repository_url
}

output "api_function_name" {
  value = aws_lambda_function.api.function_name
}

output "access_log_group" {
  value = aws_cloudwatch_log_group.access.name
}

# The dimensions of API Gateway's stage metrics (AWS/ApiGateway: ApiId, Stage), for the
# availability alarm and the dashboard (step 27).
output "api_id" {
  value = aws_apigatewayv2_api.api.id
}

output "stage_name" {
  value = aws_apigatewayv2_stage.default.name
}
