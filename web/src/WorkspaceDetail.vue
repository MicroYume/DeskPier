<script setup lang="ts">
import { computed, useId } from 'vue'
import { ChevronDown } from '@lucide/vue'
import type { Overview } from './model'
import type { Host } from './main'

type Row = Overview['rows'][number]
type Mode = NonNullable<Row['workspace']>['modes'][number]
type Kind = Row['issues'][number]['kind']

const props = defineProps<{ service: Row; host: Host; controls: string[]; busy: boolean }>()

const instanceId = useId()
const reviewId = `${instanceId}-review`
const pendingId = `${instanceId}-pending`
const historyId = `${instanceId}-history`

const workspace = computed(() => props.service.workspace)
const modeLabels: Record<Mode, string> = { ask: '要求审核', auto: '自动审核', full: '完整访问' }
const modeHints: Record<Mode, string> = {
  ask: '文件修改、测试和命令均需在本机逐项确认。',
  auto: '仅自动通过受限的开发检查和精确查询，其他修改仍需确认。',
  full: '仅对当前授权生效。共享窗口后可按需截图，手动分享图片和应用草稿仍需确认。',
}
const issueLabels: Record<Kind, string> = {
  recovery: '查看恢复',
  approval: '查看申请',
  draft: '预览草稿',
  connect: '核对授权',
  expired: '重新连接',
  verification: '检查连接',
  service: '检查服务',
}
const toolLabels: Record<string, string> = {
  write_file: '写入文件',
  create_directory: '新建目录',
  draft_batch: '批量草稿',
  run_skill_script: '运行 Skill 脚本',
  write_text: '写入文件',
  edit_text: '替换文本',
  trash_file: '删除文件',
  copy_file: '复制文件',
  move_file: '移动文件',
  make_directory: '新建目录',
  request_tests: '运行 Python 测试',
  find_files: '查找文件',
  read_log: '读取日志',
  task_checkpoint: '记录任务进度',
  request_test_job: '运行后台测试',
  request_image: '分享图片',
  request_screenshot: '截取一帧',
  vision_probe: '图传盲测',
  request_shell: '运行终端命令',
  request_tool_check: '检查开发工具',
}

function can(action: string): boolean {
  return typeof props.host.perform === 'function' && props.controls.includes(action)
}

function perform(action: string): void {
  if (props.busy || !can(action)) return
  void props.host.perform?.(action, props.service.id)
}

const modeActions = computed(
  () => workspace.value?.modes.filter((mode) => can(`workspace-mode:${mode}`)) ?? [],
)
const enabledWrites = computed(
  () => workspace.value?.writeTools.filter((tool) => tool.enabled).length ?? 0,
)
const enabledCapabilities = computed(
  () => workspace.value?.capabilities.filter((tool) => tool.enabled).length ?? 0,
)
const modeHint = computed(() => {
  const mode = workspace.value?.mode
  return mode ? modeHints[mode] : '当前快照未提供审核方式。'
})
const recoveryText = computed(() => {
  const recovery = workspace.value?.recovery
  if (!recovery) return '未提供'
  if (recovery.status === 'unreadable') return '记录不可读'
  if (recovery.status === 'none') return '无待恢复'
  return recovery.count == null ? '有待恢复修改' : `${recovery.count} 项待恢复`
})
</script>

<template>
  <section v-if="workspace" class="workspace-detail" aria-label="工作区安全详情">
    <!-- Review Mode First on Expand -->
    <section id="ws-profiles" class="workspace-block dp-svc-review-first" :aria-labelledby="reviewId">
      <div class="workspace-heading">
        <h3 :id="reviewId">审核模式</h3>
        <span v-if="workspace.fullAccess === 'local'">本机专用密钥完整访问中</span>
        <span v-else-if="workspace.fullAccess === 'link'">当前 Gemini 连接完整访问中</span>
      </div>
      <div v-if="modeActions.length" class="workspace-modes" role="group" aria-label="切换审核方式">
        <button
          v-for="mode in modeActions"
          :key="mode" :aria-label="modeLabels[mode]" :data-mode="mode"
          type="button"
          class="mode-button"
          :class="{ selected: workspace.mode === mode, 'full-entry': mode === 'full' }"
          :aria-pressed="workspace.mode === mode"
          :disabled="busy || service.state !== 'running' || workspace.mode === mode"
          @click="perform(`workspace-mode:${mode}`)"
        >
          {{ modeLabels[mode] }}<small v-if="workspace.mode === mode">当前</small><small v-else-if="mode === 'full'">需风险确认</small>
        </button>
      </div>
      <p v-if="host.native" class="workspace-hint">此处控制本机连接，公网审核模式在固定地址中单独设置。完整访问可免审执行已启用的写入和终端工具，重启后需重新确认。</p>
      <p v-else class="workspace-hint">{{ modeHint }}</p>
      <p v-if="workspace.fullAccess === 'link' && workspace.writeTools.some(t => t.enabled)" class="workspace-hint">当前连接可直接执行已开放的文件修改。内存草稿仍要手动应用。</p>
      <p v-else-if="!host.native && workspace.modes.includes('full') && workspace.mode !== 'full'" class="workspace-hint">
        {{ service.remote === '已配对' ? '当前 OAuth 配对不支持完整访问。' : service.remote === '等待 Gemini' ? '等待 Gemini 读取工具清单。' : '完整访问需要在本机确认连接和风险。' }}
      </p>
      <p v-if="workspace.fullAccess === 'local'" class="workspace-hint">
        切换 Gemini 审核方式会撤销本机完整访问。
      </p>
    </section>

    <!-- Injected Sections Slot (after review mode, before tool groups) -->
    <div class="dp-svc-sections"><slot name="sections" /></div>

    <!-- Collapsible Write Tools -->
    <section id="write-tools" v-if="workspace.writeTools.length" class="workspace-block dp-svc-ws-fold-block">
      <details class="dp-svc-fold dp-svc-fold--plain">
        <summary class="dp-svc-fold-summary">
          <span class="dp-svc-fold-title">写入工具</span>
          <span class="dp-svc-fold-count">{{ enabledWrites }} / {{ workspace.writeTools.length }} 已启用</span>
          <ChevronDown class="dp-svc-fold-chevron" aria-hidden="true" />
        </summary>
        <div class="workspace-tools dp-svc-fold-body dp-svc-scroll">
          <div v-for="tool in workspace.writeTools" :key="tool.name" class="workspace-tool">
            <div>
              <strong>{{ toolLabels[tool.name] ?? tool.name }}</strong>
              <code>{{ tool.name }}</code>
            </div>
            <button
              v-if="can(`workspace-tool:${tool.name}`)"
              type="button"
              class="tool-toggle"
              :aria-pressed="tool.enabled"
              :aria-label="`${tool.enabled ? '停用' : '启用'} ${toolLabels[tool.name] ?? tool.name}`"
              :disabled="busy || service.state !== 'running'"
              @click="perform(`workspace-tool:${tool.name}`)"
            >
              {{ tool.enabled ? '已启用 · 停用' : '未启用 · 启用' }}
            </button>
            <span v-else class="tool-state">{{ tool.enabled ? '已启用' : '未启用' }}</span>
          </div>
        </div>
      </details>
    </section>

    <!-- Collapsible Background & Approval Capabilities -->
    <section id="agent-tools" v-if="workspace.capabilities.length" class="workspace-block dp-svc-ws-fold-block">
      <details class="dp-svc-fold dp-svc-fold--plain">
        <summary class="dp-svc-fold-summary">
          <span class="dp-svc-fold-title">后台与审批能力</span>
          <span class="dp-svc-fold-count">{{ enabledCapabilities }} / {{ workspace.capabilities.length }} 已启用</span>
          <ChevronDown class="dp-svc-fold-chevron" aria-hidden="true" />
        </summary>
        <div class="workspace-tools dp-svc-fold-body dp-svc-scroll">
          <div v-for="tool in workspace.capabilities" :key="tool.name" class="workspace-tool">
            <div>
              <strong>{{ toolLabels[tool.name] ?? tool.name }}</strong>
              <code>{{ tool.name }}</code>
            </div>
            <button
              v-if="can(`workspace-tool:${tool.name}`)"
              type="button"
              class="tool-toggle"
              :aria-pressed="tool.enabled"
              :aria-label="`${tool.enabled ? '停用' : '启用'} ${toolLabels[tool.name] ?? tool.name}`"
              :disabled="busy || service.state !== 'running'"
              @click="perform(`workspace-tool:${tool.name}`)"
            >
              {{ tool.enabled ? '已启用 · 停用' : '未启用 · 启用' }}
            </button>
            <span v-else class="tool-state">{{ tool.enabled ? '已启用' : '未启用' }}</span>
          </div>
        </div>
      </details>
    </section>

    <!-- Compact Status Summary -->
    <div class="workspace-block dp-svc-summary-block">
      <dl class="workspace-summary">
        <div><dt>审核方式</dt><dd>{{ workspace.mode ? modeLabels[workspace.mode] : '未提供' }}</dd></div>
        <div><dt>有效待审批</dt><dd>{{ workspace.pending.total }} 条</dd></div>
        <div><dt>文件历史</dt><dd>{{ workspace.history == null ? '未提供' : `${workspace.history} 条` }}</dd></div>
        <div><dt>恢复状态</dt><dd :class="{ warning: workspace.recovery?.status !== 'none' && workspace.recovery }">{{ recoveryText }}</dd></div>
      </dl>
    </div>

    <!-- Pending Summary -->
    <section class="workspace-block" :aria-labelledby="pendingId">
      <div class="workspace-heading">
        <h3 :id="pendingId">待办摘要</h3>
        <span>本机 {{ workspace.pending.local }} · 公网 {{ workspace.pending.remote }}</span>
      </div>
      <p class="workspace-hint">
        {{ workspace.pending.total ? `${workspace.pending.total} 条有效申请待处理` : '没有有效待审批申请' }}<template v-if="workspace.draftFiles">；{{ workspace.draftFiles }} 个文件有待预览草稿</template>
      </p>
      <ul v-if="service.issues.length" class="workspace-issues issues">
        <li v-for="issue in service.issues" :key="issue.kind" class="workspace-issue">
          <div>
            <strong>{{ issue.title }}</strong>
            <p>{{ issue.hint }}</p>
          </div>
          <button
            v-if="can(issue.kind)"
            type="button"
            class="action"
            :disabled="busy"
            @click="perform(issue.kind)"
          >
            {{ issueLabels[issue.kind] }}
          </button>
        </li>
      </ul>
    </section>

    <!-- History & Recovery -->
    <section
      v-if="workspace.history != null || workspace.commands != null || workspace.recovery"
      class="workspace-block"
      :aria-labelledby="historyId"
    >
      <div class="workspace-heading"><h3 :id="historyId">历史与恢复</h3></div>
      <div class="workspace-history">
        <span v-if="workspace.history != null">文件历史 <strong>{{ workspace.history }}</strong> 条</span>
        <span v-if="workspace.commands != null">本机指令记录 <strong>{{ workspace.commands }}</strong> 条</span>
      </div>
      <p v-if="workspace.recovery?.status === 'unreadable'" class="workspace-warning">
        恢复记录不可读。请先处理恢复异常，再继续修改。
      </p>
      <p v-else-if="workspace.recovery?.status === 'active'" class="workspace-warning">
        {{ recoveryText }}。完成恢复前请避免继续修改。
      </p>
      <p v-else-if="workspace.recovery" class="workspace-hint">当前没有待恢复修改。</p>
    </section>
  </section>
</template>
