<script setup lang="ts">
import type { TaskStatus } from '../types'

defineProps<{
  status: TaskStatus
}>()

const LABELS: Record<TaskStatus, string> = {
  pending: '排队',
  running: '运行中',
  succeeded: '成功',
  failed: '失败',
  cancelled: '已取消',
  timeout: '超时',
}
</script>

<template>
  <span :class="['badge', status]">{{ LABELS[status] }}</span>
</template>
