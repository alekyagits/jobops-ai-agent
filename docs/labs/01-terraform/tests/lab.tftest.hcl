# The providers are mocked, so these tests create nothing and do not need Docker.
mock_provider "docker" {}
mock_provider "random" {}

run "one_url_per_server" {
  command = plan

  variables {
    web_servers = { red = 9001 }
  }

  assert {
    condition     = output.web_urls == { red = "http://localhost:9001" }
    error_message = "web_urls should have one entry per web server."
  }
}

run "rejects_low_ports" {
  command = plan

  variables {
    web_servers = { red = 80 }
  }

  expect_failures = [var.web_servers]
}
