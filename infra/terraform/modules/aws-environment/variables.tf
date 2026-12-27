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
  description = "IAM role ARNs that may make tenant grant MACs: the api runtime's workload role."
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

variable "tenant_key_users" {
  description = "IAM role ARNs that may use tenant keys: the api and worker runtimes' workload roles."
  type        = list(string)
  default     = []
}
