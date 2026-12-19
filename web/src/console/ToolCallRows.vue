<script setup lang="ts">
import { ref, useId, watch } from 'vue'
import { ChevronDown } from '@lucide/vue'

export type ToolCallRow = {
  id: string
  name: string
  started: number
  source: 'local' | 'oauth' | 'link' | 'address'
  status: 'running' | 'completed' | 'error' | 'interrupted' | 'cancelled' | 'revoked'
  duration_ms: number | null
  argument_count: number
  argument_names: string[]
  result_count: number | null
  structured: boolean
}

const props = defineProps<{
  rows: readonly ToolCallRow[]
}>()

const instanceId = useId()
const expandedId = ref<string | null>(null)

const sourceLabels: Record<ToolCallRow['source'], string> = {
  local: '本机客户端',
  oauth: '公网 OAuth',
  link: '临时连接',
  address: '固定地址',
}

const statusLabels: Record<ToolCallRow['status'], string> = {
  running: '运行中',
  completed: '已完成',
  error: '工具报错',
  interrupted: '已中断',
  cancelled: '已取消',
  revoked: '已撤权',
}

// Keep expanded detail when the same id refreshes in place; clear once that row is evicted
// (handles both array replacement and in-place reactive mutations).
watch(
  () => (expandedId.value === null ? true : props.rows.some((row) => row.id === expandedId.value)),
  (present) => {
    if (!present) expandedId.value = null
  },
)

function isExpanded(id: string): boolean {
  return expandedId.value === id
}

function toggleRow(id: string): void {
  expandedId.value = expandedId.value === id ? null : id
}

function formatTime(started: number): string {
  if (!Number.isFinite(started)) return '--:--:--'
  return new Date(started * 1000).toLocaleTimeString('zh-CN', { hour12: false })
}

function formatDateTime(started: number): string {
  if (!Number.isFinite(started)) return '未知时间'
  return new Date(started * 1000).toLocaleString('zh-CN', { hour12: false })
}

function formatIsoTime(started: number): string | undefined {
  if (!Number.isFinite(started)) return undefined
  const date = new Date(started * 1000)
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString()
}

function formatDuration(row: ToolCallRow): string {
  if (row.duration_ms === null || !Number.isFinite(row.duration_ms)) {
    return row.status === 'running' ? '进行中' : '—'
  }
  const ms = Math.max(0, Math.round(row.duration_ms))
  if (ms < 1000) return `${ms} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms >= 10_000 ? 1 : 2)} s`
  const minutes = Math.floor(ms / 60_000)
  const seconds = Math.floor((ms % 60_000) / 1000)
  return `${minutes}m ${seconds}s`
}

</script>

<template>
  <div class="dp-call-list">
    <p v-if="!rows.length" class="dp-call-empty" role="status">暂无工具调用记录</p>

    <ul v-else class="dp-call-items" aria-label="工具调用记录列表">
      <li
        v-for="row in rows"
        :key="row.id"
        class="dp-call-item"
        :class="{ 'dp-call-item--open': isExpanded(row.id) }"
      >
        <button
          :id="`${instanceId}-call-${row.id}`"
          @keydown.esc="expandedId = null"
          type="button"
          class="dp-call-row"
          :aria-expanded="isExpanded(row.id)"
          :aria-controls="isExpanded(row.id) ? `${instanceId}-detail-${row.id}` : undefined"
          @click="toggleRow(row.id)"
        >
          <time class="dp-call-time" :datetime="formatIsoTime(row.started)">
            {{ formatTime(row.started) }}
          </time>

          <code class="dp-call-name" dir="ltr">{{ row.name }}</code>

          <span class="dp-call-summary-meta">
            <span class="dp-call-status" :class="`dp-call-status--${row.status}`">
              <span class="dp-call-dot" aria-hidden="true" />
              {{ statusLabels[row.status] }}
            </span>
            <span class="dp-call-duration">{{ formatDuration(row) }}</span>
          </span>

          <ChevronDown
            class="dp-call-chevron"
            :class="{ 'dp-call-chevron--open': isExpanded(row.id) }"
            aria-hidden="true"
          />
        </button>

        <div
          v-if="isExpanded(row.id)"
          :id="`${instanceId}-detail-${row.id}`"
          class="dp-call-detail"
          role="region"
          :aria-labelledby="`${instanceId}-call-${row.id}`"
        >
          <dl class="dp-call-dl">
            <dt>调用来源</dt><dd>{{ sourceLabels[row.source] }}</dd>
            <dt>开始时间</dt><dd>{{ formatDateTime(row.started) }}</dd>
            <dt>调用参数</dt>
            <dd>
              <span v-if="!row.argument_count">无参数</span>
              <template v-else>
                <span>共 {{ row.argument_count }} 项</span>
                <code v-for="name in row.argument_names" :key="name" class="dp-call-chip" dir="ltr">{{ name }}</code>
                <span v-if="row.argument_names.length < row.argument_count">另有 {{ row.argument_count - row.argument_names.length }} 项未显示</span>
              </template>
            </dd>
            <dt>返回结果</dt>
            <dd v-if="row.result_count !== null">
              {{ row.result_count }} 个内容块{{ row.structured ? ' · 含结构化数据' : '' }}
            </dd>
            <dd v-else>{{ row.status === 'running' ? '等待返回' : '未记录返回结果' }}</dd>
          </dl>
        </div>
      </li>
    </ul>
  </div>
</template>
