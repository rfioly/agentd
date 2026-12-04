.PHONY: help dev test lint fmt typecheck migrate up down logs clean sandbox-image workspace-init

help:
	@echo "dev        启动 uvicorn（--reload）"
	@echo "test       pytest"
	@echo "lint       ruff check"
	@echo "fmt        ruff format + ruff check --fix"
	@echo "typecheck  mypy"
	@echo "migrate    alembic upgrade head"
	@echo "up         docker compose up -d"
	@echo "down       docker compose down"
	@echo "logs       docker compose logs -f"
	@echo "sandbox-image  构建 Docker 沙箱镜像"
	@echo "workspace-init  初始化宿主工作区配额"
	@echo "clean      删除 __pycache__ / .pytest_cache / .mypy_cache / .ruff_cache"

dev:
	.venv/bin/uvicorn agentd.main:app --reload --host $${API_HOST:-127.0.0.1} --port $${API_PORT:-8000}

test:
	.venv/bin/pytest -q

lint:
	.venv/bin/ruff check src tests

fmt:
	.venv/bin/ruff format src tests
	.venv/bin/ruff check --fix src tests

typecheck:
	.venv/bin/mypy

migrate:
	.venv/bin/alembic upgrade head

up:
	docker compose up -d postgres redis

down:
	docker compose down

logs:
	docker compose logs -f

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache .mypy_cache .ruff_cache

sandbox-image:
	docker build -t agentd-sandbox:latest -f Dockerfile.sandbox .

workspace-init:
	sudo bash scripts/setup_workspace_quota.sh
