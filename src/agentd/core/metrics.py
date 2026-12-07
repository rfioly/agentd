"""Process-specific metrics for the independently deployed API and worker."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

API_REGISTRY = CollectorRegistry(auto_describe=True)
WORKER_REGISTRY = CollectorRegistry(auto_describe=True)

TASK_DURATION_BUCKETS = (1, 5, 15, 30, 60, 120, 180, 240, 300, 600)
TOOL_DURATION_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1, 2, 5, 15, 30, 60)
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
LLM_DURATION_BUCKETS = (*HTTP_DURATION_BUCKETS, 15, 30, 60, 120, 300)

tasks_total = Counter(
    "agent_tasks_total",
    "Running task attempts that reached a terminal status",
    ["status"],
    registry=WORKER_REGISTRY,
)
task_duration = Histogram(
    "agent_task_duration_seconds",
    "Seconds from claim to terminal state",
    ["status"],
    buckets=TASK_DURATION_BUCKETS,
    registry=WORKER_REGISTRY,
)
tool_calls_total = Counter(
    "agent_tool_calls_total",
    "Tool invocations by outcome",
    ["tool", "status"],
    registry=WORKER_REGISTRY,
)
tool_duration = Histogram(
    "agent_tool_duration_seconds",
    "Tool execution wall clock seconds",
    ["tool"],
    buckets=TOOL_DURATION_BUCKETS,
    registry=WORKER_REGISTRY,
)
sandbox_starts_total = Counter(
    "agent_sandbox_starts_total",
    "Sandbox container starts by outcome",
    ["outcome"],
    registry=WORKER_REGISTRY,
)
llm_calls_total = Counter(
    "agent_llm_calls_total",
    "LLM round trips by outcome",
    ["outcome"],
    registry=WORKER_REGISTRY,
)
llm_duration = Histogram(
    "agent_llm_duration_seconds",
    "LLM round trip wall clock seconds",
    ["outcome"],
    buckets=LLM_DURATION_BUCKETS,
    registry=WORKER_REGISTRY,
)
llm_tokens_total = Counter(
    "agent_llm_tokens_total",
    "LLM tokens consumed by direction",
    ["direction"],
    registry=WORKER_REGISTRY,
)
quota_rejections_worker = Counter(
    "agent_quota_rejections_total",
    "Rejected task submissions or deferred claims",
    ["reason"],
    registry=WORKER_REGISTRY,
)
slow_queries_worker = Counter(
    "agent_db_slow_queries_total",
    "SQL statements slower than the configured threshold",
    ["statement"],
    registry=WORKER_REGISTRY,
)

http_requests_total = Counter(
    "agent_http_requests_total",
    "HTTP requests by route template and status",
    ["method", "route", "status"],
    registry=API_REGISTRY,
)
http_request_duration = Histogram(
    "agent_http_request_duration_seconds",
    "HTTP request seconds by route template",
    ["method", "route"],
    buckets=HTTP_DURATION_BUCKETS,
    registry=API_REGISTRY,
)
queue_depth = Gauge(
    "agent_queue_depth",
    "ARQ jobs in the queue, split by whether they are already due",
    ["state"],
    registry=API_REGISTRY,
)
worker_active_tasks = Gauge(
    "agent_worker_active_tasks",
    "Execution slots currently held across all tenants",
    registry=API_REGISTRY,
)
# A process that has never collected live slots has no measured value yet.
worker_active_tasks.set(float("nan"))

metrics_errors_total = Counter(
    "agent_metrics_collector_errors_total",
    "Live collectors that failed during a scrape",
    ["collector"],
    registry=API_REGISTRY,
)
slow_queries_api = Counter(
    "agent_db_slow_queries_total",
    "SQL statements slower than the configured threshold",
    ["statement"],
    registry=API_REGISTRY,
)
quota_rejections_api = Counter(
    "agent_quota_rejections_total",
    "Rejected task submissions or deferred claims",
    ["reason"],
    registry=API_REGISTRY,
)
