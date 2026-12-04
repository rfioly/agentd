#!/usr/bin/env bash
cd /home/rfioly/agentd
echo '=== event types emitted ==='
grep -rn 'append_event' src/agentd/ | head -20
echo
echo '=== literal type strings ==='
grep -rn "type=\"" src/agentd/ | grep -v test | head -20
echo
echo '=== local_llm ==='
cat src/agentd/worker/local_llm.py
