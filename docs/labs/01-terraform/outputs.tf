output "web_urls" {
  description = "Address of each web server."
  value       = { for name, server in module.web : name => server.url }
}

output "db_password" {
  description = "Generated database password."
  value       = random_password.db.result
  sensitive   = true
}
