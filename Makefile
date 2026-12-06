# Common commands. Recipes only chain with `&&`, so they work from PowerShell, cmd and bash.
COMPOSE ?= docker compose

.PHONY: help up down logs ps build test lint

help:
	@echo up    - build and start app, Postgres and otel-lgtm, wait until healthy
	@echo down  - stop the stack (data volumes are kept)
	@echo logs  - follow logs from all services
	@echo ps    - show service status
	@echo build - rebuild the app image
	@echo test  - run the test suite
	@echo lint  - ruff, format check and pyright

up:
	$(COMPOSE) up -d --build --wait

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps

build:
	$(COMPOSE) build app

test:
	uv run pytest

lint:
	uv run ruff check . && uv run ruff format --check . && uv run pyright
