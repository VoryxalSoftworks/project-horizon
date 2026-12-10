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
