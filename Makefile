.PHONY: help dev test lint fmt format-check typecheck check ci migrate up down logs clean \
        sandbox-image workspace-init web-install web-typecheck web-build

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
	@echo "check      lint + format-check + typecheck + test（提交前跑这个）"
	@echo "ci         同 check，加上 alembic check"
	@echo "clean      删除 __pycache__ / .pytest_cache / .mypy_cache / .ruff_cache"

dev:
	.venv/bin/uvicorn agentd.main:app --reload --host $${API_HOST:-127.0.0.1} --port $${API_PORT:-8000}

test:
	.venv/bin/pytest -q

lint:
	.venv/bin/ruff check src tests scripts migrations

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

format-check:
	.venv/bin/ruff format --check src tests

# 提交前的单一入口。缺一条就会有人只跑 pytest 就推上去。
check: lint format-check typecheck test

ci: migrate
	.venv/bin/alembic check
	$(MAKE) check

web-install:
	cd web && npm ci

web-typecheck:
	cd web && npm run typecheck

web-build:
	cd web && npm run build

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache .mypy_cache .ruff_cache

sandbox-image:
	docker build -t agentd-sandbox:latest -f Dockerfile.sandbox .

workspace-init:
	sudo bash scripts/setup_workspace_quota.sh
