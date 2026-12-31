# Horizon production environment. Applied by .github/workflows/infra-production.yml through the
# infra-production GitHub environment; state lives in the bootstrap bucket.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.80"
    }
  }
  # Partial configuration: bucket, region and lock table are passed by CI with -backend-config.
  backend "s3" {
    key = "horizon/production/terraform.tfstate"
  }
}

provider "aws" {
  region = "sa-east-1"
  default_tags {
    tags = { project = "horizon", environment = "production", managed_by = "terraform" }
  }
}

variable "tenant_key_roles" {
  description = "IAM role ARNs of the workloads that use tenant keys, by runtime. Name every one before the first tenant: without them there is no tenant_key_policy, and no tenant can be created."
  type = object({
    api          = string
    workers      = list(string)
    audit_worker = string
    gateway      = string
    redrive      = string
  })
  default = null
}

variable "clickhouse_password_roles" {
  description = "IAM role ARNs of what makes the passwords of tenants' ClickHouse users. Until they are named, nothing signs in to ClickHouse and no tenant can be created."
  type = object({
    api        = string
    workers    = list(string)
    operator   = string
    migrations = string
  })
  default = null
}

variable "provisioner_role" {
  description = "IAM role ARN of the provisioner of tenants, named with tenant_key_roles. It may be in no other list."
  type        = string
  default     = null
}

module "environment" {
  source = "../../modules/aws-environment"

  environment        = "production"
  vpc_cidr           = "10.30.0.0/16"
  single_nat_gateway = false
  app_instance_types = ["m7g.large"]
  app_min_nodes      = 3
  app_max_nodes      = 10

  tenant_key_roles          = var.tenant_key_roles
  clickhouse_password_roles = var.clickhouse_password_roles
  provisioner_role          = var.provisioner_role
}

output "cluster_name" {
  value = module.environment.cluster_name
}

output "tenant_grant_key" {
  description = "HORIZON_GRANT_KEY of the api and worker runtimes."
  value       = module.environment.tenant_grant_key
}

output "agent_plan_key" {
  description = "HORIZON_PLAN_KEY of the api runtime only (`planKey` of its values), once its role is a signer."
  value       = module.environment.agent_plan_key
}

output "clickhouse_key" {
  description = "HORIZON_CH_KEY of the api, the workers with ClickHouse, the operator job and the migration job."
  value       = module.environment.clickhouse_key
}

output "tenant_key_pattern" {
  description = "HORIZON_TENANT_KEY_PATTERN of the runtimes that use tenant keys."
  value       = module.environment.tenant_key_pattern
}

output "tenant_key_policy" {
  description = "HORIZON_TENANT_KEY_POLICY of the operator job that creates tenants and of the provisioner."
  value       = module.environment.tenant_key_policy
}

output "tenant_keys_policy_arns" {
  description = "`use`: attached to the api, worker and audit worker workload roles; `seal`: to the ingestion gateway's and the re-drive job's; `provision`: to the operator job that creates tenants and to the provisioner."
  value       = module.environment.tenant_keys_policy_arns
}
