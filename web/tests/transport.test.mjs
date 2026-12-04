import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'

import { createPinia, setActivePinia } from 'pinia'
import { createServer } from 'vite'

const auth = new Map()
globalThis.sessionStorage = {
  getItem: key => auth.get(key) ?? null,
  setItem: (key, value) => auth.set(key, value),
  removeItem: key => auth.delete(key),
}

let server
let setApiKey
let streamTaskEvents
let useTasksStore

before(async () => {
  server = await createServer({
    configFile: false,
    optimizeDeps: { noDiscovery: true, include: [] },
    server: { middlewareMode: true, hmr: false },
  })
  const client = await server.ssrLoadModule('/src/api/client.ts')
  const sse = await server.ssrLoadModule('/src/api/sse.ts')
  const stores = await server.ssrLoadModule('/src/stores/tasks.ts')
  setApiKey = client.setApiKey
  streamTaskEvents = sse.streamTaskEvents
  useTasksStore = stores.useTasksStore
})

after(async () => { await server?.close() })

function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

function task(id, status = 'succeeded') {
  return {
    id,
    tenant_id: 'tenant',
    trace_id: 'trace',
    session_id: null,
    input: 'input',
    status,
    output: null,
    error: null,
    attempts: 1,
    max_attempts: 3,
    created_at: new Date(0).toISOString(),
    started_at: null,
    finished_at: null,
  }
}

function event(seq) {
  return { id: String(seq), task_id: 'task', seq, type: 'turn_start', payload: {}, created_at: '' }
}

function frame(seq) {
  return 'id: ' + seq + '\nevent: task_event\ndata: ' + JSON.stringify(event(seq)) + '\n\n'
}

function storeWithKey() {
  setApiKey('session-a')
  setActivePinia(createPinia())
  return useTasksStore()
}

test('SSE resumes clean EOF with the last delivered ID and ends on stream_end', { timeout: 2500 }, async t => {
  setApiKey('session-a')
  const replies = [
    frame(1),
    frame(2) + 'event: stream_end\ndata: {}\n\n',
  ]
  const cursors = []
  t.mock.method(globalThis, 'fetch', async (_url, init) => {
    cursors.push(init.headers['Last-Event-ID'])
    return new Response(replies.shift())
  })
  const finish = deferred()
  const received = []
  const errors = []
  const stop = streamTaskEvents('task', {
    onEvent: value => received.push(value.seq),
    onError: (error, willRetry) => errors.push([error, willRetry]),
    onEnd: finish.resolve,
  }, { retryBaseMs: 0 })
  try {
    await finish.promise
    assert.deepEqual(cursors, [undefined, '1'])
    assert.deepEqual(received, [1, 2])
    assert.deepEqual(errors.map(entry => entry[1]), [true])
  } finally {
    stop()
  }
})

test('successful opens and replay duplicates do not replenish SSE retries', { timeout: 2500 }, async t => {
  setApiKey('session-a')
  const responses = [frame(1), frame(1), ': keepalive\n\n']
  const fetch = t.mock.method(globalThis, 'fetch', async () => new Response(responses.shift()))
  const terminal = deferred()
  const received = []
  const stop = streamTaskEvents('task', {
    onEvent: value => received.push(value.seq),
    onEnd: () => terminal.resolve('unexpected end'),
    onError: (_error, willRetry) => {
      if (!willRetry) terminal.resolve('retry limit')
    },
  }, { retryBaseMs: 0, maxRetries: 2 })
  try {
    assert.equal(await terminal.promise, 'retry limit')
    assert.equal(fetch.mock.callCount(), 3)
    assert.deepEqual(received, [1])
  } finally {
    stop()
  }
})

test('key switch clears list, detail and history and fences late responses', async t => {
  const store = storeWithKey()
  const lateList = deferred()
  const historyStarted = deferred()
  const lateEvents = deferred()
  const signals = []
  t.mock.method(globalThis, 'fetch', async (url, { headers, signal }) => {
    const old = headers.Authorization === 'Bearer session-a'
    if (old) signals.push(signal)
    if (url === '/v1/tasks/task') return Response.json({ ...task('task'), tool_calls: [] })
    if (url.startsWith('/v1/tasks/task/events?')) {
      historyStarted.resolve()
      return lateEvents.promise
    }
    if (url.startsWith('/v1/tasks?') && old) return lateList.promise
    return Response.json({ items: [task('tenant-b')], next_cursor: null })
  })
  const listing = store.loadFirstPage()
  const detail = store.showDetail('task')
  await historyStarted.promise
  assert.equal(store.detail.id, 'task')
  store.updateApiKey('session-b')
  await store.loadFirstPage()
  lateList.resolve(Response.json({ items: [task('tenant-a')], next_cursor: 'old' }))
  lateEvents.resolve(Response.json({ items: [event(1)], next_after_seq: 1, has_more: false }))
  await Promise.all([listing, detail])
  assert.equal(signals.length, 3)
  assert.ok(signals.every(signal => signal.aborted))
  assert.deepEqual(store.items.map(item => item.id), ['tenant-b'])
  assert.equal(store.detail, null)
  assert.deepEqual(store.events, [])
  assert.equal(store.nextCursor, null)
  assert.equal(store.listLoading, false)
})

test('terminal detail includes the last committed status event', async t => {
  const store = storeWithKey()
  const finalEvent = { ...event(2), type: 'status_changed', payload: { status: 'succeeded' } }
  let finished = false
  const fetch = t.mock.method(globalThis, 'fetch', async url => {
    if (url.includes('/events?')) {
      const items = finished ? [event(1), finalEvent] : [event(1)]
      return Response.json({ items, next_after_seq: items.length, has_more: false })
    }
    if (url.endsWith('/stream')) throw new Error('Unexpected stream for terminal snapshot')
    await Promise.resolve()
    finished = true
    return Response.json({ ...task('task'), tool_calls: [] })
  })

  await store.showDetail('task')
  assert.equal(store.detail.status, 'succeeded')
  assert.deepEqual(store.events, [event(1), finalEvent])
  assert.equal(fetch.mock.callCount(), 2)
})

test('detail follows history pages and cancel merges a TaskOut response', async t => {
  const store = storeWithKey()
  const cursors = []
  const tool = { id: 'tool', task_id: 'task', seq: 1, tool_name: 'fs_read' }
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.endsWith('/cancel')) return Response.json(task('task', 'cancelled'))
    if (url.includes('/events?')) {
      const cursor = new URL(url, 'https://test.invalid').searchParams.get('after_seq')
      cursors.push(cursor)
      return cursor === '0'
        ? Response.json({ items: [event(1)], next_after_seq: 1, has_more: true })
        : Response.json({ items: [event(2)], next_after_seq: 2, has_more: false })
    }
    return Response.json({ ...task('task'), tool_calls: [tool] })
  })
  await store.showDetail('task')
  assert.deepEqual(cursors, ['0', '1'])
  assert.deepEqual(store.events.map(item => item.seq), [1, 2])
  await store.cancel('task')
  assert.equal(store.detail.status, 'cancelled')
  assert.deepEqual(store.detail.tool_calls, [tool])
})


test('a key change closes an active stream and ignores its late event', { timeout: 2500 }, async t => {
  const store = storeWithKey()
  const cancelled = deferred()
  let controller
  let streamSignal
  const fetch = t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/stream')) {
      assert.equal(init.headers.Authorization, 'Bearer session-a')
      streamSignal = init.signal
      return new Response(new ReadableStream({
        start: connection => { controller = connection },
        cancel: cancelled.resolve,
      }))
    }
    if (url.includes('/events?')) {
      return Response.json({ items: [], next_after_seq: 0, has_more: false })
    }
    return Response.json({ ...task('task', 'running'), tool_calls: [] })
  })

  await store.showDetail('task')
  assert.equal(store.streaming, true)
  store.updateApiKey('session-b')
  controller.enqueue(new TextEncoder().encode(frame(1)))
  await cancelled.promise

  assert.ok(streamSignal.aborted)
  assert.equal(store.streaming, false)
  assert.deepEqual(store.events, [])
  assert.equal(fetch.mock.callCount(), 3)
})

test('retry preserves history and opens the next stream at the existing sequence', async t => {
  const store = storeWithKey()
  const tool = { id: 'tool', task_id: 'task', seq: 1, tool_name: 'fs_read' }
  const requests = []
  let controller
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url.endsWith('/retry')) return Response.json(task('task', 'pending'))
    if (url.endsWith('/stream')) {
      requests.push(init.headers['Last-Event-ID'])
      return new Response(new ReadableStream({ start: connection => { controller = connection } }))
    }
    if (url.includes('/events?')) {
      return Response.json({ items: [event(1)], next_after_seq: 1, has_more: false })
    }
    return Response.json({ ...task('task', 'failed'), tool_calls: [tool] })
  })

  await store.showDetail('task')
  await store.retry('task')
  assert.equal(store.detail.status, 'pending')
  assert.deepEqual(store.detail.tool_calls, [tool])
  assert.deepEqual(store.events.map(item => item.seq), [1])
  assert.deepEqual(requests, ['1'])
  store.closeDetail('task')
  controller.close()
})
