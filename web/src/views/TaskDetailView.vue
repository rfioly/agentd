<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '../api/client'
import StatusBadge from '../components/StatusBadge.vue'
import { useTasksStore } from '../stores/tasks'
import type { TaskEvent, ToolCall } from '../types'

const props = defineProps<{ id: string }>()
const store = useTasksStore()
const router = useRouter()

const actionError = ref<string | null>(null)
const busy = ref(false)

const task = computed(() => store.detail)
const canCancel = computed(
  () => task.value !== null && (task.value.status === 'pending' || task.value.status === 'running'),
)
const canRetry = computed(
  () => task.value !== null && ['failed', 'cancelled', 'timeout'].includes(task.value.status),
)

onMounted(async () => {
  await Promise.all([store.loadDetail(props.id), store.loadEvents(props.id)])
  if (store.detail !== null && !store.detailIsTerminal) {
    store.openStream(props.id)
  }
})

// 离开页面必须显式关流：SSE 连接不会因为路由切换自动断开，
// 忘了关的话每进一次详情页就多一条常驻 HTTP 连接。
onBeforeUnmount(() => {
  store.closeStream()
})

function guard(error: unknown): string {
  return error instanceof ApiError
    ? `${error.status} ${error.detail}`
    : error instanceof Error
      ? error.message
      : String(error)
}

async function cancel(): Promise<void> {
  if (busy.value) return
  busy.value = true
  actionError.value = null
  try {
    await store.cancel(props.id)
  } catch (error) {
    actionError.value = guard(error)
  } finally {
    busy.value = false
  }
}

async function retry(): Promise<void> {
  if (busy.value) return
  busy.value = true
  actionError.value = null
  try {
    await store.retry(props.id)
  } catch (error) {
    actionError.value = guard(error)
  } finally {
    busy.value = false
  }
}

function refresh(): void {
  void store.loadDetail(props.id)
  void store.loadEvents(props.id)
}

function back(): void {
  void router.push({ name: 'tasks' })
}

function formatTime(iso: string | null): string {
  if (iso === null) return '—'
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString('zh-CN', { hour12: false })
}

function durationOf(call: ToolCall): string {
  return call.duration_ms === null ? '—' : `${call.duration_ms} ms`
}

function pretty(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

// 打开一个已经跑完的任务时根本不会开流（见 onMounted 里的 detailIsTerminal 判断），
// 所以这里必须先看任务本身是否终态，否则终态任务会显示「未连接」——把正常状态渲染成故障。
const streamLabel = computed<string>(() => {
  if (store.streaming) return '实时连接中'
  if (store.detail !== null && store.detailIsTerminal) return '任务已结束'
  if (store.streamDone) return '事件流已结束'
  if (store.streamError !== null) return '连接中断'
  return '未连接'
})

function eventLabel(event: TaskEvent): string {
  // 名字必须与后端 emit 的字符串逐字一致，来源：
  //   agentd/task_state.py:42 emit "status_changed"
  //   agentd/agent/loop.py:125/140/152/164/183/221 emit turn_start/turn_end/
  //   tool_call/tool_result/tool_error
  const map: Record<string, string> = {
    status_changed: '状态变更',
    turn_start: '开始回合',
    turn_end: '结束回合',
    tool_call: '调用工具',
    tool_result: '工具结果',
    tool_error: '工具报错',
    message: '消息',
  }
  return map[event.type] ?? event.type
}
</script>

<template>
  <div class="panel">
    <div class="row wrap" style="margin-bottom: 12px">
      <button @click="back">← 返回列表</button>
      <button :disabled="store.detailLoading" @click="refresh">刷新</button>
      <button v-if="canCancel" class="danger" :disabled="busy" @click="cancel">取消</button>
      <button v-if="canRetry" :disabled="busy" @click="retry">重试</button>
      <div style="flex: 1" />
      <span class="live-dot" :class="{ on: store.streaming, done: store.streamDone }">
        <i />{{ streamLabel }}
      </span>
    </div>

    <div v-if="actionError" class="error-box">{{ actionError }}</div>
    <div v-if="store.streamError" class="error-box">{{ store.streamError }}</div>
    <div v-if="store.detailError" class="error-box">{{ store.detailError }}</div>

    <div v-if="task === null" class="empty">
      {{ store.detailLoading ? '加载中…' : '任务不存在或无权访问。' }}
    </div>

    <template v-else>
      <div class="row" style="margin-bottom: 10px">
        <StatusBadge :status="task.status" />
        <span class="mono muted">{{ task.id }}</span>
      </div>

      <dl class="kv">
        <dt>输入</dt>
        <dd>{{ task.input }}</dd>
        <dt>trace_id</dt>
        <dd class="mono">{{ task.trace_id }}</dd>
        <dt>尝试次数</dt>
        <dd>{{ task.attempts }} / {{ task.max_attempts }}</dd>
        <dt>创建 / 开始 / 结束</dt>
        <dd class="mono">
          {{ formatTime(task.created_at) }} → {{ formatTime(task.started_at) }} →
          {{ formatTime(task.finished_at) }}
        </dd>
        <dt v-if="task.output !== null">输出</dt>
        <dd v-if="task.output !== null"><pre>{{ task.output }}</pre></dd>
        <dt v-if="task.error !== null">错误</dt>
        <dd v-if="task.error !== null"><pre style="color: #ffb4ad">{{ task.error }}</pre></dd>
      </dl>
    </template>
  </div>

  <div class="panel">
    <h2 class="panel-title">事件流（{{ store.events.length }}）</h2>
    <div class="event-list">
      <div v-for="event in store.events" :key="event.id" class="event">
        <div class="event-head">
          <span class="event-seq">#{{ event.seq }}</span>
          <span class="event-type">{{ eventLabel(event) }}</span>
          <span class="mono">{{ formatTime(event.created_at) }}</span>
        </div>
        <pre>{{ pretty(event.payload) }}</pre>
      </div>
      <div v-if="store.events.length === 0" class="empty">暂无事件</div>
    </div>
  </div>

  <div v-if="task !== null" class="panel">
    <h2 class="panel-title">工具调用（{{ task.tool_calls.length }}）</h2>
    <table v-if="task.tool_calls.length > 0">
      <thead>
        <tr>
          <th style="width: 56px">#</th>
          <th style="width: 130px">工具</th>
          <th style="width: 90px">状态</th>
          <th style="width: 90px">耗时</th>
          <th>参数</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="call in task.tool_calls" :key="call.id">
          <td class="mono">{{ call.seq }}</td>
          <td class="mono">{{ call.tool_name }}</td>
          <td class="mono">{{ call.status }}</td>
          <td class="mono">{{ durationOf(call) }}</td>
          <td><pre style="max-height: 140px">{{ pretty(call.args) }}</pre></td>
        </tr>
      </tbody>
    </table>
    <div v-else class="empty">还没有工具调用</div>
  </div>
</template>
