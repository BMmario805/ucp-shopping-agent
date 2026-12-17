output "chat_url" {
  description = "Public chat page."
  value       = google_cloud_run_v2_service.web.uri
}

output "store_url" {
  description = "The store. Its business profile is at /.well-known/ucp and MCP at /ucp/mcp."
  value       = google_cloud_run_v2_service.store.uri
}

output "image" {
  description = "Where to push the image before the first full apply."
  value       = local.image
}
