# One-time account bootstrap: Terraform state, and the GitHub OIDC trust that lets
# GitHub Actions deploy without any stored cloud keys. Apply it once per AWS account
# with an administrator's credentials (see ../../README.md); everything else runs from CI.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.80"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { project = "horizon", managed_by = "terraform", stack = "bootstrap" }
  }
}

data "aws_caller_identity" "current" {}

locals {
  state_bucket = coalesce(var.state_bucket_name, "horizon-tfstate-${data.aws_caller_identity.current.account_id}-${var.region}")
}

# --- Terraform state ---------------------------------------------------------

resource "aws_s3_bucket" "state" {
  bucket = local.state_bucket
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "aws:kms"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_dynamodb_table" "lock" {
  name         = "horizon-tfstate-lock"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "LockID"
  attribute {
    name = "LockID"
    type = "S"
  }
}

# --- GitHub Actions OIDC -----------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = ["6938fd4d98bab03faadb97b34396831e3780aea1", "1c58a3a8518e8759bf075b76b750d4f2df264fcd"]
}

# Each role trusts exactly one GitHub environment of this repository. GitHub only
# issues a token for that environment to jobs that passed its protection rules
# (branch policy today; reviewers once the plan allows it), so the AWS side inherits
# those rules.
data "aws_iam_policy_document" "trust" {
  for_each = toset(concat(var.environments, [for e in var.environments : "infra-${e}"]))
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repository}:environment:${each.key}"]
    }
  }
}

# Deploy roles: may only describe their environment's cluster. Kubernetes rights come
# from an EKS access entry limited to the `horizon` namespace (modules/aws-environment).
resource "aws_iam_role" "deploy" {
  for_each           = toset(var.environments)
  name               = "horizon-gha-deploy-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.trust[each.key].json
}

resource "aws_iam_role_policy" "deploy" {
  for_each = aws_iam_role.deploy
  name     = "describe-cluster"
  role     = each.value.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["eks:DescribeCluster"]
      Resource = "arn:aws:eks:${var.region}:${data.aws_caller_identity.current.account_id}:cluster/horizon-${each.key}"
    }]
  })
}

# Infrastructure roles: run `terraform apply` for one environment. Broad by necessity;
# a permissions boundary that forbids IAM changes outside `horizon-*` is a tracked follow-up.
resource "aws_iam_role" "infra" {
  for_each           = toset(var.environments)
  name               = "horizon-gha-infra-${each.key}"
  assume_role_policy = data.aws_iam_policy_document.trust["infra-${each.key}"].json
}

resource "aws_iam_role_policy_attachment" "infra" {
  for_each   = aws_iam_role.infra
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
}
