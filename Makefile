.DEFAULT_GOAL := help
IMAGE ?= runcloud/training-service:dev
PORT ?= 8103

.PHONY: help install lint format test test-llm-live run worker migrate rebuild-projections verify-projections docker-build

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## Install dependencies (incl. dev tools) from uv.lock
	uv sync --frozen

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Auto-fix lint issues and format code
	uv run ruff check --fix .
	uv run ruff format .

test: ## Run tests (database tests run only if TEST_DATABASE_URL is set)
	uv run pytest -v

test-llm-live: ## OPT-IN: one generation with the real LLM (needs RUNCLOUD_LLM_LIVE_TESTS=1 and LLM_API_KEY; costs tokens)
	uv run pytest -m llm_live -s tests/llm_live

run: ## Run the service locally with auto-reload (needs DATABASE_URL, see .env.example)
	uv run uvicorn --factory app.main:create_app --reload --port $(PORT)

worker: ## Run the background worker (generation jobs, Kafka consumer, outbox publisher)
	uv run python -m app.worker

rebuild-projections: ## Rebuild the read model from the event store (PLAN_ID=... for one plan)
	uv run python -m app.cli rebuild-projections $(if $(PLAN_ID),--plan-id $(PLAN_ID))

verify-projections: ## Compare the read model with a fresh replay of the event store
	uv run python -m app.cli verify-projections

migrate: ## Apply database migrations to DATABASE_URL
	uv run alembic upgrade head

docker-build: ## Build the Docker image
	docker build -t $(IMAGE) .
