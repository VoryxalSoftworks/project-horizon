# One Horizon environment: network and Kubernetes. Data services (Aurora, ClickHouse,
# Redis, Temporal) are added by their own Phase 0 work items.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.80"
    }
  }
}

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  name = "horizon-${var.environment}"
  azs  = slice(data.aws_availability_zones.available.names, 0, 3)
}

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.16"

  name            = local.name
  cidr            = var.vpc_cidr
  azs             = local.azs
  private_subnets = [for i in range(3) : cidrsubnet(var.vpc_cidr, 4, i)]
  public_subnets  = [for i in range(3) : cidrsubnet(var.vpc_cidr, 8, 48 + i)]

  enable_nat_gateway = true
  single_nat_gateway = var.single_nat_gateway

  public_subnet_tags  = { "kubernetes.io/role/elb" = 1 }
  private_subnet_tags = { "kubernetes.io/role/internal-elb" = 1 }
}

data "aws_iam_role" "deploy" {
  name = "horizon-gha-deploy-${var.environment}"
}

module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.31"

  cluster_name    = local.name
  cluster_version = var.kubernetes_version
  vpc_id          = module.vpc.vpc_id
  subnet_ids      = module.vpc.private_subnets

  # GitHub-hosted runners reach the API server over the internet. Restrict with
  # var.api_allowed_cidrs (or move deploys to self-hosted runners in the VPC).
  cluster_endpoint_public_access       = true
  cluster_endpoint_public_access_cidrs = var.api_allowed_cidrs

  enable_cluster_creator_admin_permissions = true

  # Without it the network plugin ignores every NetworkPolicy of the charts (08-multi-tenancy-and-security §5).
  cluster_addons = {
    vpc-cni = {
      before_compute       = true
      configuration_values = jsonencode({ enableNetworkPolicy = "true" })
    }
  }

  eks_managed_node_groups = {
    app = {
      ami_type       = "AL2023_ARM_64_STANDARD"
      instance_types = var.app_instance_types
      min_size       = var.app_min_nodes
      max_size       = var.app_max_nodes
      desired_size   = var.app_min_nodes
    }
  }

  # The deploy role can manage workloads in the `horizon` namespace only.
  access_entries = {
    github_deploy = {
      principal_arn = data.aws_iam_role.deploy.arn
      policy_associations = {
        horizon = {
          policy_arn = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSEditPolicy"
          access_scope = {
            type       = "namespace"
            namespaces = ["horizon"]
          }
        }
      }
    }
  }
}
