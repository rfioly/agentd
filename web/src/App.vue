<script setup lang="ts">
import { ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { useTasksStore } from './stores/tasks'

const route = useRoute()
const router = useRouter()
const store = useTasksStore()
const keyInput = ref('')

function saveKey(): void {
  store.updateApiKey(keyInput.value)
  keyInput.value = ''
  if (store.hasApiKey && route.name !== 'tasks') {
    void router.push({ name: 'tasks' })
  }
}

function clearKey(): void {
  store.updateApiKey('')
  keyInput.value = ''
}

watch(() => route.fullPath, store.syncApiKey)
</script>

<template>
  <div class="app">
    <header class="topbar">
      <div class="brand">agentd <span>执行平台控制台</span></div>
      <div class="spacer" />
      <RouterLink v-if="store.hasApiKey" to="/tasks">任务</RouterLink>
      <button v-if="store.hasApiKey" class="chip" @click="clearKey">清除 Key</button>
    </header>

    <main class="content">
      <div v-if="!store.hasApiKey" class="panel" style="max-width: 520px; margin: 40px auto">
        <h2 class="panel-title">API Key</h2>
        <p class="muted" style="margin-top: 0">
          粘贴租户 API key。请求时会发给后端。Key 只存于 sessionStorage，关闭标签页即清除。
        </p>
        <input
          v-model="keyInput"
          type="password"
          placeholder="dev-key-tenant-one"
          autocomplete="off"
          @keyup.enter="saveKey"
        />
        <div class="row" style="margin-top: 12px">
          <button class="primary" :disabled="keyInput.trim() === ''" @click="saveKey">
            使用此 Key
          </button>
        </div>
      </div>

      <RouterView v-else :key="`${store.keyVersion}:${route.path}`" />
    </main>
  </div>
</template>
