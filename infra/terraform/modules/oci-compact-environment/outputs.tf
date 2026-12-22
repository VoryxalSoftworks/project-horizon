output "cluster_id" {
  description = "Set as OKE_CLUSTER_ID on the matching GitHub environment."
  value       = oci_containerengine_cluster.this.id
}

output "cluster_name" {
  value = oci_containerengine_cluster.this.name
}

output "object_storage_namespace" {
  value = data.oci_objectstorage_namespace.this.namespace
}

output "buckets" {
  value = merge({ for k, b in oci_objectstorage_bucket.this : k => b.name }, { lake = oci_objectstorage_bucket.lake.name })
}

output "vault_id" {
  value = oci_kms_vault.this.id
}

output "envelope_key_id" {
  value = oci_kms_key.this.id
}

output "lake_groups" {
  description = "The IAM group of each runtime's lake user. Its Customer Secret Key reaches the pods through External Secrets."
  value       = { for runtime, group in oci_identity_group.lake : runtime => group.name }
}

output "audit_bucket" {
  description = "HORIZON_S3_BUCKET of the audit worker."
  value       = oci_objectstorage_bucket.audit.name
}

output "audit_group" {
  description = "The audit worker's IAM group. Its Customer Secret Key reaches the pod through External Secrets."
  value       = oci_identity_group.audit.name
}
