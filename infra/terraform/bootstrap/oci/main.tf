# One-time OCI tenancy bootstrap for the zero-cost sandbox (ADR-0017,
# docs/01-architecture/13-hosting-substrates-and-sandbox.md §6 and §8).
#
# Creates, with a tenancy administrator's credentials (see ../../README.md):
#   - compartment `horizon-sandbox`, the only place sandbox resources may live;
#   - a quota policy that only allows Always Free capacity in it (A1 shape, 200 GB block);
#   - a budget that alerts on any actual spend;
#   - the Terraform state bucket (native `oci` backend, versioned);
#   - one API-key-only user + group per GitHub environment (sandbox, infra-sandbox),
#     with policies scoped to the compartment;
#   - the node dynamic group External Secrets uses to read OCI Vault.
# Only public key files are read: private keys never enter Terraform state.

terraform {
  required_version = ">= 1.12"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 7.0"
    }
  }
}

provider "oci" {
  region              = var.region
  config_file_profile = var.oci_profile
}

locals {
  compartment = "horizon-sandbox"
  tags        = { project = "horizon", environment = "sandbox", managed_by = "terraform", stack = "bootstrap" }

  # GitHub environment -> OCI identity (one each, never shared).
  ci_identities = {
    deploy = "GitHub Actions, environment `sandbox`: helm deploys into namespace horizon"
    infra  = "GitHub Actions, environment `infra-sandbox`: terraform apply for envs/sandbox"
  }
}

data "oci_objectstorage_namespace" "this" {
  compartment_id = var.tenancy_ocid
}

# --- Compartment and zero-cost guardrails ------------------------------------

resource "oci_identity_compartment" "sandbox" {
  compartment_id = var.tenancy_ocid
  name           = local.compartment
  description    = "Horizon sandbox environment: Always Free capacity only, synthetic data only (ADR-0017)."
  enable_delete  = true
  freeform_tags  = local.tags
}

# Later statements override earlier ones for the same quota: everything is zeroed,
# then only the Always Free allowance is granted back.
resource "oci_limits_quota" "always_free_only" {
  compartment_id = var.tenancy_ocid
  name           = "horizon-sandbox-always-free-only"
  description    = "Only Always Free capacity can be created in horizon-sandbox (ADR-0017)."
  statements = [
    "zero compute-core quotas in compartment ${local.compartment}",
    "set compute-core quota standard-a1-core-count to 4 in compartment ${local.compartment}",
    "zero compute-memory quotas in compartment ${local.compartment}",
    "set compute-memory quota standard-a1-memory-count to 24 in compartment ${local.compartment}",
    "set block-storage quota total-storage-gb to 200 in compartment ${local.compartment}",
  ]
  freeform_tags = local.tags
  depends_on    = [oci_identity_compartment.sandbox]
}

resource "oci_budget_budget" "sandbox" {
  compartment_id = var.tenancy_ocid
  display_name   = "horizon-sandbox-zero-cost"
  description    = "Any actual spend in horizon-sandbox is a defect (ADR-0017)."
  amount         = var.budget_amount
  reset_period   = "MONTHLY"
  target_type    = "COMPARTMENT"
  targets        = [oci_identity_compartment.sandbox.id]
  freeform_tags  = local.tags
}

resource "oci_budget_alert_rule" "any_actual_spend" {
  budget_id      = oci_budget_budget.sandbox.id
  display_name   = "any-actual-spend"
  type           = "ACTUAL"
  threshold_type = "PERCENTAGE"
  threshold      = 1
  recipients     = var.budget_alert_email
  message        = "horizon-sandbox has non-zero spend. Something outside the Always Free allowance exists: find it and remove it (docs/01-architecture/13-hosting-substrates-and-sandbox.md §6)."
}

resource "oci_budget_alert_rule" "forecast_spend" {
  budget_id      = oci_budget_budget.sandbox.id
  display_name   = "forecast-over-budget"
  type           = "FORECAST"
  threshold_type = "PERCENTAGE"
  threshold      = 100
  recipients     = var.budget_alert_email
  message        = "horizon-sandbox is forecast to spend this month."
}

# --- Terraform state -----------------------------------------------------------

resource "oci_objectstorage_bucket" "state" {
  compartment_id = oci_identity_compartment.sandbox.id
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = "horizon-tfstate"
  access_type    = "NoPublicAccess"
  versioning     = "Enabled"
  freeform_tags  = local.tags
}

# --- CI identities (one per GitHub environment) ------------------------------

resource "oci_identity_group" "ci" {
  for_each       = local.ci_identities
  compartment_id = var.tenancy_ocid
  name           = "horizon-gha-${each.key}-sandbox"
  description    = each.value
  freeform_tags  = local.tags
}

resource "oci_identity_user" "ci" {
  for_each       = local.ci_identities
  compartment_id = var.tenancy_ocid
  name           = "horizon-gha-${each.key}-sandbox"
  description    = each.value
  email          = lookup(var.ci_user_emails, each.key, null)
  freeform_tags  = local.tags
}

# API keys only: no console password, auth tokens, S3 keys or SMTP credentials.
resource "oci_identity_user_capabilities_management" "ci" {
  for_each                     = oci_identity_user.ci
  user_id                      = each.value.id
  can_use_api_keys             = true
  can_use_auth_tokens          = false
  can_use_console_password     = false
  can_use_customer_secret_keys = false
  can_use_smtp_credentials     = false
}

resource "oci_identity_user_group_membership" "ci" {
  for_each = oci_identity_user.ci
  user_id  = each.value.id
  group_id = oci_identity_group.ci[each.key].id
}

resource "oci_identity_api_key" "ci" {
  for_each  = oci_identity_user.ci
  user_id   = each.value.id
  key_value = file(pathexpand(var.ci_public_key_files[each.key]))
}

resource "oci_identity_policy" "compartment" {
  compartment_id = oci_identity_compartment.sandbox.id
  name           = "horizon-sandbox-ci"
  description    = "CI identities for the sandbox (docs/01-architecture/13-hosting-substrates-and-sandbox.md §8.1)."
  statements = [
    # terraform apply for envs/sandbox, including the state bucket.
    "Allow group ${oci_identity_group.ci["infra"].name} to manage all-resources in compartment ${local.compartment}",
    # Generate an OKE token; Kubernetes RBAC then limits it to namespace horizon.
    "Allow group ${oci_identity_group.ci["deploy"].name} to use clusters in compartment ${local.compartment}",
    # External Secrets on the nodes (OKE Basic has no workload identity).
    "Allow dynamic-group ${oci_identity_dynamic_group.nodes.name} to read secret-bundles in compartment ${local.compartment}",
  ]
  freeform_tags = local.tags
}

resource "oci_identity_policy" "tenancy" {
  compartment_id = var.tenancy_ocid
  name           = "horizon-sandbox-ci-tenancy"
  description    = "Tenancy-level reads the sandbox infra identity needs (namespace, availability domains)."
  statements = [
    "Allow group ${oci_identity_group.ci["infra"].name} to read objectstorage-namespaces in tenancy",
    "Allow group ${oci_identity_group.ci["infra"].name} to inspect compartments in tenancy",
  ]
  freeform_tags = local.tags
}

resource "oci_identity_dynamic_group" "nodes" {
  compartment_id = var.tenancy_ocid
  name           = "horizon-sandbox-nodes"
  description    = "Worker nodes of the sandbox OKE cluster (every instance in horizon-sandbox)."
  matching_rule  = "ALL {instance.compartment.id = '${oci_identity_compartment.sandbox.id}'}"
  freeform_tags  = local.tags
}
