# Copy to terraform.tfvars (git-ignored) and fill in. See ../../README.md.
tenancy_ocid       = "ocid1.tenancy.oc1..replace-me"
region             = "sa-saopaulo-1"
budget_alert_email = "cloud-devops@example.com"

# Public halves only. The .pem files are git-ignored; keep them outside the repository.
ci_public_key_files = {
  deploy = "~/.oci/horizon-gha-deploy-sandbox.pub.pem"
  infra  = "~/.oci/horizon-gha-infra-sandbox.pub.pem"
}
