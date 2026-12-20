variable "name" {
  description = "Container name."
  type        = string
}

variable "port" {
  description = "Port on this computer."
  type        = number
}

variable "network" {
  description = "Docker network to join."
  type        = string
}

variable "page" {
  description = "HTML of the start page."
  type        = string
}
