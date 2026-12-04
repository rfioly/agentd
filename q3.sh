#!/usr/bin/env bash
cd /home/rfioly/agentd
echo '=== loop.py emit calls ==='
grep -n "emit\|turn_start\|tool_calls\b" src/agentd/agent/loop.py | head -40
echo
echo '=== worker/tasks.py around 260-300 ==='
sed -n '255,300p' src/agentd/worker/tasks.py
