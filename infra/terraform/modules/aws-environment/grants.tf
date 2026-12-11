# Signed tenant grants (horizon.core.grants, ADR-0016): an HMAC key that never leaves KMS. The API, which starts
# workflows from a verified request, may only make MACs; the worker may only check them, so a compromised worker
# cannot mint a grant for any tenant. The runtimes' workload roles attach these policies when they arrive.

resource "aws_kms_key" "tenant_grants" {
  description              = "${local.name} tenant grant MACs"
  key_usage                = "GENERATE_VERIFY_MAC"
  customer_master_key_spec = "HMAC_256"
  deletion_window_in_days  = 30
  # HMAC keys do not rotate automatically; a new key and a new alias replace it (grants live at most 7 days).
}

resource "aws_kms_alias" "tenant_grants" {
  name          = "alias/${local.name}-tenant-grants"
  target_key_id = aws_kms_key.tenant_grants.key_id
}

data "aws_iam_policy_document" "tenant_grants" {
  for_each = {
    api    = "kms:GenerateMac"
    worker = "kms:VerifyMac"
  }

  statement {
    sid       = "TenantGrants"
    effect    = "Allow"
    actions   = [each.value]
    resources = [aws_kms_key.tenant_grants.arn]
  }
}

resource "aws_iam_policy" "tenant_grants" {
  for_each    = data.aws_iam_policy_document.tenant_grants
  name        = "${local.name}-tenant-grants-${each.key}"
  description = "Tenant grants: the ${each.key} runtime's side (horizon.core.grants)"
  policy      = each.value.json
}
