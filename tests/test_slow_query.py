from time import sleep

from prometheus_client import CollectorRegistry, Counter, generate_latest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from agentd.core.slow_query import install_slow_query_logging, normalize_statement


def test_sql_labels_strip_literals_before_truncating() -> None:
    first = "SELECT 'a hidden ''value''', $$another secret$$, 1234"
    second = "SELECT 'different', $tag$other secret$tag$, 5678"
    assert normalize_statement(first) == normalize_statement(second)
    assert len(normalize_statement("SELECT '" + "sensitive" * 100 + "'")) < 20
    assert normalize_statement("SELECT 42 -- credentials") == "SELECT ?"
    assert normalize_statement("SELECT $42, 0.25e+1") == "SELECT ?, ?"


async def test_slow_sql_counts_once_on_async_engine_without_bound_values() -> None:
    registry = CollectorRegistry()
    counter = Counter("test_slow_statements_total", "Slow SQL", ["statement"], registry=registry)
    engine = create_async_engine("sqlite+aiosqlite://")

    def pause(seconds: float) -> float:
        sleep(seconds)
        return seconds

    @event.listens_for(engine.sync_engine, "connect")
    def register_pause(connection, record) -> None:
        connection.create_function("test_pause", 1, pause)

    install_slow_query_logging(engine, counter, 5)
    install_slow_query_logging(engine, counter, 5)
    try:
        async with engine.connect() as db:
            assert (
                await db.execute(
                    text("SELECT test_pause(0.02), :value"), {"value": "unlogged test string"}
                )
            ).one()[1] == "unlogged test string"
        sample = registry.get_sample_value(
            "test_slow_statements_total", {"statement": "SELECT test_pause(?), ?"}
        )
        assert sample == 1
        assert b"unlogged test string" not in generate_latest(registry)
    finally:
        await engine.dispose()
