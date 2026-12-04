"""Sample async-engine SQL latency without emitting bound values."""

from __future__ import annotations

import re
from threading import Lock
from time import perf_counter
from typing import Any

from prometheus_client import Counter
from sqlalchemy import event
from sqlalchemy.engine import Connection, ExecutionContext
from sqlalchemy.ext.asyncio import AsyncEngine

from .logging import get_logger

log = get_logger(__name__)
_STARTED = "_agentd_query_started"
_MAX_STATEMENT_LABELS = 128
_SQL_VALUES = re.compile(
    r"""
      (?P<comment> /\* .*? \*/ | --[^\r\n]* )
    | \$ (?P<tag>[A-Za-z_][A-Za-z0-9_]*|) \$ .*? \$ (?P=tag) \$
    | (?:\b[Ee])? '(?:''|\\.|[^'\\])*'
    | \$\d+
    | (?<![\w$]) [-+]? (?:\d+(?:\.\d*)?|\.\d+) (?:[eE][-+]?\d+)? (?![\w.])
    """,
    re.DOTALL | re.VERBOSE,
)


def normalize_statement(statement: str) -> str:
    """Redact literals before clipping the shape used in logs and metric labels."""
    scrubbed = _SQL_VALUES.sub(lambda match: " " if match.group("comment") else "?", statement)
    return " ".join(scrubbed.split())[:200]


def _start_timer(
    conn: Connection,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: ExecutionContext | None,
    executemany: bool,
) -> None:
    if context is not None:
        context.__dict__[_STARTED] = perf_counter()


def install_slow_query_logging(engine: AsyncEngine, counter: Counter, threshold_ms: int) -> None:
    """Install the observers once on the async engine's synchronous event target."""
    sync_engine = engine.sync_engine
    if event.contains(sync_engine, "before_cursor_execute", _start_timer):
        return

    labels: set[str] = set()
    labels_lock = Lock()

    def record(
        conn: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext | None,
        executemany: bool,
    ) -> None:
        started = None if context is None else context.__dict__.get(_STARTED)
        if not isinstance(started, float):
            return
        elapsed_ms = (perf_counter() - started) * 1000
        if elapsed_ms < threshold_ms:
            return

        shape = normalize_statement(statement)
        with labels_lock:
            if len(labels) < _MAX_STATEMENT_LABELS:
                labels.add(shape)
            label = shape if shape in labels else "other"
        counter.labels(statement=label).inc()
        log.warning("slow_query", elapsed_ms=round(elapsed_ms, 1), statement=label)

    event.listen(sync_engine, "before_cursor_execute", _start_timer)
    event.listen(sync_engine, "after_cursor_execute", record)
