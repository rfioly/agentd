/** Keep task data and network requests scoped to the current API key and detail view. */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import { api, ApiError, getApiKey, setApiKey } from '../api/client'
import { streamTaskEvents } from '../api/sse'
import type { Task, TaskDetail, TaskEvent, TaskStatus } from '../types'
import { isTerminal } from '../types'

interface DetailScope {
  id: string
  controller: AbortController
  readId: number
  visibleReads: number
}

export const useTasksStore = defineStore('tasks', () => {
  const items = ref<Task[]>([])
  const nextCursor = ref<string | null>(null)
  const listLoading = ref(false)
  const listError = ref<string | null>(null)
  const statusFilter = ref<TaskStatus | null>(null)

  const detail = ref<TaskDetail | null>(null)
  const events = ref<TaskEvent[]>([])
  const detailLoading = ref(false)
  const detailError = ref<string | null>(null)
  const streaming = ref(false)
  const streamDone = ref(false)
  const streamError = ref<string | null>(null)
  const lastSeq = ref(0)

  let activeKey = getApiKey()
  const hasApiKey = ref(activeKey !== '')
  const keyVersion = ref(0)

  let session = new AbortController()
  let listReadId = 0
  let selectedDetail: DetailScope | null = null
  let streamVersion = 0
  let stopStream: (() => void) | null = null

  const hasMore = computed(() => nextCursor.value !== null)
  const detailIsTerminal = computed(() =>
    detail.value === null ? true : isTerminal(detail.value.status),
  )

  function errorText(error: unknown): string {
    if (error instanceof ApiError) {
      return error.traceId === null
        ? `${error.status} ${error.detail}`
        : `${error.status} ${error.detail} (trace ${error.traceId})`
    }
    return error instanceof Error ? error.message : String(error)
  }

  function mergeTask(task: Task): void {
    const index = items.value.findIndex((row) => row.id === task.id)
    if (statusFilter.value !== null && statusFilter.value !== task.status) {
      if (index !== -1) items.value = items.value.filter((row) => row.id !== task.id)
      return
    }
    items.value =
      index === -1
        ? [task, ...items.value]
        : items.value.map((row, i) => (i === index ? task : row))
  }

  async function loadPage(cursor?: string): Promise<void> {
    const signal = session.signal
    const readId = ++listReadId
    const current = (): boolean => !signal.aborted && readId === listReadId
    listLoading.value = true
    listError.value = null
    try {
      const page = await api.listTasks({
        ...(statusFilter.value === null ? {} : { status: statusFilter.value }),
        ...(cursor === undefined ? {} : { cursor }),
        limit: 20,
      }, signal)
      if (!current()) return
      if (cursor === undefined) {
        items.value = page.items
      } else {
        const seen = new Set(items.value.map((row) => row.id))
        items.value = [...items.value, ...page.items.filter((row) => !seen.has(row.id))]
      }
      nextCursor.value = page.next_cursor
    } catch (error) {
      if (current()) listError.value = errorText(error)
    } finally {
      if (current()) listLoading.value = false
    }
  }

  async function loadFirstPage(): Promise<void> {
    await loadPage()
  }

  async function loadMore(): Promise<void> {
    if (nextCursor.value !== null && !listLoading.value) {
      await loadPage(nextCursor.value)
    }
  }

  async function setFilter(status: TaskStatus | null): Promise<void> {
    statusFilter.value = status
    nextCursor.value = null
    await loadFirstPage()
  }

  async function submit(input: string): Promise<string | null> {
    const signal = session.signal
    try {
      const accepted = await api.createTask(input, signal)
      if (signal.aborted) return null
      await loadFirstPage()
      return signal.aborted ? null : accepted.id
    } catch (error) {
      if (!signal.aborted) throw error
      return null
    }
  }

  function scopeFor(id: string): DetailScope | null {
    return selectedDetail?.id === id ? selectedDetail : null
  }

  async function loadDetail(id: string, quiet = false): Promise<void> {
    const scope = scopeFor(id)
    if (scope === null) return
    const signal = scope.controller.signal
    const readId = ++scope.readId
    if (!quiet) {
      scope.visibleReads += 1
      detailLoading.value = true
      detailError.value = null
    }
    try {
      const fresh = await api.getTask(id, signal)
      if (!signal.aborted && scope.readId === readId) {
        detail.value = fresh
        mergeTask(fresh)
      }
    } catch (error) {
      if (!quiet && !signal.aborted && scope.readId === readId) {
        detailError.value = errorText(error)
      }
    } finally {
      if (!quiet && !signal.aborted) {
        scope.visibleReads -= 1
        detailLoading.value = scope.visibleReads > 0
      }
    }
  }

  async function loadEvents(id: string): Promise<void> {
    const scope = scopeFor(id)
    if (scope === null) return
    const signal = scope.controller.signal
    let cursor = lastSeq.value
    try {
      while (!signal.aborted) {
        const page = await api.listEvents(id, cursor, 1000, signal)
        if (signal.aborted) return
        for (const event of page.items) appendEvent(id, event)
        if (!page.has_more) return
        if (page.next_after_seq <= cursor) throw new Error('事件分页游标未前进')
        cursor = page.next_after_seq
      }
    } catch (error) {
      if (!signal.aborted) detailError.value = errorText(error)
    }
  }

  function appendEvent(id: string, event: TaskEvent): boolean {
    if (event.task_id !== id || event.seq <= lastSeq.value) return false
    lastSeq.value = event.seq
    events.value.push(event)
    return true
  }

  function openStream(id: string): void {
    const scope = scopeFor(id)
    if (scope === null) return
    closeStream()
    const version = streamVersion
    const current = (): boolean =>
      !scope.controller.signal.aborted && version === streamVersion
    streaming.value = true
    streamError.value = null

    stopStream = streamTaskEvents(id, {
      onEvent: (event) => {
        if (!current() || !appendEvent(id, event)) return
        if (event.type === 'status_changed') void loadDetail(id, true)
      },
      onEnd: () => {
        if (!current()) return
        streaming.value = false
        streamDone.value = true
        void loadDetail(id)
      },
      onError: (error, willRetry) => {
        if (!current()) return
        streamError.value = willRetry
          ? `连接中断，正在重试：${error.message}`
          : `连接中断：${error.message}`
        if (!willRetry) streaming.value = false
      },
      onOpen: () => {
        if (current()) streamError.value = null
      },
    }, { afterSeq: lastSeq.value, signal: scope.controller.signal })
  }

  function closeStream(): void {
    streamVersion += 1
    stopStream?.()
    stopStream = null
    streaming.value = false
    streamDone.value = false
  }

  function closeDetail(id?: string): void {
    if (id !== undefined && selectedDetail?.id !== id) return
    closeStream()
    selectedDetail?.controller.abort()
    selectedDetail = null
    detail.value = null
    events.value = []
    lastSeq.value = 0
    detailLoading.value = false
    detailError.value = null
    streamError.value = null
  }

  async function showDetail(id: string): Promise<void> {
    closeDetail()
    const controller = new AbortController()
    selectedDetail = { id, controller, readId: 0, visibleReads: 0 }
    await loadDetail(id)
    if (controller.signal.aborted || detail.value === null) return

    // Fetch history after the snapshot so a terminal status includes its committed event.
    await loadEvents(id)
    if (!controller.signal.aborted && !detailIsTerminal.value) {
      openStream(id)
    }
  }

  async function updateTask(
    id: string,
    action: (id: string, signal: AbortSignal) => Promise<Task>,
  ): Promise<boolean> {
    const scope = scopeFor(id)
    if (scope === null) return false
    const signal = scope.controller.signal
    const readId = scope.readId
    try {
      const updated = await action(id, signal)
      if (signal.aborted) return false
      if (scope.readId === readId) {
        scope.readId += 1
        if (detail.value?.id === id) {
          detail.value = { ...detail.value, ...updated }
        }
        mergeTask(updated)
      } else {
        void loadDetail(id, true)
      }
      return true
    } catch (error) {
      if (!signal.aborted) throw error
      return false
    }
  }

  async function cancel(id: string): Promise<void> {
    await updateTask(id, api.cancelTask)
  }

  async function retry(id: string): Promise<void> {
    const scope = scopeFor(id)
    if (scope !== null && await updateTask(id, api.retryTask) && !scope.controller.signal.aborted) {
      openStream(id)
    }
  }

  function reset(): void {
    session.abort()
    session = new AbortController()
    closeDetail()
    items.value = []
    nextCursor.value = null
    listLoading.value = false
    listError.value = null
    statusFilter.value = null
  }

  function syncApiKey(): void {
    const key = getApiKey()
    if (key === activeKey) return
    reset()
    activeKey = key
    hasApiKey.value = key !== ''
    keyVersion.value += 1
  }

  function updateApiKey(key: string): void {
    setApiKey(key)
    syncApiKey()
  }

  return {
    items,
    nextCursor,
    listLoading,
    listError,
    statusFilter,
    detail,
    events,
    detailLoading,
    detailError,
    streaming,
    streamDone,
    streamError,
    lastSeq,
    hasMore,
    detailIsTerminal,
    hasApiKey,
    keyVersion,
    loadFirstPage,
    loadMore,
    setFilter,
    submit,
    loadDetail,
    loadEvents,
    showDetail,
    closeDetail,
    cancel,
    retry,
    syncApiKey,
    updateApiKey,
    reset,
  }
})
