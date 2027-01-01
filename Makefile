# Horizon task runner. `make help` lists the targets.
# Every recipe is a plain uv, pnpm or docker command, so GNU make behaves the same on Linux, macOS and
# Windows. Make is optional: the README quickstart runs the same commands directly.

.DEFAULT_GOAL := help
UV := uv run --project backend
WEB_PACKAGES := $(wildcard apps/*/package.json packages/*/package.json)
PROFILE ?= default
SEED ?= 42
DATASET ?= synthetic-default

COMPOSE := docker compose -f infra/docker/compose.yaml
# `make up SERVICES="postgres clickhouse"` starts only those, and sets up only what they hold.
SET_UP := $(or $(SERVICES),postgres minio keycloak)

.PHONY: help setup worktrees up down reset migrate seed bench module test lint fmt check check-changed openapi api worker scheduler provisioner web

help: ## List the targets
	@uv run --no-project tools/make_help.py Makefile

setup: ## Install dependencies from the lock files; offers once to run your CI checks on this PC
	uv sync --project backend --all-groups --locked
ifneq ($(WEB_PACKAGES),)
	pnpm install --frozen-lockfile
endif
	@uv run --no-project tools/runner/enrol.py

up: ## Start the local stack in Docker Compose, wait until every service is healthy, create the database roles, the lake and the local Keycloak secret (SERVICES="postgres ..." for a part of it)
	$(COMPOSE) up -d --wait $(SERVICES)
	$(if $(filter postgres,$(SET_UP)),$(UV) python -m horizon.entrypoints.db_roles)
	$(if $(filter minio,$(SET_UP)),$(UV) tools/lake_local.py)
	$(if $(filter keycloak,$(SET_UP)),$(UV) tools/keycloak_local.py)

worktrees: ## List the worktrees whose pull request was merged (`uv run --no-project tools/worktrees.py --remove` removes them)
	@uv run --no-project tools/worktrees.py

down: ## Stop the local stack and keep its data
	$(COMPOSE) down

reset: ## Stop the local stack and wipe its volumes
	$(COMPOSE) down -v --remove-orphans

migrate: ## Apply the PostgreSQL and ClickHouse migrations to the local stack (run `make up` first)
	uv run --directory backend alembic upgrade head
	$(UV) python -m horizon.entrypoints.clickhouse_migrate

seed: ## Write synthetic demand data to data/synthetic (PROFILE=tiny|default|large, SEED=42)
	$(UV) python -m horizon.synthetic --profile $(PROFILE) --seed $(SEED) --out data/synthetic --overwrite

bench: ## Run the forecasting benchmark on one dataset (DATASET=synthetic-default|synthetic-tiny|m5-ca1-weekly)
	$(UV) python -m horizon.benchmarks run $(DATASET)

module: ## Create a backend module from the template (NAME=<snake_case name>)
	$(UV) python tools/new_module.py $(NAME)

# --directory backend: pytest, ruff and mypy read their settings from backend/pyproject.toml.
test: ## Run the backend and tools tests
	uv run --directory backend pytest -q
	$(UV) python -m pytest -q tools

lint: ## Lint, format-check, type-check and check module boundaries in the backend
	uv run --directory backend ruff check .
	uv run --directory backend ruff format --check .
	uv run --directory backend mypy src
	uv run --directory backend lint-imports

fmt: ## Format the backend and apply safe lint fixes
	uv run --directory backend ruff format .
	uv run --directory backend ruff check --fix .

check-changed: ## Before a push: only what this branch changes; CI runs the rest
	$(UV) tools/check.py --changed

check: ## Every check, quiet, failures only (AREA=backend|tools|web|infra|docs for one)
	$(UV) tools/check.py $(AREA)

openapi: ## Regenerate the contracts in api/ from the API, the admin console and the supplier portal, then the types of the three web apps' clients
	$(UV) python -m horizon.entrypoints.openapi
	pnpm --filter @horizon/api-client-ts run generate
	$(UV) python -m horizon_console.openapi
	pnpm --filter @horizon/console run generate
	$(UV) python -m horizon_portal.openapi
	pnpm --filter @horizon/portal run generate

api: ## Run the API with reload on http://localhost:8000
	$(UV) uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src

worker: ## Run a Temporal worker against the local stack (run `make up` first); Ctrl+C stops it gracefully
	$(UV) python -m horizon.entrypoints.worker

scheduler: ## Run the scheduler of tenants' scheduled starts against the local stack (ADR-0020)
	$(UV) python -m horizon.entrypoints.scheduler

provisioner: ## Create the tenants that the admin console asked for, on the local stack (ADR-0031)
	$(UV) python -m horizon.entrypoints.provisioner

web: ## Run the web app's dev server on http://127.0.0.1:5173; it proxies /api to the API (make api)
	pnpm --filter @horizon/web dev
