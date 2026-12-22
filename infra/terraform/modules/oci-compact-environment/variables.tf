variable "environment" {
  type = string
}

variable "tenancy_ocid" {
  description = "Needed to list availability domains."
  type        = string
}

variable "compartment_ocid" {
  description = "The environment's compartment, created by bootstrap/oci."
  type        = string
}

variable "vcn_cidr" {
  type    = string
  default = "10.30.0.0/16"
}

variable "kubernetes_version" {
  description = "OKE version, as listed by `oci ce cluster-options get --cluster-option-id all`. Follows the version used in dev."
  type        = string
  default     = "v1.34.1"
}

variable "api_allowed_cidrs" {
  description = "Who may reach the Kubernetes API (authentication is still required)."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "node_count" {
  type    = number
  default = 2
}

variable "node_ocpus" {
  type    = number
  default = 2
}

variable "node_memory_gbs" {
  type    = number
  default = 12
}

variable "boot_volume_gbs" {
  description = "50 GB is the OCI minimum; 2 boot volumes + 2 × 50 GB persistent volumes = the 200 GB free allowance."
  type        = number
  default     = 50
}

variable "region" {
  description = "The region of the environment: part of the lake bucket name, and the Object Storage service principal."
  type        = string
}

variable "audit_retention_lock_at" {
  description = "When the audit bucket's retention rule locks (RFC 3339, at least 14 days after it is set). Locked, nobody can shorten or remove it; null leaves it unlocked."
  type        = string
  default     = null
}
