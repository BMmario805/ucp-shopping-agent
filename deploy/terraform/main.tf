# The demo: the store (UCP over MCP) and the chat page with the agent, each a Cloud Run service
# that scales to zero, on at most one instance. The agent calls Gemini on Vertex AI with its own
# service account; there are no API keys to store.

data "google_project" "this" {}

locals {
  services = ["run.googleapis.com", "artifactregistry.googleapis.com", "cloudbuild.googleapis.com", "aiplatform.googleapis.com"]
  image    = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}/app:${var.image_tag}"

  # Cloud Run's deterministic URL, so the store can advertise its own address.
  store_url = "https://rebote-store-${data.google_project.this.number}.${var.region}.run.app"
}

resource "google_project_service" "apis" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "images" {
  repository_id = "rebote"
  format        = "DOCKER"
  location      = var.region
  description   = "Images for the UCP shopping agent demo."

  # Keep only the last few images: storage beyond 0.5 GB is billed.
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 3
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_service_account" "store" {
  account_id   = "rebote-store"
  display_name = "Rebote demo store (no permissions)"
}

resource "google_service_account" "web" {
  account_id   = "rebote-web"
  display_name = "Rebote chat and agent (calls Gemini on Vertex AI)"
}

resource "google_project_iam_member" "web_vertex" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.web.email}"
}

resource "google_cloud_run_v2_service" "store" {
  name                = "rebote-store"
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.store.email
    scaling {
      min_instance_count = 0
      max_instance_count = 1 # in-memory demo data lives in one instance
    }
    containers {
      image   = local.image
      command = ["ucp-store"]
      env {
        name  = "STORE_BASE_URL"
        value = local.store_url
      }
      env {
        name  = "STORE_DB_PATH"
        value = ":memory:"
      }
      resources {
        limits = { cpu = "1", memory = "512Mi" }
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
      }
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_service" "web" {
  name                = "rebote-web"
  location            = var.region
  deletion_protection = false
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.web.email
    scaling {
      min_instance_count = 0
      max_instance_count = 1 # the rate limits and daily cap are kept in memory
    }
    containers {
      image   = local.image
      command = ["ucp-web"]
      env {
        name  = "STORE_MCP_URL"
        value = "${local.store_url}/ucp/mcp"
      }
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "TRUE"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = var.gemini_location
      }
      env {
        name  = "GEMINI_MODEL"
        value = var.gemini_model
      }
      env {
        name  = "WEB_MESSAGES_PER_DAY"
        value = tostring(var.messages_per_day)
      }
      resources {
        limits = { cpu = "1", memory = "1Gi" }
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
      }
    }
  }
  depends_on = [google_project_iam_member.web_vertex]
}

# Both are public: the chat page for visitors, and the store because UCP stores are meant to be
# called by any agent (point your own at it). Neither exposes anything that costs model tokens
# except the chat, which has its own limits.
resource "google_cloud_run_v2_service_iam_member" "public" {
  for_each = {
    store = google_cloud_run_v2_service.store.name
    web   = google_cloud_run_v2_service.web.name
  }
  name     = each.value
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_billing_budget" "demo" {
  count           = var.billing_account == "" ? 0 : 1
  billing_account = var.billing_account
  display_name    = "rebote-demo"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }
  amount {
    specified_amount {
      units = tostring(var.budget_amount)
    }
  }
  # Alerts only: Google Cloud budgets notify, they do not stop spending. The daily message cap
  # and max_instance_count = 1 are what bound the cost.
  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
  }
}
