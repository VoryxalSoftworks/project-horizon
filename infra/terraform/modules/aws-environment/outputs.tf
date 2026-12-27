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

output "agent_plan_key" {
  description = "HORIZON_PLAN_KEY of the api runtime only."
  value       = aws_kms_alias.agent_plans.arn
}

output "audit_bucket" {
  description = "HORIZON_S3_BUCKET of the audit worker."
  value       = aws_s3_bucket.audit.id
}

output "audit_policy_arn" {
  description = "The audit worker's bucket policy, for its workload role."
  value       = aws_iam_policy.audit_runtime.arn
}

output "certificate_policy_arn" {
  description = "The audit bucket policy of the job that erases a closed tenant, beside its lake policy (`offboard`)."
  value       = aws_iam_policy.certificate.arn
}

output "tenant_key_pattern" {
  description = "HORIZON_TENANT_KEY_PATTERN of the api and worker runtimes, and of the operator job."
  value       = local.tenant_key_pattern
}

output "tenant_key_policy" {
  description = "HORIZON_TENANT_KEY_POLICY of the operator job. Null until the roles that use the keys are known: a key made before would be of no use to them."
  value       = length(var.tenant_key_users) > 0 ? data.aws_iam_policy_document.tenant_key.json : null
}

output "tenant_keys_policy_arns" {
  description = "Who may do what with tenant keys: `use` for the api and worker workload roles, `provision` for the operator job."
  value = {
    use       = aws_iam_policy.tenant_keys_use.arn
    provision = aws_iam_policy.tenant_keys_provision.arn
  }
}
