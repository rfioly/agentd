#!/usr/bin/env bash
set -uo pipefail
cd /home/rfioly/agentd

# 上一提交误把临时探针脚本带进来了，清掉。
git rm -q --cached commit.sh e2e.sh q1.sh q2.sh q3.sh verify.sh 2>/dev/null || true
rm -f commit.sh e2e.sh q1.sh q2.sh q3.sh verify.sh

# web/dist 是构建产物，不该进版本库
grep -qxF 'web/dist/' .gitignore 2>/dev/null || printf 'web/dist/\nweb/node_modules/\n' >> .gitignore

git add -A
git -c user.name="agentd" -c user.email="agentd@local" commit -q -m "chore: drop ad-hoc probe scripts and ignore web build output"
git tag -f v0.7.0-stage7 >/dev/null 2>&1

echo '--- log ---'
git log --oneline -3
echo '--- status ---'
git status --porcelain | head -5
echo "clean=$(git status --porcelain | wc -l)"
echo '--- tracked junk? ---'
git ls-files | grep -E '^(commit|e2e|q1|q2|q3|verify)\.sh$' || echo 'none'
echo '--- web tracked ---'
git ls-files web | head -20
