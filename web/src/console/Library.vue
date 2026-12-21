<script setup lang="ts">
import { computed, nextTick, ref, useId, watch } from 'vue'
import {
  AlertTriangle,
  ArrowUpRight,
  FolderPlus,
  LoaderCircle,
  Search,
  Server,
  Sparkles,
  Trash2,
  Upload,
  X,
} from '@lucide/vue'

export type LibrarySnapshot = {
  revision: number
  services: { id: string; title: string; enabled: boolean; running: boolean; count: number }[]
  skills: { name: string; description: string; enabled: boolean; package?: boolean; python?: boolean }[]
  overrides: Record<string, Record<string, 'on' | 'off'>>
  gateway: string | null
}

export type LibraryChange =
  | { action: 'set'; key: string; mode: 'on' | 'off' | 'inherit' }
  | { action: 'import'; text: string }
  | { action: 'remove'; key: string }
  | { action: 'create' }
  | { action: 'open'; id: string }

const MAX_SKILL_BYTES = 48 * 1024

const props = defineProps<{
  snapshot: LibrarySnapshot
  workspace?: string
  native?: boolean
  section?: 'all' | 'skills'
  demo?: boolean
  busy: boolean
}>()

const emit = defineEmits<{
  manage: [name: string]
  change: [payload: LibraryChange, onSaved?: () => void]
}>()

const instanceId = useId()
const searchId = `${instanceId}-search`
const importId = `${instanceId}-import`

const query = ref('')
const searchInput = ref<HTMLInputElement | null>(null)

const importText = ref('')
const importError = ref('')
const fileInput = ref<HTMLInputElement | null>(null)

type PendingConfirm = {
  revision: number
  workspace: string | undefined
  section: 'all' | 'skills'
  title: string
  detail: string
  confirmLabel: string
  payload: LibraryChange
}

const pendingConfirm = ref<PendingConfirm | null>(null)
const confirmBox = ref<HTMLElement | null>(null)
const confirmCancelButton = ref<HTMLButtonElement | null>(null)

const isWorkspaceMode = computed(() => typeof props.workspace === 'string' && props.workspace.length > 0)
const activeSection = computed<'all' | 'skills'>(() =>
  !isWorkspaceMode.value && props.section === 'skills' ? 'skills' : 'all',
)
const isSkillsOnly = computed(() => activeSection.value === 'skills')
const workspaceOverrides = computed<Record<string, 'on' | 'off'>>(() =>
  isWorkspaceMode.value && props.workspace ? props.snapshot.overrides[props.workspace] ?? {} : {},
)

const trimmedQuery = computed(() => query.value.trim().toLowerCase())

const filteredServices = computed(() => {
  const needle = trimmedQuery.value
  if (!needle) return props.snapshot.services
  return props.snapshot.services.filter(
    (s) => s.title.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle),
  )
})

const filteredSkills = computed(() => {
  const needle = trimmedQuery.value
  if (!needle) return props.snapshot.skills
  return props.snapshot.skills.filter(
    (s) => s.name.toLowerCase().includes(needle) || s.description.toLowerCase().includes(needle),
  )
})

const encoder = new TextEncoder()
const importBytes = computed(() => encoder.encode(importText.value).length)
const importOverLimit = computed(() => importBytes.value > MAX_SKILL_BYTES)

// Invalidate pending confirmation whenever revision, workspace, or section changes;
// also clear stale search filter when switching workspaces or view sections.
watch(
  [() => props.snapshot.revision, () => props.workspace, activeSection],
  ([revision, workspace, section], [, prevWorkspace, prevSection]) => {
    if (
      pendingConfirm.value &&
      (pendingConfirm.value.revision !== revision ||
        pendingConfirm.value.workspace !== workspace ||
        pendingConfirm.value.section !== section)
    ) {
      pendingConfirm.value = null
    }
    if (workspace !== prevWorkspace || section !== prevSection) {
      query.value = ''
    }
  },
)

// Clear client-side validation notice when user edits the text.
watch(importText, () => {
  if (importError.value) importError.value = ''
})

function mcpKey(id: string): string {
  return `mcp:${id}`
}

function skillKey(name: string): string {
  return `skill:${name}`
}

function getOverrideMode(key: string): 'on' | 'off' | 'inherit' {
  const val = workspaceOverrides.value[key]
  return val === 'on' || val === 'off' ? val : 'inherit'
}

function getEffectiveEnabled(key: string, globalEnabled: boolean): boolean {
  if (!isWorkspaceMode.value) return globalEnabled
  const mode = getOverrideMode(key)
  if (mode === 'on') return true
  if (mode === 'off') return false
  return globalEnabled
}

function getWorkspaceModeNote(key: string, globalEnabled: boolean): string {
  const mode = getOverrideMode(key)
  if (mode === 'on') return '工作区覆盖：强制启用'
  if (mode === 'off') return '工作区覆盖：强制关闭'
  return globalEnabled ? '继承全局（全局已启用）' : '继承全局（全局已关闭）'
}

function clearSearch(): void {
  query.value = ''
  searchInput.value?.focus()
}

function handleSearchKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && query.value.length > 0) {
    event.preventDefault()
    event.stopPropagation()
    query.value = ''
  }
}

function emitSafe(payload: LibraryChange): void {
  if (props.busy) return
  emit('change', payload)
}

function openConfirm(item: PendingConfirm): void {
  pendingConfirm.value = item
  void nextTick(() => {
    confirmBox.value?.scrollIntoView({ block: 'nearest' })
    confirmCancelButton.value?.focus()
  })
}

function requestSet(
  key: string,
  label: string,
  mode: 'on' | 'off' | 'inherit',
  globalEnabled: boolean,
): void {
  if (props.busy) return

  // Ignore redundant clicks on the already-active state.
  if (!isWorkspaceMode.value) {
    if (mode === 'inherit') return
    if ((mode === 'on') === globalEnabled) return
  } else {
    if (getOverrideMode(key) === mode) return
  }

  const payload: LibraryChange = { action: 'set', key, mode }
  const currentlyEffective = getEffectiveEnabled(key, globalEnabled)
  const nextEffective = isWorkspaceMode.value
    ? mode === 'on'
      ? true
      : mode === 'off'
        ? false
        : globalEnabled
    : mode === 'on'

  // Any effective capability change (global or workspace) can disconnect affected public
  // authorizations and discard unapplied drafts; require concise in-component confirmation.
  if (currentlyEffective !== nextEffective) {
    const actionVerb = nextEffective ? '启用' : '关闭'
    const scopeHint = props.native
      ? '本机工作区的变更不修改固定地址，固定地址中的资源需单独管理。'
      : isWorkspaceMode.value
      ? '调整当前工作区的生效能力会断开受影响的公网授权，未应用的草稿可能丢失。'
      : '调整全局开关会断开受影响的公网授权，继承此项的工作区未应用草稿可能丢失。'
    const risk = key.startsWith('mcp:') ? '第三方工具按自身权限运行。' : '连接方可读取 Skill 和配套文本。在有终端权限的工作区，Python 脚本按终端审核模式运行。'
    openConfirm({
      revision: props.snapshot.revision,
      workspace: props.workspace,
      section: activeSection.value,
      title: `确认${actionVerb}「${label}」？`,
      detail: (props.native && mode === 'on' && key.startsWith('skill:') ? '同时启动本机 Skill 文件服务，不执行脚本。' : '')
        + (nextEffective ? risk : '') + scopeHint,
      confirmLabel: `确认${actionVerb}`,
      payload,
    })
    return
  }

  // Override mode changed without altering effective capability (e.g., inherit(on) -> on).
  emitSafe(payload)
}

function requestRemoveSkill(name: string, enabled: boolean): void {
  if (props.busy || isWorkspaceMode.value) return
  openConfirm({
    revision: props.snapshot.revision,
    workspace: props.workspace,
    section: activeSection.value,
    title: `确认删除 Skill「${name}」？`,
    detail: enabled
      ? '将从本机库、全局扩展和所有关联地址移除此 Skill。只绑定它的地址会暂停。使用它的单服务连接会断开，未应用的草稿会丢失。'
      : '将从本机库、工作区和关联地址移除此 Skill。只绑定它的地址会暂停。使用它的单服务连接会断开，未应用的草稿会丢失。',
    confirmLabel: '确认删除',
    payload: { action: 'remove', key: skillKey(name) },
  })
}

function confirmPending(): void {
  const item = pendingConfirm.value
  if (!item || props.busy) return
  if (
    item.revision !== props.snapshot.revision ||
    item.workspace !== props.workspace ||
    item.section !== activeSection.value
  ) {
    pendingConfirm.value = null
    return
  }
  pendingConfirm.value = null
  emit('change', item.payload)
}

function cancelPending(): void {
  pendingConfirm.value = null
}

function handleRootKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && pendingConfirm.value) {
    event.preventDefault()
    event.stopPropagation()
    pendingConfirm.value = null
  }
}

function openFilePicker(): void {
  if (props.busy) return
  fileInput.value?.click()
}

async function handleFileSelect(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (!file) return
  importError.value = ''
  try {
    if (file.size > MAX_SKILL_BYTES) {
      importError.value = '文件超过 48 KiB 上限，请精简后重试。'
      return
    }
    const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
    if (text.includes('\0')) {
      importError.value = '仅支持纯文本 UTF-8 格式的 SKILL.md 文件。'
      return
    }
    if (encoder.encode(text).length > MAX_SKILL_BYTES) {
      importError.value = 'UTF-8 内容超过 48 KiB 上限。'
      return
    }
    importText.value = text
  } catch {
    importError.value = '请使用 UTF-8 编码保存文件，或直接粘贴 SKILL.md 内容。'
  } finally {
    if (input) input.value = ''
  }
}

function submitImport(): void {
  if (props.busy || isWorkspaceMode.value) return
  if (!importText.value.trim()) {
    importError.value = '请先选择或粘贴 SKILL.md 内容。'
    return
  }
  if (importText.value.includes('\0')) {
    importError.value = '内容包含无效字符，请粘贴纯文本 SKILL.md。'
    return
  }
  if (importOverLimit.value) {
    importError.value = '内容超过 48 KiB 上限。'
    return
  }
  importError.value = ''
  // Another tab may advance the library revision even when this import fails.
  const text = importText.value
  emit('change', { action: 'import', text }, () => {
    if (importText.value === text) importText.value = ''
  })
}
</script>

<template>
  <section
    class="dp-library-root"
    :aria-busy="busy || undefined"
    @keydown="handleRootKeydown"
  >
    <!-- Standalone Skills Header (Skills Section Only) -->
    <header v-if="isSkillsOnly" class="dp-library-hero">
      <div class="dp-library-hero-text">
        <div class="dp-library-title-row">
          <h2 class="dp-library-title">本机 Skill 库</h2>
          <span v-if="busy" class="dp-library-busy-pill" role="status" aria-live="polite">
            <LoaderCircle class="dp-library-icon dp-library-spin" aria-hidden="true" />
            <span>同步中…</span>
          </span>
        </div>
        <p class="dp-library-subtitle">
          集中管理已导入的 Skill。全局启用后各工作区默认继承；也可在固定地址中按需挂载。
        </p>
      </div>
    </header>

    <!-- Global Gateway Header (Global All Mode Only) -->
    <header v-else-if="!isWorkspaceMode" class="dp-library-hero">
      <div class="dp-library-hero-text">
        <div class="dp-library-title-row">
          <h2 class="dp-library-title">全局 MCP 与 Skill 库</h2>
          <span v-if="busy" class="dp-library-busy-pill" role="status" aria-live="polite">
            <LoaderCircle class="dp-library-icon dp-library-spin" aria-hidden="true" />
            <span>同步中…</span>
          </span>
        </div>
        <p class="dp-library-subtitle">
          <template v-if="native">本机工作区默认继承全局设置。新建固定地址时可带入当前选择，已有地址独立管理。</template>
          <template v-else>全局启用后，各工作区默认继承。单独连接全局入口不开放工作区工具，第三方 MCP 仍按自身权限运行。</template>
        </p>
      </div>
      <div class="dp-library-hero-actions">
        <button
          v-if="snapshot.gateway === null"
          type="button"
          class="dp-library-btn dp-library-btn--primary"
          :disabled="busy"
          @click="emitSafe({ action: 'create' })"
        >
          <FolderPlus class="dp-library-icon" aria-hidden="true" />
          <span>{{ native ? '用全局扩展创建固定地址' : '创建全局入口' }}</span>
        </button>
        <button
          v-else
          type="button"
          class="dp-library-btn dp-library-btn--primary"
          :disabled="busy"
          @click="emitSafe({ action: 'open', id: snapshot.gateway })"
        >
          <span>打开管理</span>
          <ArrowUpRight class="dp-library-icon" aria-hidden="true" />
        </button>
      </div>
    </header>

    <!-- Workspace Embedded Header -->
    <header v-else class="dp-library-ws-head">
      <div class="dp-library-hero-text">
        <div class="dp-library-title-row">
          <h3 class="dp-library-ws-title">当前工作区的扩展</h3>
          <span v-if="busy" class="dp-library-busy-pill" role="status" aria-live="polite">
            <LoaderCircle class="dp-library-icon dp-library-spin" aria-hidden="true" />
            <span>同步中…</span>
          </span>
        </div>
        <p class="dp-library-ws-hint">
          默认继承全局设置。第三方 MCP 使用自身权限，不受上方审核模式限制。
        </p>
      </div>
    </header>

    <!-- Dangerous Change Confirmation Banner -->
    <div
      v-if="pendingConfirm"
      ref="confirmBox"
      class="dp-library-confirm"
      role="alertdialog"
      aria-modal="false"
      :aria-label="pendingConfirm.title"
    >
      <AlertTriangle class="dp-library-confirm-icon" aria-hidden="true" />
      <div class="dp-library-confirm-body">
        <strong class="dp-library-confirm-title">{{ pendingConfirm.title }}</strong>
        <p class="dp-library-confirm-detail">{{ pendingConfirm.detail }}</p>
      </div>
      <div class="dp-library-confirm-actions">
        <button
          ref="confirmCancelButton"
          type="button"
          class="dp-library-btn dp-library-btn--ghost"
          :disabled="busy"
          @click="cancelPending"
        >
          取消
        </button>
        <button
          type="button"
          class="dp-library-btn dp-library-btn--danger"
          :disabled="busy"
          @click="confirmPending"
        >
          {{ pendingConfirm.confirmLabel }}
        </button>
      </div>
    </div>

    <!-- Search Bar -->
    <div class="dp-library-toolbar">
      <div class="dp-library-search">
        <Search class="dp-library-search-icon" aria-hidden="true" />
        <label :for="searchId" class="dp-library-sr-only">
          {{ isSkillsOnly ? '搜索 Skill' : '搜索 MCP 服务或 Skill' }}
        </label>
        <input
          :id="searchId"
          ref="searchInput"
          v-model="query"
          type="search"
          autocomplete="off"
          spellcheck="false"
          :placeholder="isSkillsOnly ? '搜索 Skill 名称或说明…' : '搜索 MCP 服务或 Skill…'"
          class="dp-library-search-input"
          @keydown="handleSearchKeydown"
        />
        <button
          v-if="query.length > 0"
          type="button"
          aria-label="清空搜索"
          class="dp-library-search-clear"
          @click="clearSearch"
        >
          <X class="dp-library-icon" aria-hidden="true" />
        </button>
      </div>
    </div>

    <!-- MCP Services Group -->
    <section
      v-if="!isSkillsOnly"
      class="dp-library-group"
      :aria-label="isWorkspaceMode ? '工作区 MCP 服务覆盖' : '全局 MCP 服务'"
    >
      <div class="dp-library-group-head">
        <Server class="dp-library-icon" aria-hidden="true" />
        <h4 class="dp-library-group-title">MCP 服务</h4>
        <span class="dp-library-count">{{ filteredServices.length }}</span>
      </div>

      <p v-if="!filteredServices.length" class="dp-library-empty" role="status">
        {{ trimmedQuery ? '没有匹配的 MCP 服务' : '暂无全局 MCP 服务' }}
      </p>

      <ul v-else class="dp-library-list">
        <li v-for="svc in filteredServices" :key="svc.id" class="dp-library-item">
          <div class="dp-library-item-info">
            <div class="dp-library-item-title-row">
              <strong class="dp-library-item-title">{{ svc.title }}</strong>
              <span
                class="dp-library-badge"
                :class="
                  getEffectiveEnabled(mcpKey(svc.id), svc.enabled)
                    ? 'dp-library-badge--on'
                    : 'dp-library-badge--off'
                "
              >
                {{ getEffectiveEnabled(mcpKey(svc.id), svc.enabled) ? '已启用' : '已关闭' }}
              </span>
            </div>
            <p class="dp-library-item-meta">
              <code class="dp-library-code" dir="ltr">{{ svc.id }}</code>
              <span>· {{ svc.running ? '运行中' : '未运行' }} · {{ svc.count }} 项工具</span>
              <span v-if="isWorkspaceMode" class="dp-library-override-note">
                · {{ getWorkspaceModeNote(mcpKey(svc.id), svc.enabled) }}
              </span>
            </p>
          </div>

          <div class="dp-library-item-controls">
            <template v-if="!isWorkspaceMode">
              <button
                type="button"
                class="dp-library-btn dp-library-btn--sm"
                :class="svc.enabled ? 'dp-library-btn--active' : ''"
                :aria-pressed="svc.enabled"
                :disabled="busy || svc.enabled"
                @click="requestSet(mcpKey(svc.id), svc.title, 'on', svc.enabled)"
              >
                启用
              </button>
              <button
                type="button"
                class="dp-library-btn dp-library-btn--sm"
                :class="!svc.enabled ? 'dp-library-btn--active' : ''"
                :aria-pressed="!svc.enabled"
                :disabled="busy || !svc.enabled"
                @click="requestSet(mcpKey(svc.id), svc.title, 'off', svc.enabled)"
              >
                关闭
              </button>
            </template>
            <div v-else class="dp-library-segmented" role="group" :aria-label="`${svc.title} 工作区覆盖`">
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(mcpKey(svc.id)) === 'inherit' }"
                :aria-pressed="getOverrideMode(mcpKey(svc.id)) === 'inherit'"
                :disabled="busy || getOverrideMode(mcpKey(svc.id)) === 'inherit'"
                @click="requestSet(mcpKey(svc.id), svc.title, 'inherit', svc.enabled)"
              >
                继承
              </button>
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(mcpKey(svc.id)) === 'on' }"
                :aria-pressed="getOverrideMode(mcpKey(svc.id)) === 'on'"
                :disabled="busy || getOverrideMode(mcpKey(svc.id)) === 'on'"
                @click="requestSet(mcpKey(svc.id), svc.title, 'on', svc.enabled)"
              >
                启用
              </button>
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(mcpKey(svc.id)) === 'off' }"
                :aria-pressed="getOverrideMode(mcpKey(svc.id)) === 'off'"
                :disabled="busy || getOverrideMode(mcpKey(svc.id)) === 'off'"
                @click="requestSet(mcpKey(svc.id), svc.title, 'off', svc.enabled)"
              >
                关闭
              </button>
            </div>
          </div>
        </li>
      </ul>
    </section>

    <!-- Skills Group -->
    <section
      class="dp-library-group"
      :aria-label="isWorkspaceMode ? '工作区 Skill 覆盖' : '全局 Skill'"
    >
      <div class="dp-library-group-head">
        <Sparkles class="dp-library-icon" aria-hidden="true" />
        <h4 class="dp-library-group-title">Skill</h4>
        <span class="dp-library-count">{{ filteredSkills.length }}</span>
      </div>

      <p v-if="!filteredSkills.length" class="dp-library-empty" role="status">
        {{ trimmedQuery ? '没有匹配的 Skill' : '暂无已导入的 Skill' }}
      </p>

      <ul v-else class="dp-library-list">
        <li v-for="skill in filteredSkills" :key="skill.name" class="dp-library-item">
          <div class="dp-library-item-info">
            <div class="dp-library-item-title-row">
              <button v-if="native && !isWorkspaceMode" type="button" class="dp-library-manage" :disabled="busy"
                :aria-label="`管理 Skill 服务 ${skill.name}`" title="管理服务" @click="emit('manage', skill.name)">
                <code class="dp-library-code dp-library-code--strong" dir="ltr">{{ skill.name }}</code>
              </button>
              <code v-else class="dp-library-code dp-library-code--strong" dir="ltr">{{ skill.name }}</code>
              <span
                class="dp-library-badge"
                :class="
                  getEffectiveEnabled(skillKey(skill.name), skill.enabled)
                    ? 'dp-library-badge--on'
                    : 'dp-library-badge--off'
                "
              >
                {{ getEffectiveEnabled(skillKey(skill.name), skill.enabled) ? '已启用' : '已关闭' }}
              </span>
            </div>
            <p class="dp-library-item-desc">
              <strong v-if="skill.package">{{ skill.python ? '含 Python 脚本' : '本机包' }} · </strong>
              {{ skill.description }}
              <span v-if="isWorkspaceMode" class="dp-library-override-note">
                · {{ getWorkspaceModeNote(skillKey(skill.name), skill.enabled) }}
              </span>
            </p>
          </div>

          <div class="dp-library-item-controls">
            <template v-if="!isWorkspaceMode">
              <button
                type="button"
                class="dp-library-btn dp-library-btn--sm"
                :class="skill.enabled ? 'dp-library-btn--active' : ''"
                :aria-pressed="skill.enabled"
                :disabled="busy || skill.enabled"
                @click="requestSet(skillKey(skill.name), skill.name, 'on', skill.enabled)"
              >
                启用
              </button>
              <button
                type="button"
                class="dp-library-btn dp-library-btn--sm"
                :class="!skill.enabled ? 'dp-library-btn--active' : ''"
                :aria-pressed="!skill.enabled"
                :disabled="busy || !skill.enabled"
                @click="requestSet(skillKey(skill.name), skill.name, 'off', skill.enabled)"
              >
                关闭
              </button>
              <button
                type="button"
                class="dp-library-btn dp-library-btn--sm dp-library-btn--danger-ghost"
                :aria-label="`删除 Skill ${skill.name}`"
                :title="`删除 Skill ${skill.name}`"
                :disabled="busy"
                @click="requestRemoveSkill(skill.name, skill.enabled)"
              >
                <Trash2 class="dp-library-icon" aria-hidden="true" />
                <span>删除</span>
              </button>
            </template>
            <div v-else class="dp-library-segmented" role="group" :aria-label="`${skill.name} 工作区覆盖`">
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(skillKey(skill.name)) === 'inherit' }"
                :aria-pressed="getOverrideMode(skillKey(skill.name)) === 'inherit'"
                :disabled="busy || getOverrideMode(skillKey(skill.name)) === 'inherit'"
                @click="requestSet(skillKey(skill.name), skill.name, 'inherit', skill.enabled)"
              >
                继承
              </button>
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(skillKey(skill.name)) === 'on' }"
                :aria-pressed="getOverrideMode(skillKey(skill.name)) === 'on'"
                :disabled="busy || getOverrideMode(skillKey(skill.name)) === 'on'"
                @click="requestSet(skillKey(skill.name), skill.name, 'on', skill.enabled)"
              >
                启用
              </button>
              <button
                type="button"
                class="dp-library-seg-btn"
                :class="{ 'dp-library-seg-btn--active': getOverrideMode(skillKey(skill.name)) === 'off' }"
                :aria-pressed="getOverrideMode(skillKey(skill.name)) === 'off'"
                :disabled="busy || getOverrideMode(skillKey(skill.name)) === 'off'"
                @click="requestSet(skillKey(skill.name), skill.name, 'off', skill.enabled)"
              >
                关闭
              </button>
            </div>
          </div>
        </li>
      </ul>
    </section>

    <!-- Skill Import Panel (Global Mode Only) -->
    <section v-if="!isWorkspaceMode" class="dp-library-import" aria-label="导入 Skill">
      <div class="dp-library-import-head">
        <div class="dp-library-import-copy">
          <h4 class="dp-library-group-title">导入 Skill</h4>
          <p v-if="demo" class="dp-library-import-note">请粘贴示例文本。演示只保留名称和说明，刷新后重置。</p>
          <p v-else class="dp-library-import-note">
            选择或粘贴 <code class="dp-library-code" dir="ltr">SKILL.md</code>（最大 48 KiB）。仅解析并加密保存指令说明，不会执行任何脚本。
          </p>
        </div>
        <button
          v-if="!demo"
          type="button"
          class="dp-library-btn dp-library-btn--ghost"
          :disabled="busy"
          @click="openFilePicker"
        >
          <Upload class="dp-library-icon" aria-hidden="true" />
          <span>选择 SKILL.md</span>
        </button>
        <input
          v-if="!demo"
          ref="fileInput"
          type="file"
          tabindex="-1"
          aria-hidden="true"
          accept=".md,.markdown,text/markdown,text/plain"
          class="dp-library-sr-only"
          :disabled="busy"
          @change="handleFileSelect"
        />
      </div>

      <label :for="importId" class="dp-library-sr-only">SKILL.md 内容</label>
      <textarea
        :id="importId"
        v-model="importText"
        rows="4"
        spellcheck="false"
        placeholder="---&#10;name: my-skill&#10;description: 一句话说明&#10;---&#10;指令正文…"
        class="dp-library-textarea"
        :disabled="busy"
      />

      <div class="dp-library-import-foot">
        <span class="dp-library-byte-count" :class="{ 'dp-library-byte-count--error': importOverLimit }">
          {{ (importBytes / 1024).toFixed(1) }} / 48.0 KiB
        </span>
        <span v-if="importError" class="dp-library-error" role="alert">{{ importError }}</span>
        <button
          type="button"
          class="dp-library-btn dp-library-btn--primary"
          :disabled="busy || !importText.trim() || importOverLimit"
          @click="submitImport"
        >
          导入 Skill
        </button>
      </div>
    </section>
  </section>
</template>
