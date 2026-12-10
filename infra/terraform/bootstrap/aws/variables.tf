variable "region" {
  description = "Primary AWS region (ADR-0010)."
  type        = string
  default     = "sa-east-1"
}

variable "github_repository" {
  description = "owner/name of the repository whose environments may assume the roles."
  type        = string
  default     = "VoryxalSoftworks/forecasting-saas-project"
}

variable "environments" {
  description = "AWS deployment environments (docs/01-architecture/11-infrastructure.md §4). sandbox runs on OCI: see ../oci."
  type        = list(string)
  default     = ["dev", "staging", "production"]
}

variable "state_bucket_name" {
  description = "Override for the Terraform state bucket name."
  type        = string
  default     = null
}
