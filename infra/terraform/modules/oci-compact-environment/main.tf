# oci-compact substrate: one OKE Basic cluster on Always Free Ampere A1 nodes, plus the
# object storage and vault the in-cluster data services use
# (docs/01-architecture/13-hosting-substrates-and-sandbox.md §4.2).
#
# Data services themselves (CloudNativePG, ClickHouse, Valkey, Temporal, Keycloak, KubeRay)
# are installed in the cluster by their own work item, not by Terraform.

terraform {
  required_version = ">= 1.6"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 7.0"
    }
  }
}

locals {
  name = "horizon-${var.environment}"
  tags = { project = "horizon", environment = var.environment, substrate = "oci-compact", managed_by = "terraform" }

  api_cidr   = cidrsubnet(var.vcn_cidr, 12, 0) # /28: Kubernetes API endpoint
  lb_cidr    = cidrsubnet(var.vcn_cidr, 8, 1)  # /24: network load balancer
  nodes_cidr = cidrsubnet(var.vcn_cidr, 8, 10) # /24: worker nodes (private)

  oci_services_cidr = data.oci_core_services.all.services[0].cidr_block
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.tenancy_ocid
}

data "oci_core_services" "all" {
  filter {
    name   = "name"
    values = ["All .* Services In Oracle Services Network"]
    regex  = true
  }
}

# --- Network -------------------------------------------------------------------

resource "oci_core_vcn" "this" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = [var.vcn_cidr]
  display_name   = local.name
  dns_label      = substr(replace("horizon${var.environment}", "-", ""), 0, 15)
  freeform_tags  = local.tags
}

resource "oci_core_internet_gateway" "this" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-igw"
  enabled        = true
  freeform_tags  = local.tags
}

resource "oci_core_nat_gateway" "this" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-nat"
  freeform_tags  = local.tags
}

resource "oci_core_service_gateway" "this" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-sgw"
  services {
    service_id = data.oci_core_services.all.services[0].id
  }
  freeform_tags = local.tags
}

resource "oci_core_route_table" "public" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-public"
  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.this.id
  }
  freeform_tags = local.tags
}

resource "oci_core_route_table" "private" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-private"
  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_nat_gateway.this.id
  }
  route_rules {
    destination       = local.oci_services_cidr
    destination_type  = "SERVICE_CIDR_BLOCK"
    network_entity_id = oci_core_service_gateway.this.id
  }
  freeform_tags = local.tags
}

# Kubernetes API endpoint: 6443 from the allowed CIDRs (GitHub-hosted runners need it,
# as with the EKS public endpoint); 6443 and 12250 from the nodes.
resource "oci_core_security_list" "api" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-api"

  dynamic "ingress_security_rules" {
    for_each = var.api_allowed_cidrs
    content {
      protocol    = "6"
      source      = ingress_security_rules.value
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = 6443
        max = 6443
      }
    }
  }
  dynamic "ingress_security_rules" {
    for_each = [6443, 12250]
    content {
      protocol    = "6"
      source      = local.nodes_cidr
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = ingress_security_rules.value
        max = ingress_security_rules.value
      }
    }
  }
  ingress_security_rules {
    protocol    = "1"
    source      = local.nodes_cidr
    source_type = "CIDR_BLOCK"
    icmp_options {
      type = 3
      code = 4
    }
  }

  egress_security_rules {
    protocol         = "6"
    destination      = local.oci_services_cidr
    destination_type = "SERVICE_CIDR_BLOCK"
  }
  egress_security_rules {
    protocol         = "all"
    destination      = local.nodes_cidr
    destination_type = "CIDR_BLOCK"
  }
  freeform_tags = local.tags
}

# Worker nodes: everything inside the node subnet, the control plane, and node ports
# from the load balancer subnet only.
resource "oci_core_security_list" "nodes" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-nodes"

  ingress_security_rules {
    protocol    = "all"
    source      = local.nodes_cidr
    source_type = "CIDR_BLOCK"
  }
  ingress_security_rules {
    protocol    = "6"
    source      = local.api_cidr
    source_type = "CIDR_BLOCK"
  }
  ingress_security_rules {
    protocol    = "1"
    source      = "0.0.0.0/0"
    source_type = "CIDR_BLOCK"
    icmp_options {
      type = 3
      code = 4
    }
  }
  dynamic "ingress_security_rules" {
    for_each = [{ min = 30000, max = 32767 }, { min = 10256, max = 10256 }]
    content {
      protocol    = "6"
      source      = local.lb_cidr
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = ingress_security_rules.value.min
        max = ingress_security_rules.value.max
      }
    }
  }

  egress_security_rules {
    protocol         = "all"
    destination      = "0.0.0.0/0"
    destination_type = "CIDR_BLOCK"
  }
  freeform_tags = local.tags
}

# Network load balancer: HTTP (redirect only) and HTTPS from anywhere, to node ports.
resource "oci_core_security_list" "lb" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.this.id
  display_name   = "${local.name}-lb"

  dynamic "ingress_security_rules" {
    for_each = [80, 443]
    content {
      protocol    = "6"
      source      = "0.0.0.0/0"
      source_type = "CIDR_BLOCK"
      tcp_options {
        min = ingress_security_rules.value
        max = ingress_security_rules.value
      }
    }
  }
  dynamic "egress_security_rules" {
    for_each = [{ min = 30000, max = 32767 }, { min = 10256, max = 10256 }]
    content {
      protocol         = "6"
      destination      = local.nodes_cidr
      destination_type = "CIDR_BLOCK"
      tcp_options {
        min = egress_security_rules.value.min
        max = egress_security_rules.value.max
      }
    }
  }
  freeform_tags = local.tags
}

resource "oci_core_subnet" "api" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = local.api_cidr
  display_name               = "${local.name}-api"
  dns_label                  = "api"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.api.id]
  prohibit_public_ip_on_vnic = false
  freeform_tags              = local.tags
}

resource "oci_core_subnet" "lb" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = local.lb_cidr
  display_name               = "${local.name}-lb"
  dns_label                  = "lb"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.lb.id]
  prohibit_public_ip_on_vnic = false
  freeform_tags              = local.tags
}

resource "oci_core_subnet" "nodes" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = local.nodes_cidr
  display_name               = "${local.name}-nodes"
  dns_label                  = "nodes"
  route_table_id             = oci_core_route_table.private.id
  security_list_ids          = [oci_core_security_list.nodes.id]
  prohibit_public_ip_on_vnic = true
  freeform_tags              = local.tags
}

# --- Kubernetes ----------------------------------------------------------------

# BASIC_CLUSTER: the control plane is free. Enhanced clusters (workload identity,
# add-on management) are billed per cluster-hour; see ADR-0017 for what that trades away.
resource "oci_containerengine_cluster" "this" {
  compartment_id     = var.compartment_ocid
  name               = local.name
  kubernetes_version = var.kubernetes_version
  vcn_id             = oci_core_vcn.this.id
  type               = "BASIC_CLUSTER"

  cluster_pod_network_options {
    cni_type = "FLANNEL_OVERLAY"
  }

  endpoint_config {
    is_public_ip_enabled = true
    subnet_id            = oci_core_subnet.api.id
  }

  options {
    service_lb_subnet_ids = [oci_core_subnet.lb.id]
    kubernetes_network_config {
      pods_cidr     = "10.244.0.0/16"
      services_cidr = "10.96.0.0/16"
    }
  }

  freeform_tags = local.tags
}

data "oci_containerengine_node_pool_option" "this" {
  node_pool_option_id = oci_containerengine_cluster.this.id
  compartment_id      = var.compartment_ocid
}

locals {
  # Latest OKE-optimised Oracle Linux image for arm64 matching the cluster version.
  node_images = [
    for s in data.oci_containerengine_node_pool_option.this.sources : s.image_id
    if strcontains(s.source_name, "aarch64") &&
    strcontains(s.source_name, "OKE-${trimprefix(var.kubernetes_version, "v")}") &&
    !strcontains(s.source_name, "GPU")
  ]
}

resource "oci_containerengine_node_pool" "a1" {
  compartment_id     = var.compartment_ocid
  cluster_id         = oci_containerengine_cluster.this.id
  name               = "${local.name}-a1"
  kubernetes_version = var.kubernetes_version

  # Always Free: 4 OCPU and 24 GB of A1 per tenancy in total (quota-enforced).
  node_shape = "VM.Standard.A1.Flex"
  node_shape_config {
    ocpus         = var.node_ocpus
    memory_in_gbs = var.node_memory_gbs
  }

  node_source_details {
    source_type             = "IMAGE"
    image_id                = local.node_images[0]
    boot_volume_size_in_gbs = var.boot_volume_gbs
  }

  node_config_details {
    size = var.node_count
    dynamic "placement_configs" {
      for_each = data.oci_identity_availability_domains.ads.availability_domains
      content {
        availability_domain = placement_configs.value.name
        subnet_id           = oci_core_subnet.nodes.id
      }
    }
    node_pool_pod_network_option_details {
      cni_type = "FLANNEL_OVERLAY"
    }
    freeform_tags = local.tags
  }

  initial_node_labels {
    key   = "horizon.io/substrate"
    value = "oci-compact"
  }

  freeform_tags = local.tags

  lifecycle {
    precondition {
      condition     = var.node_count * var.node_ocpus <= 4 && var.node_count * var.node_memory_gbs <= 24
      error_message = "The sandbox node pool must stay inside the Always Free A1 allowance (4 OCPU, 24 GB)."
    }
  }
}

# --- Object storage and vault --------------------------------------------------

data "oci_objectstorage_namespace" "this" {
  compartment_id = var.compartment_ocid
}

# Lake, artifacts and exports (S3-compatible API), and database backups.
resource "oci_objectstorage_bucket" "this" {
  for_each       = toset(["lake", "backups"])
  compartment_id = var.compartment_ocid
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = "${local.name}-${each.key}"
  access_type    = "NoPublicAccess"
  versioning     = "Disabled"
  freeform_tags  = local.tags
}

# DEFAULT vaults and software-protected keys are free. Application secrets live here
# and reach pods through External Secrets.
resource "oci_kms_vault" "this" {
  compartment_id = var.compartment_ocid
  display_name   = local.name
  vault_type     = "DEFAULT"
  freeform_tags  = local.tags
}

resource "oci_kms_key" "this" {
  compartment_id      = var.compartment_ocid
  display_name        = "${local.name}-envelope"
  management_endpoint = oci_kms_vault.this.management_endpoint
  protection_mode     = "SOFTWARE"
  key_shape {
    algorithm = "AES"
    length    = 32
  }
  freeform_tags = local.tags
}
