"""Create a development tenant and print its one-time bearer key."""

from __future__ import annotations

import asyncio
import secrets

from agentd.config import Settings
from agentd.db import dispose_all, get_sessionmaker, init_engine
from agentd.deps import hash_api_key
from agentd.models import ApiKey, Tenant


async def main() -> None:
    settings = Settings()
    key = f"dev-key-{secrets.token_hex(32)}"
    prefix = key[:16]

    init_engine(settings)
    try:
        async with get_sessionmaker().begin() as session:
            tenant = Tenant(name=f"dev-{prefix[8:]}")
            session.add(tenant)
            await session.flush()
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    key_hash=hash_api_key(settings.api_key_salt, key),
                    prefix=prefix,
                )
            )
        print(f"tenant={tenant.id}  api_key={key}")
    finally:
        await dispose_all()


if __name__ == "__main__":
    asyncio.run(main())
