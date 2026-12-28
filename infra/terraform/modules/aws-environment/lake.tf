# The lake (02-data-platform §3): one private bucket per environment, each tenant's objects encrypted under the tenant's
# KMS key (tenant_keys.tf) and the rest under the environment's, versioned, TLS only, with the lifecycle and the
# per-runtime access of infra/lake (one definition for every substrate). The runtimes' workload roles arrive with their
# deployment; they attach the policies below. The `benchmark` identity reads only benchmarks/public/ (the benchmark
# harness), never a tenant prefix.

data "aws_region" "current" {}

locals {
  lake_bucket    = "horizon-lake-${var.environment}-${data.aws_region.current.name}"
  lake_retention = jsondecode(file("${path.module}/../../../lake/retention.json"))
  lake_runtimes  = toset(["api", "worker", "benchmark", "offboard"])
  lake_s3        = "s3.${data.aws_region.current.name}.amazonaws.com"
  # Where each runtime writes and reads tenants' objects: there, and nowhere else, S3 uses tenants' keys for it.
  lake_tenant_paths = { for runtime in local.lake_runtimes : runtime => {
    for action in ["s3:PutObject", "s3:GetObject"] : action => distinct(flatten([
      for statement in jsondecode(templatefile("${path.module}/../../../lake/policies/${runtime}.json", { bucket = local.lake_bucket })).Statement :
      [for resource in statement.Resource : resource if startswith(resource, "arn:aws:s3:::${local.lake_bucket}/tenant=*/")]
      if statement.Effect == "Allow" && contains(statement.Action, action)
    ]))
  } }
}

# The account's own key for S3 (`aws/s3`). Anyone who may write to S3 may use it, so the bucket has to refuse it.
data "aws_kms_key" "s3_managed" {
  key_id = "alias/aws/s3"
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
    # Few KMS calls for the objects of no tenant (models/, benchmarks/). A tenant's object turns it off for itself
    # (horizon.core.platform.object_storage), so that KMS is told the object.
    bucket_key_enabled = true
  }
}

data "aws_iam_policy_document" "lake_bucket" {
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

  # Under tenants' prefixes, what KMS does not refuse by itself. That the key is the right tenant's is in the key's own
  # policy: no condition here can compare the tenant in the path with the one in the key. A write that names no
  # encryption passes here, since the parts of an upload name none either; it would take the environment's key, which no
  # runtime may encrypt with.
  statement {
    sid       = "DenyTenantObjectsWithoutKms"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.lake.arn}/tenant=*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "StringNotEquals"
      variable = "s3:x-amz-server-side-encryption"
      values   = ["aws:kms"]
    }
    condition {
      test     = "Null"
      variable = "s3:x-amz-server-side-encryption"
      values   = ["false"]
    }
  }

  # `aws:kms` with no key named means the account's own key.
  statement {
    sid       = "DenyTenantObjectsUnderAnUnnamedKey"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.lake.arn}/tenant=*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "StringEquals"
      variable = "s3:x-amz-server-side-encryption"
      values   = ["aws:kms"]
    }
    condition {
      test     = "Null"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values   = ["true"]
    }
  }

  # By every name a request may give them: S3 documents the condition for key ARNs only.
  statement {
    sid       = "DenyTenantObjectsUnderASharedKey"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.lake.arn}/tenant=*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "StringLike"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values = [
        "*alias/aws/*", "*${data.aws_kms_key.s3_managed.id}",
        "*${aws_kms_alias.lake.name}", "*${aws_kms_key.lake.key_id}",
      ]
    }
  }
}

resource "aws_s3_bucket_policy" "lake" {
  bucket     = aws_s3_bucket.lake.id
  policy     = data.aws_iam_policy_document.lake_bucket.json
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

# Each runtime's access: its prefixes (infra/lake/policies) and, through S3 only, the keys that encrypt them. A key's own
# policy says which tenant's prefix it works for (tenant_keys.tf); here is which part of it the runtime reaches.
data "aws_iam_policy_document" "lake_runtime" {
  for_each = local.lake_runtimes

  source_policy_documents = [templatefile("${path.module}/../../../lake/policies/${each.key}.json", {
    bucket = aws_s3_bucket.lake.id
  })]

  # Objects of no tenant, and tenants' objects written before each had a key. None encrypts under it.
  statement {
    sid       = "ReadUnderTheLakeKey"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.lake.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = [local.lake_s3]
    }
  }

  # Only under keys that the operator job made: another key of the account, whose policy may let any role use it, has no
  # such tag. Unlike tenant_keys.tf this waits for KMS to see the tag, so a tenant's first writes may be refused for a few
  # minutes after it is created. Decrypt too: S3 needs it for the parts of an upload.
  dynamic "statement" {
    for_each = length(local.lake_tenant_paths[each.key]["s3:PutObject"]) > 0 ? [local.lake_tenant_paths[each.key]["s3:PutObject"]] : []
    content {
      sid       = "WriteUnderTenantKeys"
      effect    = "Allow"
      actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
      resources = [local.kms_keys]
      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = [local.lake_s3]
      }
      condition {
        test     = "StringLike"
        variable = "kms:EncryptionContext:aws:s3:arn"
        values   = statement.value
      }
      condition {
        test     = "StringEquals"
        variable = "aws:ResourceTag/horizon:environment"
        values   = [var.environment]
      }
    }
  }

  dynamic "statement" {
    for_each = length(local.lake_tenant_paths[each.key]["s3:GetObject"]) > 0 ? [local.lake_tenant_paths[each.key]["s3:GetObject"]] : []
    content {
      sid       = "ReadUnderTenantKeys"
      effect    = "Allow"
      actions   = ["kms:Decrypt"]
      resources = [local.kms_keys]
      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = [local.lake_s3]
      }
      condition {
        test     = "StringLike"
        variable = "kms:EncryptionContext:aws:s3:arn"
        values   = statement.value
      }
      condition {
        test     = "StringEquals"
        variable = "aws:ResourceTag/horizon:environment"
        values   = [var.environment]
      }
    }
  }
}

resource "aws_iam_policy" "lake_runtime" {
  for_each    = local.lake_runtimes
  name        = "${local.name}-lake-${each.key}"
  description = "Lake access of the ${lookup({ benchmark = "benchmark harness", offboard = "job that erases a closed tenant" }, each.key, "${each.key} runtime")} (infra/lake/policies/${each.key}.json)"
  policy      = data.aws_iam_policy_document.lake_runtime[each.key].json
}
