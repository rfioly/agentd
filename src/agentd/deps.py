"""Database, queue, and tenant dependencies for task routes."""

from collections.abc import AsyncIterator
from hashlib import sha256
from typing import Annotated

from arq.connections import ArqRedis
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .db import get_sessionmaker
from .models import ApiKey, Tenant

_bearer = HTTPBearer(auto_error=False)


def hash_api_key(salt: str, key: str) -> str:
    return sha256((salt + key).encode()).hexdigest()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as db:
        yield db


async def get_task_queue(request: Request) -> ArqRedis:
    queue: ArqRedis = request.app.state.task_queue
    return queue


Db = Annotated[AsyncSession, Depends(get_db)]
TaskQueue = Annotated[ArqRedis, Depends(get_task_queue)]


async def get_tenant(
    request: Request,
    db: Db,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Tenant:
    if credentials is not None:
        settings: Settings = request.app.state.settings
        digest = hash_api_key(settings.api_key_salt, credentials.credentials)
        tenant = await db.scalar(
            select(Tenant)
            .join(ApiKey, ApiKey.tenant_id == Tenant.id)
            .where(ApiKey.key_hash == digest, ApiKey.revoked_at.is_(None))
        )
        if tenant is not None:
            request.state.tenant_id = tenant.id
            return tenant
    raise HTTPException(
        status_code=401,
        detail="Invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


CurrentTenant = Annotated[Tenant, Depends(get_tenant)]
