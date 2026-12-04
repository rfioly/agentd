"""Request and response models for task APIs."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import TaskStatus


class TaskCreate(BaseModel):
    input: str = Field(min_length=1)

    @field_validator("input")
    @classmethod
    def require_nonblank_input(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("input must not be blank")
        return value


class TaskAccepted(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: TaskStatus
    trace_id: str


class TaskOut(TaskAccepted):
    tenant_id: UUID
    session_id: UUID | None
    input: str
    output: str | None
    error: str | None
    attempts: int
    max_attempts: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class ToolCallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    seq: int
    tool_name: str
    args: dict[str, Any]
    result: Any
    status: str
    error: str | None
    duration_ms: int | None
    sandbox_id: str | None


class TaskDetail(TaskOut):
    tool_calls: list[ToolCallOut]


class TaskPage(BaseModel):
    items: list[TaskOut]
    next_cursor: str | None


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: datetime


class EventPage(BaseModel):
    items: list[EventOut]
    next_after_seq: int
    has_more: bool
