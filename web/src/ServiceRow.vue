<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronDown, ChevronRight, CircleCheck, FolderOpen, GraduationCap, Server, Trash2 } from '@lucide/vue'
import type { Overview } from './model'
import type { Host } from './main'
import IssueList from './IssueList.vue'
import WorkspaceDetail from './WorkspaceDetail.vue'
import PermissionsEditor from './console/PermissionsEditor.vue'
import ToolHistory from './console/ToolHistory.vue'
import FixedConnection from './console/FixedConnection.vue'

const props = defineProps<{
  service: Overview['rows'][number]
  host: Host
  controls: string[]
  busy: boolean
  expanded: boolean
  queue: boolean
}>()
defineEmits<{ toggle: [] }>()

const lifecycleOptions = [
  { key: 'start', label: '启动服务' },
  { key: 'restart', label: '重启' },
  { key: 'stop', label: '停止' },
] as const

const detailOptions = [
  { key: 'probe', label: '测试连接' },
  { key: 'publish', label: '开启公网访问' },
  { key: 'issue', label: '生成连接地址' },
  { key: 'disconnect', label: '关闭公网访问' },
] as const

const lifecycleButtons = computed(() =>
  lifecycleOptions.filter((item) => props.controls.includes(item.key)),
)
const detailButtons = computed(() =>
  detailOptions.filter((item) => props.controls.includes(item.key)),
)
const hasPermissionsEditor = computed(() => Boolean(props.service.permissions && props.host.setTools))
const editing = ref(false)
const fixedSummary = computed(() => {
  const fixed = props.service.fixed
  if (!fixed?.saved) return ''
  switch (fixed.phase) {
    case 'active':
      return '固定连接'
    case 'waiting':
      return props.controls.includes('fixed-approve') ? '固定 · 待批准' : '固定 · 待接入'
    case 'offline':
      return '固定 · 待恢复'
    case 'paused':
      return '固定 · 已暂停'
    case 'changed':
      return '固定 · 需复核'
    case 'error':
      return '固定 · 需重置'
    default:
      return '固定连接'
  }
})
const expiry = computed(() => {
  if (props.service.expires == null) {
    if (props.service.authorized && props.service.linkTools) {
      return props.service.fixedLink ? '长期有效（按策略恢复）' : '直到服务停止'
    }
    return ''
  }
  return new Date(props.service.expires * 1000).toLocaleString('zh-CN', { hour12: false }) + ' 到期'
})
</script>

<template>
  <article :data-sid="service.id">
    <div class="dp-svc-head" :class="{ 'dp-svc-head--open': expanded, 'dp-svc-head--quick': lifecycleButtons.length > 0 }">
      <button
        type="button"
        class="grid row"
        :aria-expanded="expanded"
        :aria-label="service.folder ? `${expanded ? '收起工作区详情' : '展开工作区详情'}：${service.title}` : undefined"
        @click="$emit('toggle')"
      >
        <span class="name">
          <span class="tile" :class="{ folder: service.folder, school: service.school }">
            <component :is="service.folder ? FolderOpen : service.school ? GraduationCap : Server" />
          </span>
          <span class="meta">
            <span class="dp-fixed-title-line">
              <strong>{{ service.title }}</strong>
              <span
                v-if="fixedSummary"
                class="dp-fixed-pill"
                :class="`dp-fixed-pill--${service.fixed!.phase}`"
              >
                {{ fixedSummary }}
              </span>
            </span>
            <small>{{ service.folder ? `工作区 · ${service.review}` : service.id }}</small>
          </span>
        </span>
        <span class="status" :class="service.state">{{ service.status }}</span>
        <span class="amount">
          <template v-if="service.state === 'running'">{{ service.tools.length }} <span>/ {{ service.total }}</span></template>
          <template v-else>—</template>
        </span>
        <span class="remote" :class="{ allowed: service.authorized }">
          <CircleCheck v-if="service.authorized" />{{ service.remote }}
        </span>
        <span class="end">
          <span v-if="service.action" class="attention">
            {{ queue || service.issues.length > 1 ? `${service.issues.length} 项待处理` : service.action }}
          </span>
          <span v-else-if="service.folder" class="overview-entry">{{ expanded ? '收起详情' : '展开详情' }}</span>
          <ChevronDown v-if="expanded" /><ChevronRight v-else />
        </span>
      </button>

      <div
        v-if="lifecycleButtons.length"
        class="dp-svc-quick"
        role="group"
        :aria-label="`${service.title} 启停控制`"
      >
        <button
          v-for="item in lifecycleButtons"
          :key="item.key"
          type="button"
          class="action dp-svc-quick-btn"
          :class="`dp-svc-quick-btn--${item.key}`"
          :disabled="busy"
          @click="host.perform?.(item.key, service.id)"
        >
          {{ item.label }}
        </button>
      </div>
    </div>

    <ToolHistory
      v-if="service.calls?.count && host.listCalls"
      :id="service.id"
      :snapshot="service.calls"
      :host="host"
      :busy="busy"
    />

    <div v-if="expanded" class="detail">
      <div v-if="hasPermissionsEditor || detailButtons.length || controls.includes('remove')" class="actions">
        <button
          v-if="hasPermissionsEditor"
          type="button"
          class="action"
          :disabled="busy"
          :aria-expanded="editing"
          @click="editing = !editing"
        >
          {{ editing ? '收起工具权限' : '工具权限' }}
        </button>
        <button
          v-for="item in detailButtons"
          :key="item.key"
          type="button"
          class="action"
          :disabled="busy"
          @click="host.perform?.(item.key, service.id)"
        >
          {{ item.label }}
        </button>
        <button
          v-if="controls.includes('remove')"
          type="button"
          class="action dp-svc-remove"
          :disabled="busy"
          @click="host.perform?.('remove', service.id)"
        >
          <Trash2 aria-hidden="true" />{{ service.folder ? '删除工作区' : service.aggregate ? '移除全局入口' : '删除服务' }}
        </button>
      </div>

      <WorkspaceDetail
        v-if="service.workspace"
        :service="service"
        :host="host"
        :controls="controls"
        :busy="busy"
      >
        <template #sections>
          <FixedConnection
            v-if="service.fixed"
            :service-id="service.id"
            :fixed="service.fixed"
            :controls="controls"
            :host="host"
            :busy="busy"
            :folder="true"
          />
          <slot name="sections" />
        </template>
      </WorkspaceDetail>

      <template v-else>
        <FixedConnection
          v-if="service.fixed"
          :service-id="service.id"
          :fixed="service.fixed"
          :controls="controls"
          :host="host"
          :busy="busy"
          :aggregate="service.aggregate"
        />
        <div class="dp-svc-sections"><slot name="sections" /></div>
      </template>

      <PermissionsEditor
        v-if="editing && hasPermissionsEditor && service.permissions && host.setTools"
        :service-id="service.id"
        :title="service.title"
        :snapshot="service.permissions" :native="host.native"
        :running="service.state === 'running'"
        :busy="busy"
        @save="host.setTools"
      />
      <p v-else-if="service.state !== 'running'">服务未运行，暂时无法获取工具。</p>
      <details v-else class="dp-svc-fold toolset">
        <summary class="dp-svc-fold-summary">
          <span class="dp-svc-fold-title">本机已启用的工具</span>
          <span class="dp-svc-fold-count">{{ service.tools.length }} / {{ service.total }} 已启用</span>
          <ChevronDown class="dp-svc-fold-chevron" aria-hidden="true" />
        </summary>
        <div class="dp-svc-fold-body dp-svc-scroll">
          <p v-if="!service.tools.length" class="dp-svc-fold-empty">暂无已启用的工具</p>
          <div v-else class="dp-svc-code-list">
            <code v-for="name in service.tools" :key="name">{{ name }}</code>
          </div>
        </div>
      </details>

      <details v-if="service.linkTools || expiry" class="dp-svc-fold toolset">
        <summary class="dp-svc-fold-summary">
          <span class="dp-svc-fold-title">
            {{
              service.fixedLink
                ? (service.linkTools ? '固定连接的工具' : '固定连接')
                : (service.linkTools ? '临时连接的工具' : '临时连接')
            }}
          </span>
          <span class="dp-svc-fold-count">
            <template v-if="service.linkTools">{{ service.linkTools.length }} 项</template>
            <template v-if="service.linkTools && expiry"> · </template>
            <template v-if="expiry">{{ expiry }}</template>
          </span>
          <ChevronDown class="dp-svc-fold-chevron" aria-hidden="true" />
        </summary>
        <div class="dp-svc-fold-body dp-svc-scroll">
          <p v-if="!service.linkTools?.length" class="dp-svc-fold-empty">
            {{ service.fixedLink ? '当前固定连接未列出工具' : '当前临时连接未列出工具' }}
          </p>
          <div v-else class="dp-svc-code-list">
            <code v-for="name in service.linkTools" :key="name">{{ name }}</code>
          </div>
        </div>
      </details>

      <p v-if="service.calls?.count === 0 && host.listCalls">暂无工具调用。客户端实际调用后，记录会显示在这里。</p>
    </div>

    <IssueList
      v-if="(queue || expanded) && !(expanded && service.workspace)"
      :service="service"
      :host="host"
      :controls="controls"
      :busy="busy"
    />
  </article>
</template>
