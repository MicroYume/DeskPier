<script setup lang="ts">
import { onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'
import { ChevronDown, ChevronRight, Wrench } from '@lucide/vue'
import type { Host } from '../main'
import type { Overview } from '../model'
import ToolCallRows, { type ToolCallRow } from './ToolCallRows.vue'

const props = defineProps<{
  id: string; title?: string; snapshot: NonNullable<Overview['rows'][number]['calls']>
  host: Host; busy: boolean
}>()
const open = ref(false)
const confirming = ref(false)
const notice = ref('')
const rows = shallowRef<ToolCallRow[]>([])
const loaded = ref<number>()
function collapse() { open.value = false }
onMounted(() => document.addEventListener('visibilitychange', collapse))
onUnmounted(() => document.removeEventListener('visibilitychange', collapse))

// Poll only the counter/version with the rest of the panel. Fetch a fresh
// snapshot on expansion or version change; ignore responses after navigation.
watch([open, () => props.id, () => props.snapshot.revision], async ([visible, id, revision], old, cleanup) => {
  confirming.value = false
  notice.value = ''
  loaded.value = undefined
  if (!visible || id !== old[1]) rows.value = []
  if (!visible || !props.host.listCalls) return
  let stale = false
  cleanup(() => { stale = true })
  try {
    const result = await props.host.listCalls(id)
    if (stale || document.hidden) return
    if (revision !== result.revision) {
      rows.value = []
      notice.value = '记录已更新，正在刷新…'
      return
    }
    rows.value = result.rows
    loaded.value = result.revision
  } catch {
    if (stale) return
    rows.value = []
    notice.value = '读取失败，请收起后重试。'
  }
})

function clear() {
  if (props.busy || !confirming.value || loaded.value !== props.snapshot.revision) return
  confirming.value = false
  props.host.clearCalls?.(props.id, loaded.value)
}
</script>

<template>
  <div class="call-history">
    <button type="button" class="call-toggle" :aria-expanded="open" @click="open = !open">
      <Wrench aria-hidden="true"/>
      <span v-if="title">{{ title }}<small v-if="title !== id"> ({{ id }})</small> · </span>工具调用 {{ snapshot.count }} 次
      <span v-if="snapshot.running" class="call-live">运行中</span>
      <component :is="open ? ChevronDown : ChevronRight" aria-hidden="true"/>
    </button>
    <div v-if="open" class="call-body">
      <p v-if="notice" role="status">{{ notice }}</p>
      <ToolCallRows v-if="rows.length" :rows="rows" />
      <p v-else-if="!notice" role="status">正在读取调用记录…</p>
      <div v-if="loaded === snapshot.revision && rows.length" class="call-footer">
        <template v-if="confirming">
          <span>清空此服务的调用记录？运行中的调用会继续。</span>
          <button class="link" @click="confirming = false">取消</button>
          <button class="link" :disabled="busy" @click="clear">确认清空</button>
        </template>
        <template v-else>
          <span>{{ host.native ? '本机保留最近 50 次调用。命令原文可在操作记录中查看。' : '本机仅保留最近 30 次，不记录参数值和返回正文。' }}</span>
          <button v-if="host.clearCalls" class="link" :disabled="busy" @click="confirming = true">清空记录</button>
        </template>
      </div>
    </div>
  </div>
</template>
