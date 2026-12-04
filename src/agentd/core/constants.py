"""Task ownership timings shared by the worker and slot ledger."""

from datetime import timedelta

HEARTBEAT_INTERVAL = 10
STALE_AFTER = timedelta(seconds=30)
