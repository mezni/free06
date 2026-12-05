.PHONY: help sync check lint test eval-holdout up down logs

help:
	@echo "Targets: sync, check, lint, test, eval-holdout, up, down, logs"

sync:
	uv sync --group dev

lint:
	uv run ruff check .
	uv run ruff format --check .

test:
	uv run pytest

eval-holdout:
	uv run python evals/run_eval.py --verify-holdout-hash

check: lint test eval-holdout

up:
	docker compose up -d --build

down:
	docker compose down

logs:
	docker compose logs -f api user_app admin_app
