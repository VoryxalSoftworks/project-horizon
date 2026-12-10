# Every value below is an identifier, not a secret: set them as GitHub environment
# variables as listed in ../../README.md.

output "tenancy_ocid" {
  value = var.tenancy_ocid
}

output "region" {
  value = var.region
}

output "compartment_ocid" {
  value = oci_identity_compartment.sandbox.id
}

output "state_bucket" {
  value = oci_objectstorage_bucket.state.name
}

output "state_namespace" {
  value = data.oci_objectstorage_namespace.this.namespace
}

output "ci_user_ocids" {
  description = "deploy -> OCI_USER_OCID on `sandbox` (and OCI_DEPLOY_USER_OCID on `infra-sandbox`); infra -> OCI_USER_OCID on `infra-sandbox`."
  value       = { for k, u in oci_identity_user.ci : k => u.id }
}

output "ci_key_fingerprints" {
  description = "OCI_KEY_FINGERPRINT on the matching GitHub environment."
  value       = { for k, key in oci_identity_api_key.ci : k => key.fingerprint }
}
