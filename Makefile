# Common commands. Recipes only chain with `&&`, so they work from PowerShell, cmd and bash.
COMPOSE ?= docker compose

.PHONY: help up down logs ps build test test-browser lint migrate migrations-check watchlist replay regions purge profiles prescore top eval-export eval-import eval-label eval smoke smoke-prod discover discover-list data-check skills-backfill agent resume tailor-helper backup backups restore mail-check inbox links users invite uninvite sign-out agent-key admin not-admin email-test secret-key new-phone stats

help:
	@echo up    - build and start app, Postgres and otel-lgtm, wait until healthy
	@echo down  - stop the stack (data volumes are kept)
	@echo logs  - follow logs from all services
	@echo ps    - show service status
	@echo build - rebuild the app image
	@echo smoke - build the image, then run it like make up: migrate, app healthy, worker up
	@echo smoke-prod - build the image, then start the production stack as a server would
	@echo migrate - apply database migrations from the host (port from .env)
	@echo migrations-check - upgrade, check models match, downgrade to base, upgrade again
	@echo watchlist - sync src/jobops/data/watchlist.yaml into the company table
	@echo resume   - full resume PDF from a profile file, PROFILE=example by default
	@echo profiles - validate profiles/*.yaml and sync them to the database
	@echo prescore - score new or changed postings for every profile [ALL=1 re-scores all]
	@echo top - best postings for a profile: make top PROFILE=you [N=20]
	@echo eval-export - CSV of postings to label: make eval-export PROFILE=you [N=200]
	@echo eval-import - load a labelled CSV: make eval-import PROFILE=you FILE=path.csv
	@echo eval-label - label postings one at a time: make eval-label PROFILE=you [N=20]
	@echo eval - precision@10 now, history and worst misses: make eval PROFILE=you
	@echo discover - find boards of new Adzuna employers [LIMIT=20]; adds nothing itself
	@echo discover-list - proposals to review, with the watchlist line to paste [ALL=1]
	@echo agent - let one agent use the MCP server: make agent NAME=my-agent, or NAME=off
	@echo tailor-helper - make the resumes asked for with the Tailor resume button, KEY=1 asks whose
	@echo replay - re-parse stored responses: make replay [RUN=9] [SOURCE=lever] [REGION=us] [DRY=1]
	@echo regions - the countries that are on, and how many jobs each has
	@echo purge  - count the jobs of a switched-off country, YES=1 deletes them: make purge REGION=us
	@echo backup - save the database to backups/, and to the bucket if one is set
	@echo backups - list the backups here and in the bucket
	@echo restore - fill an empty database: make restore FILE=name.dump [TO=new_database]
	@echo mail-check - read new messages from the job mailbox once
	@echo links - close jobs whose own page says they are gone, DRY=1 only shows them
	@echo inbox - import new roles of the board check, DRY=1 only counts, RETRY=1 rejected files too
	@echo users - who may sign in, and who is signed in
	@echo invite - let an address sign up and sign in: make invite NAME=bela EMAIL=address
	@echo uninvite - end their access; their data is deleted after 60 days: make uninvite NAME=bela
	@echo admin - let a user manage accounts on the Users page, or not-admin: make admin NAME=bela
	@echo sign-out - end all their sessions: make sign-out NAME=bela
	@echo secret-key - create the key that protects the authenticator secrets, in .env
	@echo new-phone - let a user connect a new authenticator app: make new-phone NAME=bela
	@echo email-test - send a test email: make email-test TO=address
	@echo agent-key - new key for their agent, shown once: make agent-key NAME=bela [OFF=1]
	@echo stats - print the totals for the public page, PUBLISH=1 also uploads them
	@echo test  - run the test suite (database tests need the stack up)
	@echo test-browser - sign in, search, track and chat in a real browser; needs the stack up too
	@echo lint  - lockfile matches pyproject, ruff, format check and pyright
	@echo skills-backfill - re-read what each stored job can be searched by, DRY=1 to only count
	@echo data-check - validate profiles/*.yaml and the watchlist (no database needed)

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

agent:
	uv run python scripts/set_agent.py "$(NAME)" && $(COMPOSE) up -d --no-deps --wait app

tailor-helper:
	uv run python -m jobops.tailor_helper $(if $(KEY),--key)

# Needs sh (Git Bash on Windows). Uses its own network and containers, not the stack.
smoke:
	$(COMPOSE) build app && sh scripts/ci/smoke.sh

# The same, with compose.prod.yaml. Also checks that no private file is in the image.
smoke-prod:
	$(COMPOSE) build app && uv run python scripts/ci/check_image_files.py jobops:dev && sh scripts/ci/smoke_prod.sh

migrate:
	uv run python -m jobops.db upgrade head

migrations-check:
	uv run python -m jobops.db upgrade head && uv run python -m jobops.db check && uv run python -m jobops.db downgrade base && uv run python -m jobops.db upgrade head

watchlist:
	uv run python -m jobops.watchlist sync

profiles:
	uv run python -m jobops.profiles check && uv run python -m jobops.profiles sync

resume:
	uv run python -m jobops.resume $(or $(PROFILE),example)

prescore:
	uv run python -m jobops.scoring score $(if $(ALL),--all)

top:
	uv run python -m jobops.scoring top --profile $(PROFILE) -n $(if $(N),$(N),20) --why

eval-export:
	uv run python -m jobops.evals export --profile $(PROFILE) -n $(if $(N),$(N),200)

eval-import:
	uv run python -m jobops.evals import $(FILE) --profile $(PROFILE)

eval-label:
	uv run python -m jobops.evals label --profile $(PROFILE) -n $(if $(N),$(N),20)

eval:
	uv run python -m jobops.evals run --profile $(PROFILE) && uv run python -m jobops.evals report --profile $(PROFILE)

discover:
	uv run python -m jobops.discovery scan --limit $(if $(LIMIT),$(LIMIT),20)

discover-list:
	uv run python -m jobops.discovery list $(if $(ALL),--all)

mail-check:
	uv run python -m jobops.mailbox check

links:
	uv run python -m jobops.links $(if $(DRY),--dry-run)

inbox:
	uv run python -m jobops.ingest inbox $(if $(DRY),--dry-run) $(if $(RETRY),--retry)

users:
	uv run python -m jobops.accounts list

invite:
	uv run python -m jobops.accounts invite "$(NAME)" "$(EMAIL)"

uninvite:
	uv run python -m jobops.accounts uninvite "$(NAME)"

admin not-admin:
	uv run python -m jobops.accounts $@ "$(NAME)"

sign-out:
	uv run python -m jobops.accounts sign-out "$(NAME)"

secret-key:
	uv run python scripts/set_secret_key.py

new-phone:
	uv run python -m jobops.accounts new-phone "$(NAME)"

email-test:
	uv run python -m jobops.outbox "$(TO)"

agent-key:
	uv run python -m jobops.accounts $(if $(OFF),cancel-key,new-key) "$(NAME)"

backup:
	uv run python -m jobops.backup create

backups:
	uv run python -m jobops.backup list

restore:
	uv run python -m jobops.backup restore "$(FILE)" $(if $(TO),--to $(TO))

replay:
	uv run python -m jobops.replay $(if $(RUN),--run $(RUN)) $(if $(SOURCE),--source $(SOURCE)) $(if $(REGION),--region $(REGION)) $(if $(DRY),--dry-run)

regions:
	uv run python -m jobops.postings.area show

stats:
	uv run python -m jobops.public_stats $(if $(PUBLISH),--publish)

purge:
	uv run python -m jobops.postings.area purge --region "$(REGION)" $(if $(YES),,--dry-run)

test:
	uv run pytest

# The first time it downloads the browser
test-browser:
	uv run playwright install chromium-headless-shell && uv run pytest -m browser tests/browser

lint:
	uv lock --check && uv run ruff check . && uv run ruff format --check . && uv run pyright

skills-backfill:
	uv run python -m jobops.postings.job_skills backfill $(if $(DRY),--dry-run)

data-check:
	uv run python -m jobops.profiles check && uv run python -m jobops.watchlist check
