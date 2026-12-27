# Signed tenant grants (horizon.core.grants, ADR-0016): an HMAC key that never leaves KMS. What starts
# workflows (the API, the ingestion gateway and the re-drive job) may only make MACs; the worker may only check them,
# so a compromised worker cannot mint a grant for any tenant.
#
# The key policy names the runtimes itself, so no IAM policy elsewhere in the account (an administrator's
# `kms:*`, a deploy role) can use the key: the account keeps key administration, never the MAC operations. The
# runtimes' workload roles are passed in when they exist; until then nobody can make or check a grant.

data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "tenant_grants_key" {
  statement {
    sid       = "AccountAdministersTheKeyButCannotUseIt"
    effect    = "Allow"
    resources = ["*"]
    actions = [
      "kms:CancelKeyDeletion", "kms:CreateAlias", "kms:DeleteAlias", "kms:DescribeKey", "kms:DisableKey",
      "kms:EnableKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListAliases", "kms:ListResourceTags",
      "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:TagResource", "kms:UntagResource", "kms:UpdateAlias",
      "kms:UpdateKeyDescription",
    ]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }

  dynamic "statement" {
    for_each = length(var.tenant_grant_issuers) > 0 ? [1] : []
    content {
      sid       = "IssuersMakeMacs"
      effect    = "Allow"
      actions   = ["kms:GenerateMac"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = var.tenant_grant_issuers
      }
      condition {
        test     = "StringEquals"
        variable = "kms:MacAlgorithm"
        values   = ["HMAC_SHA_256"]
      }
    }
  }

  dynamic "statement" {
    for_each = length(var.tenant_grant_verifiers) > 0 ? [1] : []
    content {
      sid       = "VerifiersCheckMacs"
      effect    = "Allow"
      actions   = ["kms:VerifyMac"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = var.tenant_grant_verifiers
      }
      condition {
        test     = "StringEquals"
        variable = "kms:MacAlgorithm"
        values   = ["HMAC_SHA_256"]
      }
    }
  }
}

resource "aws_kms_key" "tenant_grants" {
  description              = "${local.name} tenant grant MACs"
  key_usage                = "GENERATE_VERIFY_MAC"
  customer_master_key_spec = "HMAC_256"
  deletion_window_in_days  = 30
  policy                   = data.aws_iam_policy_document.tenant_grants_key.json
  # HMAC keys do not rotate automatically; a new key and a new alias replace it (grants live at most 7 days).
}

resource "aws_kms_alias" "tenant_grants" {
  name          = "alias/${local.name}-tenant-grants"
  target_key_id = aws_kms_key.tenant_grants.key_id
}
