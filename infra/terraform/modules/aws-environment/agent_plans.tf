# The key that signs the job plans of Bridge Agents (horizon.modules.ingestion, #507): what an agent may read of a
# customer's database. The API signs a plan when a tenant admin approves a mapping. The ingestion gateway hands plans out
# and must never be a signer: a gateway that is taken over then cannot make a plan.
#
# As with the grant key, the key policy names the runtimes itself, so no other IAM policy in the account can use the key.

data "aws_iam_policy_document" "agent_plans_key" {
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
    for_each = length(var.agent_plan_signers) > 0 ? [1] : []
    content {
      sid       = "SignersSignPlans"
      effect    = "Allow"
      actions   = ["kms:Sign"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = var.agent_plan_signers
      }
      condition {
        test     = "StringEquals"
        variable = "kms:SigningAlgorithm"
        values   = ["ECDSA_SHA_256"]
      }
    }
  }

  dynamic "statement" {
    for_each = length(var.agent_plan_signers) > 0 ? [1] : []
    content {
      sid       = "SignersReadThePublicKey"
      effect    = "Allow"
      actions   = ["kms:GetPublicKey"]
      resources = ["*"]
      principals {
        type        = "AWS"
        identifiers = var.agent_plan_signers
      }
    }
  }
}

resource "aws_kms_key" "agent_plans" {
  description              = "${local.name} Bridge Agent job plan signatures"
  key_usage                = "SIGN_VERIFY"
  customer_master_key_spec = "ECC_NIST_P256"
  deletion_window_in_days  = 30
  policy                   = data.aws_iam_policy_document.agent_plans_key.json
  # Asymmetric keys do not rotate automatically. Agents trust a key by its fingerprint: before a new key takes the
  # alias, `horizon-agent trust` gives its fingerprint to each agent. The API shows only the key in use; for the next:
  # aws kms get-public-key --key-id <id> --query PublicKey --output text | base64 -d | openssl dgst -sha256 -binary |
  # base32 | tr -d = | tr A-Z a-z
}

resource "aws_kms_alias" "agent_plans" {
  name          = "alias/${local.name}-agent-plans"
  target_key_id = aws_kms_key.agent_plans.key_id
}
