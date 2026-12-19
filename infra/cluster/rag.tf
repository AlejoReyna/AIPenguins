# Knowledge retrieval (RAG) for the bots. Off by default: with bots_rag_enabled = false
# nothing in this file exists and the bots pod is unchanged.
#
# - embedder: a sidecar in the bots pod (fastembed, ONNX, model baked into the image)
#   on 127.0.0.1:9104. Only the player's query is embedded at runtime.
# - rag-postgres: a dedicated PostgreSQL with pgvector, used only with backend
#   "pgvector". It is not the game database: Houdini's instance, data and
#   credentials are untouched. Its contents are rebuilt from the bots image on start,
#   so its PVC carries no prevent_destroy and is not part of the operator backup.

variable "bots_rag_enabled" {
  description = "Knowledge retrieval in the reply graph (needs room dialogue)."
  type        = bool
  default     = false
  validation {
    condition     = !var.bots_rag_enabled || var.bots_dialogue_enabled
    error_message = "RAG runs in the room director's reply graph; enable bots_dialogue_enabled first."
  }
}

variable "bots_rag_backend" {
  description = "memory (index in RAM) or pgvector (the dedicated rag-postgres instance)."
  type        = string
  default     = "memory"
  validation {
    condition     = contains(["memory", "pgvector"], var.bots_rag_backend)
    error_message = "Choose memory or pgvector."
  }
}

variable "bots_embedder_image_tag" {
  type    = string
  default = null
  validation {
    condition     = !var.bots_rag_enabled || (var.bots_embedder_image_tag != null && var.bots_embedder_image_tag != "latest")
    error_message = "RAG needs an explicit embedder image tag."
  }
}

variable "bots_embedder_memory_limit" {
  description = "Settles at 575-605 MiB RSS on ARM64 with paraphrase-multilingual-MiniLM-L12-v2; 768Mi was OOM-killed on the Pi while loading the model."
  type        = string
  default     = "1Gi"
}

variable "rag_postgres_image" {
  description = "pgvector on PostgreSQL 16, pinned by digest (multi-arch index)."
  type        = string
  default     = "pgvector/pgvector:pg16@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30"
}

locals {
  rag_enabled  = var.bots_enabled && var.bots_rag_enabled
  rag_pgvector = local.rag_enabled && var.bots_rag_backend == "pgvector"
}

resource "random_password" "rag_admin" {
  count   = local.rag_pgvector ? 1 : 0
  length  = 32
  special = false
}

resource "random_password" "rag_bots" {
  count   = local.rag_pgvector ? 1 : 0
  length  = 32
  special = false
}

resource "kubernetes_secret_v1" "rag_postgres" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres-credentials"
    namespace = local.game_namespace
  }
  data = {
    POSTGRES_PASSWORD = random_password.rag_admin[0].result
    RAG_BOTS_PASSWORD = random_password.rag_bots[0].result
    # The bots' least-privilege login (created by 001-rag.sh on first start).
    BOTS_RAG_DSN = "postgresql://bots_rag:${random_password.rag_bots[0].result}@rag-postgres:5432/rag"
  }
}

resource "kubernetes_config_map_v1" "rag_postgres_init" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres-init"
    namespace = local.game_namespace
  }
  data = { "001-rag.sh" = file("${path.module}/../../containers/bots/rag-postgres/001-rag.sh") }
}

resource "kubernetes_persistent_volume_claim_v1" "rag_postgres" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres-data"
    namespace = local.game_namespace
  }
  spec {
    access_modes       = ["ReadWriteOnce"]
    storage_class_name = "local-path"
    resources { requests = { storage = "256Mi" } }
  }
  wait_until_bound = false
}

resource "kubernetes_stateful_set_v1" "rag_postgres" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres"
    namespace = local.game_namespace
  }
  spec {
    service_name = "rag-postgres"
    replicas     = 1
    selector { match_labels = { app = "rag-postgres" } }
    template {
      metadata { labels = merge(local.game_labels, { app = "rag-postgres" }) }
      spec {
        automount_service_account_token = false
        enable_service_links            = false
        security_context {
          run_as_non_root = true
          run_as_user     = 999
          run_as_group    = 999
          fs_group        = 999
        }
        container {
          name  = "postgres"
          image = var.rag_postgres_image
          args  = ["-c", "shared_buffers=16MB", "-c", "max_connections=10"]
          port { container_port = 5432 }
          env {
            name  = "POSTGRES_DB"
            value = "rag"
          }
          env {
            name  = "POSTGRES_USER"
            value = "rag_admin"
          }
          env {
            name  = "PGDATA"
            value = "/var/lib/postgresql/data/pgdata"
          }
          dynamic "env" {
            for_each = toset(["POSTGRES_PASSWORD", "RAG_BOTS_PASSWORD"])
            content {
              name = env.value
              value_from {
                secret_key_ref {
                  name = kubernetes_secret_v1.rag_postgres[0].metadata[0].name
                  key  = env.value
                }
              }
            }
          }
          security_context {
            allow_privilege_escalation = false
            read_only_root_filesystem  = true
            capabilities { drop = ["ALL"] }
          }
          resources {
            requests = { cpu = "10m", memory = "32Mi" }
            limits   = { cpu = "250m", memory = "192Mi" }
          }
          readiness_probe {
            exec { command = ["pg_isready", "-U", "rag_admin", "-d", "rag", "-h", "127.0.0.1"] }
            period_seconds = 10
          }
          volume_mount {
            name       = "data"
            mount_path = "/var/lib/postgresql/data"
          }
          volume_mount {
            name       = "init"
            mount_path = "/docker-entrypoint-initdb.d"
            read_only  = true
          }
          volume_mount {
            name       = "run"
            mount_path = "/var/run/postgresql"
          }
          volume_mount {
            name       = "tmp"
            mount_path = "/tmp"
          }
        }
        volume {
          name = "data"
          persistent_volume_claim { claim_name = kubernetes_persistent_volume_claim_v1.rag_postgres[0].metadata[0].name }
        }
        volume {
          name = "init"
          config_map {
            name         = kubernetes_config_map_v1.rag_postgres_init[0].metadata[0].name
            default_mode = "0555"
          }
        }
        volume {
          name = "run"
          empty_dir { medium = "Memory" }
        }
        volume {
          name = "tmp"
          empty_dir {}
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "rag_postgres" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres"
    namespace = local.game_namespace
  }
  spec {
    selector = { app = "rag-postgres" }
    port {
      port        = 5432
      target_port = 5432
    }
  }
}

# Only the bots pod may connect; rag-postgres itself has no egress at all.
resource "kubernetes_network_policy_v1" "rag_postgres" {
  count = local.rag_pgvector ? 1 : 0
  metadata {
    name      = "rag-postgres"
    namespace = local.game_namespace
  }
  spec {
    pod_selector { match_labels = { app = "rag-postgres" } }
    policy_types = ["Ingress", "Egress"]
    ingress {
      from {
        pod_selector { match_labels = { app = "bots" } }
      }
      ports {
        port     = "5432"
        protocol = "TCP"
      }
    }
  }
}
