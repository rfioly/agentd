#!/usr/bin/env bash
set -euo pipefail
cd /home/rfioly/agentd
docker compose exec -T postgres psql -U agentd -d agentd -t -A -F' | ' \
  -c "select t.name, k.prefix from tenants t join api_keys k on k.tenant_id=t.id where k.revoked_at is null order by t.name limit 10;"
