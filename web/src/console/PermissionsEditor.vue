<script setup lang="ts">
import { onMounted, ref, shallowRef, watch } from 'vue'
import type { Overview } from '../model'
import ToolPermissions, { type ToolPermissionsChangePayload } from './ToolPermissions.vue'
import css from './console.css?inline'

const props = defineProps<{
  serviceId: string
  native?: boolean
  title: string
  snapshot: NonNullable<Overview['rows'][number]['permissions']>
  running: boolean
  busy: boolean
}>()
const emit = defineEmits<{ save: [id: string, names: string[], revision: number] }>()

// Keep Tailwind's reset and utilities separate from the existing overview's
// selectors (.grid, button, etc.) until the full console is the page root.
const surface = ref<HTMLElement>()
const target = shallowRef<HTMLElement>()
onMounted(() => {
  const shadow = surface.value!.attachShadow({ mode: 'open' })
  const sheet = new CSSStyleSheet()
  sheet.replaceSync(css)
  shadow.adoptedStyleSheets = [sheet]
  target.value = shadow.appendChild(document.createElement('div'))
})

const dialog = ref<HTMLDialogElement>()
const notice = ref('')
const pending = shallowRef<{
  serviceId: string; revision: number; names: string[]; added: string[]; removed: string[]
}>()

function discard() {
  pending.value = undefined
  dialog.value?.close()
}
watch([() => props.serviceId, () => props.snapshot.revision, () => props.running, () => props.busy],
  ([id, revision, running, busy]) => {
    const item = pending.value
    if (!item || (item.serviceId === id && item.revision === revision && running && !busy)) return
    discard()
    notice.value = '服务状态已变化，请重新核对工具权限。'
  })

function propose({ serviceId, names }: ToolPermissionsChangePayload) {
  if (!props.running || props.busy || pending.value || serviceId !== props.serviceId) return
  notice.value = ''
  const { tools, published, revision } = props.snapshot
  const next = new Set(names)
  const added = tools.filter(t => next.has(t.name) && !t.enabled).map(t => t.name)
  const removed = tools.filter(t => !next.has(t.name) && t.enabled).map(t => t.name)
  if (!added.length && !removed.length) return
  if (!published && !added.length) return emit('save', serviceId, names, revision)
  pending.value = { serviceId, names, revision, added, removed }
  dialog.value?.showModal()
}

function confirm() {
  const item = pending.value
  discard()
  if (item && !props.busy && props.running && item.serviceId === props.serviceId && item.revision === props.snapshot.revision)
    emit('save', item.serviceId, item.names, item.revision)
}
</script>

<template>
  <div ref="surface" class="permission-editor" />
  <Teleport v-if="target" :to="target">
    <p v-if="notice" role="status" class="mb-2 text-sm text-amber-900">{{ notice }}</p>
    <ToolPermissions :service-id="serviceId" :tools="snapshot.tools" :published="snapshot.published"
      :running="running" :busy="busy" @change="propose" />
    <dialog ref="dialog" aria-label="确认工具权限" @cancel.prevent="discard"
      class="m-auto w-[min(420px,92vw)] rounded-xl border border-slate-200 bg-white p-5 text-sm text-slate-700 shadow-xl backdrop:bg-slate-950/40">
      <div v-if="pending" class="space-y-3 [overflow-wrap:anywhere]">
        <h2 class="text-base font-semibold text-slate-950">修改「{{ title }}」的工具权限？</h2>
        <div class="max-h-[40vh] space-y-2 overflow-y-auto">
          <p v-if="pending.added.length"><strong>启用 {{ pending.added.length }} 项：</strong>{{ pending.added.join('、') }}</p>
          <p v-if="pending.removed.length"><strong>关闭 {{ pending.removed.length }} 项：</strong>{{ pending.removed.join('、') }}</p>
        </div>
        <p v-if="pending.added.length">工具可能读写文件或修改账号数据。请只启用你信任的工具。</p>
        <p v-if="snapshot.published" class="text-amber-900">{{ native ? '修改工具权限会暂停关联的固定地址，请在核对权限后重新启用。' : '保存后会撤销当前公网授权和临时连接。共享此服务的工作区和全局入口也会断开公网，未应用的草稿将丢失。' }}</p>
      </div>
      <div class="mt-5 flex justify-end gap-2">
        <button class="cursor-pointer rounded-lg border border-slate-200 px-4 py-2 hover:bg-slate-50" @click="discard">取消</button>
        <button class="cursor-pointer rounded-lg bg-blue-700 px-4 py-2 text-white hover:bg-blue-800" :disabled="busy || !pending" @click="confirm">确认修改</button>
      </div>
    </dialog>
  </Teleport>
</template>
