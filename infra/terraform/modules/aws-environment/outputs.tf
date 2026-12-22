output "cluster_name" {
  value = module.eks.cluster_name
}

output "vpc_id" {
  value = module.vpc.vpc_id
}

output "lake_bucket" {
  value = aws_s3_bucket.lake.id
}

output "lake_policy_arns" {
  description = "The lake policy of each runtime, for its workload role, and of the benchmark identity."
  value       = { for runtime, policy in aws_iam_policy.lake_runtime : runtime => policy.arn }
}

output "tenant_grant_key" {
  description = "HORIZON_GRANT_KEY of the api and worker runtimes."
  value       = aws_kms_alias.tenant_grants.arn
}

output "audit_bucket" {
  description = "HORIZON_S3_BUCKET of the audit worker."
  value       = aws_s3_bucket.audit.id
}

output "audit_policy_arn" {
  description = "The audit worker's bucket policy, for its workload role."
  value       = aws_iam_policy.audit_runtime.arn
}
