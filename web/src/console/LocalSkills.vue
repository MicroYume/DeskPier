<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, useId, watch } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Download,
  FileCode2,
  FileText,
  FolderOpen,
  FolderSearch,
  LoaderCircle,
  Search,
  ShieldAlert,
  X,
} from '@lucide/vue'

export type LocalScan = {
  ticket: string
  items: {
    id: string
    name: string
    description: string
    source: string
    scripts: string[]
    files: string[]
    bytes: number
    installed: boolean
  }[]
  skipped: number
  truncated: boolean
}

type ScanItem = LocalScan['items'][number]

const props = defineProps<{
  revision: number
  busy: boolean
  pick?: () => Promise<string>
  scan: (path?: string) => Promise<LocalScan>
  install: (ticket: string, ids: string[], revision: number) => Promise<boolean>
}>()

const uid = useId()
const headingId = `${uid}-heading`
const pathInputId = `${uid}-path`
const searchInputId = `${uid}-search`

const pathInput = ref<HTMLInputElement | null>(null)
const searchInput = ref<HTMLInputElement | null>(null)
const confirmBox = ref<HTMLElement | null>(null)
const confirmCancelBtn = ref<HTMLButtonElement | null>(null)

const customPath = ref('')
const picking = ref(false)
async function chooseFolder() {
  if (!props.pick || locked.value || picking.value) return
  const previous = customPath.value
  const revision = props.revision
  picking.value = true
  try {
    const path = await props.pick()
    if (path && !locked.value && previous === customPath.value && revision === props.revision) customPath.value = path
  } finally { picking.value = false }
}
const query = ref('')
const scanResult = ref<LocalScan | null>(null)
const resultRevision = ref<number | null>(null)
const scanScopeLabel = ref<'default' | 'custom'>('default')

const selectedIds = ref<string[]>([])
const expandedIds = ref<string[]>([])
const confirmOpen = ref(false)

const scanning = ref(false)
const installing = ref(false)
const errorNotice = ref('')
const statusNotice = ref('')

let scanTimer: ReturnType<typeof setTimeout> | undefined
let scanSeq = 0
let unmounted = false

const locked = computed(() => props.busy || scanning.value || installing.value)

const busyLabel = computed(() => {
  if (scanning.value) return '扫描中…'
  if (installing.value) return '导入中…'
  return '同步中…'
})

function normalizeName(name: string): string {
  return name.trim().toLowerCase()
}

function isValidScan(raw: unknown): raw is LocalScan {
  if (!raw || typeof raw !== 'object') return false
  const obj = raw as Record<string, unknown>
  if (typeof obj.ticket !== 'string' || !Array.isArray(obj.items)) return false
  if (typeof obj.skipped !== 'number' || typeof obj.truncated !== 'boolean') return false
  return obj.items.every(
    (entry) =>
      entry !== null &&
      typeof entry === 'object' &&
      typeof (entry as Record<string, unknown>).id === 'string' &&
      typeof (entry as Record<string, unknown>).name === 'string' &&
      typeof (entry as Record<string, unknown>).description === 'string' &&
      typeof (entry as Record<string, unknown>).source === 'string' &&
      Array.isArray((entry as Record<string, unknown>).scripts) &&
      Array.isArray((entry as Record<string, unknown>).files) &&
      typeof (entry as Record<string, unknown>).bytes === 'number' &&
      typeof (entry as Record<string, unknown>).installed === 'boolean',
  )
}

const items = computed<ScanItem[]>(() => scanResult.value?.items ?? [])

const itemById = computed(() => new Map(items.value.map((item) => [item.id, item])))

const selectedSet = computed(() => new Set(selectedIds.value))

const selectedItems = computed<ScanItem[]>(() => {
  const map = itemById.value
  const list: ScanItem[] = []
  for (const id of selectedIds.value) {
    const found = map.get(id)
    if (found) list.push(found)
  }
  return list
})

const selectedWithScriptsCount = computed(
  () => selectedItems.value.filter((item) => item.scripts.length > 0).length,
)

const duplicateNameSet = computed(() => {
  const counts = new Map<string, number>()
  for (const item of items.value) {
    const key = normalizeName(item.name)
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  const dups = new Set<string>()
  for (const [key, count] of counts) {
    if (count > 1) dups.add(key)
  }
  return dups
})

const installedNameSet = computed(() => {
  const set = new Set<string>()
  for (const item of items.value) {
    if (item.installed) set.add(normalizeName(item.name))
  }
  return set
})

const selectedNameOwner = computed(() => {
  const owners = new Map<string, string>()
  for (const item of selectedItems.value) {
    const key = normalizeName(item.name)
    if (!owners.has(key)) owners.set(key, item.id)
  }
  return owners
})

const selectableCount = computed(
  () => items.value.filter((item) => !item.installed && !installedNameSet.value.has(normalizeName(item.name))).length,
)

const trimmedQuery = computed(() => query.value.trim().toLowerCase())

const filteredItems = computed<ScanItem[]>(() => {
  const needle = trimmedQuery.value
  if (!needle) return items.value
  return items.value.filter(
    (item) =>
      item.name.toLowerCase().includes(needle) ||
      item.source.toLowerCase().includes(needle) ||
      item.description.toLowerCase().includes(needle),
  )
})

function isAlreadyInstalled(item: ScanItem): boolean {
  return item.installed || installedNameSet.value.has(normalizeName(item.name))
}

function isNameBlocked(item: ScanItem): boolean {
  if (isAlreadyInstalled(item)) return false
  const owner = selectedNameOwner.value.get(normalizeName(item.name))
  return owner !== undefined && owner !== item.id
}

function isDuplicateName(item: ScanItem): boolean {
  return duplicateNameSet.value.has(normalizeName(item.name))
}

function isItemDisabled(item: ScanItem): boolean {
  return locked.value || isAlreadyInstalled(item) || isNameBlocked(item)
}

function clearTransientScan(): void {
  clearTimeout(scanTimer)
  scanTimer = undefined
  scanResult.value = null
  resultRevision.value = null
  selectedIds.value = []
  expandedIds.value = []
  confirmOpen.value = false
  query.value = ''
}

// Clear stale scan results whenever the library revision advances.
watch(
  () => props.revision,
  (nextRev) => {
    const hadResult = scanResult.value !== null || confirmOpen.value || selectedIds.value.length > 0
    if (hadResult && resultRevision.value !== nextRev) {
      clearTransientScan()
      errorNotice.value = ''
      if (!installing.value) {
        statusNotice.value = 'Skill 库已更新，先前的扫描结果已清空，请重新扫描本机目录。'
      }
    }
  },
)

onBeforeUnmount(() => {
  unmounted = true
  scanSeq++
  clearTransientScan()
})

async function runScan(path?: string): Promise<void> {
  if (locked.value) return
  const trimmed = typeof path === 'string' ? path.trim() : ''
  const useCustom = typeof path === 'string' && trimmed.length > 0
  if (typeof path === 'string' && !useCustom) {
    errorNotice.value = '请输入有效的 Skill 目录或父目录路径。'
    pathInput.value?.focus()
    return
  }

  const token = ++scanSeq
  const startRevision = props.revision
  scanning.value = true
  errorNotice.value = ''
  statusNotice.value = ''
  clearTransientScan()

  try {
    const result = await props.scan(useCustom ? trimmed : undefined)
    if (unmounted || token !== scanSeq) return
    if (props.revision !== startRevision) {
      clearTransientScan()
      statusNotice.value = '扫描期间 Skill 库已更新，结果已自动清空，请重新扫描。'
      return
    }
    if (!isValidScan(result)) {
      clearTransientScan()
      errorNotice.value = '扫描结果格式无效，请稍后重试。'
      return
    }
    scanResult.value = result
    resultRevision.value = startRevision
    scanScopeLabel.value = useCustom ? 'custom' : 'default'
    scanTimer = setTimeout(() => {
      clearTransientScan()
      if (!installing.value) statusNotice.value = '扫描结果已过期，请重新扫描。'
    }, 300_000)
  } catch {
    if (unmounted || token !== scanSeq) return
    clearTransientScan()
    errorNotice.value = '本机目录扫描未完成，请确认路径存在且可访问后重试。'
  } finally {
    if (!unmounted && token === scanSeq) {
      scanning.value = false
    }
  }
}

function handleDefaultScan(): void {
  void runScan(undefined)
}

function handleCustomScan(): void {
  void runScan(customPath.value)
}

function toggleItem(item: ScanItem): void {
  if (locked.value || isAlreadyInstalled(item)) return
  if (selectedSet.value.has(item.id)) {
    selectedIds.value = selectedIds.value.filter((id) => id !== item.id)
    if (selectedIds.value.length === 0) confirmOpen.value = false
    return
  }
  if (isNameBlocked(item)) return
  selectedIds.value = [...selectedIds.value, item.id]
  if (errorNotice.value) errorNotice.value = ''
}

function clearSelection(): void {
  if (locked.value) return
  selectedIds.value = []
  confirmOpen.value = false
}

function isExpanded(id: string): boolean {
  return expandedIds.value.includes(id)
}

function toggleExpanded(id: string): void {
  if (isExpanded(id)) {
    expandedIds.value = expandedIds.value.filter((entry) => entry !== id)
  } else {
    expandedIds.value = [...expandedIds.value, id]
  }
}

function openConfirm(): void {
  if (locked.value || !scanResult.value || selectedIds.value.length === 0) return
  if (resultRevision.value !== props.revision) {
    clearTransientScan()
    statusNotice.value = 'Skill 库已更新，先前的扫描结果已清空，请重新扫描本机目录。'
    return
  }
  errorNotice.value = ''
  confirmOpen.value = true
  void nextTick(() => {
    confirmBox.value?.scrollIntoView({ block: 'nearest' })
    confirmCancelBtn.value?.focus()
  })
}

function cancelConfirm(): void {
  if (locked.value) return
  confirmOpen.value = false
}

async function confirmInstall(): Promise<void> {
  if (locked.value || !scanResult.value || selectedIds.value.length === 0) return
  if (resultRevision.value !== props.revision) {
    clearTransientScan()
    statusNotice.value = 'Skill 库已更新，先前的扫描结果已清空，请重新扫描本机目录。'
    return
  }

  const ticket = scanResult.value.ticket
  const ids = [...selectedIds.value]
  const rev = resultRevision.value
  installing.value = true
  errorNotice.value = ''
  statusNotice.value = ''

  try {
    const ok = await props.install(ticket, ids, rev)
    if (unmounted) return
    if (ok === true) {
      clearTransientScan()
      statusNotice.value = `已导入 ${ids.length} 个 Skill（默认关闭，以加密快照保存）。如需继续导入请重新扫描。`
    } else {
      confirmOpen.value = false
      if (resultRevision.value === props.revision) {
        errorNotice.value = '导入未完成。请核对来源和同名项，重新扫描后再试。'
      } else {
        statusNotice.value = 'Skill 库已更新，先前的扫描结果已清空，请重新扫描本机目录。'
      }
    }
  } catch {
    if (unmounted) return
    confirmOpen.value = false
    if (resultRevision.value === props.revision) {
      errorNotice.value = '导入请求未成功完成，请稍后重试或重新扫描。'
    } else {
      statusNotice.value = 'Skill 库已更新，先前的扫描结果已清空，请重新扫描本机目录。'
    }
  } finally {
    if (!unmounted) {
      installing.value = false
    }
  }
}

function clearCustomPath(): void {
  customPath.value = ''
  pathInput.value?.focus()
}

function clearSearch(): void {
  query.value = ''
  searchInput.value?.focus()
}

function handleFieldEsc(event: KeyboardEvent, field: 'path' | 'search'): void {
  if (event.key !== 'Escape') return
  const value = field === 'path' ? customPath.value : query.value
  if (value.length > 0) {
    event.preventDefault()
    event.stopPropagation()
    if (field === 'path') customPath.value = ''
    else query.value = ''
  }
}

function handleRootKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && confirmOpen.value && !locked.value) {
    event.preventDefault()
    event.stopPropagation()
    confirmOpen.value = false
  }
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '0 B'
  if (bytes < 1024) return `${Math.round(bytes)} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`
}

function previewToggleLabel(item: ScanItem): string {
  const s = item.scripts.length
  const f = item.files.length
  if (s > 0 && f > 0) return `预览脚本与配套文件（${s} 脚本 / ${f} 文件）`
  if (s > 0) return `预览脚本（${s}）`
  return `预览配套文件（${f}）`
}
</script>

<template>
  <section
    class="dp-local-root"
    :aria-labelledby="headingId"
    :aria-busy="locked || undefined"
    @keydown="handleRootKeydown"
  >
    <!-- Header & Default Scan Trigger -->
    <header class="dp-local-head">
      <div class="dp-local-head-copy">
        <div class="dp-local-title-row">
          <FolderSearch class="dp-local-icon" aria-hidden="true" />
          <h3 :id="headingId" class="dp-local-title">从本机目录导入 Skill</h3>
          <span v-if="locked" class="dp-local-busy-pill" role="status" aria-live="polite">
            <LoaderCircle class="dp-local-icon dp-local-spin" aria-hidden="true" />
            <span>{{ busyLabel }}</span>
          </span>
        </div>
        <p class="dp-local-subtitle">
          点击后检查 Codex、Claude Code、Gemini、CC Switch 等常用目录，结果保留 5 分钟。也可以指定 Skill 目录或它的上一级目录。遇到目录链接，请填实际路径。
        </p>
      </div>

      <div class="dp-local-head-actions">
        <button
          type="button"
          class="dp-local-btn dp-local-btn--primary"
          :disabled="locked"
          @click="handleDefaultScan"
        >
          <FolderSearch class="dp-local-icon" aria-hidden="true" />
          <span>扫描本机 Skill</span>
        </button>
      </div>
    </header>

    <!-- Custom Directory Form -->
    <form class="dp-local-path-form" novalidate @submit.prevent="handleCustomScan">
      <label :for="pathInputId" class="dp-local-sr-only">自定义 Skill 目录或父目录路径</label>
      <div class="dp-local-input-wrap">
        <FolderOpen class="dp-local-input-icon" aria-hidden="true" />
        <input
          :id="pathInputId"
          ref="pathInput"
          v-model="customPath"
          type="text"
          autocomplete="off"
          spellcheck="false"
          dir="ltr"
          placeholder="可选：填写自定义 Skill 所在目录或父目录路径…"
          class="dp-local-input"
          :disabled="locked"
          @keydown="handleFieldEsc($event, 'path')"
        />
        <button
          v-if="customPath.length > 0"
          type="button"
          aria-label="清空路径"
          class="dp-local-icon-btn"
          :disabled="locked"
          @click="clearCustomPath"
        >
          <X class="dp-local-icon" aria-hidden="true" />
        </button>
      </div>

      <button v-if="pick" type="button" class="dp-local-btn" :disabled="locked || picking" @click="chooseFolder">
        {{ picking ? '选择中…' : '选择文件夹' }}
      </button>
      <button
        type="submit"
        class="dp-local-btn"
        :disabled="locked || !customPath.trim()"
      >
        扫描指定目录
      </button>
    </form>

    <!-- Error / Status Notices -->
    <div v-if="errorNotice" class="dp-local-banner dp-local-banner--error" role="alert">
      <AlertTriangle class="dp-local-banner-icon" aria-hidden="true" />
      <span>{{ errorNotice }}</span>
    </div>

    <div v-if="statusNotice" class="dp-local-banner dp-local-banner--info" role="status" aria-live="polite">
      <CheckCircle2 class="dp-local-banner-icon" aria-hidden="true" />
      <span>{{ statusNotice }}</span>
    </div>

    <!-- Pre-Scan Idle Prompt -->
    <div v-if="scanResult === null && !scanning && !statusNotice" class="dp-local-idle">
      <p class="dp-local-idle-text">
        尚未执行扫描。点击「扫描本机 Skill」检查默认目录，或输入本机 Skill 目录 / 父目录路径后扫描。
      </p>
    </div>

    <!-- Active Scan Results -->
    <div v-else-if="scanResult !== null" class="dp-local-results">
      <!-- Result Summary & Search Bar -->
      <div class="dp-local-results-bar">
        <div class="dp-local-results-meta">
          <span class="dp-local-meta-chip">
            {{ scanScopeLabel === 'custom' ? '自定义目录' : '默认本机目录' }}
          </span>
          <span class="dp-local-meta-text">
            发现 {{ items.length }} 项（可选 {{ selectableCount }} 项）
          </span>
          <span v-if="scanResult.skipped > 0" class="dp-local-meta-text">
            · 已跳过 {{ scanResult.skipped }} 项
          </span>
          <span v-if="scanResult.truncated" class="dp-local-badge dp-local-badge--warn">
            结果已截断，建议缩小目录范围
          </span>
        </div>

        <div v-if="items.length > 0" class="dp-local-search">
          <Search class="dp-local-input-icon" aria-hidden="true" />
          <label :for="searchInputId" class="dp-local-sr-only">按名称、来源或描述搜索扫描结果</label>
          <input
            :id="searchInputId"
            ref="searchInput"
            v-model="query"
            type="search"
            autocomplete="off"
            spellcheck="false"
            placeholder="按名称、来源或描述搜索…"
            class="dp-local-search-input"
            @keydown="handleFieldEsc($event, 'search')"
          />
          <button
            v-if="query.length > 0"
            type="button"
            aria-label="清空搜索"
            class="dp-local-icon-btn"
            @click="clearSearch"
          >
            <X class="dp-local-icon" aria-hidden="true" />
          </button>
        </div>
      </div>

      <!-- Import Confirmation Panel -->
      <div
        v-if="confirmOpen"
        ref="confirmBox"
        class="dp-local-confirm"
        role="alertdialog"
        aria-modal="false"
        aria-label="确认导入所选本机 Skill"
      >
        <div class="dp-local-confirm-head">
          <ShieldAlert class="dp-local-confirm-icon" aria-hidden="true" />
          <strong class="dp-local-confirm-title">
            确认导入 {{ selectedItems.length }} 个 Skill？
            <template v-if="selectedWithScriptsCount > 0">
              （其中 {{ selectedWithScriptsCount }} 个包含脚本）
            </template>
          </strong>
        </div>

        <div class="dp-local-confirm-names">
          <code v-for="item in selectedItems" :key="item.id" class="dp-local-code" dir="ltr">
            {{ item.name }}
          </code>
        </div>

        <ul class="dp-local-confirm-notes">
          <li>所选包将以<strong>加密快照</strong>形式保存到本机库，导入后<strong>默认不开启</strong>。</li>
          <li>启用或挂载到固定地址后，<strong>已授权用户能够读取所选包内的文本内容</strong>。</li>
          <li>导入时不运行脚本。开启工作区终端后，Python 脚本以当前用户身份运行，可修改工作区外文件和联网。<strong>完整访问会免去逐次确认。</strong></li>
          <li>只导入清单内的文件。请核对脚本、配置与配套文件是否含有隐私，<strong>仅选择并导入可信包</strong>。</li>
        </ul>

        <div class="dp-local-confirm-actions">
          <button
            ref="confirmCancelBtn"
            type="button"
            class="dp-local-btn dp-local-btn--ghost"
            :disabled="locked"
            @click="cancelConfirm"
          >
            取消
          </button>
          <button
            type="button"
            class="dp-local-btn dp-local-btn--primary"
            :disabled="locked || selectedItems.length === 0"
            @click="confirmInstall"
          >
            <Download class="dp-local-icon" aria-hidden="true" />
            <span>确认导入</span>
          </button>
        </div>
      </div>

      <!-- Empty Scan / Empty Search States -->
      <div v-if="items.length === 0" class="dp-local-empty" role="status">
        <p class="dp-local-empty-title">未发现可导入的本机 Skill</p>
        <p class="dp-local-empty-desc">
          请确认目录内包含有效的 <code class="dp-local-code" dir="ltr">SKILL.md</code> 文件，或更换其他目录重新扫描。
        </p>
      </div>

      <div v-else-if="filteredItems.length === 0" class="dp-local-empty" role="status">
        <p class="dp-local-empty-title">没有匹配的扫描结果</p>
        <button type="button" class="dp-local-btn dp-local-btn--sm" @click="clearSearch">
          清空搜索
        </button>
      </div>

      <!-- Scanned Items Checklist -->
      <ul v-else class="dp-local-list">
        <li
          v-for="item in filteredItems"
          :key="item.id"
          class="dp-local-item"
          :class="{
            'dp-local-item--selected': selectedSet.has(item.id),
            'dp-local-item--installed': isAlreadyInstalled(item),
            'dp-local-item--blocked': isNameBlocked(item),
          }"
        >
          <div class="dp-local-item-top">
            <label
              class="dp-local-check-wrap"
              :class="{ 'dp-local-check-wrap--disabled': isItemDisabled(item) }"
            >
              <input
                type="checkbox"
                class="dp-local-checkbox"
                :checked="selectedSet.has(item.id)"
                :disabled="isItemDisabled(item)"
                :aria-label="`选择 Skill ${item.name}`"
                @change="toggleItem(item)"
              />
              <span class="dp-local-item-body">
                <span class="dp-local-item-head">
                  <code class="dp-local-code dp-local-code--strong" dir="ltr">{{ item.name }}</code>
                  <span v-if="item.installed" class="dp-local-badge dp-local-badge--installed">已导入</span>
                  <span
                    v-else-if="isAlreadyInstalled(item)"
                    class="dp-local-badge dp-local-badge--installed"
                  >
                    已导入同名
                  </span>
                  <span v-else-if="isNameBlocked(item)" class="dp-local-badge dp-local-badge--warn">
                    同名不可同选
                  </span>
                  <span v-else-if="isDuplicateName(item)" class="dp-local-badge dp-local-badge--dup">
                    存在同名项
                  </span>
                  <span v-if="item.scripts.length > 0" class="dp-local-badge dp-local-badge--script">
                    <FileCode2 class="dp-local-icon-xs" aria-hidden="true" />
                    <span>含 {{ item.scripts.length }} 个脚本</span>
                  </span>
                </span>

                <span class="dp-local-item-desc">{{ item.description }}</span>

                <span class="dp-local-item-meta">
                  <span class="dp-local-source">来源：{{ item.source }}</span>
                  <span class="dp-local-sep" aria-hidden="true">·</span>
                  <span>{{ formatBytes(item.bytes) }}</span>
                  <template v-if="item.files.length > 0">
                    <span class="dp-local-sep" aria-hidden="true">·</span>
                    <span>{{ item.files.length }} 个配套文件</span>
                  </template>
                </span>

                <span v-if="isNameBlocked(item)" class="dp-local-conflict-note">
                  已勾选同名 Skill 的其他来源，取消前者后可选此项。
                </span>
              </span>
            </label>
          </div>

          <!-- Expandable Scripts & Companion Files Preview -->
          <div
            v-if="item.scripts.length > 0 || item.files.length > 0"
            class="dp-local-preview"
          >
            <button
              type="button"
              class="dp-local-preview-toggle"
              :aria-expanded="isExpanded(item.id)"
              @click="toggleExpanded(item.id)"
            >
              <FileText class="dp-local-icon-xs" aria-hidden="true" />
              <span>{{ previewToggleLabel(item) }}</span>
              <ChevronDown
                class="dp-local-icon-xs dp-local-chevron"
                :class="{ 'dp-local-chevron--open': isExpanded(item.id) }"
                aria-hidden="true"
              />
            </button>

            <div v-if="isExpanded(item.id)" class="dp-local-preview-panel">
              <div v-if="item.scripts.length > 0" class="dp-local-file-group">
                <div class="dp-local-file-group-head dp-local-file-group-head--warn">
                  <FileCode2 class="dp-local-icon-xs" aria-hidden="true" />
                  <span>脚本文件（{{ item.scripts.length }}）</span>
                </div>
                <p class="dp-local-file-note">
                  导入不会执行脚本；Python 脚本仅在工作区终端授权后以当前用户权限运行。
                </p>
                <ul class="dp-local-file-list">
                  <li v-for="(rel, idx) in item.scripts" :key="`${idx}:${rel}`">
                    <code class="dp-local-path" dir="ltr">{{ rel }}</code>
                  </li>
                </ul>
              </div>

              <div v-if="item.files.length > 0" class="dp-local-file-group">
                <div class="dp-local-file-group-head">
                  <FileText class="dp-local-icon-xs" aria-hidden="true" />
                  <span>配套相对文件（{{ item.files.length }}）</span>
                </div>
                <ul class="dp-local-file-list">
                  <li v-for="(rel, idx) in item.files" :key="`${idx}:${rel}`">
                    <code class="dp-local-path" dir="ltr">{{ rel }}</code>
                  </li>
                </ul>
              </div>
            </div>
          </div>
        </li>
      </ul>

      <!-- Selection Footer -->
      <footer v-if="items.length > 0" class="dp-local-foot">
        <span class="dp-local-foot-summary">
          已选 {{ selectedItems.length }} 项
          <template v-if="selectedWithScriptsCount > 0">
            （含脚本 {{ selectedWithScriptsCount }} 项）
          </template>
        </span>

        <div class="dp-local-foot-actions">
          <button
            v-if="selectedItems.length > 0"
            type="button"
            class="dp-local-btn dp-local-btn--sm dp-local-btn--ghost"
            :disabled="locked"
            @click="clearSelection"
          >
            清空已选
          </button>
          <button
            type="button"
            class="dp-local-btn dp-local-btn--primary"
            :disabled="locked || selectedItems.length === 0"
            @click="openConfirm"
          >
            <Download class="dp-local-icon" aria-hidden="true" />
            <span>导入所选（{{ selectedItems.length }}）</span>
          </button>
        </div>
      </footer>
    </div>
  </section>
</template>
