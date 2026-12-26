# The lake (02-data-platform §3): one private bucket per environment, encrypted with the environment's KMS key,
# versioned, TLS only, with the lifecycle and the per-runtime access of infra/lake (one definition for every
# substrate). The runtimes' workload roles arrive with their deployment; they attach the policies below. The
# `benchmark` identity reads only benchmarks/public/ (the benchmark harness), never a tenant prefix.

data "aws_region" "current" {}

locals {
  lake_bucket    = "horizon-lake-${var.environment}-${data.aws_region.current.name}"
  lake_retention = jsondecode(file("${path.module}/../../../lake/retention.json"))
  lake_runtimes  = toset(["api", "worker", "benchmark", "offboard"])
  # An identity that never writes may only decrypt with the lake key.
  lake_writes = { for runtime in local.lake_runtimes : runtime => anytrue([
    for statement in jsondecode(file("${path.module}/../../../lake/policies/${runtime}.json")).Statement :
    contains(statement.Action, "s3:PutObject")
  ]) }
}

resource "aws_kms_key" "lake" {
  description             = "${local.name} lake encryption at rest"
  enable_key_rotation     = true
  deletion_window_in_days = 30
}

resource "aws_kms_alias" "lake" {
  name          = "alias/${local.name}-lake"
  target_key_id = aws_kms_key.lake.key_id
}

resource "aws_s3_bucket" "lake" {
  bucket = local.lake_bucket
}

resource "aws_s3_bucket_public_access_block" "lake" {
  bucket                  = aws_s3_bucket.lake.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "lake" {
  bucket = aws_s3_bucket.lake.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "lake" {
  bucket = aws_s3_bucket.lake.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.lake.arn
    }
    bucket_key_enabled = true # one data key per object prefix burst, not one KMS call per object
  }
}

data "aws_iam_policy_document" "lake_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.lake.arn, "${aws_s3_bucket.lake.arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "lake" {
  bucket     = aws_s3_bucket.lake.id
  policy     = data.aws_iam_policy_document.lake_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.lake]
}

resource "aws_s3_bucket_lifecycle_configuration" "lake" {
  bucket     = aws_s3_bucket.lake.id
  depends_on = [aws_s3_bucket_versioning.lake]

  dynamic "rule" {
    for_each = local.lake_retention.classes
    content {
      id     = "class-${rule.key}"
      status = "Enabled"
      filter {
        tag {
          key   = "horizon-class"
          value = rule.key
        }
      }
      dynamic "transition" {
        for_each = can(rule.value.infrequent_access_after_days) ? [rule.value.infrequent_access_after_days] : []
        content {
          days          = transition.value
          storage_class = "GLACIER_IR"
        }
      }
      expiration {
        days = rule.value.delete_after_days
      }
    }
  }

  rule {
    id     = "every-object"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = local.lake_retention.noncurrent_version_after_days
    }
    expiration {
      expired_object_delete_marker = true
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = local.lake_retention.incomplete_multipart_upload_after_days
    }
  }
}

# Each runtime's access: its prefixes (infra/lake/policies) and the key that encrypts them.
data "aws_iam_policy_document" "lake_runtime" {
  for_each = local.lake_runtimes

  source_policy_documents = [templatefile("${path.module}/../../../lake/policies/${each.key}.json", {
    bucket = aws_s3_bucket.lake.id
  })]

  statement {
    sid       = "UseTheLakeKey"
    effect    = "Allow"
    actions   = local.lake_writes[each.key] ? ["kms:GenerateDataKey", "kms:Decrypt"] : ["kms:Decrypt"]
    resources = [aws_kms_key.lake.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${data.aws_region.current.name}.amazonaws.com"]
    }
  }
}

resource "aws_iam_policy" "lake_runtime" {
  for_each    = local.lake_runtimes
  name        = "${local.name}-lake-${each.key}"
  description = "Lake access of the ${lookup({ benchmark = "benchmark harness", offboard = "job that erases a closed tenant" }, each.key, "${each.key} runtime")} (infra/lake/policies/${each.key}.json)"
  policy      = data.aws_iam_policy_document.lake_runtime[each.key].json
}
