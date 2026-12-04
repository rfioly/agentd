#!/usr/bin/env bash
set -uo pipefail
cd /home/rfioly/agentd

echo '===== pytest ====='
.venv/bin/pytest -q 2>&1 | tail -5

echo '===== ruff ====='
.venv/bin/ruff check src tests scripts migrations 2>&1 | tail -3

echo '===== mypy ====='
.venv/bin/mypy 2>&1 | tail -3

echo '===== web build ====='
cd web && /usr/local/bin/npx vue-tsc --noEmit 2>&1 | tail -5 && /usr/local/bin/npx vite build 2>&1 | tail -6
