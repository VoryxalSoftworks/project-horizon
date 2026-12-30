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

output "clickhouse_key" {
  description = "HORIZON_CH_KEY of the api, the workers with ClickHouse, the operator job, the provisioner and the migration job."
  value       = aws_kms_alias.clickhouse_passwords.name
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
  description = "HORIZON_TENANT_KEY_PATTERN of the runtimes that use tenant keys, of the operator job and of the provisioner."
  value       = local.tenant_key_pattern
}

output "tenant_key_policy" {
  description = "HORIZON_TENANT_KEY_POLICY of the operator job and of the provisioner. Null until tenant_key_roles is set: a key keeps the policy it was made with, so name every role first."
  value       = var.tenant_key_roles == null ? null : data.aws_iam_policy_document.tenant_key.json
}

output "tenant_keys_policy_arns" {
  description = "Who may do what with tenant keys: `use` for the api, worker and audit worker workload roles, `seal` for the ingestion gateway's and the re-drive job's, `provision` for the operator job and the provisioner."
  value = {
    use       = aws_iam_policy.tenant_keys_use.arn
    seal      = aws_iam_policy.tenant_keys_seal.arn
    provision = aws_iam_policy.tenant_keys_provision.arn
  }
}
