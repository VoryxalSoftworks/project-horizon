# Horizon dev environment. Applied by .github/workflows/infra-dev.yml through the
# infra-dev GitHub environment; state lives in the bootstrap bucket.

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
    key = "horizon/dev/terraform.tfstate"
  }
}

provider "aws" {
  region = "sa-east-1"
  default_tags {
    tags = { project = "horizon", environment = "dev", managed_by = "terraform" }
  }
}

module "environment" {
  source = "../../modules/aws-environment"

  environment        = "dev"
  vpc_cidr           = "10.10.0.0/16"
  single_nat_gateway = true
  app_instance_types = ["t4g.medium"]
  app_min_nodes      = 1
  app_max_nodes      = 3
}

output "cluster_name" {
  value = module.environment.cluster_name
}
