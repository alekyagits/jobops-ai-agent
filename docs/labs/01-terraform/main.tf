resource "docker_network" "lab" {
  name = var.project
}

# Web servers: one copy of the module per entry in var.web_servers.
module "web" {
  source   = "./modules/web"
  for_each = var.web_servers

  name    = "${var.project}-web-${each.key}"
  port    = each.value
  network = docker_network.lab.name
  page = templatefile("${path.module}/templates/index.html.tftpl", {
    message = var.message
    server  = each.key
  })
}

# Database: the password is generated, and the data outlives the container.
resource "random_password" "db" {
  length  = 24
  special = false
}

resource "docker_volume" "db" {
  name = "${var.project}-db"
}

resource "docker_image" "db" {
  name         = "postgres:17-alpine"
  keep_locally = true
}

resource "docker_container" "db" {
  name  = "${var.project}-db"
  image = docker_image.db.image_id

  env = [
    "POSTGRES_USER=lab",
    "POSTGRES_DB=lab",
    "POSTGRES_PASSWORD=${random_password.db.result}",
  ]

  networks_advanced {
    name = docker_network.lab.name
  }

  volumes {
    volume_name    = docker_volume.db.name
    container_path = "/var/lib/postgresql/data"
  }

  healthcheck {
    test     = ["CMD-SHELL", "pg_isready -U lab"]
    interval = "2s"
    timeout  = "2s"
    retries  = 15
  }

  wait         = true
  wait_timeout = 60
}
