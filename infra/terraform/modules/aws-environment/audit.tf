# The audit bucket (08-multi-tenancy-and-security §10): each tenant's sealed audit day, one digest per object,
# written once by the audit worker and locked in compliance mode for as long as the audit log is kept (5 years,
# 02-data-platform §6). Object Lock can be turned on only when a bucket is made, so it is a bucket of its own,
# with its own key: nobody, the account's root included, can delete or shorten a locked digest.

locals {
  audit_bucket          = "horizon-audit-${var.environment}-${data.aws_region.current.name}"
  audit_retention_years = 5
}

resource "aws_kms_key" "audit" {
  description             = "${local.name} audit digests encryption at rest"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  lifecycle {
    prevent_destroy = true # without the key, the locked digests cannot be read
  }
}

resource "aws_kms_alias" "audit" {
  name          = "alias/${local.name}-audit"
  target_key_id = aws_kms_key.audit.key_id
}

resource "aws_s3_bucket" "audit" {
  bucket              = local.audit_bucket
  object_lock_enabled = true
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "audit" {
  bucket                  = aws_s3_bucket.audit.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "audit" {
  bucket = aws_s3_bucket.audit.id
  versioning_configuration {
    status = "Enabled" # Object Lock needs it; a second write of a key is a version the check reports
  }
}

# A backstop: the audit worker sets each digest's own retention (the end of its day's month plus 5 years).
resource "aws_s3_bucket_object_lock_configuration" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    default_retention {
      mode  = "COMPLIANCE"
      years = local.audit_retention_years
    }
  }
  depends_on = [aws_s3_bucket_versioning.audit]
}

# Digests go 6 years after the seal (infra/lake/retention.json), a year after their lock ends: the chain's start is
# still there when the log drops a month, and a drop that is late can still be checked. S3 deletes no locked version.
# Turn the rule off while a retention hold keeps months of the log longer than that (docs/04-operations/data-retention.md).
resource "aws_s3_bucket_lifecycle_configuration" "audit" {
  bucket     = aws_s3_bucket.audit.id
  depends_on = [aws_s3_bucket_versioning.audit]

  rule {
    id     = "digests"
    status = "Enabled"
    filter {
      prefix = "audit/"
    }
    expiration {
      days = local.lake_retention.audit_digests.delete_after_days
    }
    noncurrent_version_expiration {
      noncurrent_days = 1 # what the expiration leaves behind; a digest that was written again stays while it is locked
    }
  }

  rule {
    id     = "delete-markers"
    status = "Enabled"
    filter {
      prefix = "audit/"
    }
    expiration {
      expired_object_delete_marker = true
    }
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "audit" {
  bucket = aws_s3_bucket.audit.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.audit.arn
    }
    bucket_key_enabled = true
  }
}

data "aws_iam_policy_document" "audit_tls_only" {
  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.audit.arn, "${aws_s3_bucket.audit.arn}/*"]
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

resource "aws_s3_bucket_policy" "audit" {
  bucket     = aws_s3_bucket.audit.id
  policy     = data.aws_iam_policy_document.audit_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.audit]
}

# The audit worker's access (infra/lake/policies/audit.json): write each digest once, read it back, delete nothing.
data "aws_iam_policy_document" "audit_runtime" {
  source_policy_documents = [templatefile("${path.module}/../../../lake/policies/audit.json", {
    bucket = aws_s3_bucket.audit.id
  })]

  statement {
    sid       = "UseTheAuditKey"
    effect    = "Allow"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [aws_kms_key.audit.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${data.aws_region.current.name}.amazonaws.com"]
    }
  }
}

# The certificates of erasure (infra/lake/policies/certificate.json), for the job that erases a closed tenant: write each
# once under a lock, and read it back. Attached beside its lake policy.
data "aws_iam_policy_document" "certificate" {
  source_policy_documents = [templatefile("${path.module}/../../../lake/policies/certificate.json", {
    bucket = aws_s3_bucket.audit.id
  })]

  statement {
    sid       = "UseTheAuditKey"
    effect    = "Allow"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [aws_kms_key.audit.arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${data.aws_region.current.name}.amazonaws.com"]
    }
  }
}

resource "aws_iam_policy" "certificate" {
  name        = "${local.name}-erasure-certificates"
  description = "Certificates of erasure in the audit bucket (infra/lake/policies/certificate.json)"
  policy      = data.aws_iam_policy_document.certificate.json
}

resource "aws_iam_policy" "audit_runtime" {
  name        = "${local.name}-audit-digests"
  description = "Audit bucket access of the audit worker (infra/lake/policies/audit.json)"
  policy      = data.aws_iam_policy_document.audit_runtime.json
}
