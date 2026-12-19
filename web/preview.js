// This isolated demo owns only synthetic JS objects. Never call the panel, clipboard, network or local files.
const tools = ['list_directory', 'read_text', 'find_files', 'read_log', 'write_text', 'edit_text', 'request_status', 'request_shell']
const writeTools = ['write_text', 'edit_text']
const agentTools = ['find_files', 'read_log', 'request_shell']
const courses = ['get_courses', 'get_homeworks', 'get_exams', 'get_todos', 'get_chapters', 'get_materials']
const linkTools = [...tools.slice(0, 6), 'draft_batch', 'draft_status']
const MAX_SKILL_BYTES = 48 * 1024
const SKILL_NAME_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/
const MAX_ADDR_GROUP = 64
const ADDR_SLUG_RE = /^[a-z][a-z0-9-]{0,31}$/
const ADDR_RESERVED_SLUGS = new Set(['session', 'mcp', 'oauth', 'api', 'static', 'vision-probe'])
const ADDR_KEY_RE = /^[A-Za-z0-9_-]{43}$/
const ADDR_WEAK_REPEAT_RE = /(.)\1{7,}/
const ADDR_PHASE_NAMES = {
  active: '生效中',
  paused: '已暂停',
  offline: '待恢复',
  changed: '需复核',
}
const ADDR_MODE_NAMES = {
  ask: '要求审核',
  auto: '自动审核',
  full: '完整访问',
}
const ADDR_POLICY_NAMES = {
  manual: '手动恢复',
  auto: '自动恢复',
}
const ADDR_TAILS = ['4f8k', '7m2q', '9p5r', '2c6v', '8h3n', '5w9t', '6b4x', '3d7y']
const FIXED_POLICIES = [
  ['manual', '手动恢复（重启不自动恢复）'],
  ['forward', '启动恢复转发、要本机批准'],
  ['auto', '启动恢复转发和常规权限'],
]
const FIXED_POLICY_NAMES = Object.fromEntries(FIXED_POLICIES)
const FIXED_PHASE_NAMES = {
  none: '未创建',
  paused: '已暂停',
  offline: '待恢复',
  waiting: '等待本机批准',
  active: '已生效',
  changed: '配置有变需复核',
  error: '需重置',
}
const encoder = new TextEncoder()
const deadline = () => Math.floor(Date.now() / 1000) + 900
const nowTime = () => new Date().toLocaleTimeString('zh-CN', { hour12: false })
let fixedSeq = 1
let addrSeq = 2
let tailSeq = 0
let wsDemoSeq = 0

function makeDemoTail(avoid) {
  for (let i = 0; i < ADDR_TAILS.length; i++) {
    const candidate = ADDR_TAILS[(tailSeq++) % ADDR_TAILS.length]
    if (candidate !== avoid) return candidate
  }
  return `s${String(++addrSeq).padStart(3, '0').slice(-3)}`
}

function makeFixed(overrides) {
  return { saved: false, policy: 'manual', phase: 'none', ...overrides }
}

function makeFixedAddr(id) {
  return `https://demo-only.example.invalid/session/sim-${id}-v${++fixedSeq}`
}

function service(id, title, names, count, options) {
  return {
    id, title, state: 'running', public: false, linked: false,
    call_count: 0, call_revision: 1, calls: [],
    tools_revision: 1, tools: names.map(name => ({ name })), allowed: names.slice(0, count),
    extensions: [], fixed: makeFixed(), ...options,
  }
}

function makeWorkspace(overrides) {
  return {
    pending: [],
    review_mode: 'ask',
    write_tools: [...writeTools],
    agent_tools: [...agentTools],
    history: [],
    command_count: 0,
    full_access_target: null,
    ...overrides,
  }
}

function effectiveEnabled(lib, key, globalEnabled, workspaceId) {
  if (!workspaceId) return globalEnabled
  const mode = lib.overrides[workspaceId]?.[key]
  if (mode === 'on') return true
  if (mode === 'off') return false
  return globalEnabled
}

function syncLibrary(target) {
  const lib = target.library
  if (!lib) return
  const prevEnabled = new Map(lib.services.map(item => [item.id, item.enabled]))
  const mcpServers = target.servers.filter(s => !s.workspace && !s.aggregate)
  lib.services = mcpServers.map(s => ({
    id: s.id,
    title: s.title,
    enabled: prevEnabled.has(s.id) ? prevEnabled.get(s.id) : false,
    running: s.state === 'running',
    count: s.allowed.length,
  }))
  const byId = new Map(mcpServers.map(s => [s.id, s]))
  for (const s of target.servers) {
    if (!s.workspace && !s.aggregate) {
      s.extensions = []
      continue
    }
    const scope = s.workspace ? s.id : undefined
    const ext = []
    for (const item of lib.services) {
      if (!effectiveEnabled(lib, `mcp:${item.id}`, item.enabled, scope)) continue
      const src = byId.get(item.id)
      if (!src || src.state !== 'running') continue
      for (const name of src.allowed) ext.push(`mcp_${item.id}__${name}`)
    }
    if (lib.skills.some(skill => effectiveEnabled(lib, `skill:${skill.name}`, skill.enabled, scope))) {
      ext.push('list_skills', 'read_skill')
    }
    s.extensions = ext
  }
  syncAddresses(target)
}

function syncAddresses(target) {
  const addr = target.addresses
  if (!addr) return
  addr.workspaces = target.servers
    .filter(s => s.workspace)
    .map(s => ({ id: s.id, title: s.title, running: s.state === 'running' }))
  addr.services = target.servers
    .filter(s => !s.workspace && !s.aggregate)
    .map(s => ({ id: s.id, title: s.title, running: s.state === 'running' }))
  const online = new Set(target.servers.filter(s => s.state === 'running').map(s => s.id))
  for (const item of addr.items) {
    item.unavailable = item.phase === 'active' ? [...item.workspaces, ...item.services].filter(id => !online.has(id)) : []
  }
  addr.skills = (target.library?.skills ?? []).map(skill => ({
    id: skill.name,
    title: skill.name,
    running: true,
  }))
}

function sample(kind) {
  const multi = kind === 'multi'
  const active = kind === 'active' || multi
  const connected = active || kind === 'waiting'
  const now = Math.floor(Date.now() / 1000)
  const calls = kind === 'active' ? [
    {
      id: 'b', name: 'get_todos', started: now - 15, source: 'oauth', status: 'completed',
      duration_ms: 426, argument_count: 1, argument_names: ['cursor'], result_count: 1, structured: true,
    },
    {
      id: 'a', name: 'get_courses', started: now - 20, source: 'oauth', status: 'completed',
      duration_ms: 312, argument_count: 0, argument_names: [], result_count: 1, structured: false,
    },
  ] : []
  const data = {
    version: '1.8.0', base: kind === 'empty' ? null : 'example.test',
    tunnel: { mode: connected ? 'managed' : 'idle', error: kind === 'error' ? '转发已断开' : '' },
    servers: kind === 'empty' ? [] : [
      service('journal', '项目笔记', tools, 6, {
        public: connected,
        workspace: makeWorkspace({
          pending: active ? [{}] : [],
          review_mode: 'ask',
          history: active ? [{}, {}] : [],
          command_count: active ? 1 : 0,
        }),
        workspace_link: connected ? { seen: true, active, tools: linkTools, expires: deadline(), changed_files: multi ? 2 : 0 } : null,
      }),
      service('xuexitong', '学习通', courses, multi ? 1 : 4, {
        adapter: 'xuexitong', public: active, linked: active && !multi,
        calls, call_count: calls.length,
        course_link: multi ? { active: false, seen: false, expires: deadline(), last_error: { status: 403 } } : null,
      }),
      service('lab', '前端实验室', tools, 8, {
        fixed: makeFixed({ saved: true, policy: 'forward', phase: 'paused' }),
        _demoFixedAddr: makeFixedAddr('lab'),
        _demoFixedApproved: true,
        workspace: makeWorkspace({
          pending: [],
          review_mode: 'auto',
          recovery: { active: multi },
          history: [{}],
        }),
      }),
      service('demo', '模拟服务', ['get_courses', 'get_todos'], 2),
      service('design', '设计素材库', ['list_assets'], 1, { state: 'stopped' }),
    ],
    library: {
      revision: 1,
      gateway: null,
      services: kind === 'empty' ? [] : [
        { id: 'xuexitong', title: '学习通', enabled: false, running: true, count: multi ? 1 : 4 },
        { id: 'demo', title: '模拟服务', enabled: true, running: true, count: 2 },
        { id: 'design', title: '设计素材库', enabled: false, running: false, count: 1 },
      ],
      skills: kind === 'empty' ? [] : [
        { name: 'code-review', description: '按核对清单检查改动范围与测试覆盖（演示 Skill）。', enabled: true },
        { name: 'release-notes', description: '整理版本说明与升级注意事项（演示 Skill）。', enabled: false },
      ],
      overrides: kind === 'empty' ? {} : { lab: { 'skill:code-review': 'off' } },
    },
    addresses: {
      revision: 1,
      items: kind === 'empty' ? [] : [
        {
          id: 'addr-dev-main',
          name: '主力研发组合',
          slug: 'dev-main',
          tail: '9k4m',
          workspaces: ['journal', 'lab'],
          services: ['demo'],
          skills: ['code-review'],
          mode: 'auto',
          remember: false,
          policy: 'auto',
          phase: kind === 'active' ? 'active' : 'offline',
          full: false,
          count: 18,
          success: 17,
          last: now - 420,
          elapsed: 6840,
          top: ['read_text', 'write_text', 'mcp_demo__get_todos'],
        },
        {
          id: 'addr-lab-debug',
          name: '实验室联调（暂停示例）',
          slug: 'lab-debug',
          tail: '3x7p',
          workspaces: ['lab'],
          services: ['xuexitong'],
          skills: ['release-notes'],
          mode: 'full',
          remember: true,
          policy: 'manual',
          phase: 'paused',
          full: false,
          count: 5,
          success: 5,
          last: now - 7200,
          elapsed: 2150,
          top: ['find_files', 'read_log'],
        },
      ],
      workspaces: [],
      services: [],
      skills: [],
    },
    logs: kind === 'empty' ? [] : [
      { time: '10:26:01', id: 'journal', event: active ? '收到文件修改申请' : connected ? '等候本机授权' : '公网转发已断开' },
      { time: '10:23:50', id: 'lab', event: '已切换为自动审核' },
      { time: '10:21:02', id: 'demo', event: '服务已启动' },
    ],
  }
  syncLibrary(data)
  return data
}

let state = sample('active')
const server = id => state.servers.find(s => s.id === id)
const dialog = document.querySelector('dialog')

function exposedTools(s) {
  if (!s) return []
  return s.aggregate ? [...(s.extensions ?? [])] : [...new Set([...s.allowed, ...(s.extensions ?? [])])]
}

function makeFixedLink(s, active) {
  return {
    fixed: true,
    active,
    seen: true,
    expires: null,
    progress: active ? 'active' : 'listed',
    tools: exposedTools(s),
    changed_files: 0,
  }
}

function switchTargets(source) {
  if (!source?.workspace) return []
  return state.servers.filter(
    other => other.id !== source.id && other.workspace && other.state === 'running'
      && !other.public && other.fixed && !other.fixed.saved && exposedTools(other).length > 0,
  )
}

function nextChangedPhase(s) {
  if (!s?.fixed?.saved) return undefined
  return s.fixed.phase === 'error' ? 'error' : 'changed'
}

function disconnectServer(s, nextFixedPhase) {
  if (!s) return
  s.public = s.linked = false
  s.workspace_link = s.course_link = null
  if (s.workspace && s.workspace.full_access_target === 'link') {
    s.workspace.full_access_target = null
    if (s.workspace.review_mode === 'full') s.workspace.review_mode = 'ask'
  }
  if (s.fixed?.saved && nextFixedPhase) s.fixed.phase = nextFixedPhase
}

function applyFixedRecoveryPolicy(s) {
  if (!s?.fixed?.saved || s.state !== 'running') return
  if (s.workspace?.full_access_target === 'link') {
    s.workspace.full_access_target = null
    if (s.workspace.review_mode === 'full') s.workspace.review_mode = 'ask'
  }
  if (!state.base || !exposedTools(s).length) {
    s.fixed.phase = 'offline'
    return
  }
  if (!s._demoFixedApproved || s.fixed.policy === 'manual') {
    s.fixed.phase = 'offline'
    return
  }
  if (s.fixed.policy === 'forward') {
    s.public = true
    state.tunnel = { mode: 'managed' }
    s.workspace_link = makeFixedLink(s, false)
    s.fixed.phase = 'waiting'
    return
  }
  if (s.fixed.policy === 'auto') {
    s.public = true
    state.tunnel = { mode: 'managed' }
    s.workspace_link = makeFixedLink(s, true)
    s.fixed.phase = 'active'
  }
}

function fixedPolicyHint(policy, paused) {
  if (policy === 'manual') return '离线模拟说明：服务重启后保持「待恢复」，需手动点「恢复连接」沿用原模拟地址。'
  const base = policy === 'forward'
    ? '离线模拟说明：完成首次核对后，服务重启恢复转发并进入「等待本机批准」，核对工具后才允许调用。'
    : '离线模拟说明：完成首次核对后，服务重启将自动恢复转发与常规权限；完整访问与窗口共享不自动恢复。'
  return paused ? `${base}当前暂停状态会保留。` : base
}

function parseSkillMarkdown(text) {
  if (typeof text !== 'string' || !text.trim()) return { error: '请输入 SKILL.md 内容。' }
  if (text.includes('\0')) return { error: '仅支持纯文本 UTF-8 格式的 SKILL.md。' }
  if (encoder.encode(text).length > MAX_SKILL_BYTES) return { error: 'SKILL.md 内容超过 48 KiB 上限。' }
  const normalized = text.replace(/\r\n/g, '\n')
  const match = normalized.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/)
  if (!match) return { error: '请使用标准 YAML frontmatter（以 --- 包裹 name 和 description）及非空正文。' }
  const [, header, body] = match
  if (!body.trim()) return { error: 'SKILL.md 正文不能为空。' }
  let name = ''
  let description = ''
  const lines = header.split('\n')
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (!line.trim()) continue
    const kv = line.match(/^([a-zA-Z0-9_-]+)\s*:\s*(.*)$/)
    if (!kv) continue
    const [, key, raw] = kv
    let value = raw.trim()
    if ((value === '|' || value === '>') && i + 1 < lines.length) {
      const chunks = []
      while (i + 1 < lines.length && /^[ \t]+/.test(lines[i + 1])) {
        chunks.push(lines[++i].trim())
      }
      value = chunks.join(value === '>' ? ' ' : '\n').trim()
    } else if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1).trim()
    }
    if (key === 'name') name = value
    if (key === 'description') description = value
  }
  if (!SKILL_NAME_RE.test(name)) return { error: 'name 须为 1–64 位小写英文字母、数字或短横线。' }
  if (!description) return { error: '请提供非空的 description 说明。' }
  return { name, description }
}

function controls(id) {
  if (!id) return ['network', 'folder', 'json', 'import']
  const s = server(id)
  if (!s) return []
  const actions = s.workspace?.recovery?.active ? ['recovery'] : ['remove']
  const names = exposedTools(s)
  const replaceable = state.base && s.state === 'running' && names.length && s.workspace && s.public && !s.linked && !s.workspace_link?.fixed
  const fixedAvailable = Boolean(state.base && s.state === 'running' && names.length && (!s.public || s.workspace_link?.fixed))
  if (s.fixed) {
    if (!s.fixed.saved) {
      if (replaceable || (fixedAvailable && !s.public && !s.linked && !s.workspace_link && !s.course_link)) {
        actions.push('fixed-create')
      }
    } else {
      actions.push('fixed-forget')
      if (fixedAvailable) actions.push('fixed-reset')
      if (s.fixed.phase !== 'error') {
        if (state.base) actions.push('fixed-copy')
        if (state.base && (!s.public || s.workspace_link?.fixed)) actions.push('fixed-settings')
        if (s.fixed.phase !== 'paused') actions.push('fixed-pause')
        if (s.workspace_link?.fixed && s.workspace_link.active && s.workspace) actions.push('fixed-switch')
        if (s.workspace_link?.fixed && !s.workspace_link.active && s.workspace_link.seen) {
          actions.push('fixed-approve', 'connect')
        }
        if (replaceable || (fixedAvailable && !s.public)) actions.push('fixed-resume')
      }
    }
  }
  if (s.state !== 'running') return [...actions, 'start']
  actions.push('restart', 'stop', 'probe')
  if (s.workspace) {
    actions.push('workspace-mode:ask', 'workspace-mode:auto', 'workspace-mode:full')
    for (const tool of [...(s.workspace.write_tools ?? []), ...(s.workspace.agent_tools ?? [])]) {
      if (s.tools.some(item => item.name === tool)) actions.push(`workspace-tool:${tool}`)
    }
    if (s.workspace.pending.length) actions.push('approval')
  }
  if (!s.public) {
    if (state.base && names.length && (!s.fixed?.saved || s.fixed.policy === 'manual' || s.fixed.phase === 'paused')) actions.push('publish')
    return actions
  }
  if (s.workspace_link?.fixed) {
    if (s.workspace_link.active && s.workspace_link.changed_files) actions.push('draft')
    return actions
  }
  actions.push('disconnect')
  if (s.workspace_link?.changed_files) actions.push('draft')
  if ((s.workspace || s.aggregate) && !s.workspace_link && !s.linked && names.length) actions.push('issue')
  if (s.workspace_link?.seen && !s.workspace_link.active) actions.push('connect')
  return actions
}

let pendingDialogResolve = null

function settleDialog(value) {
  const resolve = pendingDialogResolve
  pendingDialogResolve = null
  if (resolve) resolve(value)
}

function clearDialogExtra() {
  dialog.querySelector('.demo-extra')?.remove()
}

function makeSelect(labelText, options, selected, describe) {
  const wrap = document.createElement('div')
  wrap.className = 'demo-extra'
  wrap.style.cssText = 'display:grid;gap:8px;margin-top:12px;max-width:100%;box-sizing:border-box;'
  const label = document.createElement('label')
  label.style.cssText = 'display:grid;gap:6px;font-size:13px;color:#203b64;'
  const span = document.createElement('span')
  span.textContent = labelText
  const select = document.createElement('select')
  select.style.cssText = 'width:100%;max-width:100%;box-sizing:border-box;padding:7px 10px;border:1px solid #cad8eb;border-radius:8px;background:#fff;color:#16243d;font:inherit;'
  for (const [value, text] of options) {
    const opt = document.createElement('option')
    opt.value = value
    opt.textContent = text
    if (value === selected) opt.selected = true
    select.append(opt)
  }
  label.append(span, select)
  wrap.append(label)
  if (typeof describe === 'function') {
    const note = document.createElement('p')
    note.setAttribute('role', 'status')
    note.style.cssText = 'margin:0;padding:8px 10px;border:1px solid #dbe5f4;border-radius:8px;background:#f7faff;color:#35517a;font-size:12px;line-height:1.5;'
    const sync = () => { note.textContent = describe(select.value) }
    select.addEventListener('change', sync)
    sync()
    wrap.append(note)
  }
  return { wrap, select }
}

function show(title, text, label, change, extra) {
  settleDialog(false)
  clearDialogExtra()
  dialog.querySelector('h2').textContent = title
  const p = dialog.querySelector('p')
  p.textContent = text
  if (extra) p.after(extra)
  const button = dialog.querySelector('#apply')
  button.hidden = !change
  button.textContent = label || ''
  button.onclick = () => {
    const after = change()
    syncLibrary(state)
    demo.update(state)
    clearDialogExtra()
    dialog.close()
    if (typeof after === 'function') queueMicrotask(after)
  }
  dialog.showModal()
}

function confirmDialog(title, text, label, onApply, extra) {
  settleDialog(false)
  clearDialogExtra()
  dialog.querySelector('h2').textContent = title
  const p = dialog.querySelector('p')
  p.textContent = text
  if (extra) p.after(extra)
  const button = dialog.querySelector('#apply')
  button.hidden = !onApply
  button.textContent = label || ''
  return new Promise(resolve => {
    pendingDialogResolve = resolve
    button.onclick = () => {
      const outcome = onApply ? onApply() : false
      syncLibrary(state)
      demo.update(state)
      clearDialogExtra()
      settleDialog(outcome === undefined ? true : outcome)
      dialog.close()
    }
    dialog.showModal()
  })
}

function performFixed(action, s, full = false) {
  const id = s.id
  const visible = exposedTools(s)
  const replacing = s.public && s.workspace && !s.workspace_link?.fixed && ['fixed-create', 'fixed-resume'].includes(action)
  if (replacing && (s.workspace.pending.length || s.workspace_link?.changed_files || s.workspace.recovery?.active)) {
    return show('请先完成工作区待办', '离线模拟：请先处理草稿、审批和恢复记录，再切换连接。')
  }
  const notice = replacing ? '原临时地址和该连接的完整访问将失效。' : ''
  switch (action) {
    case 'fixed-create': {
      const { wrap, select } = makeSelect(
        '选择重启后的恢复策略（离线模拟）',
        FIXED_POLICIES,
        'forward',
        policy => fixedPolicyHint(policy, false),
      )
      show(
        `创建固定连接（模拟） · ${s.title}`,
        `离线模拟：${notice}将开放以下工具：${visible.join('、')}。\n纯内存演示，不发网络请求、不写本地持久化、不写入系统剪贴板；重启均不恢复完整访问或窗口共享。\n创建后将模拟 Gemini 已读取工具清单并进入「等待本机批准」，以便演示首次核对。`,
        '模拟创建',
        () => {
          const policy = select.value
          if (replacing) disconnectServer(s)
          s._demoFixedAddr = makeFixedAddr(id)
          s._demoFixedApproved = false
          s.fixed = makeFixed({ saved: true, policy, phase: 'waiting' })
          s.public = true
          state.tunnel = { mode: 'managed' }
          s.workspace_link = makeFixedLink(s, false)
          state.logs.unshift({ time: nowTime(), id, event: `已创建固定连接（模拟 · ${FIXED_POLICY_NAMES[policy]} · 待首次核对）` })
        },
        wrap,
      )
      return
    }
    case 'fixed-approve': {
      const firstCheck = !s._demoFixedApproved
      show(
        `${firstCheck ? '首次核对并允许访问（模拟）' : '允许本次访问（模拟）'} · ${s.title}`,
        `离线模拟核对：原模拟固定地址保持不变，将允许调用以下工具：${visible.join('、')}。\n当前恢复策略：${FIXED_POLICY_NAMES[s.fixed.policy]}（重启均不恢复完整访问或窗口共享）。`,
        '模拟允许访问',
        () => {
          s._demoFixedApproved = true
          s.fixed.phase = 'active'
          s.public = true
          state.tunnel = { mode: 'managed' }
          s.workspace_link = makeFixedLink(s, true)
          state.logs.unshift({
            time: nowTime(),
            id,
            event: firstCheck ? '已完成固定连接首次核对并允许访问（模拟）' : '已允许固定连接本次访问（模拟）',
          })
        },
      )
      return
    }
    case 'fixed-pause':
      show(
        `暂停固定连接（模拟） · ${s.title}`,
        '离线模拟：暂停后原模拟固定地址立即停止外部访问，清除未应用草稿、待审批请求与完整访问；保留固定记录，重启不会自动恢复。',
        '模拟暂停',
        () => {
          if (s.workspace_link?.fixed) {
            disconnectServer(s)
            if (s.workspace) s.workspace.pending = []
          }
          s.fixed.phase = 'paused'
          state.logs.unshift({ time: nowTime(), id, event: '已暂停固定连接（模拟）' })
        },
      )
      return
    case 'fixed-resume': {
      const approved = Boolean(s._demoFixedApproved)
      show(
        `恢复固定连接（模拟） · ${s.title}`,
        approved
          ? `离线模拟：${notice}沿用原模拟固定地址立即按当前工具清单恢复访问：${visible.join('、')}（不恢复完整访问或窗口共享）。`
          : `离线模拟：${notice}该模拟地址尚未完成首次核对，恢复转发后将进入「等待本机批准」，请点「允许本次访问」完成首次核对。`,
        '模拟恢复',
        () => {
          if (replacing) disconnectServer(s)
          s.fixed.phase = approved ? 'active' : 'waiting'
          s.public = true
          state.tunnel = { mode: 'managed' }
          s.workspace_link = makeFixedLink(s, approved)
          state.logs.unshift({
            time: nowTime(),
            id,
            event: approved ? '已恢复固定连接（模拟）' : '已恢复固定连接转发，等待首次核对（模拟）',
          })
          if (full) return () => perform('workspace-mode:full', id)
        },
      )
      return
    }
    case 'fixed-settings': {
      const { wrap, select } = makeSelect(
        '重启后的恢复策略（离线模拟）',
        FIXED_POLICIES,
        s.fixed.policy,
        policy => fixedPolicyHint(policy, s.fixed.phase === 'paused'),
      )
      show(
        `恢复设置（模拟） · ${s.title}`,
        '离线模拟：仅修改内存中的策略，不写磁盘。在固定连接生效后点「重启」可演示不同策略。单独停止服务会暂停固定连接，重新启动后需手动恢复。',
        '模拟保存策略',
        () => {
          s.fixed.policy = select.value
          state.logs.unshift({ time: nowTime(), id, event: `固定连接策略改为：${FIXED_POLICY_NAMES[select.value]}（模拟）` })
        },
        wrap,
      )
      return
    }
    case 'fixed-copy': {
      s._demoFixedAddr ??= makeFixedAddr(id)
      const box = document.createElement('div')
      box.className = 'demo-extra'
      box.style.cssText = 'display:grid;gap:6px;margin-top:12px;padding:10px;border:1px solid #d2dceb;border-radius:8px;background:#f7faff;max-width:100%;box-sizing:border-box;'
      const tag = document.createElement('span')
      tag.textContent = '模拟占位地址（未复制到系统剪贴板）：'
      tag.style.cssText = 'font-size:12px;color:#576986;'
      const code = document.createElement('code')
      code.textContent = s._demoFixedAddr
      code.style.cssText = 'font-size:12px;color:#16243d;word-break:break-all;'
      box.append(tag, code)
      show(
        `查看模拟固定地址 · ${s.title}`,
        `离线模拟：不会读取或写入系统剪贴板，也不指向任何真实公网服务。\n当前状态：${FIXED_PHASE_NAMES[s.fixed.phase] || s.fixed.phase} · 策略：${FIXED_POLICY_NAMES[s.fixed.policy]}`,
        undefined,
        undefined,
        box,
      )
      return
    }
    case 'fixed-switch': {
      const targets = switchTargets(s)
      if (!targets.length) {
        show(
          `切换固定连接工作区（模拟） · ${s.title}`,
          '离线模拟：当前没有可切换的空闲工作区。\n请先通过「添加服务 → 添加本地目录」新增演示工作区，或先关闭另一个工作区的公网访问/固定连接后再试。',
        )
        return
      }
      const { wrap, select } = makeSelect(
        '选择新的目标工作区（离线模拟）',
        targets.map(item => [item.id, `${item.title}（${exposedTools(item).length} 项工具）`]),
        targets[0].id,
        targetId => {
          const item = server(targetId)
          return item ? `目标工具（模拟）：${exposedTools(item).join('、')}` : ''
        },
      )
      show(
        `切换固定连接目标（模拟） · ${s.title}`,
        '离线模拟：原模拟固定地址保持不变并改指向所选工作区，旧工作区授权、待审批与完整访问立即结束，新工作区按常规权限生效。',
        '模拟切换',
        () => {
          const target = server(select.value)
          if (!target) return
          const policy = s.fixed.policy
          const addr = s._demoFixedAddr ?? makeFixedAddr(id)
          disconnectServer(s)
          if (s.workspace) s.workspace.pending = []
          s.fixed = makeFixed()
          delete s._demoFixedAddr
          delete s._demoFixedApproved
          disconnectServer(target)
          target._demoFixedAddr = addr
          target._demoFixedApproved = true
          target.fixed = makeFixed({ saved: true, policy, phase: 'active' })
          target.public = true
          state.tunnel = { mode: 'managed' }
          target.workspace_link = makeFixedLink(target, true)
          state.logs.unshift({ time: nowTime(), id: target.id, event: `固定连接已从「${s.title}」切换至「${target.title}」（模拟）` })
          return () => demo.select(target.id)
        },
        wrap,
      )
      return
    }
    case 'fixed-reset':
      show(
        `重置固定地址（模拟） · ${s.title}`,
        '离线模拟：旧模拟地址立即失效，生成新的内存占位地址（不写入系统剪贴板），清除旧授权与完整访问，并进入「等待本机批准」重新首次核对。',
        '模拟重置',
        () => {
          disconnectServer(s)
          if (s.workspace) s.workspace.pending = []
          s._demoFixedAddr = makeFixedAddr(id)
          s._demoFixedApproved = false
          s.fixed.phase = 'waiting'
          s.public = true
          state.tunnel = { mode: 'managed' }
          s.workspace_link = makeFixedLink(s, false)
          state.logs.unshift({ time: nowTime(), id, event: '已重置固定连接地址（模拟 · 待首次核对）' })
        },
      )
      return
    case 'fixed-forget':
      show(
        `删除固定连接（模拟） · ${s.title}`,
        '离线模拟：删除内存中的固定连接记录并撤销当前授权，原模拟地址永久失效；本机演示服务与文件保留。',
        '模拟删除',
        () => {
          if (s.workspace_link?.fixed) {
            disconnectServer(s)
            if (s.workspace) s.workspace.pending = []
          }
          s.fixed = makeFixed()
          delete s._demoFixedAddr
          delete s._demoFixedApproved
          state.logs.unshift({ time: nowTime(), id, event: '已删除固定连接（模拟）' })
        },
      )
      return
  }
}

function perform(action, id) {
  if (!controls(id).includes(action)) return
  const s = server(id)
  if ((action.startsWith('fixed-') || (action === 'connect' && s?.workspace_link?.fixed)) && s?.fixed) {
    performFixed(action === 'connect' ? 'fixed-approve' : action, s)
    return
  }
  if (action.startsWith('workspace-mode:') && s?.workspace) {
    const mode = action.slice('workspace-mode:'.length)
    if (s.workspace.review_mode === mode) return
    if (mode === 'full') {
      if (s.fixed?.saved && !s.public && controls(id).includes('fixed-resume')) return performFixed('fixed-resume', s, true)
      const approve = s.workspace_link?.fixed && !s.workspace_link.active
      return show(
        `开启完整访问 · ${s.title}`,
        `离线演示：${approve ? '同时批准固定连接。' : ''}仅为本次连接开启完整访问，暂停或重启后结束。持有地址的人可直接执行 PowerShell。`,
        '模拟开启完整访问',
        () => {
          if (approve) {
            s._demoFixedApproved = true
            s.fixed.phase = 'active'
            s.workspace_link = makeFixedLink(s, true)
          }
          s.workspace.review_mode = 'full'
          s.workspace.full_access_target = 'link'
          state.logs.unshift({ time: nowTime(), id, event: '已切换为完整访问（演示）' })
        },
      )
    }
    s.workspace.review_mode = mode
    s.workspace.full_access_target = null
    const label = mode === 'auto' ? '自动审核' : '要求审核'
    state.logs.unshift({ time: nowTime(), id, event: `已切换为${label}` })
    demo.update(state)
    return
  }
  if (action.startsWith('workspace-tool:') && s?.workspace) {
    const tool = action.slice('workspace-tool:'.length)
    const enabled = s.allowed.includes(tool)
    const applyToggle = () => {
      const next = new Set(s.allowed)
      if (enabled) next.delete(tool)
      else next.add(tool)
      s.allowed = s.tools.map(item => item.name).filter(name => next.has(name))
      s.tools_revision++
      updateBindings(item => item.workspaces.includes(s.id), 'changed')
      if (s.public || s.fixed?.saved) disconnectServer(s, nextChangedPhase(s))
      state.logs.unshift({ time: nowTime(), id, event: `${enabled ? '停用' : '启用'}工作区工具 ${tool}` })
    }
    if (s.public) {
      return show(
        `${enabled ? '停用' : '启用'} ${tool} · ${s.title}`,
        '调整工作区工具权限将撤销当前模拟公网连接并丢弃未应用的草稿。',
        '模拟修改',
        applyToggle,
      )
    }
    applyToggle()
    syncLibrary(state)
    demo.update(state)
    return
  }
  const visible = exposedTools(s)
  const operations = {
    folder: ['添加本地目录', '添加一个名为「会议资料」的演示工作区。', '模拟添加'],
    json: ['粘贴 JSON', '导入一个虚构的图表服务。', '模拟导入'],
    import: ['从 Codex 导入', '导入一个虚构的笔记服务。', '模拟导入'],
    start: ['启动服务', '启动后可测试连接；已暂停的固定连接需手动恢复。', '模拟启动'],
    restart: ['重启服务', '重启将撤销这项服务的公网授权并丢弃未应用的草稿；固定连接按所选恢复策略处理。', '模拟重启'],
    stop: ['停止服务', '以此为主要工作区的地址会暂停。其他组合地址只会暂时隐藏此资源。原单服务授权将断开。', '模拟停止'],
    remove: [s?.workspace ? '删除工作区' : '删除服务', '仅移除演示配置与相关绑定。删除主要工作区或最后一项资源会暂停对应地址。', '模拟删除'],
    probe: ['测试连接', `本机可见 ${visible.length} 个工具。未调用业务工具。`],
    network: ['重新检测', '模拟 Tailscale 重新连接。', '模拟检测'],
    disconnect: ['关闭公网访问', '公网访问将失效，未应用的草稿会丢失。本机服务继续运行。', '模拟关闭'],
    publish: ['开启公网访问', `将开放以下工具：${visible.join('、')}。`, '模拟开启'],
    issue: ['生成连接地址', '模拟 Gemini 已读取工具清单，下一步需要核对授权。', '模拟生成'],
    connect: ['核对授权', `允许 Gemini 使用以下工具：${s?.workspace_link?.tools.join('、')}。`, '模拟授权'],
    approval: ['查看申请', '申请新建「会议纪要.txt」，内容为“周五讨论下周计划”。', '模拟批准'],
    draft: ['预览草稿', '笔记.md：将标题改为“迭代计划”。\n任务.md：增加“整理界面反馈”。', '模拟应用'],
    recovery: ['查看恢复', '检测到一次未完成的修改，可将演示文件恢复至修改前的状态。', '模拟恢复'],
  }
  const entry = operations[action]
  if (!entry) return
  const [title, text, label] = entry
  show(s ? `${title} · ${s.title}` : title, text, label, label && (() => {
    let index = state.servers.length + 1
    while (state.servers.some(item => item.id === `${action}-${index}`)) index++
    const key = `${action}-${index}`
    switch (action) {
      case 'folder':
        state.servers.push(service(key, '会议资料', tools, 2, { workspace: makeWorkspace() }))
        break
      case 'json':
      case 'import':
        state.servers.push(service(key, action === 'json' ? '图表服务' : '笔记服务', ['list_items'], 0, { state: 'stopped' }))
        break
      case 'remove':
        state.servers = state.servers.filter(item => item !== s)
        if (s.aggregate) state.library.gateway = null
        delete state.library.overrides[s.id]
        for (const row of Object.values(state.library.overrides)) delete row[`mcp:${s.id}`]
        state.library.revision++
        removeBinding(s.workspace ? 'workspaces' : 'services', s.id)
        break
      case 'start':
        s.state = 'running'
        break
      case 'stop':
      case 'restart': {
        const keepPhase = s.fixed?.saved && ['paused', 'changed', 'error'].includes(s.fixed.phase)
          ? s.fixed.phase
          : null
        const recover = action === 'restart' && s.workspace_link?.fixed && !keepPhase
        const next = action === 'stop' && s.fixed?.phase !== 'error' ? 'paused' : (keepPhase ?? 'offline')
        disconnectServer(s, next)
        updateBindings(item => item.workspaces[0] === s.id, action)
        s.calls = []; s.call_count = 0; s.call_revision++
        if (s.workspace) s.workspace.pending = []
        s.state = action === 'stop' ? 'stopped' : 'running'
        if (recover) applyFixedRecoveryPolicy(s)
        break
      }
      case 'network':
        state.base = 'example.test'; state.tunnel = { mode: 'idle' }
        break
      case 'disconnect':
        disconnectServer(s, s.fixed?.saved ? 'paused' : undefined)
        break
      case 'publish':
        s.public = true; state.tunnel = { mode: 'managed' }
        break
      case 'issue':
        s.workspace_link = { active: false, seen: true, expires: deadline(), tools: exposedTools(s) }
        break
      case 'connect':
        s.workspace_link.active = true; s.workspace_link.expires = deadline()
        break
      case 'approval':
        s.workspace.pending.shift()
        break
      case 'draft':
        s.workspace_link.changed_files = 0
        break
      case 'recovery':
        s.workspace.recovery.active = false
        break
    }
    state.logs.unshift({ time: nowTime(), id: id ?? key, event: title })
  }))
}

function library(change, workspace, revision) {
  const lib = state.library
  if (!lib || lib.revision !== revision) return
  if (change.action === 'create') {
    if (lib.gateway && server(lib.gateway)) {
      demo.select(lib.gateway)
      return
    }
    const id = 'global-mcp'
    state.servers.push(service(id, '全局扩展入口', [], 0, { aggregate: true }))
    lib.gateway = id
    lib.revision++
    syncLibrary(state)
    state.logs.unshift({ time: nowTime(), id, event: '已创建全局扩展入口（演示）' })
    demo.update(state)
    queueMicrotask(() => demo.select(id))
    return
  }
  if (change.action === 'import') {
    const parsed = parseSkillMarkdown(change.text)
    if (parsed.error) {
      show('模拟导入 Skill 失败', parsed.error)
      return
    }
    if (lib.skills.some(item => item.name === parsed.name)) {
      show('模拟导入 Skill 失败', `已存在同名 Skill「${parsed.name}」。`)
      return
    }
    lib.skills.push({ name: parsed.name, description: parsed.description, enabled: false })
    lib.revision++
    syncLibrary(state)
    state.logs.unshift({ time: nowTime(), id: 'library', event: `已导入 Skill：${parsed.name}（默认关闭）` })
    demo.update(state)
    return true
  }
  if (change.action === 'remove' && change.key.startsWith('skill:')) {
    const name = change.key.slice('skill:'.length)
    const index = lib.skills.findIndex(item => item.name === name)
    if (index < 0) return
    const wasGlobal = lib.skills[index].enabled
    lib.skills.splice(index, 1)
    removeBinding('skills', name)
    for (const s of state.servers) {
      if (s.aggregate && wasGlobal && (s.public || s.fixed?.saved)) disconnectServer(s, nextChangedPhase(s))
      if (s.workspace && (s.public || s.fixed?.saved)) {
        const prevMode = lib.overrides[s.id]?.[change.key]
        if (prevMode === 'on' || (prevMode !== 'off' && wasGlobal)) disconnectServer(s, nextChangedPhase(s))
      }
    }
    for (const wsId of Object.keys(lib.overrides)) {
      delete lib.overrides[wsId][change.key]
      if (!Object.keys(lib.overrides[wsId]).length) delete lib.overrides[wsId]
    }
    lib.revision++
    syncLibrary(state)
    state.logs.unshift({ time: nowTime(), id: 'library', event: `已删除 Skill：${name}` })
    demo.update(state)
    return
  }
  if (change.action === 'set') {
    const isMcp = change.key.startsWith('mcp:')
    const isSkill = change.key.startsWith('skill:')
    if (!isMcp && !isSkill) return
    const targetName = change.key.slice(isMcp ? 4 : 6)
    const item = isMcp
      ? lib.services.find(entry => entry.id === targetName)
      : lib.skills.find(entry => entry.name === targetName)
    if (!item) return
    if (!workspace) {
      const next = change.mode === 'on'
      if (item.enabled === next) return
      item.enabled = next
      for (const s of state.servers) {
        if (!s.public && !s.fixed?.saved) continue
        if (s.aggregate) disconnectServer(s, nextChangedPhase(s))
        else if (s.workspace && !lib.overrides[s.id]?.[change.key]) disconnectServer(s, nextChangedPhase(s))
      }
      lib.revision++
      syncLibrary(state)
      state.logs.unshift({ time: nowTime(), id: 'library', event: `${next ? '启用' : '关闭'}全局扩展：${targetName}` })
      demo.update(state)
      return
    }
    const ws = server(workspace)
    if (!ws?.workspace) return
    const prevEffective = effectiveEnabled(lib, change.key, item.enabled, workspace)
    if (change.mode === 'inherit') {
      if (lib.overrides[workspace]) {
        delete lib.overrides[workspace][change.key]
        if (!Object.keys(lib.overrides[workspace]).length) delete lib.overrides[workspace]
      }
    } else {
      lib.overrides[workspace] ??= {}
      lib.overrides[workspace][change.key] = change.mode
    }
    const nextEffective = effectiveEnabled(lib, change.key, item.enabled, workspace)
    if (prevEffective !== nextEffective && (ws.public || ws.fixed?.saved)) disconnectServer(ws, nextChangedPhase(ws))
    lib.revision++
    syncLibrary(state)
    state.logs.unshift({ time: nowTime(), id: workspace, event: `更新工作区扩展覆盖：${targetName}` })
    demo.update(state)
  }
}

function dedupeIds(list, allowedIds) {
  if (!Array.isArray(list)) return []
  const seen = new Set()
  const out = []
  for (const raw of list) {
    if (typeof raw !== 'string' || !raw || seen.has(raw) || !allowedIds.has(raw)) continue
    seen.add(raw)
    out.push(raw)
    if (out.length >= MAX_ADDR_GROUP) break
  }
  return out
}

function removeBinding(kind, id) {
  const affected = state.addresses.items.filter(item => item[kind].includes(id))
  for (const item of affected) {
    const primary = kind === 'workspaces' && item.workspaces[0] === id
    item[kind] = item[kind].filter(key => key !== id)
    if (primary || !(item.workspaces.length + item.services.length + item.skills.length)) pauseAddress(item)
    if (!item.workspaces.length) {
      item.mode = 'ask'
      item.remember = false
    }
  }
  if (affected.length) state.addresses.revision++
}

function updateBindings(matches, event) {
  const affected = state.addresses.items.filter(item => item.phase !== 'paused' && matches(item))
  for (const item of affected) {
    pauseAddress(item)
    if (event === 'restart') item.phase = item.policy === 'auto' ? 'active' : 'offline'
    if (event === 'changed') item.phase = 'changed'
  }
  if (affected.length) state.addresses.revision++
}

function pauseAddress(item) {
  item.phase = 'paused'
  item.full = false
  if (!item.remember && item.mode === 'full') item.mode = 'ask'
}

function validateAddressFields(change, existing) {
  const addr = state.addresses
  const name = typeof change.name === 'string' ? change.name.trim() : ''
  if (!name || name.length > 64) return { error: '请输入 1–64 字的固定地址名称。' }
  const rawSlug = typeof change.slug === 'string' ? change.slug.trim() : ''
  let slug = rawSlug
  if (!slug) {
    slug = existing ? existing.slug : `demo-${++addrSeq}`
    while (!existing && addr.items.some(item => item.slug === slug)) {
      slug = `demo-${++addrSeq}`
    }
  } else {
    if (!ADDR_SLUG_RE.test(slug)) {
      return { error: '短路径须以小写英文字母起头，仅含小写字母、数字或短横线（1–32 位）。' }
    }
    if (ADDR_RESERVED_SLUGS.has(slug)) {
      return { error: `短路径「${slug}」为系统保留路径，请更换其他名称。` }
    }
    if (addr.items.some(item => item.slug === slug && (!existing || item.id !== existing.id))) {
      return { error: `短路径「${slug}」已被其他固定地址使用。` }
    }
  }
  if (!existing && typeof change.key === 'string' && change.key.length > 0) {
    // Validate custom key transiently; never retain, echo or log any part of it.
    if (
      !ADDR_KEY_RE.test(change.key)
      || new Set(change.key).size < 10
      || ADDR_WEAK_REPEAT_RE.test(change.key)
    ) {
      return { error: '自定义密钥须为 43 位高熵 URL 安全随机字符（A-Z、a-z、0-9、-、_），避免重复或弱规律。' }
    }
  }
  const wsSet = new Set(addr.workspaces.map(opt => opt.id))
  const svcSet = new Set(addr.services.map(opt => opt.id))
  const skillSet = new Set(addr.skills.map(opt => opt.id))
  const workspaces = dedupeIds(change.workspaces, wsSet)
  const services = dedupeIds(change.services, svcSet)
  const skills = dedupeIds(change.skills, skillSet)
  if (workspaces.length + services.length + skills.length === 0) {
    return { error: '请至少选择一个有效的工作区、MCP 服务或 Skill。' }
  }
  const rawMode = change.mode === 'auto' || change.mode === 'full' ? change.mode : 'ask'
  const mode = workspaces.length > 0 ? rawMode : 'ask'
  const remember = mode === 'full' ? Boolean(change.remember) : false
  const policy = change.policy === 'auto' ? 'auto' : 'manual'
  return { name, slug, workspaces, services, skills, mode, remember, policy }
}

async function address(change) {
  const addr = state.addresses
  if (!addr || !change || typeof change !== 'object') return false
  syncAddresses(state)
  if (change.action === 'add-workspace') {
    const nextNum = wsDemoSeq + 1
    const title = `演示目录 ${nextNum}`
    return confirmDialog(
      '添加演示工作区（模拟）',
      `离线模拟：将在当前页面内存中新建工作区「${title}」并自动选中，不读取本机文件，也不改变固定地址版本号。`,
      '模拟添加工作区',
      () => {
        wsDemoSeq++
        const id = `ws-demo-${wsDemoSeq}`
        state.servers.push(service(id, title, tools, 4, { workspace: makeWorkspace() }))
        state.logs.unshift({ time: nowTime(), id, event: `已新建演示工作区「${title}」（模拟）` })
        return id
      },
    )
  }
  if (change.revision !== addr.revision) return false
  const findItem = () => addr.items.find(item => item.id === change.id)
  switch (change.action) {
    case 'create': {
      const parsed = validateAddressFields(change, null)
      if (parsed.error) {
        await confirmDialog('创建固定地址失败（模拟）', `离线模拟校验未通过：${parsed.error}`)
        return false
      }
      const hadCustomKey = typeof change.key === 'string' && change.key.length > 0
      const primaryTitle = parsed.workspaces.length
        ? (addr.workspaces.find(opt => opt.id === parsed.workspaces[0])?.title ?? parsed.workspaces[0])
        : '无（纯扩展）'
      return confirmDialog(
        `创建固定地址（模拟） · ${parsed.name}`,
        `离线模拟：短路径 /${parsed.slug} · 主工作区：${primaryTitle} · 资源：${parsed.workspaces.length} 工作区 / ${parsed.services.length} MCP / ${parsed.skills.length} Skill。\n审核：${ADDR_MODE_NAMES[parsed.mode]} · 恢复策略：${ADDR_POLICY_NAMES[parsed.policy]}。\n纯内存演示，不发请求、不写持久化、不读取或写入剪贴板${hadCustomKey ? '；自定义密钥仅做格式校验，不会保留或回显' : ''}。${parsed.mode === 'full' ? '\n确认后，本次将模拟开启完整访问。' : ''}`,
        '模拟创建',
        () => {
          const item = {
            id: `addr-${++addrSeq}`,
            name: parsed.name,
            slug: parsed.slug,
            tail: makeDemoTail(),
            workspaces: parsed.workspaces,
            services: parsed.services,
            skills: parsed.skills,
            mode: parsed.mode,
            remember: parsed.remember,
            policy: parsed.policy,
            phase: 'active',
            full: parsed.mode === 'full',
            count: 0,
            success: 0,
            last: null,
            elapsed: 0,
            top: [],
          }
          addr.items.unshift(item)
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已创建固定地址「${item.name}」（/${item.slug} · 模拟）` })
          return true
        },
      )
    }
    case 'edit': {
      const existing = findItem()
      if (!existing) return false
      const parsed = validateAddressFields(change, existing)
      if (parsed.error) {
        await confirmDialog('保存固定地址失败（模拟）', `离线模拟校验未通过：${parsed.error}`)
        return false
      }
      const slugChanged = parsed.slug !== existing.slug
      const primaryTitle = parsed.workspaces.length
        ? (addr.workspaces.find(opt => opt.id === parsed.workspaces[0])?.title ?? parsed.workspaces[0])
        : '无（纯扩展）'
      return confirmDialog(
        `保存固定地址修改（模拟） · ${parsed.name}`,
        `离线模拟：${slugChanged ? `短路径将从 /${existing.slug} 变更为 /${parsed.slug}，模拟地址会随之变化。\n` : ''}主工作区：${primaryTitle} · 资源：${parsed.workspaces.length} 工作区 / ${parsed.services.length} MCP / ${parsed.skills.length} Skill。\n审核：${ADDR_MODE_NAMES[parsed.mode]} · 恢复策略：${ADDR_POLICY_NAMES[parsed.policy]}。`,
        '模拟保存',
        () => {
          existing.name = parsed.name
          existing.slug = parsed.slug
          existing.workspaces = parsed.workspaces
          existing.services = parsed.services
          existing.skills = parsed.skills
          existing.mode = parsed.mode
          existing.remember = parsed.remember
          existing.policy = parsed.policy
          if (existing.phase !== 'paused') existing.phase = 'active'
          existing.full = parsed.mode === 'full' && existing.phase === 'active'
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已更新固定地址「${existing.name}」（/${existing.slug} · 模拟）` })
          return true
        },
      )
    }
    case 'copy': {
      const item = findItem()
      if (!item) return false
      const box = document.createElement('div')
      box.className = 'demo-extra'
      box.style.cssText = 'display:grid;gap:6px;margin-top:12px;padding:10px;border:1px solid #d2dceb;border-radius:8px;background:#f7faff;max-width:100%;box-sizing:border-box;'
      const tag = document.createElement('span')
      tag.textContent = '离线模拟占位地址（未读取或写入系统剪贴板）：'
      tag.style.cssText = 'font-size:12px;color:#576986;'
      const code = document.createElement('code')
      code.textContent = `https://demo-only.example.invalid/${item.slug}/sim-demo-${item.tail}`
      code.style.cssText = 'font-size:12px;color:#16243d;word-break:break-all;'
      box.append(tag, code)
      await confirmDialog(
        `查看模拟固定地址 · ${item.name}`,
        `离线模拟：仅展示虚构占位地址，不会读取或写入系统剪贴板，也不指向任何真实公网服务。\n当前状态：${ADDR_PHASE_NAMES[item.phase] || item.phase} · 尾号：••••${item.tail}`,
        undefined,
        undefined,
        box,
      )
      return false
    }
    case 'pause': {
      const item = findItem()
      if (!item || item.phase === 'paused') return false
      return confirmDialog(
        `暂停固定地址（模拟） · ${item.name}`,
        `离线模拟：暂停后「${item.name}」（/${item.slug}）立即停止模拟访问并结束当前完整访问状态，保留配置与尾号以便随时启用。`,
        '模拟暂停',
        () => {
          pauseAddress(item)
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已暂停固定地址「${item.name}」（模拟）` })
          return true
        },
      )
    }
    case 'resume': {
      const item = findItem()
      if (!item || item.phase === 'active') return false
      if (item.workspaces.length && server(item.workspaces[0])?.state !== 'running') {
        show('主要工作区未启动', '请先启动主要工作区，或编辑地址并将其他工作区设为主要。', '')
        return false
      }
      return confirmDialog(
        `启用固定地址（模拟） · ${item.name}`,
        `离线模拟：恢复「${item.name}」（/${item.slug}）的模拟访问。${item.workspaces.length && item.mode === 'full' ? '完整访问不会自动恢复，启用后需另点「确认完整访问」。' : ''}`,
        '模拟启用',
        () => {
          item.phase = 'active'
          item.full = false
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已启用固定地址「${item.name}」（模拟）` })
          return true
        },
      )
    }
    case 'reset': {
      const item = findItem()
      if (!item) return false
      return confirmDialog(
        `重置密钥（模拟） · ${item.name}`,
        `离线模拟：原模拟尾号 ••••${item.tail} 立即失效，将生成新的演示尾号并暂停地址（不写入系统剪贴板）。`,
        '模拟重置密钥',
        () => {
          item.tail = makeDemoTail(item.tail)
          pauseAddress(item)
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已重置固定地址「${item.name}」的模拟密钥（新尾号 ••••${item.tail}）` })
          return true
        },
      )
    }
    case 'delete': {
      const index = addr.items.findIndex(item => item.id === change.id)
      if (index < 0) return false
      const item = addr.items[index]
      return confirmDialog(
        `删除固定地址（模拟） · ${item.name}`,
        `离线模拟：仅从当前页面内存中删除「${item.name}」（/${item.slug}），绑定的工作区、MCP 服务与 Skill 均保留。`,
        '模拟删除',
        () => {
          addr.items.splice(index, 1)
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已删除固定地址「${item.name}」（模拟）` })
          return true
        },
      )
    }
    case 'full': {
      const item = findItem()
      if (!item || !item.workspaces.length || item.mode !== 'full') return false
      if (item.phase !== 'active') {
        await confirmDialog(
          `请先启用固定地址 · ${item.name}`,
          `离线模拟：固定地址「${item.name}」当前处于「${ADDR_PHASE_NAMES[item.phase] || item.phase}」，请先启用后再确认开启完整访问。`,
        )
        return false
      }
      return confirmDialog(
        `确认完整访问（模拟） · ${item.name}`,
        `离线模拟高风险确认：仅为当前会话开启「${item.name}」的完整访问能力（覆盖 ${item.workspaces.length} 个工作区）。暂停、重置密钥或重启后自动结束。`,
        '模拟确认完整访问',
        () => {
          item.full = true
          addr.revision++
          state.logs.unshift({ time: nowTime(), id: 'addresses', event: `已确认固定地址「${item.name}」本次完整访问（模拟）` })
          return true
        },
      )
    }
    default:
      return false
  }
}

const demo = DeskPierOverview.mount(document.getElementById('preview'), state, {
  logo: '../gateway/static/gateway.ico',
  controls,
  perform,
  library,
  address,
  async listCalls(id) {
    const s = server(id)
    return { revision: s.call_revision, rows: structuredClone(s.calls) }
  },
  clearCalls(id, revision) {
    const s = server(id)
    if (!s || s.call_revision !== revision) return
    s.calls = []; s.call_count = 0; s.call_revision++
    demo.update(state)
  },
  setTools(id, names, revision) {
    const s = server(id)
    if (!s || s.workspace || s.state !== 'running' || s.tools_revision !== revision) return
    s.allowed = names
    s.tools_revision++
    updateBindings(item => item.services.includes(s.id), 'changed')
    disconnectServer(s, nextChangedPhase(s))
    syncLibrary(state)
    state.logs.unshift({ time: nowTime(), id, event: '工具授权已更新' })
    demo.update(state)
  },
  simulate(kind) { state = sample(kind); demo.update(state) },
})
dialog.querySelector('#dismiss').onclick = () => {
  clearDialogExtra()
  dialog.close()
  settleDialog(false)
}
dialog.addEventListener('close', () => {
  clearDialogExtra()
  settleDialog(false)
})
