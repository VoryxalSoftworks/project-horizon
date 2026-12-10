# Horizon task runner. `make help` lists the targets.
# Every recipe is a plain uv, pnpm or docker command, so GNU make behaves the same on Linux, macOS and
# Windows. Make is optional: the README quickstart runs the same commands directly.

.DEFAULT_GOAL := help
UV := uv run --project backend
WEB_PACKAGES := $(wildcard apps/*/package.json packages/*/package.json)
PROFILE ?= default
SEED ?= 42

.PHONY: help setup up down seed test lint fmt check api

help: ## List the targets
	@uv run --no-project tools/make_help.py Makefile

setup: ## Install dependencies from the lock files (backend, and web once it exists)
	uv sync --project backend --all-groups --locked
ifneq ($(WEB_PACKAGES),)
	pnpm install --frozen-lockfile
endif

up: ## Start the local stack in Docker Compose
	@$(error make up arrives with issue 70, the local stack in Docker Compose)

down: ## Stop the local stack
	@$(error make down arrives with issue 70, the local stack in Docker Compose)

seed: ## Write synthetic demand data to data/synthetic (PROFILE=tiny|default|large, SEED=42)
	$(UV) python -m horizon.synthetic --profile $(PROFILE) --seed $(SEED) --out data/synthetic --overwrite

# --directory backend: pytest, ruff and mypy read their settings from backend/pyproject.toml.
test: ## Run the backend and tools tests
	uv run --directory backend pytest -q
	$(UV) python -m pytest -q tools

lint: ## Lint, format-check and type-check the backend
	uv run --directory backend ruff check .
	uv run --directory backend ruff format --check .
	uv run --directory backend mypy src

fmt: ## Format the backend and apply safe lint fixes
	uv run --directory backend ruff format .
	uv run --directory backend ruff check --fix .

check: ## Every check, quiet, failures only (AREA=backend|tools|web|infra|docs for one)
	$(UV) tools/check.py $(AREA)

api: ## Run the API with reload on http://localhost:8000
	$(UV) uvicorn horizon.entrypoints.api:app --reload --app-dir backend/src
