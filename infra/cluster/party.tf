# Disco /party scene (production/lab/party_world.py on glaciar, bots/party.py on the bots pod).
# Off by default. The world server writes the scene request to a small JSON file and the bots
# service picks it up, so both pods mount the same volume. ReadWriteOnce on local-path works
# because glaciar and bots share the Pi's only node (same reasoning as the dialog feed PVC).
# The five fiesta* guest accounts must exist and be in the bot-credentials Secret first
# (scripts/provision-party-guests.py); otherwise /party answers that guests are missing.
variable "party_enabled" {
  type        = bool
  default     = false
  description = "Answer /party in the disco with the five fiesta* guest bots."
  validation {
    condition     = !var.party_enabled || (var.game_enabled && var.bots_enabled)
    error_message = "The party needs the game and the bots enabled."
  }
}

variable "party_players" {
  type        = set(number)
  default     = []
  description = "Houdini player IDs allowed to invoke /party. Production must name at least one."
  validation {
    condition = (!var.party_enabled || length(var.party_players) > 0) && alltrue([
      for id in var.party_players : id > 0 && floor(id) == id && id <= 2147483647
    ])
    error_message = "An enabled party needs at least one positive integer player ID (never open to everyone)."
  }
}

variable "seasonal_party" {
  type        = string
  default     = ""
  description = "Seasonal party overlay enabled on the world server (e.g. holiday2412). Empty disables it."
  validation {
    condition     = contains(["", "holiday2412", "holiday2016"], var.seasonal_party)
    error_message = "seasonal_party must be empty, holiday2412, or holiday2016."
  }
}

locals {
  party_mount_path = "/var/lib/lab-party"
  party_env = var.party_enabled ? {
    LAB_PARTY_ENABLED  = "true"
    LAB_PARTY_BUS_PATH = "${local.party_mount_path}/scene.json"
  } : {}
  seasonal_party_env = var.seasonal_party != "" ? {
    LAB_SEASONAL_PARTY = var.seasonal_party
  } : {}
}

# No prevent_destroy: it only holds the current scene, which is rebuilt on the next /party.
resource "kubernetes_persistent_volume_claim_v1" "party_bus" {
  count = var.party_enabled ? 1 : 0
  metadata {
    name      = "lab-party"
    namespace = local.game_namespace
    labels    = local.game_labels
  }
  spec {
    access_modes       = ["ReadWriteOnce"]
    storage_class_name = "local-path"
    resources { requests = { storage = "16Mi" } }
  }
  wait_until_bound = false
}
