<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, useId, watch } from 'vue'
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Check,
  ChevronDown,
  Copy,
  CopyPlus,
  FolderOpen,
  FolderPlus,
  KeyRound,
  Link2,
  LoaderCircle,
  Pause,
  Pencil,
  Plus,
  RotateCcw,
  Search,
  Server,
  ShieldAlert,
  Sparkles,
  Star,
  Trash2,
  X,
} from '@lucide/vue'

export type AddressOption = {
  id: string
  title: string
  running: boolean
}

export type AddressItem = {
  id: string
  name: string
  slug: string
  tail: string
  unavailable?: string[]
  workspaces: string[]
  services: string[]
  skills: string[]
  mode: 'ask' | 'auto' | 'full'
  remember: boolean
  policy: 'manual' | 'auto'
  phase: 'active' | 'paused' | 'offline' | 'changed'
  full: boolean
  count: number
  success: number
  last: number | null
  elapsed: number
  top: string[]
}

export type AddressSnapshot = {
  revision: number
  items: AddressItem[]
  workspaces: AddressOption[]
  services: AddressOption[]
  skills: AddressOption[]
}

export type AddressChange = {
  action: 'create' | 'edit' | 'copy' | 'pause' | 'resume' | 'reset' | 'delete' | 'full' | 'add-workspace'
  revision: number
  id?: string
  name?: string
  slug?: string
  key?: string
  workspaces?: string[]
  services?: string[]
  skills?: string[]
  mode?: 'ask' | 'auto' | 'full'
  remember?: boolean
  policy?: 'manual' | 'auto'
}

const props = defineProps<{
  native?: boolean
  copyLocal?: (id: string, revision: number) => Promise<void>
  probeAddress?: (id: string, revision: number) => Promise<void>
  routeStatus?: string
  snapshot: AddressSnapshot
  busy: boolean
  run: (change: AddressChange) => Promise<string | boolean>
}>()

const MAX_GROUP_ITEMS = 64
const SLUG_RE = /^[a-z][a-z0-9-]{0,31}$/
const RESERVED_SLUGS = new Set(['session', 'mcp', 'oauth', 'api', 'static', 'vision-probe'])
const KEY_RE = /^[A-Za-z0-9_-]{43}$/
const WEAK_REPEAT_RE = /(.)\1{7,}/

const uid = useId()
const searchId = `${uid}-search`
const editorHeadingId = `${uid}-editor-heading`
const nameInputId = `${uid}-name`
const slugInputId = `${uid}-slug`
const keyInputId = `${uid}-key`
const wsSearchId = `${uid}-ws-search`
const mcpSearchId = `${uid}-mcp-search`
const skillSearchId = `${uid}-skill-search`

const searchInput = ref<HTMLInputElement | null>(null)
const nameInput = ref<HTMLInputElement | null>(null)
const editorCard = ref<HTMLElement | null>(null)

const query = ref('')
const pendingAction = ref(false)
const copiedId = ref<string | null>(null)
const liveStatus = ref('')
const expandedStats = ref<string[]>([])

let copyTimer: ReturnType<typeof setTimeout> | null = null

const locked = computed(() => props.busy || pendingAction.value)

type EditorMode = null | 'create' | 'edit'
const editorMode = ref<EditorMode>(null)
const editorTargetId = ref<string | null>(null)
const editorOriginalSlug = ref('')
const editorRevision = ref(0)
const editorStale = ref(false)
const editorBanner = ref('')
const formError = ref('')

const wsQuery = ref('')
const mcpQuery = ref('')
const skillQuery = ref('')

const form = reactive({
  name: '',
  slug: '',
  key: '',
  workspaces: [] as string[],
  services: [] as string[],
  skills: [] as string[],
  mode: 'ask' as 'ask' | 'auto' | 'full',
  remember: false,
  policy: 'manual' as 'manual' | 'auto',
})

const phaseLabels: Record<AddressItem['phase'], string> = {
  active: '生效中',
  paused: '已暂停',
  offline: '待恢复',
  changed: '需复核',
}

const modeLabels: Record<AddressItem['mode'], string> = {
  ask: '要求审核',
  auto: '自动审核',
  full: '完整访问',
}

const policyLabels: Record<AddressItem['policy'], string> = {
  manual: '手动恢复',
  auto: '自动恢复',
}

const workspaceMap = computed(() => new Map(props.snapshot.workspaces.map((item) => [item.id, item])))
const serviceMap = computed(() => new Map(props.snapshot.services.map((item) => [item.id, item])))
const skillMap = computed(() => new Map(props.snapshot.skills.map((item) => [item.id, item])))

const activeCount = computed(() => props.snapshot.items.filter((item) => item.phase === 'active').length)

function resolveTitle(map: Map<string, AddressOption>, id: string): string {
  return map.get(id)?.title ?? id
}

function dedupe(list: readonly string[]): string[] {
  const seen = new Set<string>()
  const out: string[] = []
  for (const item of list) {
    if (!item || seen.has(item)) continue
    seen.add(item)
    out.push(item)
    if (out.length >= MAX_GROUP_ITEMS) break
  }
  return out
}

const trimmedQuery = computed(() => query.value.trim().toLowerCase())

const filteredItems = computed(() => {
  const needle = trimmedQuery.value
  if (!needle) return props.snapshot.items
  return props.snapshot.items.filter((item) => {
    const parts: string[] = [
      item.name,
      item.slug,
      item.tail,
      item.id,
      phaseLabels[item.phase],
      modeLabels[item.mode],
      policyLabels[item.policy],
      ...item.workspaces.flatMap((id) => [id, resolveTitle(workspaceMap.value, id)]),
      ...item.services.flatMap((id) => [id, resolveTitle(serviceMap.value, id)]),
      ...item.skills.flatMap((id) => [id, resolveTitle(skillMap.value, id)]),
      ...item.top,
    ]
    return parts.some((text) => text.toLowerCase().includes(needle))
  })
})

const selectedWorkspaceEntries = computed(() =>
  form.workspaces.map((id, index) => {
    const opt = workspaceMap.value.get(id)
    return {
      id,
      title: opt?.title ?? id,
      running: opt?.running ?? false,
      missing: !opt,
      primary: index === 0,
    }
  }),
)

const availableWorkspaces = computed(() => {
  const selected = new Set(form.workspaces)
  const needle = wsQuery.value.trim().toLowerCase()
  return props.snapshot.workspaces.filter((item) => {
    if (selected.has(item.id)) return false
    if (!needle) return true
    return item.title.toLowerCase().includes(needle) || item.id.toLowerCase().includes(needle)
  })
})

const serviceEntries = computed(() => {
  const needle = mcpQuery.value.trim().toLowerCase()
  const missingSelected = form.services
    .filter((id) => !serviceMap.value.has(id))
    .map((id) => ({ id, title: id, running: false, missing: true }))
  const known = props.snapshot.services.map((item) => ({ ...item, missing: false }))
  const all = [...missingSelected, ...known]
  if (!needle) return all
  return all.filter(
    (item) => item.title.toLowerCase().includes(needle) || item.id.toLowerCase().includes(needle),
  )
})

const skillEntries = computed(() => {
  const needle = skillQuery.value.trim().toLowerCase()
  const missingSelected = form.skills
    .filter((id) => !skillMap.value.has(id))
    .map((id) => ({ id, title: id, running: false, missing: true }))
  const known = props.snapshot.skills.map((item) => ({ ...item, missing: false }))
  const all = [...missingSelected, ...known]
  if (!needle) return all
  return all.filter(
    (item) => item.title.toLowerCase().includes(needle) || item.id.toLowerCase().includes(needle),
  )
})

const hasWorkspaces = computed(() => form.workspaces.length > 0)
const effectiveMode = computed<'ask' | 'auto' | 'full'>(() => (hasWorkspaces.value ? form.mode : 'ask'))
const effectiveRemember = computed(() => (effectiveMode.value === 'full' ? form.remember : false))
const totalSelectedResources = computed(
  () => form.workspaces.length + form.services.length + form.skills.length,
)

const slugChangedOnEdit = computed(() => {
  if (editorMode.value !== 'edit') return false
  const nextSlug = form.slug.trim()
  return nextSlug.length > 0 && nextSlug !== editorOriginalSlug.value
})

const editingItemExists = computed(
  () =>
    editorMode.value !== 'edit' ||
    (editorTargetId.value !== null && props.snapshot.items.some((item) => item.id === editorTargetId.value)),
)

const editingPaused = computed(() => editorMode.value === 'edit' &&
  props.snapshot.items.some((item) => item.id === editorTargetId.value && item.phase === 'paused'))

const validationError = computed(() => {
  const name = form.name.trim()
  if (!name) return '请输入固定地址名称。'
  const slug = form.slug.trim()
  if (slug.length > 0 && !(props.native && editorMode.value === 'edit' && slug === editorOriginalSlug.value)) {
    if (!SLUG_RE.test(slug)) {
      return '短路径须以小写英文字母起头，仅含小写字母、数字或短横线，长度 1–32 位。'
    }
    if (RESERVED_SLUGS.has(slug)) {
      return `短路径「${slug}」为系统保留路径，请更换其他名称。`
    }
  }
  if (editorMode.value === 'create' && form.key.length > 0) {
    if (!KEY_RE.test(form.key) || new Set(form.key).size < 10 || WEAK_REPEAT_RE.test(form.key)) {
      return '自定义密钥须为 43 位高熵 URL 安全随机字符（A-Z、a-z、0-9、-、_），避免明显重复或弱规律。'
    }
  }
  if (editingPaused.value && effectiveMode.value === 'full' && !form.remember) {
    return '地址已暂停。请先启用再选择仅本次完整访问，或选择记住偏好。'
  }
  if (totalSelectedResources.value === 0) {
    return '请至少选择一个工作区、MCP 服务或 Skill。'
  }
  if (
    form.workspaces.length > MAX_GROUP_ITEMS ||
    form.services.length > MAX_GROUP_ITEMS ||
    form.skills.length > MAX_GROUP_ITEMS
  ) {
    return `每类资源最多选择 ${MAX_GROUP_ITEMS} 项。`
  }
  return ''
})

// In the native host a successful workspace creation advances the shared revision.
watch(
  () => props.snapshot.revision,
  (nextRev) => {
    if (editorMode.value !== null && nextRev !== editorRevision.value) {
      editorStale.value = true
    }
  },
)

// Prune stats expansion state if items disappear.
watch(
  () => props.snapshot.items,
  (items) => {
    const alive = new Set(items.map((item) => item.id))
    expandedStats.value = expandedStats.value.filter((id) => alive.has(id))
  },
)

// Without bound workspaces, only 'ask' review mode is valid.
watch(hasWorkspaces, (has) => {
  if (!has) {
    form.mode = 'ask'
    form.remember = false
  }
})

watch(
  () => [form.name, form.slug, form.key, form.workspaces.length, form.services.length, form.skills.length],
  () => {
    if (formError.value) formError.value = ''
  },
)

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer)
  form.key = ''
})

function announce(message: string): void {
  liveStatus.value = ''
  void nextTick(() => {
    liveStatus.value = message
  })
}

async function invokeHost(change: AddressChange): Promise<string | boolean> {
  if (locked.value) return false
  pendingAction.value = true
  try {
    return await props.run(change)
  } catch {
    return false
  } finally {
    pendingAction.value = false
  }
}

function resetFormDefaults(): void {
  form.name = ''
  form.slug = ''
  form.key = ''
  form.workspaces = []
  form.services = []
  form.skills = []
  form.mode = 'ask'
  form.remember = false
  form.policy = 'manual'
  wsQuery.value = ''
  mcpQuery.value = ''
  skillQuery.value = ''
  formError.value = ''
}

function focusEditor(): void {
  void nextTick(() => {
    editorCard.value?.scrollIntoView({ block: 'nearest' })
    nameInput.value?.focus()
  })
}

function openCreate(source?: AddressItem): void {
  if (locked.value) return
  resetFormDefaults()
  editorMode.value = 'create'
  editorTargetId.value = null
  editorOriginalSlug.value = ''
  editorRevision.value = props.snapshot.revision
  editorStale.value = false
  if (source) {
    form.name = `${Array.from(source.name).slice(0, 61).join('')} 副本`
    form.slug = ''
    form.workspaces = dedupe(source.workspaces)
    form.services = dedupe(source.services)
    form.skills = dedupe(source.skills)
    form.mode = source.workspaces.length > 0 ? source.mode : 'ask'
    form.remember = form.mode === 'full' ? source.remember : false
    form.policy = source.policy
    editorBanner.value = `基于「${source.name}」复制为新配置，将使用新的短路径与独立密钥。`
  } else {
    editorBanner.value = ''
  }
  focusEditor()
}

function openFor(ids: string[]) {
  if (locked.value) return
  openCreate()
  form.workspaces = ids.filter(id => props.snapshot.workspaces.some(w => w.id === id))
  form.services = ids.filter(id => props.snapshot.services.some(s => s.id === id))
  form.skills = ids.filter(id => props.snapshot.skills.some(s => s.id === id))
}
defineExpose({ openFor, openEdit })

function openEdit(item: AddressItem): void {
  if (locked.value) return
  resetFormDefaults()
  editorMode.value = 'edit'
  editorTargetId.value = item.id
  editorOriginalSlug.value = item.slug
  editorRevision.value = props.snapshot.revision
  editorStale.value = false
  editorBanner.value = ''
  form.name = item.name
  form.slug = item.slug
  form.workspaces = dedupe(item.workspaces)
  form.services = dedupe(item.services)
  form.skills = dedupe(item.skills)
  form.mode = item.workspaces.length > 0 ? item.mode : 'ask'
  form.remember = form.mode === 'full' ? item.remember : false
  form.policy = item.policy
  focusEditor()
}

function closeEditor(): void {
  if (locked.value) return
  form.key = ''
  editorMode.value = null
  editorTargetId.value = null
  editorOriginalSlug.value = ''
  editorStale.value = false
  editorBanner.value = ''
  formError.value = ''
}

function rebindCreateRevision(): void {
  editorRevision.value = props.snapshot.revision
  editorStale.value = false
  formError.value = ''
}

function reloadEditItem(): void {
  if (editorTargetId.value === null) return
  const latest = props.snapshot.items.find((item) => item.id === editorTargetId.value)
  if (!latest) return
  openEdit(latest)
}

function addWorkspaceOption(id: string): void {
  if (locked.value || form.workspaces.includes(id) || form.workspaces.length >= MAX_GROUP_ITEMS) return
  form.workspaces = [...form.workspaces, id]
}

function removeWorkspaceOption(id: string): void {
  if (locked.value) return
  form.workspaces = form.workspaces.filter((item) => item !== id)
}

function setPrimaryWorkspace(id: string): void {
  if (locked.value) return
  const index = form.workspaces.indexOf(id)
  if (index <= 0) return
  form.workspaces = [id, ...form.workspaces.filter((item) => item !== id)]
}

async function handleAddWorkspace(): Promise<void> {
  if (locked.value) return
  const result = await invokeHost({
    action: 'add-workspace',
    revision: props.snapshot.revision,
  })
  if (typeof result === 'string' && result.length > 0) {
    await nextTick()
    if (props.native && props.snapshot.revision === editorRevision.value + 1 && props.snapshot.workspaces.some(w => w.id === result)) {
      editorRevision.value = props.snapshot.revision
      editorStale.value = false
    }
    if (!form.workspaces.includes(result) && form.workspaces.length < MAX_GROUP_ITEMS) {
      form.workspaces = [...form.workspaces, result]
    }
    announce('已添加并选中新工作区')
  }
}

function toggleService(id: string): void {
  if (locked.value) return
  if (form.services.includes(id)) {
    form.services = form.services.filter((item) => item !== id)
    return
  }
  if (form.services.length >= MAX_GROUP_ITEMS) return
  form.services = [...form.services, id]
}

function toggleSkill(id: string): void {
  if (locked.value) return
  if (form.skills.includes(id)) {
    form.skills = form.skills.filter((item) => item !== id)
    return
  }
  if (form.skills.length >= MAX_GROUP_ITEMS) return
  form.skills = [...form.skills, id]
}

async function submitEditor(): Promise<void> {
  if (locked.value || editorMode.value === null) return
  if (editorStale.value || editorRevision.value !== props.snapshot.revision) {
    editorStale.value = true
    formError.value = '列表版本已更新，请先同步最新状态后再保存。'
    return
  }
  if (validationError.value) {
    formError.value = validationError.value
    return
  }
  formError.value = ''

  const workspaces = dedupe(form.workspaces)
  const services = dedupe(form.services)
  const skills = dedupe(form.skills)
  const mode = workspaces.length > 0 ? form.mode : 'ask'
  const remember = mode === 'full' ? form.remember : false
  const payload: AddressChange = {
    action: editorMode.value,
    revision: editorRevision.value,
    name: form.name.trim(),
    slug: form.slug.trim(),
    workspaces,
    services,
    skills,
    mode,
    remember,
    policy: form.policy,
  }
  if (editorMode.value === 'edit' && editorTargetId.value) {
    payload.id = editorTargetId.value
  }
  if (editorMode.value === 'create' && form.key.length > 0) {
    payload.key = form.key
  }

  const ok = await invokeHost(payload)
  if (ok === true) {
    const wasCreate = editorMode.value === 'create'
    if (wasCreate) query.value = ''
    form.key = ''
    editorMode.value = null
    editorTargetId.value = null
    editorOriginalSlug.value = ''
    editorStale.value = false
    editorBanner.value = ''
    formError.value = ''
    announce(wasCreate ? '已创建固定地址' : '已保存固定地址配置')
  }
}

async function handleRowAction(
  action: 'copy' | 'pause' | 'resume' | 'reset' | 'delete' | 'full',
  item: AddressItem,
): Promise<void> {
  if (locked.value) return
  const ok = await invokeHost({
    action,
    revision: props.snapshot.revision,
    id: item.id,
  })
  if (ok === true && action === 'copy') {
    copiedId.value = item.id
    announce(`已复制「${item.name}」的固定地址`)
    if (copyTimer) clearTimeout(copyTimer)
    copyTimer = setTimeout(() => {
      if (copiedId.value === item.id) copiedId.value = null
    }, 1800)
  }
}

function toggleStats(id: string): void {
  if (expandedStats.value.includes(id)) {
    expandedStats.value = expandedStats.value.filter((item) => item !== id)
  } else {
    expandedStats.value = [...expandedStats.value, id]
  }
}

function isStatsOpen(id: string): boolean {
  return expandedStats.value.includes(id)
}

function clearSearch(): void {
  query.value = ''
  searchInput.value?.focus()
}

function handleSubSearchEsc(event: KeyboardEvent, target: 'list' | 'ws' | 'mcp' | 'skill'): void {
  if (event.key !== 'Escape') return
  const current =
    target === 'list' ? query.value : target === 'ws' ? wsQuery.value : target === 'mcp' ? mcpQuery.value : skillQuery.value
  if (current.length > 0) {
    event.preventDefault()
    event.stopPropagation()
    if (target === 'list') query.value = ''
    else if (target === 'ws') wsQuery.value = ''
    else if (target === 'mcp') mcpQuery.value = ''
    else skillQuery.value = ''
  }
}

function handleEditorKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && editorMode.value !== null && !locked.value) {
    event.preventDefault()
    event.stopPropagation()
    closeEditor()
  }
}

function formatLastShort(last: number | null): string {
  if (last === null || !Number.isFinite(last) || last <= 0) return '尚未使用'
  const diffSec = Math.floor(Date.now() / 1000 - last)
  if (diffSec < 60 && diffSec >= -30) return '刚刚'
  if (diffSec >= 60 && diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`
  if (diffSec >= 3600 && diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`
  if (diffSec >= 86400 && diffSec < 86400 * 7) return `${Math.floor(diffSec / 86400)} 天前`
  return new Date(last * 1000).toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
}

function formatLastDetail(last: number | null): string {
  if (last === null || !Number.isFinite(last) || last <= 0) return '尚未使用'
  return new Date(last * 1000).toLocaleString('zh-CN', { hour12: false })
}

function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) return '0 ms'
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} s`
  const mins = Math.floor(ms / 60_000)
  const secs = Math.round((ms % 60_000) / 1000)
  return `${mins} 分 ${secs} 秒`
}

function formatSuccessRate(item: AddressItem): string {
  if (item.count <= 0) return '—'
  const clamped = Math.max(0, Math.min(item.count, item.success))
  return `${Math.round((clamped / item.count) * 100)}%`
}

function formatAverageElapsed(item: AddressItem): string {
  if (item.count <= 0) return '—'
  return formatDuration(item.elapsed / item.count)
}

function resourceState(item: AddressItem, sid: string, option?: AddressOption): string {
  if (!option) return '（已移除）'
  if (!option.running) return '（未运行）'
  return item.unavailable?.includes(sid) ? '（需核对权限）' : ''
}

function formatResourceSummary(item: AddressItem): string {
  const parts: string[] = []
  if (item.workspaces.length > 0) {
    const primary = resolveTitle(workspaceMap.value, item.workspaces[0])
    parts.push(
      item.workspaces.length === 1
        ? `工作区：${primary}`
        : `${item.workspaces.length} 个工作区（主：${primary}）`,
    )
  }
  if (item.services.length > 0) parts.push(`${item.services.length} 项 MCP`)
  if (item.skills.length > 0) parts.push(`${item.skills.length} 项 Skill`)
  if (!parts.length) return '未绑定资源，请编辑后再启用'
  return parts.join(' · ')
}

function formatReviewSummary(item: AddressItem): string {
  if (item.workspaces.length === 0) return '无工作区 · 仅扩展'
  if (item.mode !== 'full') return modeLabels[item.mode]
  if (!item.full) return item.phase === 'active' ? '当前要求审核' : '启用后要求审核'
  return item.remember ? '完整访问（重启记偏好）' : '完整访问（仅本次）'
}
</script>

<template>
  <section class="dp-addr-root" :aria-busy="locked || undefined">
    <span class="dp-addr-sr-only" role="status" aria-live="polite">{{ liveStatus }}</span>

    <!-- Top Toolbar: Summary, Search, Primary CTA -->
    <header class="dp-addr-toolbar">
      <div class="dp-addr-summary">
        <div class="dp-addr-summary-line">
          <h2 class="dp-addr-heading">地址与权限</h2>
          <span class="dp-addr-count-pill">
            {{ snapshot.items.length }} 条 · {{ activeCount }} 条{{ native ? '启用' : '生效' }}
          </span>
          <span v-if="locked" class="dp-addr-busy-pill" role="status" aria-live="polite">
            <LoaderCircle class="dp-addr-icon dp-addr-spin" aria-hidden="true" />
            <span>处理中…</span>
          </span>
        </div>
        <p class="dp-addr-lead">
          为常用工作区、MCP 服务与 Skill 组合分配独立固定地址；支持随时启停、重置密钥或切换主工作区。
        </p>
      </div>

      <div class="dp-addr-toolbar-controls">
        <div class="dp-addr-search">
          <Search class="dp-addr-search-icon" aria-hidden="true" />
          <label :for="searchId" class="dp-addr-sr-only">搜索固定地址</label>
          <input
            :id="searchId"
            ref="searchInput"
            v-model="query"
            type="search"
            autocomplete="off"
            spellcheck="false"
            placeholder="搜索名称、路径、尾号或资源…"
            class="dp-addr-search-input"
            @keydown="handleSubSearchEsc($event, 'list')"
          />
          <button
            v-if="query.length > 0"
            type="button"
            aria-label="清空搜索"
            class="dp-addr-icon-btn"
            @click="clearSearch"
          >
            <X class="dp-addr-icon" aria-hidden="true" />
          </button>
        </div>

        <button
          type="button"
          class="dp-addr-btn dp-addr-btn--primary"
          :disabled="locked"
          @click="openCreate()"
        >
          <Plus class="dp-addr-icon" aria-hidden="true" />
          <span>添加固定地址</span>
        </button>
      </div>
    </header>

    <!-- Inline Editor Card (Create / Duplicate / Edit) -->
    <section
      v-if="editorMode !== null"
      ref="editorCard"
      class="dp-addr-editor"
      role="region"
      :aria-labelledby="editorHeadingId"
      @keydown="handleEditorKeydown"
    >
      <div class="dp-addr-editor-head">
        <div class="dp-addr-editor-title-wrap">
          <h3 :id="editorHeadingId" class="dp-addr-editor-title">
            {{ editorMode === 'create' ? '添加固定地址' : '编辑固定地址' }}
          </h3>
          <p v-if="editorBanner" class="dp-addr-editor-sub">{{ editorBanner }}</p>
        </div>
        <button
          type="button"
          class="dp-addr-icon-btn"
          aria-label="关闭编辑表单"
          :disabled="locked"
          @click="closeEditor"
        >
          <X class="dp-addr-icon" aria-hidden="true" />
        </button>
      </div>

      <!-- Revision Staleness Banner -->
      <div v-if="editorStale" class="dp-addr-alert dp-addr-alert--warn" role="alert">
        <AlertTriangle class="dp-addr-alert-icon" aria-hidden="true" />
        <div class="dp-addr-alert-body">
          <strong>列表版本已更新</strong>
          <p v-if="editorMode === 'create'">
            固定地址列表刚刚在其他操作中发生变化，当前输入已保留。同步最新版本号后即可继续保存。
          </p>
          <p v-else-if="editingItemExists">
            该配置在编辑期间已被更新，为避免覆盖最新状态，请重新载入后再修改。
          </p>
          <p v-else>该固定地址已被删除，无法保存编辑；你可以关闭表单或重新添加。</p>
        </div>
        <div class="dp-addr-alert-actions">
          <button
            v-if="editorMode === 'create'"
            type="button"
            class="dp-addr-btn dp-addr-btn--sm"
            :disabled="locked"
            @click="rebindCreateRevision"
          >
            同步版本继续
          </button>
          <button
            v-else-if="editingItemExists"
            type="button"
            class="dp-addr-btn dp-addr-btn--sm"
            :disabled="locked"
            @click="reloadEditItem"
          >
            重新载入
          </button>
          <button
            type="button"
            class="dp-addr-btn dp-addr-btn--sm dp-addr-btn--ghost"
            :disabled="locked"
            @click="closeEditor"
          >
            关闭
          </button>
        </div>
      </div>

      <form class="dp-addr-form" novalidate @submit.prevent="submitEditor">
        <!-- Basic Identity: Name & Optional Slug -->
        <div class="dp-addr-field-grid">
          <div class="dp-addr-field">
            <label :for="nameInputId" class="dp-addr-label">
              名称 <span class="dp-addr-required" aria-hidden="true">*</span>
            </label>
            <input
              :id="nameInputId"
              ref="nameInput"
              v-model="form.name"
              type="text"
              maxlength="64"
              autocomplete="off"
              placeholder="例如：日常研发工作区"
              class="dp-addr-input"
              :disabled="locked"
            />
          </div>

          <div class="dp-addr-field">
            <label :for="slugInputId" class="dp-addr-label">
              短路径 <span class="dp-addr-optional">（可选）</span>
            </label>
            <input
              :id="slugInputId"
              v-model="form.slug"
              type="text"
              maxlength="32"
              autocomplete="off"
              autocapitalize="off"
              spellcheck="false"
              dir="ltr"
              :placeholder="editorMode === 'edit' ? editorOriginalSlug : '留空自动生成，如 dev-main'"
              class="dp-addr-input dp-addr-input--mono"
              :disabled="locked"
            />
            <p class="dp-addr-help">
              <template v-if="editorMode === 'edit'">
                留空保留原路径 <code class="dp-addr-code" dir="ltr">/{{ editorOriginalSlug }}</code>；小写字母起头，支持数字与短横线（1–32 位）。
              </template>
              <template v-else>
                小写字母起头，支持数字与短横线（1–32 位），留空将自动生成随机短路径。
              </template>
            </p>
            <p v-if="slugChangedOnEdit" class="dp-addr-inline-warn" role="status">
              <AlertTriangle class="dp-addr-icon-xs" aria-hidden="true" />
              <span>修改短路径会变更固定地址，保存后需在客户端更新 MCP 服务器网址。</span>
            </p>
          </div>
        </div>

        <!-- Advanced Optional Custom Key (Create Mode Only, Masked, Never Echoed) -->
        <details v-if="editorMode === 'create'" class="dp-addr-fold dp-addr-fold--advanced">
          <summary class="dp-addr-fold-summary">
            <KeyRound class="dp-addr-icon" aria-hidden="true" />
            <span class="dp-addr-fold-title">高级选项：自定义密钥</span>
            <span class="dp-addr-fold-meta">
              {{ form.key.length > 0 ? `已输入 ${form.key.length} / 43 位` : '默认自动生成' }}
            </span>
            <ChevronDown class="dp-addr-fold-chevron" aria-hidden="true" />
          </summary>
          <div class="dp-addr-fold-body">
            <div class="dp-addr-field">
              <label :for="keyInputId" class="dp-addr-label">
                自定义密钥 <span class="dp-addr-optional">（43 位 URL 安全随机串，可选）</span>
              </label>
              <input
                :id="keyInputId"
                v-model="form.key"
                type="password"
                maxlength="128"
                autocomplete="new-password"
                spellcheck="false"
                dir="ltr"
                placeholder="留空由本机自动生成高熵随机密钥"
                class="dp-addr-input dp-addr-input--mono"
                :disabled="locked"
              />
              <p class="dp-addr-help">
                仅允许 43 位 <code class="dp-addr-code" dir="ltr">A-Z a-z 0-9 - _</code> 高熵随机字符。输入框始终掩码处理，不会回显或写入日志。
              </p>
            </div>
          </div>
        </details>

        <!-- Workspaces Selector: Ordered, Primary + Remove + Add New -->
        <section class="dp-addr-section" aria-label="工作区选择">
          <div class="dp-addr-section-head">
            <div class="dp-addr-section-title-row">
              <FolderOpen class="dp-addr-icon" aria-hidden="true" />
              <h4 class="dp-addr-section-title">工作区</h4>
              <span class="dp-addr-mini-count">{{ form.workspaces.length }} 已选</span>
            </div>
            <button
              type="button"
              class="dp-addr-btn dp-addr-btn--sm"
              :disabled="locked || form.workspaces.length >= MAX_GROUP_ITEMS"
              @click="handleAddWorkspace"
            >
              <FolderPlus class="dp-addr-icon" aria-hidden="true" />
              <span>添加新工作区</span>
            </button>
          </div>
          <p class="dp-addr-help">
            Gemini 默认使用主要工作区。停止主要工作区会暂停这条地址；停止其他工作区或 MCP 只会隐藏对应工具。
            新建工作区默认只读，也可以只选 MCP 服务或 Skill。
          </p>

          <!-- Selected Workspaces List -->
          <ul v-if="selectedWorkspaceEntries.length" class="dp-addr-selected-list">
            <li
              v-for="ws in selectedWorkspaceEntries"
              :key="ws.id"
              class="dp-addr-selected-item"
              :class="{ 'dp-addr-selected-item--primary': ws.primary }"
            >
              <div class="dp-addr-selected-info">
                <span class="dp-addr-selected-name">{{ ws.title }}</span>
                <span v-if="ws.primary" class="dp-addr-tag dp-addr-tag--primary">
                  <Star class="dp-addr-icon-xs" aria-hidden="true" />
                  <span>主要</span>
                </span>
                <span v-if="ws.missing" class="dp-addr-tag dp-addr-tag--warn">已不存在</span>
                <span
                  v-else
                  class="dp-addr-tag"
                  :class="ws.running ? 'dp-addr-tag--ok' : 'dp-addr-tag--muted'"
                >
                  {{ ws.running ? '运行中' : '未运行' }}
                </span>
              </div>
              <div class="dp-addr-selected-actions">
                <button
                  v-if="!ws.primary"
                  type="button"
                  class="dp-addr-btn dp-addr-btn--xs"
                  :disabled="locked"
                  @click="setPrimaryWorkspace(ws.id)"
                >
                  设为主要
                </button>
                <button
                  type="button"
                  class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--danger-ghost"
                  :aria-label="`移除工作区 ${ws.title}`"
                  :disabled="locked"
                  @click="removeWorkspaceOption(ws.id)"
                >
                  移除
                </button>
              </div>
            </li>
          </ul>
          <p v-else class="dp-addr-empty-inline">
            未选择工作区（仅暴露下方选中的 MCP 服务或 Skill）。
          </p>

          <!-- Picker for Existing Unselected Workspaces -->
          <div v-if="snapshot.workspaces.length > 0" class="dp-addr-picker-box">
            <div v-if="snapshot.workspaces.length > 5" class="dp-addr-subsearch">
              <Search class="dp-addr-icon-xs" aria-hidden="true" />
              <label :for="wsSearchId" class="dp-addr-sr-only">筛选已有工作区</label>
              <input
                :id="wsSearchId"
                v-model="wsQuery"
                type="search"
                autocomplete="off"
                spellcheck="false"
                placeholder="筛选已有工作区…"
                class="dp-addr-subsearch-input"
                :disabled="locked"
                @keydown="handleSubSearchEsc($event, 'ws')"
              />
            </div>

            <div v-if="availableWorkspaces.length" class="dp-addr-pick-chips">
              <button
                v-for="ws in availableWorkspaces"
                :key="ws.id"
                type="button"
                class="dp-addr-pick-chip"
                :disabled="locked || form.workspaces.length >= MAX_GROUP_ITEMS"
                @click="addWorkspaceOption(ws.id)"
              >
                <Plus class="dp-addr-icon-xs" aria-hidden="true" />
                <span class="dp-addr-pick-chip-title">{{ ws.title }}</span>
                <span
                  class="dp-addr-dot"
                  :class="ws.running ? 'dp-addr-dot--on' : 'dp-addr-dot--off'"
                  :title="ws.running ? '运行中' : '未运行'"
                />
              </button>
            </div>
            <p v-else class="dp-addr-help">
              {{ wsQuery.trim() ? '没有匹配的未选工作区。' : '全部已有工作区均已选中。' }}
            </p>
          </div>
        </section>

        <!-- Collapsible Multi-Select: MCP Services & Skills -->
        <div class="dp-addr-folds-grid">
          <details class="dp-addr-fold">
            <summary class="dp-addr-fold-summary">
              <Server class="dp-addr-icon" aria-hidden="true" />
              <span class="dp-addr-fold-title">MCP 服务</span>
              <span class="dp-addr-fold-meta">
                已选 {{ form.services.length }} / {{ snapshot.services.length }}
              </span>
              <ChevronDown class="dp-addr-fold-chevron" aria-hidden="true" />
            </summary>
            <div class="dp-addr-fold-body">
              <div class="dp-addr-subsearch">
                <Search class="dp-addr-icon-xs" aria-hidden="true" />
                <label :for="mcpSearchId" class="dp-addr-sr-only">搜索 MCP 服务</label>
                <input
                  :id="mcpSearchId"
                  v-model="mcpQuery"
                  type="search"
                  autocomplete="off"
                  spellcheck="false"
                  placeholder="搜索 MCP 服务…"
                  class="dp-addr-subsearch-input"
                  :disabled="locked"
                  @keydown="handleSubSearchEsc($event, 'mcp')"
                />
                <button
                  v-if="form.services.length > 0"
                  type="button"
                  class="dp-addr-text-btn"
                  :disabled="locked"
                  @click="form.services = []"
                >
                  清空
                </button>
              </div>

              <p v-if="!serviceEntries.length" class="dp-addr-empty-inline">
                {{ mcpQuery.trim() ? '没有匹配的 MCP 服务。' : '暂无可选 MCP 服务。' }}
              </p>
              <ul v-else class="dp-addr-checklist">
                <li v-for="svc in serviceEntries" :key="svc.id">
                  <label
                    class="dp-addr-check-row"
                    :class="{
                      'dp-addr-check-row--disabled':
                        locked || (!form.services.includes(svc.id) && form.services.length >= MAX_GROUP_ITEMS),
                    }"
                  >
                    <input
                      type="checkbox"
                      class="dp-addr-checkbox"
                      :checked="form.services.includes(svc.id)"
                      :disabled="
                        locked || (!form.services.includes(svc.id) && form.services.length >= MAX_GROUP_ITEMS)
                      "
                      @change="toggleService(svc.id)"
                    />
                    <span class="dp-addr-check-text">
                      <span class="dp-addr-check-title">{{ svc.title }}</span>
                      <code v-if="svc.id !== svc.title" class="dp-addr-code" dir="ltr">{{ svc.id }}</code>
                    </span>
                    <span v-if="svc.missing" class="dp-addr-tag dp-addr-tag--warn">已移除</span>
                    <span
                      v-else
                      class="dp-addr-tag"
                      :class="svc.running ? 'dp-addr-tag--ok' : 'dp-addr-tag--muted'"
                    >
                      {{ svc.running ? '运行中' : '未运行' }}
                    </span>
                  </label>
                </li>
              </ul>
            </div>
          </details>

          <details class="dp-addr-fold">
            <summary class="dp-addr-fold-summary">
              <Sparkles class="dp-addr-icon" aria-hidden="true" />
              <span class="dp-addr-fold-title">Skill</span>
              <span class="dp-addr-fold-meta">
                已选 {{ form.skills.length }} / {{ snapshot.skills.length }}
              </span>
              <ChevronDown class="dp-addr-fold-chevron" aria-hidden="true" />
            </summary>
            <div class="dp-addr-fold-body">
              <div class="dp-addr-subsearch">
                <Search class="dp-addr-icon-xs" aria-hidden="true" />
                <label :for="skillSearchId" class="dp-addr-sr-only">搜索 Skill</label>
                <input
                  :id="skillSearchId"
                  v-model="skillQuery"
                  type="search"
                  autocomplete="off"
                  spellcheck="false"
                  placeholder="搜索 Skill…"
                  class="dp-addr-subsearch-input"
                  :disabled="locked"
                  @keydown="handleSubSearchEsc($event, 'skill')"
                />
                <button
                  v-if="form.skills.length > 0"
                  type="button"
                  class="dp-addr-text-btn"
                  :disabled="locked"
                  @click="form.skills = []"
                >
                  清空
                </button>
              </div>

              <p v-if="!skillEntries.length" class="dp-addr-empty-inline">
                {{ skillQuery.trim() ? '没有匹配的 Skill。' : '暂无可选 Skill。' }}
              </p>
              <ul v-else class="dp-addr-checklist">
                <li v-for="skill in skillEntries" :key="skill.id">
                  <label
                    class="dp-addr-check-row"
                    :class="{
                      'dp-addr-check-row--disabled':
                        locked || (!form.skills.includes(skill.id) && form.skills.length >= MAX_GROUP_ITEMS),
                    }"
                  >
                    <input
                      type="checkbox"
                      class="dp-addr-checkbox"
                      :checked="form.skills.includes(skill.id)"
                      :disabled="
                        locked || (!form.skills.includes(skill.id) && form.skills.length >= MAX_GROUP_ITEMS)
                      "
                      @change="toggleSkill(skill.id)"
                    />
                    <span class="dp-addr-check-text">
                      <span class="dp-addr-check-title">{{ skill.title }}</span>
                      <code v-if="skill.id !== skill.title" class="dp-addr-code" dir="ltr">{{ skill.id }}</code>
                    </span>
                    <span v-if="skill.missing" class="dp-addr-tag dp-addr-tag--warn">已移除</span>
                    <span v-else-if="!skill.running" class="dp-addr-tag dp-addr-tag--muted">{{ native ? '未运行' : '未启用' }}</span>
                  </label>
                </li>
              </ul>
            </div>
          </details>
        </div>

        <!-- Review Mode & Full Access Preference -->
        <fieldset class="dp-addr-fieldset">
          <legend class="dp-addr-legend">审核方式</legend>
          <p v-if="!hasWorkspaces" class="dp-addr-help">
            未选择工作区时仅适用「要求审核」，第三方 MCP 仍按自身权限运行。
          </p>
          <div class="dp-addr-radio-grid">
            <label
              class="dp-addr-radio-card"
              :class="{ 'dp-addr-radio-card--active': effectiveMode === 'ask' }"
            >
              <input
                v-model="form.mode"
                type="radio"
                value="ask"
                class="dp-addr-radio-input"
                :disabled="locked"
              />
              <span class="dp-addr-radio-copy">
                <strong>要求审核</strong>
                <small>文件改动与命令需逐条确认</small>
              </span>
            </label>

            <label
              class="dp-addr-radio-card"
              :class="{
                'dp-addr-radio-card--active': effectiveMode === 'auto',
                'dp-addr-radio-card--disabled': !hasWorkspaces,
              }"
            >
              <input
                v-model="form.mode"
                type="radio"
                value="auto"
                class="dp-addr-radio-input"
                :disabled="locked || !hasWorkspaces"
              />
              <span class="dp-addr-radio-copy">
                <strong>自动审核</strong>
                <small>只自动批准工具检查与指定查询，修改文件仍需确认</small>
              </span>
            </label>

            <label
              class="dp-addr-radio-card dp-addr-radio-card--warn"
              :class="{
                'dp-addr-radio-card--active': effectiveMode === 'full',
                'dp-addr-radio-card--disabled': !hasWorkspaces,
              }"
            >
              <input
                v-model="form.mode"
                type="radio"
                value="full"
                class="dp-addr-radio-input"
                :disabled="locked || !hasWorkspaces"
              />
              <span class="dp-addr-radio-copy">
                <strong>完整访问</strong>
                <small>高权限能力，需额外本机确认</small>
              </span>
            </label>
          </div>

          <div v-if="effectiveMode === 'full'" class="dp-addr-full-box">
            <div class="dp-addr-full-head">
              <ShieldAlert class="dp-addr-icon" aria-hidden="true" />
              <strong>完整访问重启偏好</strong>
            </div>
            <p class="dp-addr-full-note">
              保存时需在本机确认。完整访问仅适用于已启用的工具；如需 PowerShell，请先在本地工作区启用「{{ native ? '运行终端命令' : '申请终端命令' }}」。暂停或重启都会结束本次完整访问。
            </p>
            <div class="dp-addr-full-options">
              <label class="dp-addr-radio-inline">
                <input
                  v-model="form.remember"
                  type="radio"
                  :value="false"
                  class="dp-addr-radio-input"
                  :disabled="locked"
                />
                <span>仅本次会话（重启后退回常规审核）</span>
              </label>
              <label class="dp-addr-radio-inline">
                <input
                  v-model="form.remember"
                  type="radio"
                  :value="true"
                  class="dp-addr-radio-input"
                  :disabled="locked"
                />
                <span>记住偏好（重启或暂停后需要重新确认完整访问）</span>
              </label>
            </div>
          </div>
        </fieldset>

        <!-- Recovery Policy -->
        <fieldset class="dp-addr-fieldset">
          <legend class="dp-addr-legend">网关重启后的恢复策略</legend>
          <div class="dp-addr-radio-grid dp-addr-radio-grid--two">
            <label
              class="dp-addr-radio-card"
              :class="{ 'dp-addr-radio-card--active': form.policy === 'manual' }"
            >
              <input
                v-model="form.policy"
                type="radio"
                value="manual"
                class="dp-addr-radio-input"
                :disabled="locked"
              />
              <span class="dp-addr-radio-copy">
                <strong>手动恢复</strong>
                <small>重启后保持待恢复，需要时手动开启</small>
              </span>
            </label>

            <label
              class="dp-addr-radio-card"
              :class="{ 'dp-addr-radio-card--active': form.policy === 'auto' }"
            >
              <input
                v-model="form.policy"
                type="radio"
                value="auto"
                class="dp-addr-radio-input"
                :disabled="locked"
              />
              <span class="dp-addr-radio-copy">
                <strong>自动恢复</strong>
                <small>{{ native ? '重启后恢复地址与常规权限，需另行开启转发。完整访问需重新确认。' : '重启后自动恢复转发与常规权限，不自动恢复完整访问' }}</small>
              </span>
            </label>
          </div>
        </fieldset>

        <!-- Form Footer -->
        <div class="dp-addr-editor-foot">
          <p v-if="formError" class="dp-addr-error" role="alert">{{ formError }}</p>
          <p v-else class="dp-addr-foot-meta">
            已选 {{ totalSelectedResources }} 项资源 · {{ modeLabels[effectiveMode]
            }}{{ effectiveMode === 'full' ? (effectiveRemember ? '（记偏好）' : '（仅本次）') : '' }} ·
            {{ policyLabels[form.policy] }}
          </p>

          <div class="dp-addr-editor-actions">
            <button
              type="button"
              class="dp-addr-btn dp-addr-btn--ghost"
              :disabled="locked"
              @click="closeEditor"
            >
              取消
            </button>
            <button
              type="submit"
              class="dp-addr-btn dp-addr-btn--primary"
              :disabled="locked || editorStale"
            >
              {{ editorMode === 'create' ? '创建固定地址' : '保存修改' }}
            </button>
          </div>
        </div>
      </form>
    </section>

    <!-- Compact API-Key List -->
    <section v-if="snapshot.items.length || !editorMode" class="dp-addr-list-wrap" aria-label="固定地址列表">
      <div v-if="!snapshot.items.length" class="dp-addr-empty">
        <Link2 class="dp-addr-empty-icon" aria-hidden="true" />
        <p class="dp-addr-empty-title">还没有固定地址</p>
        <p class="dp-addr-empty-desc">
          创建独立固定地址，按需组合一个或多个工作区、MCP 服务与 Skill，长期稳定接入 Gemini。
        </p>
        <button
          type="button"
          class="dp-addr-btn dp-addr-btn--primary"
          :disabled="locked"
          @click="openCreate()"
        >
          <Plus class="dp-addr-icon" aria-hidden="true" />
          <span>添加固定地址</span>
        </button>
      </div>

      <div v-else-if="!filteredItems.length" class="dp-addr-empty">
        <p class="dp-addr-empty-title">没有匹配的固定地址</p>
        <p class="dp-addr-empty-desc">尝试按名称、短路径、尾号或绑定的资源名称重新搜索。</p>
        <button type="button" class="dp-addr-btn" @click="clearSearch">清空搜索</button>
      </div>

      <ul v-else class="dp-addr-list">
        <li
          v-for="item in filteredItems"
          :key="item.id"
          class="dp-addr-row"
          :class="[`dp-addr-row--${item.phase}`, { 'dp-addr-row--editing': editorTargetId === item.id }]"
        >
          <div class="dp-addr-row-top">
            <!-- Row Start/Stop Switch + Primary Identity -->
            <div class="dp-addr-row-main">
              <button
                type="button"
                role="switch"
                class="dp-addr-switch"
                :class="{ 'dp-addr-switch--on': item.phase === 'active' }"
                :aria-checked="item.phase === 'active'"
                :aria-label="item.phase === 'active' ? `暂停固定地址 ${item.name}` : `启用固定地址 ${item.name}`"
                :disabled="locked || !(item.workspaces.length || item.services.length || item.skills.length)"
                @click="handleRowAction(item.phase === 'active' ? 'pause' : 'resume', item)"
              >
                <span class="dp-addr-switch-thumb" aria-hidden="true" />
              </button>

              <div class="dp-addr-identity">
                <div class="dp-addr-name-line">
                  <strong class="dp-addr-name">{{ item.name }}</strong>
                  <span class="dp-addr-phase" :class="`dp-addr-phase--${item.phase === 'active' && routeStatus ? 'offline' : item.phase}`">
                    {{ item.phase === 'active' && routeStatus ? routeStatus : phaseLabels[item.phase] }}
                  </span>
                  <span v-if="item.phase === 'active' && item.unavailable?.length" class="dp-addr-tag dp-addr-tag--warn">
                    {{ item.unavailable.length }} 项资源暂不可用
                  </span>
                  <span v-if="item.full" class="dp-addr-full-pill dp-addr-full-pill--live">
                    完整访问已开启
                  </span>
                  <span
                    v-else-if="item.workspaces.length > 0 && item.mode === 'full'"
                    class="dp-addr-full-pill dp-addr-full-pill--pending"
                  >
                    {{ item.phase === 'active' ? '完整访问待确认' : '已记住完整访问偏好' }}
                  </span>
                </div>

                <div class="dp-addr-key-line">
                  <code class="dp-addr-code dp-addr-slug" dir="ltr">/{{ item.slug }}</code>
                  <code class="dp-addr-code dp-addr-tail" dir="ltr" :aria-label="`密钥尾号 ${item.tail}`">
                    ••••{{ item.tail }}
                  </code>
                  <span class="dp-addr-metric">
                    {{ item.count }} 次调用 · 最近 {{ formatLastShort(item.last) }}
                  </span>
                </div>
              </div>
            </div>

            <!-- Primary Quick Actions -->
            <div class="dp-addr-row-primary-actions">
              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--sm"
                :class="{ 'dp-addr-btn--copied': copiedId === item.id }"
                :disabled="locked"
                @click="handleRowAction('copy', item)"
              >
                <Check v-if="copiedId === item.id" class="dp-addr-icon" aria-hidden="true" />
                <Copy v-else class="dp-addr-icon" aria-hidden="true" />
                <span>{{ copiedId === item.id ? '已复制' : copyLocal ? '复制公网 HTTPS' : '复制地址' }}</span>
              </button>
              <button v-if="copyLocal" type="button" class="dp-addr-btn dp-addr-btn--sm" :disabled="locked"
                @click="copyLocal(item.id, snapshot.revision)">
                <Copy class="dp-addr-icon" aria-hidden="true" />复制本机 HTTP
              </button>

              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--sm"
                :aria-expanded="isStatsOpen(item.id)"
                :aria-label="`${isStatsOpen(item.id) ? '收起' : '查看'} ${item.name} 统计详情`"
                @click="toggleStats(item.id)"
              >
                <BarChart3 class="dp-addr-icon" aria-hidden="true" />
                <span>统计</span>
                <ChevronDown
                  class="dp-addr-icon-xs dp-addr-chevron"
                  :class="{ 'dp-addr-chevron--open': isStatsOpen(item.id) }"
                  aria-hidden="true"
                />
              </button>

              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--sm"
                :disabled="locked"
                @click="openEdit(item)"
              >
                <Pencil class="dp-addr-icon" aria-hidden="true" />
                <span>编辑</span>
              </button>
            </div>
          </div>

          <!-- Secondary Row Bar: Resource Summary, Review Mode & Management Actions -->
          <div class="dp-addr-row-sub">
            <p class="dp-addr-row-meta">
              <span>{{ formatResourceSummary(item) }}</span>
              <span class="dp-addr-sep" aria-hidden="true">·</span>
              <span>{{ formatReviewSummary(item) }}</span>
              <span class="dp-addr-sep" aria-hidden="true">·</span>
              <span>{{ policyLabels[item.policy] }}</span>
            </p>

            <div class="dp-addr-row-manage" role="group" :aria-label="`${item.name} 管理操作`">
              <button v-if="probeAddress" type="button" class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--subtle"
                :disabled="locked" @click="probeAddress(item.id, snapshot.revision)">
                <Activity class="dp-addr-icon-xs" aria-hidden="true" />检查连接
              </button>
              <button
                v-if="item.workspaces.length > 0 && item.mode === 'full' && item.phase === 'active' && !item.full"
                type="button"
                class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--warn"
                :disabled="locked"
                @click="handleRowAction('full', item)"
              >
                <ShieldAlert class="dp-addr-icon-xs" aria-hidden="true" />
                <span>确认完整访问</span>
              </button>

              <button
                v-if="item.phase === 'offline' || item.phase === 'changed'"
                type="button"
                class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--subtle"
                :disabled="locked"
                @click="handleRowAction('pause', item)"
              >
                <Pause class="dp-addr-icon-xs" aria-hidden="true" />
                <span>暂停</span>
              </button>

              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--subtle"
                :disabled="locked"
                @click="openCreate(item)"
              >
                <CopyPlus class="dp-addr-icon-xs" aria-hidden="true" />
                <span>复制为新配置</span>
              </button>

              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--subtle"
                :disabled="locked"
                @click="handleRowAction('reset', item)"
              >
                <RotateCcw class="dp-addr-icon-xs" aria-hidden="true" />
                <span>重置密钥</span>
              </button>

              <button
                type="button"
                class="dp-addr-btn dp-addr-btn--xs dp-addr-btn--danger-ghost"
                :disabled="locked"
                @click="handleRowAction('delete', item)"
              >
                <Trash2 class="dp-addr-icon-xs" aria-hidden="true" />
                <span>删除</span>
              </button>
            </div>
          </div>

          <!-- Expandable Stats & Bound Resources Detail -->
          <div v-if="isStatsOpen(item.id)" class="dp-addr-stats" role="region" :aria-label="`${item.name} 统计详情`">
            <dl class="dp-addr-kpi-grid">
              <div class="dp-addr-kpi">
                <dt class="dp-addr-kpi-label">{{ native ? '最近 50 次网关调用中' : '本次网关运行累计调用' }}</dt>
                <dd class="dp-addr-kpi-value">{{ item.count }} 次</dd>
              </div>
              <div class="dp-addr-kpi">
                <dt class="dp-addr-kpi-label">成功率</dt>
                <dd class="dp-addr-kpi-value">
                  {{ formatSuccessRate(item) }}
                  <small v-if="item.count > 0" class="dp-addr-kpi-sub">
                    （{{ item.success }}/{{ item.count }}）
                  </small>
                </dd>
              </div>
              <div class="dp-addr-kpi">
                <dt class="dp-addr-kpi-label">平均耗时</dt>
                <dd class="dp-addr-kpi-value">
                  {{ formatAverageElapsed(item) }}
                  <small v-if="item.count > 0" class="dp-addr-kpi-sub">
                    （累计 {{ formatDuration(item.elapsed) }}）
                  </small>
                </dd>
              </div>
              <div class="dp-addr-kpi">
                <dt class="dp-addr-kpi-label">最近使用</dt>
                <dd class="dp-addr-kpi-value">{{ formatLastDetail(item.last) }}</dd>
              </div>
            </dl>

            <div class="dp-addr-detail-lists">
              <div class="dp-addr-detail-block">
                <span class="dp-addr-detail-label">高频工具</span>
                <div v-if="item.top.length" class="dp-addr-chip-list">
                  <code v-for="tool in item.top" :key="tool" class="dp-addr-code" dir="ltr">{{ tool }}</code>
                </div>
                <span v-else class="dp-addr-detail-empty">暂无调用记录</span>
              </div>

              <div class="dp-addr-detail-block">
                <span class="dp-addr-detail-label">绑定资源</span>
                <div class="dp-addr-chip-list">
                  <span
                    v-for="(wsId, idx) in item.workspaces"
                    :key="`ws:${wsId}`"
                    class="dp-addr-res-chip"
                    :class="{ 'dp-addr-res-chip--primary': idx === 0 }"
                  >
                    {{ idx === 0 ? '主工作区' : '工作区' }} · {{ resolveTitle(workspaceMap, wsId) }}
                    {{ resourceState(item, wsId, workspaceMap.get(wsId)) }}
                  </span>
                  <span v-for="svcId in item.services" :key="`svc:${svcId}`" class="dp-addr-res-chip">
                    MCP · {{ resolveTitle(serviceMap, svcId) }}
                    {{ resourceState(item, svcId, serviceMap.get(svcId)) }}
                  </span>
                  <span v-for="skillId in item.skills" :key="`skill:${skillId}`" class="dp-addr-res-chip">
                    Skill · {{ resolveTitle(skillMap, skillId) }}
                  </span>
                  <span
                    v-if="!item.workspaces.length && !item.services.length && !item.skills.length"
                    class="dp-addr-detail-empty"
                  >
                    请点「编辑」重新添加资源后再启用。
                  </span>
                </div>
              </div>
            </div>
          </div>
        </li>
      </ul>
    </section>
  </section>
</template>
