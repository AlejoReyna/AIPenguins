# New bodies are opt-in. These defaults preserve the running three-bot release.
variable "world_capacity" {
  type    = string
  default = "20"
  validation {
    condition     = can(regex("^[1-9][0-9]*$", var.world_capacity))
    error_message = "world_capacity must be a positive integer string."
  }
}

variable "bots_cast_enabled" {
  type    = bool
  default = false
}

variable "bots_dialogue_enabled" {
  description = "Phase 2 room dialogue; independent of simulated/api provider selection."
  type        = bool
  default     = false
  validation {
    condition     = !var.bots_dialogue_enabled || var.bots_cast_enabled
    error_message = "Room dialogue requires the cast catalog."
  }
}

variable "bots_life_enabled" {
  description = "Phase 3 local travel, follow leases and calendar; defaults off."
  type        = bool
  default     = false
  validation {
    condition     = !var.bots_life_enabled || var.bots_dialogue_enabled
    error_message = "Phase 3 needs the room director for occupancy reservations."
  }
}

variable "bots_recall_enabled" {
  description = "Phase 4 SQLite relationship notes on the budget PVC; defaults off."
  type        = bool
  default     = false
  validation {
    condition     = !var.bots_recall_enabled || var.bots_dialogue_enabled
    error_message = "Phase 4 recall needs the room director."
  }
}

variable "bots_daily_spend_cap_usd" {
  type    = number
  default = null
  validation {
    condition     = var.bots_daily_spend_cap_usd == null ? true : var.bots_daily_spend_cap_usd > 0
    error_message = "The daily spend cap must be positive (null preserves the service setting)."
  }
}

variable "bots_monthly_spend_cap_usd" {
  type    = number
  default = null
  validation {
    condition     = var.bots_monthly_spend_cap_usd == null ? true : var.bots_monthly_spend_cap_usd > 0
    error_message = "The monthly spend cap must be positive (null preserves the service setting)."
  }
}

variable "bots_weekly_spend_cap_usd" {
  description = "ISO week (UTC). The service defaults to 1 USD, so this is the cap that binds first."
  type        = number
  default     = null
  validation {
    condition     = var.bots_weekly_spend_cap_usd == null ? true : var.bots_weekly_spend_cap_usd > 0
    error_message = "The weekly spend cap must be positive (null preserves the service setting)."
  }
}

variable "bots_max_requests_per_minute" {
  type    = number
  default = null
  validation {
    condition     = var.bots_max_requests_per_minute == null ? true : (var.bots_max_requests_per_minute >= 1 && floor(var.bots_max_requests_per_minute) == var.bots_max_requests_per_minute)
    error_message = "Requests per minute must be a positive integer (null preserves the service setting)."
  }
}

variable "bots_max_requests_per_day" {
  description = "0 turns the request count off, so only the USD caps apply."
  type        = number
  default     = null
  validation {
    condition     = var.bots_max_requests_per_day == null ? true : (var.bots_max_requests_per_day >= 0 && floor(var.bots_max_requests_per_day) == var.bots_max_requests_per_day)
    error_message = "Requests per day must be zero or a positive integer (null preserves the service setting)."
  }
}

variable "bots_conversation_cooldown" {
  description = "Seconds a room rests after penguins talk among themselves. Replies to people never wait for it."
  type        = number
  default     = null
  validation {
    condition     = var.bots_conversation_cooldown == null ? true : var.bots_conversation_cooldown >= 0
    error_message = "The conversation cooldown cannot be negative."
  }
}

variable "bots_max_concurrent" {
  type    = number
  default = null
  validation {
    condition     = var.bots_max_concurrent == null ? true : (var.bots_max_concurrent >= 1 && floor(var.bots_max_concurrent) == var.bots_max_concurrent)
    error_message = "Concurrency must be a positive integer."
  }
}

variable "bots_memory_limit" {
  type    = string
  default = "192Mi"
}

variable "bots_cpu_limit" {
  type    = string
  default = "250m"
}

variable "bots_timezone" {
  description = "Pending owner choice; UTC until the island time zone is confirmed."
  type        = string
  default     = "UTC"
}

variable "bots_blocklist_config_map" {
  description = "Optional external non-secret ConfigMap with blocklist.txt exported from chat_filter_rule."
  type        = string
  default     = null
}

locals {
  # With the party on, four of the five fiesta* guests stay offline until a /party scene asks for
  # them (files/start-with-party.py, started from the cast volume by the bots Deployment). The
  # script lives in the cast ConfigMap so it ships without rebuilding the bots image.
  bots_party_on_demand = var.party_enabled && var.bots_cast_enabled
  bots_cast_name       = local.bots_party_on_demand ? "bots-cast-party-on-demand" : "bots-cast"
  bots_party_launcher  = "/etc/bots-cast/start-with-party.py"
  bots_public_bench = toset([
    "avalancha.json", "bolazo.json", "bruma.json", "copito.json", "lolaritmo.json",
    "mimi.json", "nevado.json", "nube.json", "pixel.json", "sombra.json",
    "titogroove.json", "tormenta.json", "ventisca.json",
  ])
  bots_cast_cards = {
    for name in fileset("${path.module}/../../containers/bots/cast", "*.json") :
    name => file("${path.module}/../../containers/bots/cast/${name}")
  }
}

# The cast ConfigMap was "bots-cast" (address kubernetes_config_map_v1.bots_cast). The cluster was
# switched by hand to "bots-cast-party-on-demand" on 2026-12-08, so Terraform forgets the old
# object without deleting it (unused now: delete it by hand after this applies) and imports the
# live one under a new address. With the party off the name goes back to "bots-cast", which then
# has to be imported too if the old object still exists.
removed {
  from = kubernetes_config_map_v1.bots_cast
  lifecycle { destroy = false }
}

import {
  for_each = var.bots_enabled && local.bots_party_on_demand ? toset([0]) : toset([])
  to       = kubernetes_config_map_v1.bots_cast_live[each.value]
  id       = "clubpenguin/bots-cast-party-on-demand"
}

resource "kubernetes_config_map_v1" "bots_cast_live" {
  count = var.bots_enabled && var.bots_cast_enabled ? 1 : 0
  metadata {
    name      = local.bots_cast_name
    namespace = local.game_namespace
  }
  data = merge(
    local.bots_cast_cards,
    # Keep the checked-in cast available for local play and tests. The live public cards
    # have the same JSON as the base cards with an enabled flag just before the closing brace.
    local.bots_party_on_demand ? {
      for name in local.bots_public_bench :
      name => "${trimsuffix(local.bots_cast_cards[name], "\n}\n")},\n  \"enabled\": false\n}\n"
    } : {},
    local.bots_party_on_demand ? { "start-with-party.py" = file("${path.module}/files/start-with-party.py") } : {},
  )
}
