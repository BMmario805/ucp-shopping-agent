variable "project_id" {
  description = "Google Cloud project for the demo (a personal one, on the free trial)."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run and Artifact Registry. europe-southwest1 is Madrid."
  type        = string
  default     = "europe-southwest1"
}

variable "image_tag" {
  description = "Tag of the image pushed to Artifact Registry (see deploy/README.md)."
  type        = string
  default     = "v1"
}

variable "gemini_model" {
  description = "Gemini model for the agent on Vertex AI. Check it is offered in Model Garden first."
  type        = string
  default     = "gemini-3.5-flash-lite"
}

variable "gemini_location" {
  description = "Vertex AI location for Gemini. Newer models are often served only from global."
  type        = string
  default     = "global"
}

variable "messages_per_day" {
  description = "Cap on chat messages per day for the whole demo: bounds the model bill."
  type        = number
  default     = 300
}

variable "billing_account" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX) to attach a budget alert to. Empty: no budget."
  type        = string
  default     = ""
}

variable "budget_amount" {
  description = "Monthly budget for the alert, in the billing account's currency."
  type        = number
  default     = 10
}
