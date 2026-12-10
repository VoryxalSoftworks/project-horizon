output "state_bucket" {
  value = aws_s3_bucket.state.bucket
}

output "lock_table" {
  value = aws_dynamodb_table.lock.name
}

output "deploy_role_arns" {
  description = "Set as AWS_DEPLOY_ROLE_ARN on the matching GitHub environment."
  value       = { for k, r in aws_iam_role.deploy : k => r.arn }
}

output "infra_role_arns" {
  description = "Set as AWS_INFRA_ROLE_ARN on the matching infra-<env> GitHub environment."
  value       = { for k, r in aws_iam_role.infra : k => r.arn }
}
