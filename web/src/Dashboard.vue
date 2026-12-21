<script setup lang="ts">
import { computed, ref, watch, h, nextTick } from 'vue'
import { Power, LibraryBig, CircleHelp, Boxes, ChevronRight, FileClock, FolderClosed, History, LayoutDashboard,
  Link2, Settings, Monitor, RefreshCw, Search, Sparkles, Unplug, X } from '@lucide/vue'
import LocalSkills from './console/LocalSkills.vue'
import Library, { type LibraryChange } from './console/Library.vue'
import Addresses from './console/Addresses.vue'
import AddService from './AddService.vue'
import ServiceRow from './ServiceRow.vue'
import ToolHistory from './console/ToolHistory.vue'
import RouteMap from './RouteMap.vue'
import type { Overview } from './model'
import type { Host } from './main'
const props = defineProps<{ data: Overview; host: Host; controls: string[]; busy: boolean }>()
const views = [
  { id: 'home', name: '连接总览', icon: LayoutDashboard },
  { id: 'folders', name: '本地工作区', icon: FolderClosed },
  { id: 'mcp', name: 'MCP 服务', icon: Boxes },
  { id: 'skills', name: 'Skill', icon: Sparkles },
  { id: 'addresses', name: '固定地址', icon: Link2 },
  { id: 'library', name: '全局扩展', icon: LibraryBig },
  { id: 'pending', name: '待处理', icon: FileClock },
  { id: 'events', name: '操作记录', icon: History },
  { id: 'settings', name: '连接设置', icon: Settings },
] as const
const page = ref<typeof views[number]['id']>('home')
const navigation = computed(() => views.filter(t =>
  (t.id !== 'settings' || props.host.native) &&
  ((t.id !== 'library' && t.id !== 'skills') || props.data.library) &&
  (t.id !== 'addresses' || (props.data.addresses && props.host.address))))
watch(navigation, items => { if (!items.some(t => t.id === page.value)) page.value = 'home' })
const tab = computed(() => views.find(t => t.id === page.value)!)
const query = ref('')
const expanded = ref<string>()
const find = (...texts: string[]) => texts.some(t => t.toLowerCase().includes(query.value.trim().toLowerCase()))
const rows = computed(() => props.data.rows.filter(s => {
  if (page.value === 'mcp' && s.skill) return false
  if (page.value === 'folders' && !s.folder || page.value === 'mcp' && s.folder || page.value === 'pending' && !s.action) return false
  return find(s.title, s.id, s.remote, s.review || '', ...s.tools, ...(s.linkTools ?? []),
    ...(s.workspace?.writeTools.map(tool => tool.name) ?? []),
    ...(s.workspace?.capabilities.map(tool => tool.name) ?? []),
    ...s.issues.flatMap(i => [i.title, i.hint]))
}))
const networkHint = computed(() => {
  if (props.host.native) {
    if (props.data.tunnel === '未检测到网络') return '要让 Gemini 从公网访问，请在连接设置中检测 Tailscale 或填写 HTTPS 域名。'
    if (props.data.tunnel === '未开启转发') return '已设置 HTTPS 域名。使用 Tailscale 时请启动转发；自定义转发由你自行管理。'
  }
  if (props.data.tunnel === '转发异常') return '转发中断。请检查 Tailscale 是否已连接，再重新检测。'
  if (props.data.tunnel === '未检测到网络') return '请在本机登录并连接 Tailscale，再重新检测。'
  if (props.data.tunnel === '未开启转发') return '展开运行中的服务，选择「开启公网访问」以连接 Gemini。'
  return ''
})
const entries = computed(() => props.data.logs.filter(l => find(l.event, l.title)))
const histories = computed(() => props.data.rows.filter(s => s.calls?.count && find(s.title, s.id, '工具调用')))
// Native slots let the authenticated host keep credentials and review bodies
// outside Vue state. Exactly one expanded service owns the controls at a time.
const NativeSlot = (attrs: { name: string }) => h('slot', { name: attrs.name })
const Sections = () => h('slot', { name: 'sections' })
const Welcome = () => h('slot', { name: 'welcome' })
watch(page, () => { props.host.page?.(page.value); query.value = ''; expanded.value = undefined }, { flush: 'sync' })
watch(expanded, id => props.host.focus?.(id), { flush: 'sync' })
function select(id: string, stay = false) {
  const row = props.data.rows.find(s => s.id === id)
  if (!row) return
  if (!stay) page.value = row.folder ? 'folders' : row.skill ? 'home' : 'mcp'
  query.value = ''
  expanded.value = id
  if (stay) return
  void nextTick(() => {
    const active = root.value?.querySelector<HTMLElement>('button.row[aria-expanded=true]')
    active?.scrollIntoView({ block: 'nearest' })
    active?.focus({ preventScroll: true })
  })
}
const root = ref<HTMLElement>()
const addressEditor = ref<InstanceType<typeof Addresses>>()
function navigate(name: string, ids?: string[]) {
  const view = navigation.value.find(t => t.id === name)
  if (!view) return
  page.value = view.id
  if (name === 'addresses' && ids) void nextTick(() => addressEditor.value?.openFor(ids))
}
function editAddress(id: string) {
  navigate('addresses')
  void nextTick(() => {
    const item = props.data.addresses?.items.find(a => a.id === id)
    if (item) addressEditor.value?.openEdit(item)
  })
}
defineExpose({ select, navigate, editAddress })
async function libraryChange(change: LibraryChange, onSaved?: () => void, workspace?: string) {
  if (props.busy || !props.data.library) return
  if (change.action === 'open') return select(change.id)
  if (await props.host.library?.(change, workspace, props.data.library.revision)) onSaved?.()
}
watch(rows, items => { if (!items.some(r => r.id === expanded.value)) expanded.value = undefined })
</script>

<template>
  <div class="layout" :class="{ native: host.native }" ref="root">
    <aside>
      <div class="brand"><img :src="host.logo" alt="">DeskPier</div>
      <nav aria-label="网关视图">
        <button v-for="t in navigation" :key="t.id" :aria-current="page === t.id ? 'page' : undefined" @click="page = t.id">
          <component :is="t.icon" />{{ t.name }}
          <span v-if="t.id === 'pending' && data.attention" class="badge">{{ data.attention }}</span>
        </button>
      </nav>
      <template v-if="host.native">
        <div class="gateway-actions" v-if="controls.includes('help')">
          <button type="button" :disabled="busy" @click="host.perform?.('help')"><CircleHelp/>接入指南</button>
        </div>
        <NativeSlot name="gateway" />
      </template>
      <div v-else-if="controls.includes('shutdown')" class="gateway-actions">
        <button type="button" :disabled="busy" @click="host.perform?.('help')"><CircleHelp/>接入指南</button>
        <button v-if="controls.includes('disconnect-all')" :disabled="busy" @click="host.perform?.('disconnect-all')"><Unplug/>关闭全部公网</button>
        <button class="quit" :disabled="busy" @click="host.perform?.('shutdown')"><Power/>退出网关</button>
      </div>
      <div v-if="!host.native" class="foot"><Monitor/><span>{{ host.simulate ? '离线演示' : '本机网关' }}<small>v{{ data.version }}</small></span></div>
    </aside>
    <main :aria-busy="busy">
      <div class="heading">
        <h1>{{ tab.name }}</h1>
        <label v-if="host.simulate" class="example">模拟数据
          <select aria-label="模拟场景" @change="host.simulate(($event.target as HTMLSelectElement).value)">
            <option value="active">已授权</option><option value="waiting">等待确认</option>
            <option value="multi">多项待办</option><option value="error">转发异常</option><option value="empty">首次使用</option>
          </select>
        </label>
        <button v-else-if="controls.includes('network') && page === 'home' && (!networkHint || data.tunnel === '未开启转发')" class="back" :disabled="busy" @click="host.perform?.('network')"><RefreshCw/>{{ host.native ? '连接设置' : '检测网络' }}</button>
        <div v-if="host.native && page === 'skills'" class="actions">
          <button type="button" class="action" :disabled="busy" @click="host.perform?.('package')">导入 Skill 目录</button>
          <button type="button" class="action" :disabled="busy" @click="host.perform?.('skill')">添加自定义 Skill</button>
        </div>
      </div>
      <RouteMap v-if="page === 'home'" :data="data" :logo="host.logo" />
      <div v-if="networkHint && (page === 'home' || (page === 'addresses' && data.tunnel !== '未开启转发'))" class="notice">
        <Unplug/><span>{{ networkHint }}</span>
        <button v-if="controls.includes('network') && data.tunnel !== '未开启转发'" class="link" :disabled="busy" @click="host.perform?.('network')"><RefreshCw/>{{ host.native ? '连接设置' : '重新检测' }}</button>
      </div>
      <Welcome v-if="page === 'home'" />
      <NativeSlot v-if="page === 'settings'" name="settings" />
      <Addresses v-else-if="page === 'addresses' && data.addresses && host.address" :snapshot="data.addresses" :busy="busy" ref="addressEditor" :run="host.address" :native="host.native" :copy-local="host.copyLocal" :probe-address="host.probeAddress" :route-status="data.routeStatus" />
      <template v-else-if="page === 'library' || page === 'skills'">
        <LocalSkills
          v-if="page === 'skills' && data.library && host.scanSkills && host.installSkills"
          :revision="data.library.revision" :busy="busy" :pick="host.pickFolder" :scan="host.scanSkills" :install="host.installSkills"
        />
        <Library
          v-if="data.library"
          :snapshot="data.library"
          :section="page === 'skills' ? 'skills' : 'all'"
          :busy="busy"
          :demo="Boolean(host.simulate)" :native="host.native" @manage="host.perform?.('manage-skill', $event)"
          @change="libraryChange"
        />
      </template>
      <template v-else>
      <div class="toolbar">
        <h2 v-if="page === 'home'">全部服务 <span>{{ data.rows.length }}</span></h2>
        <span v-else>{{ page === 'events' ? `${entries.length} 条记录` : `${rows.length} 项服务` }}</span>
        <button v-if="page === 'home' && data.attention" class="queue-link" @click="page = 'pending'">{{ data.attention }} 项服务有待办<ChevronRight/></button>
        <label class="search">
          <Search/><input type="search" v-model="query" :placeholder="page === 'events' ? '搜索操作记录' : '搜索服务、工具或待办'" aria-label="搜索" @keydown.esc="query = ''">
          <button v-if="query" aria-label="清除搜索" @click="query = ''"><X/></button>
        </label>
        <AddService v-if="page !== 'events' && page !== 'pending'" :controls="controls" :busy="busy" @choose="host.perform?.($event)"/>
      </div>
      <NativeSlot v-if="host.native && page === 'pending'" name="pending" />
      <NativeSlot v-if="host.native && page === 'events'" name="events" />
      <section v-if="page !== 'events'" class="table" aria-label="服务列表">
        <div class="grid th" aria-hidden="true"><span>名称</span><span>服务状态</span><span>启用工具</span><span>Gemini 访问</span></div>
        <ServiceRow v-for="s in rows" :key="s.id" :service="s" :controls="host.controls?.(s.id) ?? []"
          :host="host" :busy="busy" :queue="page === 'pending'" :expanded="s.id === expanded"
          @toggle="expanded = expanded === s.id ? undefined : s.id">
          <template #sections>
            <button v-if="s.attached.length && host.address" class="link" :disabled="busy" @click="page = 'addresses'">
              管理关联的固定地址（{{ s.attached.length }}）<ChevronRight/>
            </button>
            <Sections/>
            <details v-if="s.folder && data.library" class="dp-svc-fold extensions">
              <summary class="dp-svc-fold-summary"><span class="dp-svc-fold-title">工作区扩展 · MCP 与 Skill</span><ChevronRight class="dp-svc-fold-chevron" aria-hidden="true"/></summary>
              <div class="extensions-body"><Library :snapshot="data.library" :native="host.native" :workspace="s.id" :busy="busy" @change="libraryChange($event, undefined, s.id)" /></div>
            </details>
            <button v-if="s.aggregate && data.library" class="link" @click="page = 'library'">管理全局扩展<ChevronRight/></button>
          </template>
        </ServiceRow>
        <div v-if="!rows.length" class="empty">
          {{ query ? '没有匹配的服务或工具。' : page === 'pending' ? '没有待处理项。' : page === 'home' ? '还没有服务。点击「添加服务」选择本地目录或导入 MCP。' : '此分类暂无服务。' }}
        </div>
      </section>
      <section v-else-if="host.listCalls && histories.length" class="table histories" aria-label="MCP 工具调用">
        <template v-for="s in histories" :key="s.id">
          <ToolHistory v-if="s.calls" :id="s.id" :title="s.title" :snapshot="s.calls" :host="host" :busy="busy"/>
        </template>
      </section>
      <section v-if="page === 'events'" class="table logs" aria-label="操作记录列表">
        <div v-for="(l, i) in entries" :key="i" class="log"><time>{{ l.time }}</time><strong>{{ l.title }}</strong><span>{{ l.event }}</span></div>
        <div v-if="!entries.length" class="empty">{{ query ? '没有匹配的记录。' : '暂无操作记录。' }}</div>
      </section>
      </template>
    </main>
  </div>
</template>
