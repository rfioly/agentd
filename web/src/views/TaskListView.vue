<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '../api/client'
import StatusBadge from '../components/StatusBadge.vue'
import { useTasksStore } from '../stores/tasks'
import { TASK_STATUSES, type TaskStatus } from '../types'

const store = useTasksStore()
const router = useRouter()

const draft = ref('')
const submitting = ref(false)
const submitError = ref<string | null>(null)

const filters = computed<readonly (TaskStatus | null)[]>(() => [null, ...TASK_STATUSES])

// 筛选按钮贴中文。直接渲染 status 枚举值会让界面出现
// 「pending / running / succeeded」六串英文，和表格里的「成功 / 失败」两套语言。
const FILTER_LABELS: Record<TaskStatus, string> = {
  pending: '排队中',
  running: '运行中',
  succeeded: '成功',
  failed: '失败',
  cancelled: '已取消',
  timeout: '超时',
}

function filterLabel(filter: TaskStatus | null): string {
  return filter === null ? '全部' : FILTER_LABELS[filter]
}

onMounted(async () => {
  if (store.items.length === 0) {
    await store.loadFirstPage()
  }
})

async function submit(): Promise<void> {
  const text = draft.value.trim()
  if (text === '' || submitting.value) return
  submitting.value = true
  submitError.value = null
  const keyVersion = store.keyVersion
  try {
    const id = await store.submit(text)
    if (id === null || keyVersion !== store.keyVersion) return
    draft.value = ''
    await router.push({ name: 'task-detail', params: { id } })
  } catch (error) {
    submitError.value =
      error instanceof ApiError ? `${error.status} ${error.detail}` : String(error)
  } finally {
    submitting.value = false
  }
}

function open(id: string): void {
  void router.push({ name: 'task-detail', params: { id } })
}

function shortId(id: string): string {
  return id.slice(0, 8)
}

function formatTime(iso: string | null): string {
  if (iso === null) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('zh-CN', { hour12: false })
}

function duration(row: { started_at: string | null; finished_at: string | null }): string {
  if (row.started_at === null) return '—'
  const start = new Date(row.started_at).getTime()
  const end = row.finished_at === null ? Date.now() : new Date(row.finished_at).getTime()
  if (Number.isNaN(start) || Number.isNaN(end)) return '—'
  const seconds = (end - start) / 1000
  return seconds < 1 ? `${Math.round(seconds * 1000)} ms` : `${seconds.toFixed(1)} s`
}
</script>

<template>
  <section class="panel composer">
    <h2 class="panel-title">提交任务</h2>
    <textarea
      v-model="draft"
      placeholder="用一句话描述要做的事。当前本地执行器只认「列出当前目录的文件」，演示请照抄这一句。"
      @keydown.ctrl.enter="submit"
    />
    <div class="row wrap" style="margin-top: 10px">
      <button class="primary" :disabled="draft.trim() === '' || submitting" @click="submit">
        {{ submitting ? '提交中…' : '提交（Ctrl+Enter）' }}
      </button>
      <span class="muted">引擎会把它拆成多轮工具调用，全程跑在隔离容器里。</span>
    </div>
    <div v-if="submitError" class="error-box" style="margin-top: 12px">
      {{ submitError }}
    </div>
  </section>

  <section class="panel">
    <h2 class="panel-title">任务</h2>

    <div class="toolbar">
      <button
        v-for="filter in filters"
        :key="filter ?? 'all'"
        :class="['chip', { active: store.statusFilter === filter }]"
        @click="store.setFilter(filter)"
      >
        {{ filterLabel(filter) }}
      </button>
      <div class="spacer" style="flex: 1" />
      <button :disabled="store.listLoading" @click="store.loadFirstPage()">刷新</button>
    </div>

    <div v-if="store.listError" class="error-box">{{ store.listError }}</div>

    <div v-if="store.items.length > 0" class="table-wrap">
      <table>
      <thead>
        <tr>
          <th style="width: 88px">ID</th>
          <th style="width: 92px">状态</th>
          <th>输入</th>
          <th style="width: 96px">耗时</th>
          <th style="width: 172px">创建时间</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in store.items" :key="row.id" @click="open(row.id)">
          <td class="mono">{{ shortId(row.id) }}</td>
          <td><StatusBadge :status="row.status" /></td>
          <td>{{ row.input }}</td>
          <td class="mono">{{ duration(row) }}</td>
          <td class="mono">{{ formatTime(row.created_at) }}</td>
        </tr>
        </tbody>
      </table>
    </div>

    <div v-else-if="store.listLoading" class="empty">加载中…</div>
    <div v-else class="empty">还没有任务。上面输入一句就能跑。</div>

    <div v-if="store.hasMore" class="row" style="justify-content: center; margin-top: 14px">
      <button :disabled="store.listLoading" @click="store.loadMore()">
        {{ store.listLoading ? '加载中…' : '加载更多' }}
      </button>
    </div>
  </section>
</template>
