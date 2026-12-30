variable "environment" {
  type = string
}

variable "vpc_cidr" {
  type = string
}

variable "single_nat_gateway" {
  description = "One NAT gateway instead of one per AZ (cheaper, less resilient)."
  type        = bool
  default     = true
}

variable "kubernetes_version" {
  type    = string
  default = "1.31"
}

variable "api_allowed_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "app_instance_types" {
  type    = list(string)
  default = ["t4g.large"]
}

variable "app_min_nodes" {
  type    = number
  default = 2
}

variable "app_max_nodes" {
  type    = number
  default = 4
}

variable "tenant_grant_issuers" {
  description = "IAM role ARNs that may make tenant grant MACs: the workload roles of the api, the ingestion gateway and the re-drive job (tenant_key_roles.redrive)."
  type        = list(string)
  default     = []
}

variable "tenant_grant_verifiers" {
  description = "IAM role ARNs that may check tenant grant MACs: the worker runtime's workload role."
  type        = list(string)
  default     = []
}

variable "agent_plan_signers" {
  description = "IAM role ARNs that may sign Bridge Agents' job plans: the api runtime's workload role, never the gateway's."
  type        = list(string)
  default     = []
}

variable "clickhouse_password_roles" {
  description = "IAM role ARNs that make the passwords of tenants' ClickHouse users: `api`, `workers` (those with ClickHouse: the shared pod's, projection and billing), `operator`, the job that creates tenants, and `migrations`, the migration job. The roles have to exist. The last two may not be in tenant_key_roles."
  type = object({
    api        = string
    workers    = list(string)
    operator   = string
    migrations = string
  })
  default = null

  validation {
    condition = var.clickhouse_password_roles == null ? true : alltrue([
      for arn in concat([var.clickhouse_password_roles.api, var.clickhouse_password_roles.operator, var.clickhouse_password_roles.migrations], var.clickhouse_password_roles.workers) :
      can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", arn))
    ])
    error_message = "Each of clickhouse_password_roles is the ARN of one IAM role, without wildcards."
  }
}

variable "provisioner_role" {
  description = "IAM role ARN of the provisioner, which creates tenants' keys. It uses none, and makes no ClickHouse password: Terraform refuses it in tenant_key_roles and in clickhouse_password_roles."
  type        = string
  default     = null

  validation {
    condition     = var.provisioner_role == null ? true : can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", var.provisioner_role))
    error_message = "provisioner_role is the ARN of one IAM role, without wildcards."
  }
}

variable "tenant_key_roles" {
  description = "IAM role ARNs that may use tenant keys, by runtime: `api`, `workers` (every worker but the audit worker; Terraform cannot tell if one is missing) and `audit_worker` make and unwrap data keys; `gateway`, the ingestion gateway, and `redrive`, the job that runs `admin projection-redrive`, only make them. Through S3, for the tenant's own objects, `api`, `workers` and `gateway` do both. A role need not exist yet: the keys match it by name."
  type = object({
    api          = string
    workers      = list(string)
    audit_worker = string
    gateway      = string
    redrive      = string
  })
  default = null

  # A key keeps the policy it was made with, so a mistake here would reach every tenant. ArnEquals matches wildcards.
  validation {
    condition = var.tenant_key_roles == null ? true : alltrue([
      for arn in concat([var.tenant_key_roles.api, var.tenant_key_roles.audit_worker, var.tenant_key_roles.gateway, var.tenant_key_roles.redrive], var.tenant_key_roles.workers) :
      can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", arn))
    ])
    error_message = "Each of tenant_key_roles is the ARN of one IAM role, without wildcards."
  }
  validation {
    condition = var.tenant_key_roles == null ? true : (
      length(var.tenant_key_roles.workers) > 0 &&
      !contains(concat([var.tenant_key_roles.api, var.tenant_key_roles.audit_worker], var.tenant_key_roles.workers), var.tenant_key_roles.gateway) &&
      !contains(concat([var.tenant_key_roles.api, var.tenant_key_roles.audit_worker, var.tenant_key_roles.gateway], var.tenant_key_roles.workers), var.tenant_key_roles.redrive)
    )
    error_message = "tenant_key_roles names at least one worker, and the roles of the gateway and of the re-drive job are each no other's."
  }
}
