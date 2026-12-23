# Tenant keys (08-multi-tenancy-and-security §6): one symmetric KMS key per tenant, which wraps the data keys of its
# workflow payloads. The operator job creates each key with its tenant (horizon.core.platform.aws_kms), so none is a
# resource here: this file holds what every one of them gets, and who may create and use them.
#
# Three hands, none of which can do another's work by its own policy:
# - the api and worker roles use the keys, each only for the tenant its encryption context names;
# - the operator job creates them and cannot use them. KMS lets it set a key's policy only if it may change that
#   policy later, so it could grant itself use: it is a job, never a runtime, and CloudTrail records PutKeyPolicy;
# - the account administers them (deletion at offboarding is a person's) and cannot use them.

locals {
  # HORIZON_TENANT_KEY_PATTERN. The environments' api and worker values repeat it (tools/tests/test_tenant_keys.py).
  tenant_key_pattern = "alias/${local.name}-tenant-{tenant_id}"
  # Every tenant's alias and no other: `?` is one character, so `alias/<name>-tenant-grants` does not match.
  tenant_key_aliases = replace(local.tenant_key_pattern, "{tenant_id}", "????????-????-????-????-????????????")
  kms_keys           = "arn:aws:kms:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:key/*"
}

# The policy of each key, with `{tenant_id}` where the operator job puts the tenant's id.
data "aws_iam_policy_document" "tenant_key" {
  statement {
    sid       = "AccountAdministersTheKeyButCannotUseIt"
    effect    = "Allow"
    resources = ["*"]
    actions = [
      "kms:CancelKeyDeletion", "kms:CreateAlias", "kms:DeleteAlias", "kms:DescribeKey", "kms:DisableKey",
      "kms:EnableKey", "kms:EnableKeyRotation", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListAliases",
      "kms:ListResourceTags", "kms:PutKeyPolicy", "kms:ScheduleKeyDeletion", "kms:TagResource", "kms:UntagResource",
      "kms:UpdateAlias", "kms:UpdateKeyDescription",
    ]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }

  # Allows nothing alone: the role also needs the use policy below. The roles are matched by name, so a role that is
  # made again keeps its access.
  statement {
    sid       = "RuntimesUseTheKeyForItsTenant"
    effect    = "Allow"
    resources = ["*"]
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = var.tenant_key_users
    }
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:horizon:key_ref"
      values   = [local.tenant_key_pattern]
    }
  }
}

data "aws_iam_policy_document" "tenant_keys_use" {
  statement {
    sid       = "UseTenantKeys"
    effect    = "Allow"
    resources = [local.kms_keys]
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    condition {
      test     = "StringLike"
      variable = "kms:RequestAlias"
      values   = [local.tenant_key_aliases]
    }
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:horizon:key_ref"
      values   = [local.tenant_key_aliases]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/horizon:environment"
      values   = [var.environment]
    }
  }
}

resource "aws_iam_policy" "tenant_keys_use" {
  name        = "${local.name}-tenant-keys-use"
  description = "Encrypt and decrypt under tenant keys: the api and worker workload roles, and no other."
  policy      = data.aws_iam_policy_document.tenant_keys_use.json
}

data "aws_iam_policy_document" "tenant_keys_provision" {
  statement {
    sid       = "CreateTaggedKeys"
    effect    = "Allow"
    resources = ["*"] # a key has no ARN before it is created
    actions   = ["kms:CreateKey"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/horizon:environment"
      values   = [var.environment]
    }
  }

  # CreateKey needs it for the tags. Terraform's own keys carry `managed_by`, so none of them can be tagged as a
  # tenant's and then changed by the statement below.
  statement {
    sid       = "TagTheKeysItCreates"
    effect    = "Allow"
    resources = [local.kms_keys]
    actions   = ["kms:TagResource"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/horizon:environment"
      values   = [var.environment]
    }
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "aws:TagKeys"
      values   = ["horizon:environment", "horizon:tenant_id"]
    }
    condition {
      test     = "StringNotEquals" # true for a key without the tag
      variable = "aws:ResourceTag/managed_by"
      values   = ["terraform"]
    }
  }

  statement {
    sid       = "FinishAndCheckTenantKeys"
    effect    = "Allow"
    resources = [local.kms_keys]
    actions = [
      "kms:CreateAlias", "kms:DescribeKey", "kms:EnableKeyRotation", "kms:ListResourceTags", "kms:PutKeyPolicy",
    ]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/horizon:environment"
      values   = [var.environment]
    }
  }

  statement {
    sid    = "NameTenantKeys"
    effect = "Allow"
    resources = [
      "arn:aws:kms:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:${local.tenant_key_aliases}",
    ]
    actions = ["kms:CreateAlias"]
  }
}

resource "aws_iam_policy" "tenant_keys_provision" {
  name        = "${local.name}-tenant-keys-provision"
  description = "Create tenant keys: the operator job that creates tenants, never a runtime."
  policy      = data.aws_iam_policy_document.tenant_keys_provision.json
}
