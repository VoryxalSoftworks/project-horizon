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
  description = "The lake policy of each runtime, for its workload role."
  value       = { for runtime, policy in aws_iam_policy.lake_runtime : runtime => policy.arn }
}
