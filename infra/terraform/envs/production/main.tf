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

module "environment" {
  source = "../../modules/aws-environment"

  environment        = "production"
  vpc_cidr           = "10.30.0.0/16"
  single_nat_gateway = false
  app_instance_types = ["m7g.large"]
  app_min_nodes      = 3
  app_max_nodes      = 10
}

output "cluster_name" {
  value = module.environment.cluster_name
}

output "tenant_grant_key" {
  description = "HORIZON_GRANT_KEY of the api and worker runtimes."
  value       = module.environment.tenant_grant_key
}

output "tenant_key_pattern" {
  description = "HORIZON_TENANT_KEY_PATTERN of the api and worker runtimes."
  value       = module.environment.tenant_key_pattern
}

output "tenant_key_policy" {
  description = "HORIZON_TENANT_KEY_POLICY of the operator job that creates tenants."
  value       = module.environment.tenant_key_policy
}
