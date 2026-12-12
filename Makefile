# Common commands. Recipes only chain with `&&`, so they work from PowerShell, cmd and bash.
COMPOSE ?= docker compose

.PHONY: help up down logs ps build test lint migrate migrations-check watchlist replay profiles prescore top

help:
	@echo up    - build and start app, Postgres and otel-lgtm, wait until healthy
	@echo down  - stop the stack (data volumes are kept)
	@echo logs  - follow logs from all services
	@echo ps    - show service status
	@echo build - rebuild the app image
	@echo migrate - apply database migrations from the host (port from .env)
	@echo migrations-check - upgrade, check models match, downgrade to base, upgrade again
	@echo watchlist - sync src/jobops/data/watchlist.yaml into the company table
	@echo profiles - validate profiles/*.yaml and sync them to the database
	@echo prescore - score new or changed postings for every profile [ALL=1 re-scores all]
	@echo top - best postings for a profile: make top PROFILE=you [N=20]
	@echo replay - re-parse stored responses: make replay [RUN=9] [SOURCE=lever] [DRY=1]
	@echo test  - run the test suite (database tests need the stack up)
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

migrate:
	uv run python -m jobops.db upgrade head

migrations-check:
	uv run python -m jobops.db upgrade head && uv run python -m jobops.db check && uv run python -m jobops.db downgrade base && uv run python -m jobops.db upgrade head

watchlist:
	uv run python -m jobops.watchlist sync

profiles:
	uv run python -m jobops.profiles check && uv run python -m jobops.profiles sync

prescore:
	uv run python -m jobops.scoring score $(if $(ALL),--all)

top:
	uv run python -m jobops.scoring top --profile $(PROFILE) -n $(if $(N),$(N),20) --why

replay:
	uv run python -m jobops.replay $(if $(RUN),--run $(RUN)) $(if $(SOURCE),--source $(SOURCE)) $(if $(DRY),--dry-run)

test:
	uv run pytest

lint:
	uv run ruff check . && uv run ruff format --check . && uv run pyright
