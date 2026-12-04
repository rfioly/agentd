#!/usr/bin/env bash
set -uo pipefail
cd /home/rfioly/agentd
git add -A
git -c user.name="agentd" -c user.email="agentd@local" commit -q -m "stage 7: SSE event stream endpoint and Vue 3 console" 
git tag -f v0.7.0-stage7 >/dev/null 2>&1
echo '--- log ---'
git log --oneline -3
echo '--- status ---'
git status --porcelain | head -5
echo '--- files ---'
git show --stat --oneline HEAD | tail -30
