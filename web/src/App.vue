<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { getApiKey, setApiKey } from './api/client'

const route = useRoute()
const router = useRouter()

const keyInput = ref(getApiKey())
const saved = ref(getApiKey() !== '')

const needsKey = computed(() => !saved.value)

function saveKey(): void {
  setApiKey(keyInput.value)
  saved.value = keyInput.value.trim() !== ''
  if (saved.value && route.name !== 'tasks') {
    void router.push({ name: 'tasks' })
  }
}

function clearKey(): void {
  setApiKey('')
  keyInput.value = ''
  saved.value = false
}

// 每次导航时重新读：用户可能在另一个标签页里清掉了。
watch(
  () => route.fullPath,
  () => {
    saved.value = getApiKey() !== ''
  },
)
</script>

<template>
  <div class="app">
    <header class="topbar">
      <div class="brand">agentd <span>执行平台控制台</span></div>
      <div class="spacer" />
      <RouterLink v-if="saved" to="/tasks">任务</RouterLink>
      <button v-if="saved" class="chip" @click="clearKey">清除 Key</button>
    </header>

    <main class="content">
      <div v-if="needsKey" class="panel" style="max-width: 520px; margin: 40px auto">
        <h2 class="panel-title">API Key</h2>
        <p class="muted" style="margin-top: 0">
          粘贴租户 API key。存于 sessionStorage，关闭标签页即清除；不上传、不写入
          localStorage，也不会进前端构建产物。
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

      <RouterView v-else />
    </main>
  </div>
</template>
