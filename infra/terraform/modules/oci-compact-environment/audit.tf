# The audit bucket (08-multi-tenancy-and-security §10): each tenant's sealed audit day, written once by the audit
# worker and kept for as long as the audit log (5 years, 02-data-platform §6).
#
# OCI's S3 API takes no per-object Object Lock. A retention rule on the bucket does the same: while it holds, no
# object can be overwritten or deleted. OCI refuses retention rules on a versioned bucket, so this one is not
# versioned; the rule refuses overwrites instead. The rule counts from each object's creation (the seal), so it
# lasts five years and a month: a day's digest outlives its month in the log, as on S3.
#
# Until the rule is locked (`audit_retention_lock_at`), a tenancy administrator can still remove it: the bucket is
# not tamper-proof before that apply. Once locked, nobody can shorten or remove the rule, as in S3's compliance
# mode. OCI makes the lock take effect at least 14 days after it is set, so locking is a separate apply.
#
# The audit worker's user may create and read objects and list the bucket (it holds digests only), never
# overwrite or delete. Its Customer Secret Key is created outside Terraform, as the lake users' are.

locals {
  audit_bucket = "horizon-audit-${var.environment}-${var.region}"
}

resource "oci_objectstorage_bucket" "audit" {
  compartment_id = var.compartment_ocid
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = local.audit_bucket
  access_type    = "NoPublicAccess"
  versioning     = "Disabled"
  kms_key_id     = oci_kms_key.this.id
  freeform_tags  = local.tags

  retention_rules {
    display_name = "audit-log-retention"
    duration {
      time_amount = 1858 # five years and a month, in days
      time_unit   = "DAYS"
    }
    time_rule_locked = var.audit_retention_lock_at
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [oci_identity_policy.object_storage_service]
}

# Digests go 6 years after the seal (infra/lake/retention.json), after the retention rule lets them. Turn the rule off
# while a retention hold keeps months of the log longer than that (docs/04-operations/data-retention.md).
resource "oci_objectstorage_object_lifecycle_policy" "audit" {
  namespace = data.oci_objectstorage_namespace.this.namespace
  bucket    = oci_objectstorage_bucket.audit.name

  rules {
    name        = "digests-delete"
    action      = "DELETE"
    is_enabled  = true
    target      = "objects"
    time_amount = local.lake_retention.audit_digests.delete_after_days
    time_unit   = "DAYS"
    object_name_filter {
      inclusion_prefixes = ["audit/"]
    }
  }

  depends_on = [oci_identity_policy.object_storage_service]
}

resource "oci_identity_group" "audit" {
  compartment_id = var.tenancy_ocid
  name           = "${local.name}-audit-digests"
  description    = "The audit worker's user (infra/lake/policies/audit.json)"
  freeform_tags  = local.tags
}

resource "oci_identity_user" "audit" {
  compartment_id = var.tenancy_ocid
  name           = "${local.name}-audit-digests"
  description    = "S3 API identity of the audit worker; no console password, no API key"
  freeform_tags  = local.tags
}

resource "oci_identity_user_group_membership" "audit" {
  group_id = oci_identity_group.audit.id
  user_id  = oci_identity_user.audit.id
}

resource "oci_identity_user_capabilities_management" "audit" {
  user_id = oci_identity_user.audit.id

  can_use_api_keys             = false
  can_use_auth_tokens          = false
  can_use_console_password     = false
  can_use_customer_secret_keys = true
  can_use_smtp_credentials     = false
}

resource "oci_identity_policy" "audit" {
  compartment_id = var.compartment_ocid
  name           = "${local.name}-audit-digests"
  description    = "Audit bucket access of the audit worker (infra/lake/policies/audit.json)"
  statements = [
    "Allow group id ${oci_identity_group.audit.id} to read buckets in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.audit_bucket}'",
    "Allow group id ${oci_identity_group.audit.id} to inspect objects in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.audit_bucket}'",
    "Allow group id ${oci_identity_group.audit.id} to manage objects in compartment id ${var.compartment_ocid} where all {target.bucket.name = '${local.audit_bucket}', target.object.name = /audit/*/, any {request.permission = 'OBJECT_CREATE', request.permission = 'OBJECT_READ'}}",
  ]
  freeform_tags = local.tags
}

# The certificates of erasure (infra/lake/policies/certificate.json), for the job that erases a closed tenant.
resource "oci_identity_policy" "certificate" {
  compartment_id = var.compartment_ocid
  name           = "${local.name}-erasure-certificates"
  description    = "Certificates of erasure in the audit bucket (infra/lake/policies/certificate.json)"
  statements = [
    "Allow group id ${oci_identity_group.lake["offboard"].id} to manage objects in compartment id ${var.compartment_ocid} where all {target.bucket.name = '${local.audit_bucket}', target.object.name = /audit/*/certificate-*/, any {request.permission = 'OBJECT_CREATE', request.permission = 'OBJECT_READ'}}",
  ]
  freeform_tags = local.tags
}
