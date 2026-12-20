terraform {
  required_providers {
    docker = {
      source = "kreuzwerker/docker"
    }
  }
}

resource "docker_image" "nginx" {
  name         = "nginx:1.29-alpine"
  keep_locally = true
}

resource "docker_container" "web" {
  name  = var.name
  image = docker_image.nginx.image_id

  ports {
    internal = 80
    external = var.port
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name = var.network
  }

  upload {
    file    = "/usr/share/nginx/html/index.html"
    content = var.page
  }
}
