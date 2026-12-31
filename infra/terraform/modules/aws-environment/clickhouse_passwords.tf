# The passwords of tenants' ClickHouse users (horizon.core.clickhouse, 08-multi-tenancy-and-security §4.3): each is an
# HMAC of the user's name under this key, which never leaves KMS. Nobody stores one. Whoever may make these MACs can sign
# in as any tenant's ClickHouse user, so the key policy names each of them:
# - the api, and the workers that read or load ClickHouse;
# - the operator job, which creates tenants with their users;
# - the migration job, which makes the users that are no tenant's where there are none.
# The provisioner, which creates tenants too, is not one of them: a worker makes the users of its tenants (ADR-0031).
#
# As with the grants' key, no IAM policy elsewhere in the account can use it: the account keeps its administration, never
# its use. Until the roles are named nobody can make a password.

locals {
  # The jobs that create tenants, or prepare their stores. They make passwords.
  tenant_makers = var.clickhouse_password_roles == null ? [] : [
    var.clickhouse_password_roles.operator, var.clickhouse_password_roles.migrations,
  ]
  # None of these may use a tenant's key.
  tenant_key_strangers = concat(local.tenant_makers, var.provisioner_role == null ? [] : [var.provisioner_role])
  clickhouse_password_makers = var.clickhouse_password_roles == null ? [] : distinct(concat(
    [var.clickhouse_password_roles.api], var.clickhouse_password_roles.workers, local.tenant_makers,
  ))
}

data "aws_iam_policy_document" "clickhouse_passwords_key" {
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
    for_each = length(local.clickhouse_password_makers) > 0 ? [1] : []
    content {
      sid       = "NamedRolesMakeMacs"
      effect    = "Allow"
      actions   = ["kms:GenerateMac"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = local.clickhouse_password_makers
      }
      condition {
        test     = "StringEquals"
        variable = "kms:MacAlgorithm"
        values   = ["HMAC_SHA_256"]
      }
    }
  }
}

resource "aws_kms_key" "clickhouse_passwords" {
  description              = "${local.name} ClickHouse passwords of tenants"
  key_usage                = "GENERATE_VERIFY_MAC"
  customer_master_key_spec = "HMAC_256"
  deletion_window_in_days  = 30
  policy                   = data.aws_iam_policy_document.clickhouse_passwords_key.json
  # A rotation is a new HORIZON_CH_PASSWORD_VERSION under the same key (08 §4.3). Without this key every password is
  # lost: `admin clickhouse-identities` then gives each user a new one, under a new key.

  lifecycle {
    # What creates tenants' keys can use none of them (tenant_keys.tf).
    precondition {
      condition     = length(setintersection(local.tenant_key_strangers, concat(local.tenant_key_users, local.tenant_key_sealers, local.tenant_key_lake))) == 0
      error_message = "The operator job, the provisioner and the migration job use no tenant's key: name none of their roles in tenant_key_roles."
    }
    # A key keeps the policy it was made with, so the check above comes before the first one: tenant_key_policy, without
    # which no key is made, exists only from the apply that names both.
    precondition {
      condition     = var.tenant_key_roles == null || (var.clickhouse_password_roles != null && var.provisioner_role != null)
      error_message = "Name clickhouse_password_roles and provisioner_role with tenant_key_roles: Terraform then checks that what creates tenants' keys uses none."
    }
    # It creates tenants and reads none of them.
    precondition {
      condition     = var.provisioner_role == null || !contains(local.clickhouse_password_makers, coalesce(var.provisioner_role, "none"))
      error_message = "The provisioner makes no ClickHouse password: its role is in none of clickhouse_password_roles."
    }
  }
}

resource "aws_kms_alias" "clickhouse_passwords" {
  name          = "alias/${local.name}-clickhouse"
  target_key_id = aws_kms_key.clickhouse_passwords.key_id
}
