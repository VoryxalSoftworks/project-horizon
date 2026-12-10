variable "tenancy_ocid" {
  description = "OCID of the OCI tenancy (Profile > Tenancy in the console)."
  type        = string
}

variable "region" {
  description = "Home region of the tenancy. Always Free capacity exists only there; São Paulo keeps data in Brazil (ADR-0010, ADR-0017)."
  type        = string
  default     = "sa-saopaulo-1"
}

variable "oci_profile" {
  description = "Profile in ~/.oci/config holding the tenancy administrator's API key."
  type        = string
  default     = "DEFAULT"
}

variable "ci_public_key_files" {
  description = "Paths to the PEM public keys of the CI users, generated on the administrator's machine (see ../../README.md). Private keys go only into GitHub environment secrets."
  type = object({
    deploy = string
    infra  = string
  })
}

variable "ci_user_emails" {
  description = "Optional contact emails for the CI users (tenancies with identity domains may require one)."
  type        = map(string)
  default     = {}
}

variable "budget_alert_email" {
  description = "Who is told about any spend in the sandbox compartment (the cloud-devops mailbox)."
  type        = string
}

variable "budget_amount" {
  description = "Monthly budget, in the tenancy's billing currency. Any actual spend alerts (1 % threshold)."
  type        = number
  default     = 1
}
