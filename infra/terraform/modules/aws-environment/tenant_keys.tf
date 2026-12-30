# Tenant keys (08-multi-tenancy-and-security §6): one symmetric KMS key per tenant, which wraps the data keys of its
# workflow payloads and encrypts its objects in the lake. The operator job or the provisioner creates each key with its
# tenant (horizon.core.platform.aws_kms), so none is a resource here: this file holds what every one of them gets, and who may
# create and use them.
#
# Five hands use the keys directly, each with no more than its own work needs:
# - the api, worker and audit worker roles make and unwrap data keys, each only for the tenant its encryption context
#   names;
# - the ingestion gateway makes data keys, to seal what it starts workflows with, and unwraps none: it can read no
#   payload that another process sealed (backend/tests/migrations/test_ingestion_gateway.py);
# - the re-drive job, which runs `admin projection-redrive` and nothing else, does the same for the one workflow it
#   starts (backend/tests/migrations/test_projection_retention.py);
# - the operator job and the provisioner create them. They can neither use them nor change a policy once set, and
#   Terraform refuses the role of either among those that use keys (clickhouse_passwords.tf);
# - the account administers them (deletion at offboarding is a person's) and cannot use them.
#
# S3 uses the keys too: a tenant's, for the api, worker and gateway roles, and only for an object under that
# tenant's prefix. What each of them may do there is in its lake policy (lake.tf). The gateway needs kms:Decrypt for the
# parts of an upload; it gets it through S3 only, so it still opens no payload. Its lake policy comes with its
# deployment, when `lake_runtimes` names it; the keys name its role from the start, since they keep their policy.
#
# No condition here waits for a new tag to be seen: KMS may take minutes to apply one to authorization, and the job
# finishes a key within seconds. A condition on a key's tag is written so that a missing tag passes.

locals {
  # HORIZON_TENANT_KEY_PATTERN. The environments' api and worker values repeat it (tools/tests/test_tenant_keys.py).
  tenant_key_pattern = "alias/${local.name}-tenant-{tenant_id}"
  # Every tenant's alias and no other: `?` is one character, so `alias/<name>-tenant-grants` does not match.
  tenant_key_aliases = replace(local.tenant_key_pattern, "{tenant_id}", "????????-????-????-????-????????????")
  # Who opens and seals payloads, and who only seals them. Both are empty until the roles are named.
  tenant_key_users   = var.tenant_key_roles == null ? [] : concat([var.tenant_key_roles.api, var.tenant_key_roles.audit_worker], var.tenant_key_roles.workers)
  tenant_key_sealers = var.tenant_key_roles == null ? [] : [var.tenant_key_roles.gateway, var.tenant_key_roles.redrive]
  # Who writes and reads tenants' objects: every one of these through S3 alone.
  tenant_key_lake = var.tenant_key_roles == null ? [] : concat([var.tenant_key_roles.api, var.tenant_key_roles.gateway], var.tenant_key_roles.workers)
  kms_keys        = "arn:aws:kms:${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}:key/*"
}

# The policy of each key, with `{tenant_id}` where what creates it puts the tenant's id.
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

  # The two statements for runtimes allow nothing alone: the role also needs the use or the seal policy below. The roles
  # are matched by name, so a role that is made again keeps its access.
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
      values   = local.tenant_key_users
    }
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:horizon:key_ref"
      values   = [local.tenant_key_pattern]
    }
  }

  statement {
    sid       = "SealersSealForItsTenant"
    effect    = "Allow"
    resources = ["*"]
    actions   = ["kms:GenerateDataKey"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = local.tenant_key_sealers
    }
    condition {
      test     = "StringEquals"
      variable = "kms:EncryptionContext:horizon:key_ref"
      values   = [local.tenant_key_pattern]
    }
  }

  # S3 names the object in the encryption context, unless the object uses an S3 Bucket Key: then it names the bucket,
  # which matches no tenant's prefix, and KMS refuses.
  statement {
    sid       = "S3UsesTheKeyUnderItsTenantsPrefix"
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
      values   = local.tenant_key_lake
    }
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = [local.lake_s3]
    }
    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:aws:s3:arn"
      values   = ["${aws_s3_bucket.lake.arn}/tenant={tenant_id}/*"]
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
      test     = "StringEqualsIfExists"
      variable = "aws:ResourceTag/horizon:environment"
      values   = [var.environment]
    }
  }
}

resource "aws_iam_policy" "tenant_keys_use" {
  name        = "${local.name}-tenant-keys-use"
  description = "Encrypt and decrypt under tenant keys: the api, worker and audit worker workload roles, and no other."
  policy      = data.aws_iam_policy_document.tenant_keys_use.json
}

data "aws_iam_policy_document" "tenant_keys_seal" {
  statement {
    sid       = "SealUnderTenantKeys"
    effect    = "Allow"
    resources = [local.kms_keys]
    actions   = ["kms:GenerateDataKey"]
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
      test     = "StringEqualsIfExists"
      variable = "aws:ResourceTag/horizon:environment"
      values   = [var.environment]
    }
  }
}

resource "aws_iam_policy" "tenant_keys_seal" {
  name        = "${local.name}-tenant-keys-seal"
  description = "Encrypt under tenant keys and decrypt nothing: the workload roles of the ingestion gateway and the re-drive job, and no other."
  policy      = data.aws_iam_policy_document.tenant_keys_seal.json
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

  # CreateKey needs it for the tags. Only a key without them: a tenant key of another environment in the same account
  # keeps its tags, and so do Terraform's own keys, which carry `managed_by`.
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
      test     = "Null"
      variable = "aws:ResourceTag/horizon:environment"
      values   = ["true"]
    }
    condition {
      test     = "Null"
      variable = "aws:ResourceTag/managed_by"
      values   = ["true"]
    }
  }

  statement {
    sid       = "FinishAndCheckTenantKeys"
    effect    = "Allow"
    resources = [local.kms_keys]
    actions   = ["kms:CreateAlias", "kms:DescribeKey", "kms:EnableKeyRotation", "kms:ListResourceTags"]
    condition {
      test     = "StringEqualsIfExists"
      variable = "aws:ResourceTag/horizon:environment"
      values   = [var.environment]
    }
    condition {
      test     = "Null"
      variable = "aws:ResourceTag/managed_by"
      values   = ["true"]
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
  description = "Create tenant keys, and use none: the operator job that creates tenants and the provisioner, and no other."
  policy      = data.aws_iam_policy_document.tenant_keys_provision.json
}
