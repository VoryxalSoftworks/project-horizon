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
  value = { for k, b in oci_objectstorage_bucket.this : k => b.name }
}

output "vault_id" {
  value = oci_kms_vault.this.id
}

output "envelope_key_id" {
  value = oci_kms_key.this.id
}
