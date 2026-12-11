# Horizon sandbox environment: oci-compact substrate on OCI Always Free (ADR-0017).
# Applied by .github/workflows/infra-sandbox.yml through the infra-sandbox GitHub
# environment; state lives in the bucket created by bootstrap/oci.

terraform {
  required_version = ">= 1.12"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 7.0"
    }
  }
  # Partial configuration: bucket, namespace and region are passed by CI with -backend-config.
  # The native oci backend locks state with a lock object in the same bucket.
  backend "oci" {
    key = "horizon/sandbox/terraform.tfstate"
  }
}

# Authenticates with the OCI CLI profile CI writes from the infra-sandbox environment.
provider "oci" {
  region = var.region
}

variable "region" {
  type    = string
  default = "sa-saopaulo-1"
}

variable "tenancy_ocid" {
  type = string
}

variable "compartment_ocid" {
  type = string
}

module "environment" {
  source = "../../modules/oci-compact-environment"

  environment      = "sandbox"
  region           = var.region
  tenancy_ocid     = var.tenancy_ocid
  compartment_ocid = var.compartment_ocid
  vcn_cidr         = "10.30.0.0/16"
  node_count       = 2
  node_ocpus       = 2
  node_memory_gbs  = 12
}

output "cluster_id" {
  value = module.environment.cluster_id
}

output "cluster_name" {
  value = module.environment.cluster_name
}

output "buckets" {
  value = module.environment.buckets
}

output "vault_id" {
  value = module.environment.vault_id
}
