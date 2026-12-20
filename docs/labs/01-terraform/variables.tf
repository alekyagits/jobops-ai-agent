variable "project" {
  description = "Prefix for every name, so that the lab is easy to find and remove."
  type        = string
  default     = "tf-lab"
}

variable "message" {
  description = "Text shown on the web page."
  type        = string
  default     = "Hello from Terraform"
}

variable "web_servers" {
  description = "Web servers to run: name => port on this computer."
  type        = map(number)
  default = {
    blue  = 8081
    green = 8082
  }

  validation {
    condition     = alltrue([for port in values(var.web_servers) : port >= 1024 && port <= 65535])
    error_message = "Every port must be between 1024 and 65535."
  }
}
