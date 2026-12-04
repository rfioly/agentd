/**
 * 与后端 Pydantic schema 一一对应。
 *
 * 为什么手写而不是自动生成：后端用 Pydantic，FastAPI 已经能吐 OpenAPI，
 * 理论上可以用 openapi-typescript 生成。但那会引入一个构建步骤和一份
 * 几千行的生成物，而这个项目的契约只有 8 个端点。手写 + 下面这段
 * 「改后端时必须同步改这里」的清单，比自动生成更好维护。
 *
 * 对应关系（改一处必须改两处）：
 *   agentd/schemas.py:TaskCreate         -> CreateTaskInput
 *   agentd/schemas.py:TaskAccepted       -> TaskAccepted
 *   agentd/schemas.py:TaskOut            -> Task
 *   agentd/schemas.py:ToolCallOut        -> ToolCall
 *   agentd/schemas.py:TaskDetail         -> TaskDetail
 *   agentd/schemas.py:TaskPage           -> TaskPage
 *   agentd/schemas.py:EventOut           -> TaskEvent
 *   agentd/schemas.py:EventPage          -> EventPage
 */

export const TASK_STATUSES = [
  'pending',
  'running',
  'succeeded',
  'failed',
  'cancelled',
  'timeout',
] as const

export type TaskStatus = (typeof TASK_STATUSES)[number]

export const TERMINAL_STATUSES: readonly TaskStatus[] = [
  'succeeded',
  'failed',
  'cancelled',
  'timeout',
]

export function isTerminal(status: TaskStatus): boolean {
  return TERMINAL_STATUSES.includes(status)
}

export interface CreateTaskInput {
  input: string
}

export interface TaskAccepted {
  id: string
  status: TaskStatus
  trace_id: string
}

export interface Task {
  id: string
  status: TaskStatus
  trace_id: string
  tenant_id: string
  session_id: string | null
  input: string
  output: string | null
  error: string | null
  attempts: number
  max_attempts: number
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export interface ToolCall {
  id: string
  task_id: string
  seq: number
  tool_name: string
  args: Record<string, unknown>
  result: unknown
  status: string
  error: string | null
  duration_ms: number | null
  sandbox_id: string | null
}

export interface TaskDetail extends Task {
  tool_calls: ToolCall[]
}

export interface TaskPage {
  items: Task[]
  next_cursor: string | null
}

export interface TaskEvent {
  id: string
  task_id: string
  seq: number
  type: string
  payload: Record<string, unknown>
  created_at: string
}

export interface EventPage {
  items: TaskEvent[]
  next_after_seq: number
  has_more: boolean
}
