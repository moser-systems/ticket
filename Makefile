# Docker if installed, otherwise Podman
COMPOSE ?= $(shell command -v docker >/dev/null && echo docker || echo podman) compose
LOCALE = src/ticket/locale

.PHONY: help dev up stop db migration test lint fmt typecheck check schema i18n
.DEFAULT_GOAL := help

help:
	@grep -E '^[a-z0-9]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

dev: .env db  ## Start the dev server on http://localhost:8000 with everything it needs
	$(COMPOSE) up -d keycloak mailpit
	uv run ticket serve

up:  ## Build and start the whole stack in containers
	$(COMPOSE) up --build

stop:  ## Stop the containers, keeping their data
	$(COMPOSE) stop

.env:
	cp .env.example .env

db:
	$(COMPOSE) up -d mariadb
	@timeout 90 sh -c 'until $(COMPOSE) exec -T mariadb healthcheck.sh --connect --innodb_initialized; do sleep 1; done' \
	  >/dev/null 2>&1 || { echo "MariaDB is not ready, see: $(COMPOSE) logs mariadb"; exit 1; }

migration: .env db  ## Create a migration from model changes: make migration M="add due date"
	@test -n "$(M)" || { echo 'usage: make migration M="add due date"'; exit 1; }
	uv run ticket migrate
	uv run alembic revision --autogenerate -m "$(M)"
	uv run ruff check -q --fix src/ticket/db/migrations
	uv run ruff format -q src/ticket/db/migrations

test: db  ## Run the tests, optionally with pytest options: make test ARGS="-k login"
	uv run pytest $(ARGS)

lint:  ## Lint and check formatting
	uv run ruff check
	uv run ruff format --check

fmt:  ## Apply formatting and safe fixes
	uv run ruff check --fix
	uv run ruff format

typecheck:  ## Run mypy
	uv run mypy src

check: lint typecheck test  ## Lint, type check and test

schema:  ## Update docs/schema.graphql after GraphQL changes
	uv run python -m ticket.graphql_api > docs/schema.graphql

i18n:  ## Update and compile the translation catalogs after text changes
	uv run pybabel extract -F babel.cfg -k Msg --no-location --sort-output --project ticket -o $(LOCALE)/messages.pot src
	uv run pybabel update --ignore-pot-creation-date -i $(LOCALE)/messages.pot -d $(LOCALE)
	uv run pybabel compile -d $(LOCALE)
