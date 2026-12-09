# x402-gateway: paid questions to the AI penguins over HTTP 402 (receive-only).
# Design: docs/x402-wallets.md. Off by default: with x402_enabled = false this
# file creates nothing and changes nothing else (bots.tf and game.tf only add
# to their lists when it is on).
#
# No secret ever enters Terraform. The CDP facilitator credentials are an
# external Secret created by hand (same convention as cloudflared-token):
#   kubectl -n clubpenguin create secret generic cdp-facilitator \
#     --from-literal=CDP_API_KEY_ID='...' --from-literal=CDP_API_KEY_SECRET='...'
# The payTo addresses below are public: they are announced in every 402.

variable "x402_enabled" {
  type    = bool
  default = false
  validation {
    condition     = !var.x402_enabled || var.game_enabled
    error_message = "Enable the game before the x402 gateway."
  }
}

variable "x402_image_tag" {
  type    = string
  default = null
  validation {
    condition     = !var.x402_enabled || (var.x402_image_tag != null && var.x402_image_tag != "latest" && can(regex("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", var.x402_image_tag)))
    error_message = "An enabled gateway requires an explicit image tag; latest is not a release."
  }
}

variable "x402_network" {
  description = "CAIP-2 network: eip155:84532 (Base Sepolia) or eip155:8453 (Base Mainnet)."
  type        = string
  default     = "eip155:84532"
  validation {
    condition     = contains(["eip155:84532", "eip155:8453"], var.x402_network)
    error_message = "Only Base Sepolia (eip155:84532) or Base Mainnet (eip155:8453)."
  }
}

variable "x402_backend" {
  description = "bridge: real answers from the bots Brain over bots:9103. stub: canned testnet answers."
  type        = string
  default     = "bridge"
  validation {
    condition     = contains(["bridge", "stub"], var.x402_backend)
    error_message = "Choose bridge or stub."
  }
}

variable "x402_default_price_usd" {
  type    = string
  default = "$0.01"
  validation {
    condition     = can(regex("^\\$[0-9]+(\\.[0-9]{1,6})?$", var.x402_default_price_usd)) && try(tonumber(trimprefix(var.x402_default_price_usd, "$")) > 0, false)
    error_message = "Price must look like $0.01."
  }
}

variable "x402_penguin_wallets" {
  description = "Cast username (containers/bots/cast/<name>.json) -> public EVM payTo address."
  type        = map(string)
  default     = {}
  validation {
    condition = alltrue([
      for name, addr in var.x402_penguin_wallets :
      can(regex("^[a-z0-9]{2,20}$", name)) && can(regex("^0x[0-9a-fA-F]{40}$", addr))
    ])
    error_message = "Each key must be a cast username and each payTo a 0x + 40 hex public address."
  }
}

variable "x402_cdp_secret" {
  description = "External Secret with CDP_API_KEY_ID and CDP_API_KEY_SECRET. Created by hand; never in Terraform."
  type        = string
  default     = "cdp-facilitator"
}

variable "x402_trust_cf_connecting_ip" {
  description = "Rate-limit by CF-Connecting-IP. Safe only because x402-from-cloudflared admits nothing but the tunnel connector (and Prometheus)."
  type        = bool
  default     = true
}

variable "x402_memory_limit" {
  type    = string
  default = "256Mi"
}

variable "x402_cpu_limit" {
  type    = string
  default = "250m"
}

locals {
  x402_bridge = var.x402_enabled && var.x402_backend == "bridge"
  # Deliberately NOT local.game_labels: game-ingress trusts that label to reach
  # postgres/redis/houdini, and this pod faces the Internet.
  x402_labels = { app = "x402-gateway", "app.kubernetes.io/name" = "x402-gateway" }
  # Catalog text comes from the cast cards, so wallets.json only adds the addresses.
  x402_card_paths = { for name in keys(var.x402_penguin_wallets) : name => "${path.module}/../../containers/bots/cast/${name}.json" }
  # A missing card falls back to blanks here; terraform_data.x402_guards then fails the plan clearly.
  x402_cards = {
    for name, card in local.x402_card_paths : name => {
      nickname  = fileexists(card) ? jsondecode(file(card)).nickname : name
      archetype = fileexists(card) ? jsondecode(file(card)).archetype : ""
    }
  }
  x402_wallets_json = jsonencode({
    network           = var.x402_network
    default_price_usd = var.x402_default_price_usd
    penguins = {
      for name, addr in var.x402_penguin_wallets : name => {
        pay_to    = addr
        nickname  = local.x402_cards[name].nickname
        archetype = substr(local.x402_cards[name].archetype, 0, 40)
      }
    }
  })
}

# Cross-variable checks (variable validations cannot see other variables' plans).
resource "terraform_data" "x402_guards" {
  count = var.x402_enabled ? 1 : 0
  lifecycle {
    precondition {
      condition     = length(var.x402_penguin_wallets) > 0
      error_message = "x402_penguin_wallets is empty: there is nothing to sell."
    }
    precondition {
      condition = alltrue([
        for name in keys(var.x402_penguin_wallets) :
        fileexists("${path.module}/../../containers/bots/cast/${name}.json")
      ])
      error_message = "Every x402_penguin_wallets key must be a cast card in containers/bots/cast."
    }
    precondition {
      condition     = var.x402_backend == "stub" || (var.bots_enabled && var.bots_provider_mode == "api" && var.bots_replicas == 1)
      error_message = "The bridge backend needs running bots in api mode (the bridge refuses simulated answers)."
    }
    precondition {
      condition     = var.x402_backend == "bridge" || var.x402_network == "eip155:84532"
      error_message = "The stub backend only runs on Base Sepolia: never sell canned answers for real money."
    }
    precondition {
      condition     = var.cloudflared_enabled
      error_message = "The gateway is published through the Cloudflare Tunnel; enable cloudflared."
    }
  }
}

resource "kubernetes_config_map_v1" "x402_wallets" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "bots-x402-wallets"
    namespace = local.game_namespace
    labels    = local.x402_labels
  }
  data = { "wallets.json" = local.x402_wallets_json }
}

# Append-only payments-YYYY-MM-DD.jsonl. Separate from bots-budget, so a full
# disk here can never fail the spend ledger closed.
resource "kubernetes_persistent_volume_claim_v1" "x402_payments" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "x402-payments"
    namespace = local.game_namespace
    labels    = local.x402_labels
  }
  spec {
    access_modes       = ["ReadWriteOnce"]
    storage_class_name = "local-path"
    resources { requests = { storage = "256Mi" } }
  }
  wait_until_bound = false
  lifecycle { prevent_destroy = true }
}

resource "kubernetes_deployment_v1" "x402_gateway" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "x402-gateway"
    namespace = local.game_namespace
    labels    = local.x402_labels
  }
  spec {
    # One writer for the RWO payments PVC and the in-memory replay cache.
    replicas = 1
    strategy { type = "Recreate" }
    selector { match_labels = { app = "x402-gateway" } }
    template {
      metadata {
        labels = local.x402_labels
        annotations = {
          "prometheus.io/scrape" = "true"
          "prometheus.io/port"   = "8000"
          "prometheus.io/path"   = "/metrics"
          # Rotating a payTo rolls the pod, which reloads the payment routes.
          "checksum/wallets" = sha256(jsonencode(kubernetes_config_map_v1.x402_wallets[0].data))
        }
      }
      spec {
        automount_service_account_token  = false
        enable_service_links             = false
        termination_grace_period_seconds = 15
        security_context {
          run_as_non_root        = true
          run_as_user            = 10402
          run_as_group           = 10402
          fs_group               = 10402
          fs_group_change_policy = "OnRootMismatch"
          seccomp_profile { type = "RuntimeDefault" }
        }
        container {
          name  = "x402-gateway"
          image = "${local.registry}/x402:${var.x402_image_tag}"
          port {
            name           = "http"
            container_port = 8000
          }
          dynamic "env" {
            for_each = merge(
              {
                X402_NETWORK                = var.x402_network
                X402_WALLETS_PATH           = "/etc/x402/wallets.json"
                X402_PAYMENTS_DIR           = "/var/lib/x402"
                X402_BACKEND                = var.x402_backend
                X402_TRUST_CF_CONNECTING_IP = var.x402_trust_cf_connecting_ip ? "true" : "false"
                # Python writes nothing else; keep its cache off the read-only root.
                PYTHONDONTWRITEBYTECODE = "1"
              },
              local.x402_bridge ? { X402_BOTS_INTERNAL_URL = "http://bots-internal:9103" } : {},
              var.bots_blocklist_config_map == null ? {} : { X402_BLOCKLIST_PATH = "/etc/x402-filter/blocklist.txt" },
            )
            content {
              name  = env.key
              value = env.value
            }
          }
          # Optional on Base Sepolia (the public x402.org facilitator needs no key);
          # required on mainnet, where only the CDP facilitator settles.
          dynamic "env" {
            for_each = ["CDP_API_KEY_ID", "CDP_API_KEY_SECRET"]
            content {
              name = env.value
              value_from {
                secret_key_ref {
                  name     = var.x402_cdp_secret
                  key      = env.value
                  optional = var.x402_network == "eip155:84532"
                }
              }
            }
          }
          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            run_as_non_root            = true
            capabilities { drop = ["ALL"] }
          }
          resources {
            requests = { cpu = "25m", memory = "128Mi" } # measured: ~97 MiB, ~151 MiB with the CDP SDK
            limits   = { cpu = var.x402_cpu_limit, memory = var.x402_memory_limit }
          }
          volume_mount {
            name       = "wallets"
            mount_path = "/etc/x402"
            read_only  = true
          }
          volume_mount {
            name       = "payments"
            mount_path = "/var/lib/x402"
          }
          volume_mount {
            name       = "tmp"
            mount_path = "/tmp"
          }
          dynamic "volume_mount" {
            for_each = var.bots_blocklist_config_map == null ? [] : [1]
            content {
              name       = "filter"
              mount_path = "/etc/x402-filter"
              read_only  = true
            }
          }
          readiness_probe {
            http_get {
              path = "/healthz"
              port = 8000
            }
            period_seconds = 10
          }
          liveness_probe {
            http_get {
              path = "/healthz"
              port = 8000
            }
            initial_delay_seconds = 15
            period_seconds        = 20
          }
        }
        volume {
          name = "wallets"
          config_map { name = kubernetes_config_map_v1.x402_wallets[0].metadata[0].name }
        }
        volume {
          name = "payments"
          persistent_volume_claim { claim_name = kubernetes_persistent_volume_claim_v1.x402_payments[0].metadata[0].name }
        }
        volume {
          name = "tmp"
          empty_dir { size_limit = "16Mi" }
        }
        dynamic "volume" {
          for_each = var.bots_blocklist_config_map == null ? [] : [1]
          content {
            name = "filter"
            config_map { name = var.bots_blocklist_config_map }
          }
        }
      }
    }
  }
  depends_on = [terraform_data.x402_guards]
}

resource "kubernetes_service_v1" "x402_gateway" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "x402-gateway"
    namespace = local.game_namespace
    labels    = local.x402_labels
  }
  spec {
    selector = { app = "x402-gateway" }
    port {
      name        = "http"
      port        = 8000
      target_port = 8000
    }
  }
}

# The bridge port inside the bots pod. ClusterIP only, never published.
resource "kubernetes_service_v1" "bots_internal" {
  count = local.x402_bridge ? 1 : 0
  metadata {
    name      = "bots-internal"
    namespace = local.game_namespace
    labels    = local.game_labels
  }
  spec {
    selector = { app = "bots" }
    port {
      name        = "x402-bridge"
      port        = 9103
      target_port = 9103
    }
  }
}

# Only the tunnel connector and Prometheus reach the gateway. (game-ingress
# excludes x402-gateway while this is on, so other lab pods cannot.)
resource "kubernetes_network_policy_v1" "x402_from_cloudflared" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "x402-from-cloudflared"
    namespace = local.game_namespace
  }
  spec {
    pod_selector { match_labels = { app = "x402-gateway" } }
    policy_types = ["Ingress"]
    ingress {
      from {
        pod_selector { match_labels = { app = "cloudflared" } }
      }
      ports {
        port     = "8000"
        protocol = "TCP"
      }
    }
    ingress {
      from {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "monitoring-lab" } }
      }
      ports {
        port     = "8000"
        protocol = "TCP"
      }
    }
  }
}

# Additive egress rule for cloudflared (alongside its existing cloudflared-egress
# policy, which only allows egress to web:8080 and Cloudflare edge).
resource "kubernetes_network_policy_v1" "cloudflared_to_x402" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "cloudflared-to-x402"
    namespace = local.game_namespace
  }
  spec {
    pod_selector { match_labels = { app = "cloudflared" } }
    policy_types = ["Egress"]
    egress {
      to {
        pod_selector { match_labels = { app = "x402-gateway" } }
      }
      ports {
        port     = "8000"
        protocol = "TCP"
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "x402_egress" {
  count = var.x402_enabled ? 1 : 0
  metadata {
    name      = "x402-egress"
    namespace = local.game_namespace
  }
  spec {
    pod_selector { match_labels = { app = "x402-gateway" } }
    policy_types = ["Egress"]
    egress {
      to {
        namespace_selector { match_labels = { "kubernetes.io/metadata.name" = "kube-system" } }
        pod_selector { match_labels = { "k8s-app" = "kube-dns" } }
      }
      ports {
        port     = "53"
        protocol = "UDP"
      }
      ports {
        port     = "53"
        protocol = "TCP"
      }
    }
    dynamic "egress" {
      for_each = local.x402_bridge ? [1] : []
      content {
        to {
          pod_selector { match_labels = { app = "bots" } }
        }
        ports {
          port     = "9103"
          protocol = "TCP"
        }
      }
    }
    # The facilitator. NetworkPolicy cannot restrict by FQDN: public HTTPS only,
    # private/LAN/link-local destinations excluded (same as bots-egress).
    egress {
      to {
        ip_block {
          cidr   = "0.0.0.0/0"
          except = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8"]
        }
      }
      ports {
        port     = "443"
        protocol = "TCP"
      }
    }
  }
}

# The bridge port is reachable from the gateway and nothing else. (game-ingress
# excludes the bots pod while the bridge is on; bots-metrics still admits 9102
# from monitoring-lab.)
resource "kubernetes_network_policy_v1" "bots_from_x402" {
  count = local.x402_bridge ? 1 : 0
  metadata {
    name      = "bots-from-x402"
    namespace = local.game_namespace
  }
  spec {
    pod_selector { match_labels = { app = "bots" } }
    policy_types = ["Ingress"]
    ingress {
      from {
        pod_selector { match_labels = { app = "x402-gateway" } }
      }
      ports {
        port     = "9103"
        protocol = "TCP"
      }
    }
  }
}

output "x402_tunnel_route" {
  value = var.x402_enabled ? "Cloudflare Tunnel public hostname -> http://x402-gateway.clubpenguin.svc.cluster.local:8000 (route only ^/(penguins|healthz); never /metrics)" : null
}
