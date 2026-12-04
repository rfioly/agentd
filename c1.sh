#!/usr/bin/env bash
set -euo pipefail
cd /home/rfioly/agentd
git add -A
git -c user.name=rfioly -c user.email=rfioly@local commit -q -F - <<'MSG'
docs: fix the cross-reference in the reading convention

It pointed at section 4.2 for "single task service time"; 4.2 measures full wall
clock including the container, so it should say that explicitly and state that
it is the only section whose numbers answer "how long does one task take".
MSG
git tag -f v0.8.0-stage8
git log --oneline -1
git status --short
echo CLEAN
