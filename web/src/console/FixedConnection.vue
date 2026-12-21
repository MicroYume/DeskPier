<script setup lang="ts">
import { computed, useId } from 'vue'
import { Link2 } from '@lucide/vue'
import type { FixedPhase, FixedPolicy, FixedProjection } from '../model'
import type { Host } from '../main'

type FixedActionKey =
  | 'fixed-create'
  | 'fixed-resume'
  | 'fixed-approve'
  | 'fixed-pause'
  | 'fixed-settings'
  | 'fixed-copy'
  | 'fixed-switch'
  | 'fixed-reset'
  | 'fixed-forget'

interface ActionDef {
  key: FixedActionKey
  label: string
  tone?: 'primary' | 'danger'
}

const props = defineProps<{
  serviceId: string
  fixed: FixedProjection
  controls: string[]
  host: Host
  busy: boolean
  folder?: boolean
  aggregate?: boolean
}>()

const headingId = `${useId()}-fixed`

const actionLabels: Record<FixedActionKey, string> = {
  'fixed-create': '创建固定连接',
  'fixed-resume': '恢复连接',
  'fixed-approve': '允许本次访问',
  'fixed-pause': '暂停连接',
  'fixed-settings': '恢复设置',
  'fixed-copy': '复制固定地址',
  'fixed-switch': '切换工作区',
  'fixed-reset': '重置地址',
  'fixed-forget': '删除固定连接',
}

const policyLabels: Record<FixedPolicy, string> = {
  manual: '手动恢复',
  forward: '启动恢复转发、要本机批准',
  auto: '启动恢复转发和常规权限',
}

const phaseLabels: Record<FixedPhase, string> = {
  none: '未创建',
  paused: '已暂停',
  offline: '待恢复',
  waiting: '等待本机批准',
  active: '已生效',
  changed: '配置有变需复核',
  error: '需重置',
}

const phaseHints: Record<FixedPhase, string> = {
  none: '生成长期复用的固定入口，重启按策略恢复，均不恢复完整访问或窗口共享。',
  paused: '已暂停外部访问，保留原固定地址；需要时可随时恢复。',
  offline: '固定连接已保存但尚未恢复，可沿用原固定地址直接恢复。',
  waiting: '原固定地址正在等待本机批准；核对后允许本次访问即可，无需重建临时地址。',
  active: '固定地址已生效。下次启动后可沿用同一地址。',
  changed: '服务工具或配置已变化，请复核后恢复连接或重新允许访问。',
  error: '固定连接状态异常，请重置地址或删除后重新创建。',
}

function can(key: FixedActionKey): boolean {
  return typeof props.host.perform === 'function' && props.controls.includes(key)
}

function trigger(key: FixedActionKey): void {
  if (props.busy || !can(key)) return
  void props.host.perform?.(key, props.serviceId)
}

function buildList(order: readonly FixedActionKey[], primaryKey?: FixedActionKey): ActionDef[] {
  const result: ActionDef[] = []
  for (const key of order) {
    if (!can(key)) continue
    result.push({
      key,
      label: actionLabels[key],
      tone: key === primaryKey ? 'primary' : key === 'fixed-forget' ? 'danger' : undefined,
    })
  }
  return result
}

const primaryActions = computed<ActionDef[]>(() => {
  if (!props.fixed.saved) {
    return buildList(
      ['fixed-create', 'fixed-switch', 'fixed-resume', 'fixed-approve', 'fixed-settings'],
    )
  }
  switch (props.fixed.phase) {
    case 'waiting':
      return buildList(
        ['fixed-approve', 'fixed-copy', 'fixed-switch', 'fixed-pause', 'fixed-resume', 'fixed-settings', 'fixed-create'],
        'fixed-approve',
      )
    case 'offline':
    case 'paused':
    case 'changed':
      return buildList(
        ['fixed-resume', 'fixed-approve', 'fixed-copy', 'fixed-switch', 'fixed-settings', 'fixed-pause', 'fixed-create'],
        'fixed-resume',
      )
    case 'active':
      return buildList(
        ['fixed-copy', 'fixed-switch', 'fixed-pause', 'fixed-settings', 'fixed-approve', 'fixed-resume', 'fixed-create'],
        'fixed-copy',
      )
    case 'error':
      return buildList(
        ['fixed-reset', 'fixed-forget', 'fixed-resume', 'fixed-settings', 'fixed-create', 'fixed-switch'],
        'fixed-reset',
      )
    default:
      return buildList(
        ['fixed-create', 'fixed-resume', 'fixed-approve', 'fixed-copy', 'fixed-switch', 'fixed-pause', 'fixed-settings'],
      )
  }
})

const maintenanceActions = computed<ActionDef[]>(() => {
  if (!props.fixed.saved || props.fixed.phase === 'error') return []
  return buildList(['fixed-reset', 'fixed-forget'])
})

const firstContact = computed(() => props.fixed.phase === 'waiting' && !can('fixed-approve'))
const uncreatedSummary = computed(() =>
  props.host.native ? '固定地址可跨重启复用。可在地址编辑器中选择工作区、MCP 服务和 Skill。'
    : !can('fixed-create')
    ? '请先启动服务、启用需要的工具并检测 Tailscale。如果已开通其他公网连接，请先关闭该服务的公网访问。'
    : props.folder && props.controls.includes('disconnect')
    ? '可直接切换到固定连接。首次需在 Gemini 换一次地址，原临时地址会失效。'
    : props.folder
    ? '固定地址可跨重启复用，也可切换工作区。需要免批运行命令时，点上方「完整访问」。'
    : '固定地址可跨重启复用，启动时按所选策略恢复。',
)
</script>

<template>
  <section
    class="dp-fixed-card"
    :class="{
      'dp-fixed-card--saved': fixed.saved,
      [`dp-fixed-card--${fixed.phase}`]: fixed.saved,
    }"
    :aria-labelledby="headingId"
    :aria-busy="busy || undefined"
  >
    <!-- Lightweight uncreated bar -->
    <template v-if="!fixed.saved">
      <div class="dp-fixed-empty-row">
        <div class="dp-fixed-empty-copy">
          <div class="dp-fixed-head-line">
            <Link2 class="dp-fixed-icon" aria-hidden="true" />
            <h3 :id="headingId" class="dp-fixed-title">固定连接</h3>
            <span class="dp-fixed-tag dp-fixed-tag--none">未创建</span>
          </div>
          <p class="dp-fixed-hint">{{ uncreatedSummary }}</p>
        </div>
        <div v-if="primaryActions.length" class="dp-fixed-actions" role="group" aria-label="固定连接操作">
          <button
            v-for="item in primaryActions"
            :key="item.key"
            type="button"
            class="dp-fixed-btn"
            :class="{ 'dp-fixed-btn--danger': item.tone === 'danger' }"
            :disabled="busy"
            @click="trigger(item.key)"
          >
            {{ host.native && item.key === 'fixed-copy' ? '复制公网 HTTPS' : item.label }}
          </button>
        </div>
      </div>
    </template>

    <!-- Saved fixed connection card -->
    <template v-else>
      <div class="dp-fixed-top">
        <div class="dp-fixed-head-line">
          <Link2 class="dp-fixed-icon" aria-hidden="true" />
          <h3 :id="headingId" class="dp-fixed-title">固定连接</h3>
          <span class="dp-fixed-tag" :class="`dp-fixed-tag--${fixed.phase}`">
            {{ firstContact ? '等待 Gemini 读取清单' : phaseLabels[fixed.phase] }}
          </span>
        </div>
        <span class="dp-fixed-policy">策略：{{ host.native && fixed.policy === 'auto' ? '自动恢复地址与常规权限' : policyLabels[fixed.policy] }}</span>
      </div>

      <p class="dp-fixed-hint">
        {{ firstContact ? '把固定地址填入 Gemini 的 MCP 服务器网址并保存应用。读取清单后，这里会显示「允许本次访问」。' : phaseHints[fixed.phase] }}
        <template v-if="host.native && folder">公网审核方式在固定地址中单独设置。</template>
        <template v-else-if="folder && fixed.phase !== 'error' && controls.includes('workspace-mode:full')">完整访问仅限当前连接，重启后点上方「完整访问」重新确认。</template>
      </p>

      <div v-if="primaryActions.length || maintenanceActions.length" class="dp-fixed-controls">
        <div v-if="primaryActions.length" class="dp-fixed-actions" role="group" aria-label="固定连接常用操作">
          <button
            v-for="item in primaryActions"
            :key="item.key"
            type="button"
            class="dp-fixed-btn"
            :class="{
              'dp-fixed-btn--primary': item.tone === 'primary',
              'dp-fixed-btn--danger': item.tone === 'danger',
            }"
            :disabled="busy"
            @click="trigger(item.key)"
          >
            {{ host.native && item.key === 'fixed-copy' ? '复制公网 HTTPS' : item.label }}
          </button>
        </div>

        <div v-if="maintenanceActions.length" class="dp-fixed-manage" role="group" aria-label="固定连接维护操作">
          <button
            v-for="item in maintenanceActions"
            :key="item.key"
            type="button"
            class="dp-fixed-btn dp-fixed-btn--subtle"
            :class="{ 'dp-fixed-btn--danger': item.tone === 'danger' }"
            :disabled="busy"
            @click="trigger(item.key)"
          >
            {{ host.native && item.key === 'fixed-copy' ? '复制公网 HTTPS' : item.label }}
          </button>
        </div>
      </div>
    </template>
  </section>
</template>
