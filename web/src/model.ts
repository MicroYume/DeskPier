import type { AddressSnapshot, AddressOption } from './console/Addresses.vue'
import type { LibrarySnapshot } from './console/Library.vue'
// Subset of Panel.api('state'). Do not retain the raw workspace, grants or tool descriptions.
interface Link {
  active: boolean
  seen: boolean
  expires: number | null
  progress: string
  fixed?: boolean
  tools?: string[]
  changed_files?: number
  last_error?: { status: number }
}
type IssueKind = 'recovery' | 'approval' | 'draft' | 'connect' | 'expired' | 'verification' | 'service'
type ReviewMode = 'ask' | 'auto' | 'full'
export type FixedPolicy = 'manual' | 'forward' | 'auto'
export type FixedPhase = 'none' | 'paused' | 'offline' | 'waiting' | 'active' | 'changed' | 'error'
export interface FixedProjection {
  saved: boolean
  policy: FixedPolicy
  phase: FixedPhase
}
interface Issue {
  kind: IssueKind
  title: string
  hint: string
}
interface Connection {
  remote: string
  authorized?: boolean
  issue?: Issue
  expires: number | null
  linkTools: string[] | null
  changedFiles: number
  expired: boolean
  fixedLink: boolean
}
interface Backend {
  id: string
  title: string
  state: 'running' | 'starting' | 'stopping' | 'stopped' | 'error'
  public: boolean
  linked: boolean
  skill?: boolean
  draftCount?: number
  workspace?: {
    pending: { public?: boolean; address?: string; expires?: number }[]
    recovery?: { active?: boolean; unreadable?: boolean; count?: number }
    review_mode: ReviewMode
    write_tools?: string[]
    agent_tools?: string[]
    history?: unknown[]
    command_count?: number
    full_access_target?: 'link' | 'local' | null
  } | null
  adapter?: string
  workspace_link?: Link | null
  course_link?: Link | null
  fixed?: {
    saved?: unknown
    policy?: unknown
    phase?: unknown
  } | null
  shared_public?: boolean
  aggregate?: boolean
  extensions?: string[]
  allowed: string[]
  tools_revision?: number
  call_count?: number
  call_revision?: number
  call_running?: boolean
  tools: { name: string }[]
}
interface WorkspaceProjection {
  mode: ReviewMode | null
  modes: ReviewMode[]
  writeTools: { name: string; enabled: boolean }[]
  capabilities: { name: string; enabled: boolean }[]
  pending: { total: number; local: number; remote: number }
  draftFiles: number
  history: number | null
  commands: number | null
  recovery: { status: 'none' | 'active' | 'unreadable'; count: number | null } | null
  fullAccess: 'link' | 'local' | null
}

export interface GatewayState {
  addresses?: AddressSnapshot
  localAddressesOnly?: boolean
  managedBase?: boolean
  library?: LibrarySnapshot
  version: string
  base: string | null
  tunnel: { mode: string; error?: string } | null
  servers: Backend[]
  logs: { time: string; id: string; event: string }[]
}
const states = { running: '运行中', starting: '启动中', stopping: '停止中', stopped: '已停止', error: '异常' }
const reviews = { ask: '要求审核', auto: '自动审核', full: '完整访问' }
const fixedPolicies = new Set<FixedPolicy>(['manual', 'forward', 'auto'])
const fixedPhases = new Set<FixedPhase>(['none', 'paused', 'offline', 'waiting', 'active', 'changed', 'error'])

function projectFixed(raw: Backend['fixed']): FixedProjection | null {
  if (!raw || typeof raw !== 'object') return null
  if (typeof raw.saved !== 'boolean') return null
  if (typeof raw.policy !== 'string' || !fixedPolicies.has(raw.policy as FixedPolicy)) return null
  if (typeof raw.phase !== 'string' || !fixedPhases.has(raw.phase as FixedPhase)) return null
  return {
    saved: raw.saved,
    policy: raw.policy as FixedPolicy,
    phase: raw.phase as FixedPhase,
  }
}

function connection(server: Backend, now: number, fixed: FixedProjection | null): Connection {
  const link = server.workspace_link ?? server.course_link
  const fixedLink = server.workspace_link?.fixed === true
  const fixedWaiting = Boolean(fixed?.saved && fixed.phase === 'waiting')
  const inactive = { expires: null, linkTools: null, changedFiles: 0, expired: false, fixedLink: false }
  if (server.state !== 'running' || !server.public) {
    if (server.state === 'running' && fixedWaiting) {
      return {
        ...inactive,
        remote: '等待本机批准',
        fixedLink,
        issue: {
          kind: 'connect',
          title: '允许本次访问',
          hint: '固定连接已保留原地址，确认后允许本次访问即可，无需重建临时地址。',
        },
      }
    }
    return { ...inactive, remote: '未开放' }
  }
  if (server.linked) return { ...inactive, remote: '已配对', authorized: true }
  if (!link) {
    if (fixedWaiting) {
      return {
        ...inactive,
        remote: '等待本机批准',
        issue: {
          kind: 'connect',
          title: '允许本次访问',
          hint: '固定连接已保留原地址，确认后允许本次访问即可，无需重建临时地址。',
        },
      }
    }
    return { ...inactive, remote: '待接入' }
  }
  if (link.expires != null && link.expires <= now) {
    return {
      ...inactive,
      remote: '已过期',
      expired: true,
      fixedLink,
      issue: fixedLink
        ? {
            kind: 'expired',
            title: '恢复固定连接',
            hint: '固定连接本次授权已失效，请恢复连接或重新允许访问，无需重建临时地址。',
          }
        : {
            kind: 'expired',
            title: '重新连接',
            hint: '重新生成临时连接，再完成工具核对和授权。',
          },
    }
  }
  const pendingConfirmation = !link.active && link.seen
  const usable = link.active || pendingConfirmation
  const course = server.workspace_link == null
  const current = {
    expires: link.expires != null && link.expires > now ? link.expires : null,
    linkTools: usable ? (course ? ['get_courses'] : Array.isArray(link.tools) ? [...link.tools] : null) : null,
    changedFiles: link.active && typeof link.changed_files === 'number' ? link.changed_files : 0,
    expired: false,
    fixedLink,
  }
  if (link.active) return { ...current, remote: '已授权', authorized: true }
  if (pendingConfirmation) {
    if (fixedLink || fixedWaiting) {
      return {
        ...current,
        remote: '等待本机批准',
        issue: {
          kind: 'connect',
          title: '允许本次访问',
          hint: '核对固定连接工具后允许本次访问，无需重建临时地址。',
        },
      }
    }
    return {
      ...current,
      remote: '待本机确认',
      issue: { kind: 'connect', title: '确认连接', hint: '核对实际工具，确认后再授权。' },
    }
  }
  if (link.last_error) return {
    ...current, remote: `验证失败 · ${link.last_error.status}`,
    issue: { kind: 'verification', title: '检查连接', hint: link.last_error.status === 403
      ? (fixedLink
          ? '仅在 Gemini 的 MCP 服务器网址栏粘贴完整固定地址，其他设置留空，再用原地址重试。'
          : '仅在 Gemini 的 MCP 服务器网址栏粘贴完整地址，其他设置留空，再用原地址重试。')
      : '检查 Gemini 连接配置和网络后重试。' },
  }
  if (fixedLink && !link.seen) return { ...current, remote: '等待 Gemini 读取清单' }
  if (link.progress === 'initialized') return { ...current, remote: '等待读取工具' }
  if (link.progress === 'initialize' || link.progress === 'reached') return { ...current, remote: '握手中' }
  return { ...current, remote: '等待 Gemini' }
}

function projectAddresses(raw?: AddressSnapshot): AddressSnapshot | null {
  if (!raw || !Number.isSafeInteger(raw.revision) || raw.revision < 0) return null
  const options = (items: AddressOption[]) => items.map(({ id, title, running }) => ({ id, title, running }))
  return {
    revision: raw.revision, workspaces: options(raw.workspaces), services: options(raw.services), skills: options(raw.skills),
    items: raw.items.map(({ id, name, slug, tail, workspaces, services, skills, unavailable, mode, remember, policy, phase,
      full, count, success, last, elapsed, top }) => ({
      id, name, slug, tail: tail.slice(-4), workspaces: [...workspaces], services: [...services], skills: [...skills],
      unavailable: [...workspaces, ...services, ...skills].filter(sid => unavailable?.includes(sid)),
      mode, remember, policy, phase, full, count, success, last, elapsed, top: [...top],
    })),
  }
}

export function project(state: GatewayState, now = Date.now() / 1000) {
  const addresses = projectAddresses(state.addresses)
  const waitingForTunnel = state.managedBase === true && (state.tunnel?.mode !== 'managed' || !!state.tunnel.error)
  const routeStatus = state.localAddressesOnly ? '仅本机地址' : waitingForTunnel
    ? (state.tunnel?.mode === 'starting' ? '转发启动中' : '等待转发')
    : state.managedBase === false ? '自定义转发' : ''
  const rows = state.servers.map(s => {
    const attached = addresses?.items.filter(a => a.workspaces.includes(s.id) || a.services.includes(s.id) || (s.skill && a.skills.includes(s.id))) ?? []
    const viaAddress = s.state === 'running' && attached.some(a => a.phase === 'active' && !a.unavailable?.includes(s.id))
    const ws = s.workspace
    const fixed = projectFixed(s.fixed)
    const link = connection(s, now, fixed)
    if (ws && s.draftCount && Number.isSafeInteger(s.draftCount)) link.changedFiles = s.draftCount
    const pendingItems = ws?.pending.filter(item =>
      (item.expires == null || item.expires > now) && (!item.public || !!item.address || (s.public && !link.expired))) ?? []
    const pending = pendingItems.length
    const issues: Issue[] = []
    if (ws?.recovery?.unreadable) issues.push({
      kind: 'recovery', title: '检查恢复记录', hint: '检查恢复记录并处理异常。',
    })
    else if (ws?.recovery?.active) issues.push({
      kind: 'recovery', title: '待恢复', hint: '完成恢复，再继续修改。',
    })
    if (pending) issues.push({
      kind: 'approval', title: `${pending} 条待审批`, hint: '逐条核对并处理申请。',
    })
    if (link.changedFiles > 0 && !link.expired) issues.push({
      kind: 'draft', title: `${link.changedFiles} 个文件有待预览草稿`,
      hint: '预览差异，确认后再应用。',
    })
    if (link.issue) issues.push(link.issue)
    if (s.state === 'error') issues.push({
      kind: 'service', title: '检查服务', hint: '检查服务状态并处理异常。',
    })
    const action = issues[0]?.title
    const extensions = ws || s.aggregate ? s.extensions ?? [] : []
    const available = new Set([...s.tools.map(t => t.name), ...extensions])
    const enabled = new Set([...s.allowed, ...extensions])
    const tools = [...available].filter(name => enabled.has(name))
    const toolStates = (names?: string[]) => [...new Set(names ?? [])]
      .filter(name => available.has(name))
      .map(name => ({ name, enabled: enabled.has(name) }))
    const revision = s.tools_revision
    const permissions = !ws && !s.aggregate && typeof revision === 'number' && Number.isSafeInteger(revision) && revision >= 0
      ? { revision, published: viaAddress || s.public || !!s.shared_public, tools: toolStates([...available]) } : null
    const configuredMode: ReviewMode | null = ws && Object.hasOwn(reviews, ws.review_mode) ? ws.review_mode : null
    const modes: ReviewMode[] = configuredMode ? ['ask', 'auto'] : []
    if (ws && (configuredMode === 'full' ||
      (available.has('request_shell') && ws.agent_tools?.includes('request_shell')))) modes.push('full')
    const safeCount = (value: unknown) => Number.isSafeInteger(value) && Number(value) >= 0 ? Number(value) : null
    const count = safeCount(s.call_count)
    const callRevision = safeCount(s.call_revision)
    const calls = !ws && s.state === 'running' && count !== null && callRevision !== null
      ? { count, revision: callRevision, running: s.call_running === true } : null
    const remote = pendingItems.filter(item => item.public).length
    const workspace: WorkspaceProjection | null = ws ? {
      mode: ws.full_access_target === 'local' ? 'ask' : configuredMode,
      modes,
      writeTools: toolStates(ws.write_tools),
      capabilities: toolStates(ws.agent_tools),
      pending: { total: pending, local: pending - remote, remote },
      draftFiles: !link.expired ? link.changedFiles : 0,
      history: Array.isArray(ws.history) ? ws.history.length : null,
      commands: safeCount(ws.command_count),
      recovery: ws.recovery ? {
        status: ws.recovery.unreadable ? 'unreadable' : ws.recovery.active ? 'active' : 'none',
        count: safeCount(ws.recovery.count),
      } : null,
      fullAccess: ws.full_access_target === 'link' || ws.full_access_target === 'local'
        ? ws.full_access_target : null,
    } : null
    return {
      id: s.id, title: s.title, skill: !!s.skill, state: s.state, status: states[s.state], action, issues, tools,
      aggregate: !!s.aggregate, total: available.size, remote: viaAddress && !s.public ? (routeStatus || '固定地址已连接') : link.remote,
      attached: attached.map(a => a.name), authorized: (viaAddress && !state.localAddressesOnly && !waitingForTunnel) || !!link.authorized,
      expires: link.expires, linkTools: link.linkTools, fixed, fixedLink: link.fixedLink,
      workspace, permissions, calls,
      folder: !!ws, school: s.adapter === 'xuexitong', review: ws && reviews[ws.review_mode],
    }
  })
  const { mode, error } = state.tunnel ?? {}
  const forwarding = !!state.base && !error && (mode === 'managed' || mode === 'external')
  const tunnel = error ? '转发异常' : !state.tunnel ? '未接管转发' : !state.base ? '未检测到网络'
    : mode === 'starting' ? '正在启动' : forwarding ? (mode === 'external' ? '复用转发' : '转发中') : '未开启转发'
  const names = new Map(rows.map(r => [r.id, r.title]))
  const lib = state.library
  const keys = new Set([...(lib?.services.map(s => 'mcp:' + s.id) ?? []), ...(lib?.skills.map(s => 'skill:' + s.name) ?? [])])
  const library: LibrarySnapshot | null = lib ? {
    revision: lib.revision, gateway: lib.gateway,
    services: lib.services.map(({ id, title, enabled, running, count }) => ({ id, title, enabled, running, count })),
    skills: lib.skills.map(s => ({ name: s.name, description: s.description, enabled: s.enabled,
      ...(s.package === true ? { package: true, python: s.python === true } : {}) })),
    overrides: Object.fromEntries(rows.filter(s => s.folder && Object.hasOwn(lib.overrides, s.id)).map(s =>
      [s.id, Object.fromEntries(Object.entries(lib.overrides[s.id]!).filter(([key, mode]) =>
        keys.has(key) && (mode === 'on' || mode === 'off')))])),
  } : null
  return {
    addresses, library, rows, tunnel, forwarding, routeStatus, version: state.version,
    authorized: rows.filter(r => r.authorized).length,
    attention: rows.filter(r => r.issues.length > 0).length,
    logs: state.logs.map(l => ({ time: l.time, title: names.get(l.id) ?? '网关', event: l.event })),
  }
}
export type Overview = ReturnType<typeof project>
