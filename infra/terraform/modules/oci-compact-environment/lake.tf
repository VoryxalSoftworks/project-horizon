# The lake (02-data-platform §3) on OCI Object Storage through its S3-compatible API: private, versioned,
# encrypted with the environment's Vault key, with the lifecycle and per-runtime access of infra/lake, the one
# definition the local stack and AWS read too.
#
# Differences from S3, both from the OCI S3 API:
# - No object tags: the lifecycle matches `tenant=*/<class>/*` name patterns, and the runtimes run with
#   HORIZON_S3_OBJECT_TAGS=false.
# - Listing cannot be limited to a prefix: the worker may list the whole lake bucket (names only). A listing
#   limited to any other prefix is dropped rather than widened, since the bucket's names include tenant ids: the
#   benchmark identity reads known keys and never lists.
# - Name patterns take `*` only at the start or end: `tenant=*/raw/*` is written `/*/raw/*/`, "contains /raw/".
#   horizon.core.lake never puts a data class name deeper in a key, so the two match the same keys. A grant
#   outside tenant prefixes, such as `benchmarks/public/*`, is its own name prefix: `/benchmarks/public/*/`,
#   "starts with benchmarks/public/".
#
# Each runtime authenticates as its own IAM user with a Customer Secret Key (the S3 API takes no instance or
# workload principal). Keys are created outside Terraform, so none lands in the state, and reach the pods through
# External Secrets.

locals {
  lake_bucket    = "horizon-lake-${var.environment}-${var.region}"
  lake_retention = jsondecode(file("${path.module}/../../../lake/retention.json"))
  lake_runtimes  = toset(["api", "worker", "benchmark", "offboard"])
  # What each identity is, in resource descriptions: the last two are not runtimes.
  lake_holder = { for runtime in local.lake_runtimes : runtime => lookup({ benchmark = "benchmark harness", offboard = "job that erases a closed tenant" }, runtime, "${runtime} runtime") }

  # S3 actions of infra/lake/policies → OCI Object Storage permissions.
  lake_object_permissions = {
    "s3:PutObject"    = ["OBJECT_CREATE", "OBJECT_OVERWRITE"]
    "s3:GetObject"    = ["OBJECT_READ"]
    "s3:DeleteObject" = ["OBJECT_DELETE"]
  }
  lake_policy = {
    for runtime in local.lake_runtimes : runtime => jsondecode(templatefile(
      "${path.module}/../../../lake/policies/${runtime}.json", { bucket = local.lake_bucket }
    ))
  }
  # One statement per runtime, object pattern and permission set.
  lake_statements = {
    for runtime in local.lake_runtimes : runtime => flatten([
      for statement in local.lake_policy[runtime].Statement : [
        # `tenant=*/<class>/*` → "contains /<class>/", `tenant=*/*` → "starts with tenant="; a prefix outside the tenants (`models/*`) → "starts with".
        for path in [
          for resource in statement.Resource : trimprefix(resource, "arn:aws:s3:::${local.lake_bucket}/")
          if startswith(resource, "arn:aws:s3:::${local.lake_bucket}/")
          ] : {
          pattern = path == "tenant=*/*" ? "/tenant=*/" : startswith(path, "tenant=*/") ? "/*/${split("/", path)[1]}/*/" : "/${path}/"
          permissions = distinct(flatten([
            for action in statement.Action : lookup(local.lake_object_permissions, action, [])
          ]))
        }
      ] if statement.Effect == "Allow" # OCI has no deny: what is not allowed is refused, a delete of a version too
    ])
  }
  lake_lists = { for runtime in local.lake_runtimes : runtime => anytrue([
    for statement in local.lake_policy[runtime].Statement : contains(statement.Action, "s3:ListBucket") && alltrue([
      for prefix in try(statement.Condition.StringLike["s3:prefix"], [""]) : startswith(prefix, "tenant=")
    ])
  ]) }
}

moved {
  from = oci_objectstorage_bucket.this["lake"]
  to   = oci_objectstorage_bucket.lake
}

resource "oci_objectstorage_bucket" "lake" {
  compartment_id = var.compartment_ocid
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = local.lake_bucket
  access_type    = "NoPublicAccess"
  versioning     = "Enabled"
  kms_key_id     = oci_kms_key.this.id
  freeform_tags  = local.tags

  depends_on = [oci_identity_policy.object_storage_service]
}

# Object Storage itself encrypts with the Vault key and runs the lifecycle.
resource "oci_identity_policy" "object_storage_service" {
  compartment_id = var.compartment_ocid
  name           = "${local.name}-object-storage-service"
  description    = "Object Storage encrypts the lake with the environment key and applies the lifecycles"
  statements = [
    "Allow service objectstorage-${var.region} to use keys in compartment id ${var.compartment_ocid} where target.key.id = '${oci_kms_key.this.id}'",
    "Allow service objectstorage-${var.region} to manage object-family in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.lake_bucket}'",
    # The audit bucket's lifecycle too (audit.tf). Its retention rule binds the service: nothing goes while it holds.
    "Allow service objectstorage-${var.region} to manage object-family in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.audit_bucket}'",
  ]
  freeform_tags = local.tags
}

resource "oci_objectstorage_object_lifecycle_policy" "lake" {
  namespace = data.oci_objectstorage_namespace.this.namespace
  bucket    = oci_objectstorage_bucket.lake.name

  dynamic "rules" {
    for_each = local.lake_retention.classes
    content {
      name        = "class-${rules.key}-delete"
      action      = "DELETE"
      is_enabled  = true
      target      = "objects"
      time_amount = rules.value.delete_after_days
      time_unit   = "DAYS"
      object_name_filter {
        inclusion_patterns = ["tenant=*/${rules.key}/*"] # lifecycle patterns take `*` anywhere
      }
    }
  }

  dynamic "rules" {
    for_each = { for name, rule in local.lake_retention.classes : name => rule if can(rule.infrequent_access_after_days) }
    content {
      name        = "class-${rules.key}-infrequent-access"
      action      = "INFREQUENT_ACCESS"
      is_enabled  = true
      target      = "objects"
      time_amount = rules.value.infrequent_access_after_days
      time_unit   = "DAYS"
      object_name_filter {
        inclusion_patterns = ["tenant=*/${rules.key}/*"]
      }
    }
  }

  rules {
    name        = "every-object-previous-versions"
    action      = "DELETE"
    is_enabled  = true
    target      = "previous-object-versions"
    time_amount = local.lake_retention.noncurrent_version_after_days
    time_unit   = "DAYS"
  }

  rules {
    name        = "every-object-incomplete-uploads"
    action      = "ABORT"
    is_enabled  = true
    target      = "multipart-uploads"
    time_amount = local.lake_retention.incomplete_multipart_upload_after_days
    time_unit   = "DAYS"
  }

  depends_on = [oci_identity_policy.object_storage_service]
}

resource "oci_identity_group" "lake" {
  for_each       = local.lake_runtimes
  compartment_id = var.tenancy_ocid
  name           = "${local.name}-lake-${each.key}"
  description    = "The ${local.lake_holder[each.key]}'s lake user (infra/lake/policies/${each.key}.json)"
  freeform_tags  = local.tags
}

resource "oci_identity_user" "lake" {
  for_each       = local.lake_runtimes
  compartment_id = var.tenancy_ocid
  name           = "${local.name}-lake-${each.key}"
  description    = "S3 API identity of the ${local.lake_holder[each.key]}; no console password, no API key"
  freeform_tags  = local.tags
}

resource "oci_identity_user_group_membership" "lake" {
  for_each = local.lake_runtimes
  group_id = oci_identity_group.lake[each.key].id
  user_id  = oci_identity_user.lake[each.key].id
}

resource "oci_identity_user_capabilities_management" "lake" {
  for_each = local.lake_runtimes
  user_id  = oci_identity_user.lake[each.key].id

  can_use_api_keys             = false
  can_use_auth_tokens          = false
  can_use_console_password     = false
  can_use_customer_secret_keys = true
  can_use_smtp_credentials     = false
}

resource "oci_identity_policy" "lake" {
  for_each       = local.lake_runtimes
  compartment_id = var.compartment_ocid
  name           = "${local.name}-lake-${each.key}"
  description    = "Lake access of the ${local.lake_holder[each.key]} (infra/lake/policies/${each.key}.json)"
  statements = concat(
    [
      "Allow group id ${oci_identity_group.lake[each.key].id} to read buckets in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.lake_bucket}'",
    ],
    local.lake_lists[each.key] ? [
      "Allow group id ${oci_identity_group.lake[each.key].id} to inspect objects in compartment id ${var.compartment_ocid} where target.bucket.name = '${local.lake_bucket}'",
    ] : [],
    [
      for grant in local.lake_statements[each.key] :
      "Allow group id ${oci_identity_group.lake[each.key].id} to manage objects in compartment id ${var.compartment_ocid} where all {target.bucket.name = '${local.lake_bucket}', target.object.name = ${grant.pattern}, any {${join(", ", [for p in grant.permissions : "request.permission = '${p}'"])}}}"
      if length(grant.permissions) > 0
    ],
  )
  freeform_tags = local.tags
}
