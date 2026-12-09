.DEFAULT_GOAL := help
IMAGE ?= runcloud/training-service:dev
PORT ?= 8103

.PHONY: help install lint format test run migrate docker-build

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

run: ## Run the service locally with auto-reload (needs DATABASE_URL, see .env.example)
	uv run uvicorn --factory app.main:create_app --reload --port $(PORT)

migrate: ## Apply database migrations to DATABASE_URL
	uv run alembic upgrade head

docker-build: ## Build the Docker image
	docker build -t $(IMAGE) .
