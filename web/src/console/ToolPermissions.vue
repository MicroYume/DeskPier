<script setup lang="ts">
import { computed, ref, useId, watch } from 'vue'
import { SwitchRoot, SwitchThumb } from 'reka-ui'
import {
  Check,
  LoaderCircle,
  PowerOff,
  Search,
  ShieldAlert,
  Wrench,
  X,
} from '@lucide/vue'

export interface ToolPermissionItem {
  readonly name: string
  readonly enabled: boolean
}

export interface ToolPermissionsChangePayload {
  serviceId: string
  names: string[]
}

const props = defineProps<{
  serviceId: string
  tools: readonly { name: string; enabled: boolean }[]
  running: boolean
  busy: boolean
  published: boolean
}>()

const emit = defineEmits<{
  change: [payload: ToolPermissionsChangePayload]
}>()

const instanceId = useId()
const headingId = `${instanceId}-heading`
const searchId = `${instanceId}-search`
const scopeHintId = `${instanceId}-scope`

const query = ref('')
const searchInput = ref<HTMLInputElement | null>(null)

// Reset local search filter when parent switches target service so hidden matches never carry over.
watch(
  () => props.serviceId,
  () => {
    query.value = ''
  },
)

interface IndexedToolPermission extends ToolPermissionItem {
  readonly id: string
}

// Preserve canonical order while safely deduplicating accidental duplicate names.
const normalizedTools = computed<IndexedToolPermission[]>(() => {
  const indexByName = new Map<string, number>()
  const list: IndexedToolPermission[] = []
  for (const tool of props.tools) {
    const existing = indexByName.get(tool.name)
    if (existing === undefined) {
      const slot = list.length
      indexByName.set(tool.name, slot)
      list.push({ id: `${instanceId}-tool-${slot}`, name: tool.name, enabled: tool.enabled })
    } else {
      list[existing] = { id: list[existing].id, name: tool.name, enabled: tool.enabled }
    }
  }
  return list
})

const totalCount = computed(() => normalizedTools.value.length)
const enabledCount = computed(() =>
  normalizedTools.value.reduce((count, tool) => count + (tool.enabled ? 1 : 0), 0),
)
const allEnabled = computed(() => totalCount.value > 0 && enabledCount.value === totalCount.value)
const noneEnabled = computed(() => enabledCount.value === 0)
const canMutate = computed(() => props.running && !props.busy)

const trimmedQuery = computed(() => query.value.trim())
const hasQuery = computed(() => trimmedQuery.value.length > 0)

const filteredTools = computed<IndexedToolPermission[]>(() => {
  const needle = trimmedQuery.value.toLowerCase()
  if (!needle) return normalizedTools.value
  return normalizedTools.value.filter((tool) => tool.name.toLowerCase().includes(needle))
})

const hiddenCount = computed(() => totalCount.value - filteredTools.value.length)
const visibleEnabledCount = computed(() =>
  filteredTools.value.reduce((count, tool) => count + (tool.enabled ? 1 : 0), 0),
)
const hiddenEnabledCount = computed(() => enabledCount.value - visibleEnabledCount.value)

function emitNames(names: string[]): void {
  if (!canMutate.value) return
  emit('change', { serviceId: props.serviceId, names })
}

function handleToggle(toolName: string, nextEnabled: boolean): void {
  if (!canMutate.value) return
  const target = normalizedTools.value.find((tool) => tool.name === toolName)
  if (!target || target.enabled === nextEnabled) return
  const names = normalizedTools.value
    .filter((tool) => (tool.name === toolName ? nextEnabled : tool.enabled))
    .map((tool) => tool.name)
  emitNames(names)
}

function handleEnableAll(): void {
  if (!canMutate.value || totalCount.value === 0 || allEnabled.value) return
  emitNames(normalizedTools.value.map((tool) => tool.name))
}

function handleDisableAll(): void {
  if (!canMutate.value || totalCount.value === 0 || noneEnabled.value) return
  emitNames([])
}

function clearSearch(): void {
  query.value = ''
  searchInput.value?.focus()
}

function handleSearchKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && query.value.length > 0) {
    event.preventDefault()
    query.value = ''
  }
}
</script>

<template>
  <section
    class="dp-tp-root min-w-0 max-w-full rounded-xl border border-slate-200/90 bg-white text-slate-900 shadow-[0_1px_2px_rgba(15,23,42,0.04)]"
    :aria-labelledby="headingId"
    :aria-busy="busy || undefined"
    :data-running="running ? 'true' : 'false'"
    :data-busy="busy ? 'true' : 'false'"
  >
    <!-- Header -->
    <header class="flex flex-wrap items-start justify-between gap-2 px-3.5 pt-3.5 pb-3 sm:px-4">
      <div class="min-w-0 flex-1 space-y-1">
        <div class="flex flex-wrap items-center gap-2">
          <h2 :id="headingId" class="text-[15px] font-semibold tracking-[-0.01em] text-slate-900">
            工具权限
          </h2>
          <span
            v-if="running || totalCount > 0"
            class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-medium tabular-nums"
            :class="
              enabledCount > 0
                ? 'border-blue-200 bg-blue-50 text-blue-700'
                : 'border-slate-200 bg-slate-100 text-slate-600'
            "
            aria-live="polite"
          >
            已启用 {{ enabledCount }} / {{ totalCount }}
          </span>
          <span
            v-if="!running"
            class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-100 px-2 py-0.5 text-xs font-medium text-slate-600"
          >
            未运行
          </span>
        </div>
        <p class="text-xs leading-relaxed text-slate-500">
          客户端只能调用已启用的工具。
        </p>
      </div>

      <div
        v-if="busy"
        role="status"
        aria-live="polite"
        class="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-blue-200/80 bg-blue-50/90 px-2.5 py-1 text-xs font-medium text-blue-700"
      >
        <LoaderCircle class="size-3.5 motion-safe:animate-spin" aria-hidden="true" />
        <span>同步中…</span>
      </div>
    </header>

    <!-- Published Revocation Warning -->
    <div
      v-if="published"
      role="note"
      class="mx-3.5 mb-3 flex items-start gap-2 rounded-lg border border-amber-200/90 bg-amber-50/90 px-3 py-2 text-xs leading-relaxed text-amber-950 sm:mx-4"
    >
      <ShieldAlert class="mt-0.5 size-4 shrink-0 text-amber-700" aria-hidden="true" />
      <p class="min-w-0">
        <strong class="font-semibold">公网访问已开启。</strong>修改权限会撤销公网授权和临时连接，之后需重新连接。
      </p>
    </div>

    <!-- Offline Notice when cached tools exist -->
    <div
      v-if="!running && totalCount > 0"
      role="status"
      class="mx-3.5 mb-3 flex items-start gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs leading-relaxed text-slate-700 sm:mx-4"
    >
      <PowerOff class="mt-0.5 size-4 shrink-0 text-slate-500" aria-hidden="true" />
      <p class="min-w-0">
        服务当前离线，以下为只读状态预览；启动服务后即可修改工具权限。
      </p>
    </div>

    <!-- Search & Bulk Controls (when tools exist) -->
    <div
      v-if="totalCount > 0"
      class="space-y-2 border-y border-slate-100 bg-slate-50/60 px-3.5 py-2.5 sm:px-4"
    >
      <div class="flex flex-col gap-2 sm:flex-row sm:items-center">
        <div
          class="group relative flex min-w-0 flex-1 items-center rounded-lg border border-slate-200/95 bg-white transition-colors hover:border-slate-300 focus-within:border-blue-600 focus-within:ring-2 focus-within:ring-blue-600/20"
        >
          <Search
            class="pointer-events-none ml-2.5 size-4 shrink-0 text-slate-400 group-focus-within:text-blue-600"
            aria-hidden="true"
          />
          <label :for="searchId" class="sr-only">搜索工具名称</label>
          <input
            :id="searchId"
            ref="searchInput"
            v-model="query"
            type="search"
            autocomplete="off"
            spellcheck="false"
            placeholder="搜索工具名称…"
            class="dp-tp-search-input h-9 w-full min-w-0 bg-transparent px-2 text-[13px] text-slate-900 placeholder:text-slate-400 focus:outline-none sm:h-8"
            @keydown="handleSearchKeydown"
          />
          <button
            v-if="query.length > 0"
            type="button"
            aria-label="清空搜索"
            class="mr-1 inline-flex size-7 shrink-0 items-center justify-center rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
            @click="clearSearch"
          >
            <X class="size-3.5" aria-hidden="true" />
          </button>
        </div>

        <div
          class="grid shrink-0 grid-cols-2 gap-1.5 sm:flex sm:items-center"
          role="group"
          aria-label="批量工具权限操作"
          :aria-describedby="scopeHintId"
        >
          <button
            type="button"
            :disabled="!canMutate || allEnabled"
            :aria-label="`全部启用当前服务的 ${totalCount} 项工具（包含搜索隐藏项）`"
            class="inline-flex min-h-9 items-center justify-center gap-1 rounded-lg border border-slate-200/95 bg-white px-2.5 text-xs font-medium whitespace-nowrap text-slate-700 transition-colors hover:border-blue-300 hover:bg-blue-50/60 hover:text-blue-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:opacity-45 disabled:hover:border-slate-200/95 disabled:hover:bg-white disabled:hover:text-slate-700 sm:min-h-8"
            :class="busy ? 'disabled:cursor-wait' : 'disabled:cursor-not-allowed'"
            @click="handleEnableAll"
          >
            <Check class="size-3.5 shrink-0" aria-hidden="true" />
            <span>全部启用</span>
          </button>

          <button
            type="button"
            :disabled="!canMutate || noneEnabled"
            :aria-label="`全部关闭当前服务的 ${totalCount} 项工具（包含搜索隐藏项）`"
            class="inline-flex min-h-9 items-center justify-center rounded-lg border border-slate-200/95 bg-white px-2.5 text-xs font-medium whitespace-nowrap text-slate-700 transition-colors hover:border-slate-300 hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 disabled:opacity-45 disabled:hover:border-slate-200/95 disabled:hover:bg-white disabled:hover:text-slate-700 sm:min-h-8"
            :class="busy ? 'disabled:cursor-wait' : 'disabled:cursor-not-allowed'"
            @click="handleDisableAll"
          >
            全部关闭
          </button>
        </div>
      </div>

      <p
        :id="scopeHintId"
        class="flex flex-wrap items-center justify-between gap-x-3 gap-y-0.5 text-[11px] leading-relaxed text-slate-500"
      >
        <span>
          <template v-if="hasQuery">
            匹配 <strong class="font-semibold text-slate-700">{{ filteredTools.length }}</strong> / {{ totalCount }} 项
            <template v-if="hiddenCount > 0">
              · 批量操作作用于全部 {{ totalCount }} 项（含已隐藏 {{ hiddenCount }} 项<template
                v-if="hiddenEnabledCount > 0"
              >，其中 {{ hiddenEnabledCount }} 项已启用</template>）
            </template>
          </template>
          <template v-else>
            批量操作包含搜索隐藏的工具。
          </template>
        </span>
      </p>
    </div>

    <!-- Body States -->
    <div class="p-3.5 sm:p-4">
      <!-- State 1: Offline with no loaded tools -->
      <div
        v-if="!running && totalCount === 0"
        role="status"
        class="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-200 bg-slate-50/60 px-4 py-7 text-center"
      >
        <div
          class="mb-2.5 flex size-9 items-center justify-center rounded-lg border border-slate-200/80 bg-white text-slate-500"
        >
          <PowerOff class="size-4" aria-hidden="true" />
        </div>
        <p class="text-sm font-medium text-slate-800">服务未运行</p>
        <p class="mt-1 max-w-xs text-xs leading-relaxed text-slate-500">
          启动服务后将加载 MCP 工具清单，届时可逐项或批量调整开放权限。
        </p>
      </div>

      <!-- State 2: Running with empty tool list -->
      <div
        v-else-if="running && totalCount === 0"
        role="status"
        class="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-200 bg-slate-50/60 px-4 py-7 text-center"
      >
        <div
          class="mb-2.5 flex size-9 items-center justify-center rounded-lg border border-slate-200/80 bg-white text-slate-500"
        >
          <Wrench class="size-4" aria-hidden="true" />
        </div>
        <p class="text-sm font-medium text-slate-800">暂无可用工具</p>
        <p class="mt-1 max-w-xs text-xs leading-relaxed text-slate-500">
          该服务已运行，但未声明可供发现的 MCP 工具。
        </p>
      </div>

      <!-- State 3: Search has no matches -->
      <div
        v-else-if="filteredTools.length === 0"
        role="status"
        aria-live="polite"
        class="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-200 bg-slate-50/60 px-4 py-7 text-center"
      >
        <div
          class="mb-2.5 flex size-9 items-center justify-center rounded-lg border border-slate-200/80 bg-white text-slate-400"
        >
          <Search class="size-4" aria-hidden="true" />
        </div>
        <p class="text-sm font-medium text-slate-800">没有匹配的工具</p>
        <p class="dp-tp-name mt-1 max-w-xs text-xs leading-relaxed text-slate-500">
          未找到名称包含「{{ trimmedQuery }}」的工具。
        </p>
        <button
          type="button"
          class="mt-3 inline-flex min-h-8 items-center justify-center rounded-lg border border-slate-200 bg-white px-3 text-xs font-medium text-blue-700 transition-colors hover:border-blue-300 hover:bg-blue-50/70 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600"
          @click="clearSearch"
        >
          清空搜索
        </button>
      </div>

      <!-- State 4: Tool list -->
      <ul
        v-else
        class="max-h-80 divide-y divide-slate-100 overflow-y-auto rounded-lg border border-slate-200/85 bg-white"
        aria-label="工具权限列表"
      >
        <li
          v-for="tool in filteredTools"
          :key="tool.name"
          class="flex items-center justify-between gap-3 px-3 py-2.5 transition-colors hover:bg-slate-50/85"
          :class="{ 'bg-blue-50/25': tool.enabled && running }"
        >
          <label
            :for="tool.id"
            class="flex min-w-0 flex-1 items-center gap-2 select-none"
            :class="canMutate ? 'cursor-pointer' : busy ? 'cursor-wait' : 'cursor-not-allowed'"
          >
            <span
              class="size-1.5 shrink-0 rounded-full"
              :class="tool.enabled ? 'bg-blue-600' : 'bg-slate-300'"
              aria-hidden="true"
            />
            <span class="min-w-0 flex-1">
              <code class="dp-tp-name block font-mono text-[13px] font-medium leading-snug text-slate-900">
                {{ tool.name }}
              </code>
            </span>
          </label>

          <div class="flex shrink-0 items-center gap-2">
            <span
              class="hidden text-[11px] font-medium sm:inline"
              :class="tool.enabled ? 'text-blue-700' : 'text-slate-400'"
              aria-hidden="true"
            >
              {{ tool.enabled ? '已启用' : '未启用' }}
            </span>
            <SwitchRoot
              :id="tool.id"
              :model-value="tool.enabled"
              :disabled="!canMutate"
              :aria-label="`${tool.enabled ? '关闭' : '启用'}工具 ${tool.name}`"
              class="dp-tp-switch relative inline-flex h-5 w-9 shrink-0 items-center rounded-full p-0.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-600 focus-visible:ring-offset-2 data-[state=checked]:bg-blue-600 data-[state=unchecked]:bg-slate-300 disabled:opacity-45"
              :class="canMutate ? 'cursor-pointer' : busy ? 'cursor-wait' : 'cursor-not-allowed'"
              @update:model-value="(next) => handleToggle(tool.name, next)"
            >
              <SwitchThumb
                class="dp-tp-thumb pointer-events-none block size-4 rounded-full bg-white shadow-[0_1px_2px_rgba(15,23,42,0.22)]"
              />
            </SwitchRoot>
          </div>
        </li>
      </ul>
    </div>
  </section>
</template>
