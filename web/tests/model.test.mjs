import { test } from 'node:test'
import assert from 'node:assert/strict'
import { project } from '../src/model.ts'

const service = { id: 'notes', title: '项目笔记', state: 'running', public: true, linked: false,
  allowed: ['read_text', 'removed'], tools: [{ name: 'read_text', description: 'PRIVATE_DESC' }, { name: 'write_text' }],
  workspace: { pending: [], review_mode: 'ask', path: 'PRIVATE_PATH' } }
const active = { active: true, seen: true, expires: null, id: 'PRIVATE_ID' }
const view = (fields = {}, env = {}) => project({ version: '1.8.0', base: 'PRIVATE_URL',
  tunnel: { mode: 'managed' }, servers: [{ ...service, ...fields }], logs: [], ...env }, 1000)

test('tool editor requires a versioned non-workspace snapshot and never receives raw tool details', () => {
  const row = view({ workspace: null, tools_revision: 34 }).rows[0]
  assert.deepEqual(row.permissions, { revision: 34, published: true, tools: [
    { name: 'read_text', enabled: true }, { name: 'write_text', enabled: false },
  ] })
  assert.equal(view({ tools_revision: 34 }).rows[0].permissions, null)
  for (const value of [undefined, null, 'PRIVATE_REVISION', -1, 3.5]) {
    assert.equal(view({ workspace: null, tools_revision: value }).rows[0].permissions, null)
  }
})

test('call history projects counters only for a running ordinary service', () => {
  const fields = { workspace: null, call_count: 3, call_revision: 8, call_running: true, rows: ['PRIVATE_VALUE'] }
  const row = view(fields).rows[0]
  assert.deepEqual(row.calls, { count: 3, revision: 8, running: true })
  assert.doesNotMatch(JSON.stringify(row), /PRIVATE/)
  for (const override of [{ workspace: service.workspace }, { state: 'stopped' }, { call_count: -1 },
    { call_count: '3' }, { call_revision: null }, { call_revision: 1.5 }]) {
    assert.equal(view({ ...fields, ...override }).rows[0].calls, null)
  }
  assert.equal(view({ workspace: null }).rows[0].calls, null)
})

test('public route, listed, active and expired are distinct; OAuth also counts', () => {
  assert.equal(view().authorized, 0)
  const link = { ...active, active: false }
  const waiting = view({ workspace_link: link })
  assert.equal(waiting.rows[0].remote, '待本机确认')
  assert.equal(waiting.attention, 1)
  assert.equal(view({ workspace_link: active }).authorized, 1)
  assert.equal(view({ workspace_link: { ...active, expires: 1000 } }).rows[0].remote, '已过期')
  assert.equal(view({ workspace_link: { ...active, expires: 1000 } }).authorized, 0)
  assert.equal(view({ linked: true }).authorized, 1)
  assert.equal(view({ public: false, linked: true }).authorized, 0)
  assert.equal(view({ state: 'stopped', linked: true }).authorized, 0)
})

test('do not infer an active Funnel from a DNS name or a saved authorization', () => {
  assert.equal(view({}, { tunnel: { mode: 'idle' } }).forwarding, false)
  assert.equal(view({}, { tunnel: null }).forwarding, false)
  assert.equal(view({}, { tunnel: { mode: 'external' } }).forwarding, true)
  assert.equal(view({}, { base: null }).forwarding, false)
  assert.match(view({}, { tunnel: { mode: 'idle', error: 'PRIVATE_ERROR' } }).tunnel, /异常/)
})

test('count actual available tools; omit local paths, link IDs, URLs, pending contents and tool descriptions', () => {
  const data = view({ workspace_link: active, workspace: { ...service.workspace, pending: [{id: 'PRIVATE_ITEM'}] } })
  assert.deepEqual(data.rows[0].tools, ['read_text'])
  assert.equal(data.rows[0].total, 2)
  assert.equal(data.attention, 1)
  assert.doesNotMatch(JSON.stringify(data), /PRIVATE/)
})

test('surface recovery, error, pending handshake and missing services', () => {
  assert.equal(view({ workspace: { ...service.workspace, recovery: { unreadable: true } } }).attention, 1)
  assert.equal(view({ state: 'error' }).attention, 1)
  assert.equal(view({ course_link: { active: false, seen: false, last_error: { status: 403 } } }).rows[0].remote, '验证失败 · 403')
  assert.equal(view({ workspace_link: { progress: 'initialize' } }).rows[0].remote, '握手中')
  assert.equal(view({}, { servers: [] }).rows.length, 0)
})

test('issues coexist in priority order, action uses the first title and attention counts services', () => {
  const urgent = { ...service,
    workspace: { ...service.workspace, recovery: { active: true }, pending: [{ id: 'ONE' }, { id: 'TWO' }] },
    workspace_link: { ...active, expires: 1200, tools: ['draft_status', 'client_only'], changed_files: 2 } }
  const data = view({}, { servers: [urgent, { ...service, id: 'quiet', title: '无待办' }] })
  const row = data.rows[0]
  assert.deepEqual(row.issues.map(issue => issue.kind), ['recovery', 'approval', 'draft'])
  assert.equal(row.issues[1].title, '2 条待审批')
  assert.equal(row.action, row.issues[0].title)
  assert.equal(data.attention, 1)
  assert.equal(row.expires, 1200)
  assert.deepEqual(row.linkTools, ['draft_status', 'client_only'])
  assert.notStrictEqual(row.linkTools, urgent.workspace_link.tools)
  for (const issue of row.issues) {
    assert.ok(issue.title.length > 0)
    assert.ok(issue.hint.length > 0)
    assert.doesNotMatch(issue.hint, /前往原控制台/)
  }
})

test('expired links suppress their own approval and draft, not valid local pending', () => {
  const workspace = { ...service.workspace, recovery: { active: true }, pending: [{ id: 'PRIVATE_REQUEST', public: true }] }
  const row = view({ workspace, workspace_link: { ...active, expires: 1000, tools: ['read_text'], changed_files: 3 } }).rows[0]
  assert.deepEqual(row.issues.map(issue => issue.kind), ['recovery', 'expired'])
  assert.equal(row.action, '待恢复')
  assert.equal(row.remote, '已过期')
  assert.equal(row.authorized, false)
  assert.equal(row.expires, null)
  assert.equal(row.linkTools, null)
  const mixed = view({
    workspace: { ...service.workspace, pending: [
      { id: 'PRIVATE_REMOTE', public: true }, { id: 'PRIVATE_LOCAL', public: false },
    ] },
    workspace_link: { ...active, expires: 1000, tools: ['read_text'], changed_files: 3 },
  }).rows[0]
  assert.deepEqual(mixed.issues.map(issue => issue.kind), ['approval', 'expired'])
  assert.equal(mixed.issues[0].title, '1 条待审批')
  assert.doesNotMatch(JSON.stringify(mixed), /PRIVATE/)
  const withoutRecovery = view({ workspace_link: { ...active, active: false, seen: true, expires: 999 } }).rows[0]
  assert.deepEqual(withoutRecovery.issues.map(issue => issue.kind), ['expired'])
  assert.equal(withoutRecovery.action, '重新连接')
})

test('link expiry and actual tools distinguish confirmation, handshake, course and OAuth', () => {
  const waiting = view({ workspace_link: { active: false, seen: true, expires: 1001, progress: 'listed',
    tools: ['client_only'], changed_files: 2 } }).rows[0]
  assert.deepEqual(waiting.issues.map(issue => issue.kind), ['connect'])
  assert.equal(waiting.issues[0].hint, '核对实际工具，确认后再授权。')
  assert.equal(waiting.expires, 1001)
  assert.deepEqual(waiting.linkTools, ['client_only'])
  const handshake = view({ workspace_link: { active: false, seen: false, expires: 1200, progress: 'initialize',
    tools: ['read_text'] } }).rows[0]
  assert.deepEqual(handshake.issues, [])
  assert.equal(handshake.expires, 1200)
  assert.equal(handshake.linkTools, null)
  const course = view({ adapter: 'xuexitong', workspace_link: null, course_link: { ...active, expires: 1500 } }).rows[0]
  assert.deepEqual(course.linkTools, ['get_courses'])
  assert.equal(course.expires, 1500)
  const oauth = view({ linked: true, workspace_link: { ...active, expires: 1500, tools: ['client_only'], changed_files: 1 } }).rows[0]
  assert.equal(oauth.remote, '已配对')
  assert.equal(oauth.expires, null)
  assert.equal(oauth.linkTools, null)
  assert.deepEqual(oauth.issues, [])
  const closed = view({ public: false, workspace_link: { ...active, expires: 1500 } }).rows[0]
  assert.equal(closed.expires, null)
  assert.equal(closed.linkTools, null)
  const noLink = view({ workspace_link: null, course_link: null }).rows[0]
  assert.equal(noLink.remote, '待接入')
  assert.equal(noLink.authorized, false)
  assert.equal(noLink.expires, null)
  assert.equal(noLink.linkTools, null)
  assert.deepEqual(noLink.issues, [])
})

test('verification and service failures have generic actionable issues', () => {
  const failed = view({ workspace_link: { active: false, seen: false, expires: 1200, progress: 'waiting',
    tools: ['read_text'], last_error: { status: 403, method: 'PRIVATE_METHOD' } } }).rows[0]
  assert.equal(failed.remote, '验证失败 · 403')
  assert.deepEqual(failed.issues.map(issue => issue.kind), ['verification'])
  assert.equal(failed.action, '检查连接')
  assert.equal(failed.expires, 1200)
  assert.equal(failed.linkTools, null)
  const serviceError = view({ state: 'error', error: 'PRIVATE_BACKEND',
    workspace: { ...service.workspace, recovery: { active: true, unreadable: true }, pending: [{ id: 'PRIVATE_REQUEST' }] } }).rows[0]
  assert.deepEqual(serviceError.issues.map(issue => issue.kind), ['recovery', 'approval', 'service'])
  assert.equal(serviceError.issues[0].title, '检查恢复记录')
  for (const issue of [...failed.issues, ...serviceError.issues]) assert.doesNotMatch(issue.hint, /前往原控制台/)
  assert.doesNotMatch(JSON.stringify(failed), /PRIVATE/)
  assert.doesNotMatch(JSON.stringify(serviceError), /PRIVATE/)
})

test('new issue, expiry and link tool projections do not retain private state', () => {
  const data = view({
    error: 'PRIVATE_BACKEND',
    workspace: { ...service.workspace, path: 'PRIVATE_PATH',
      pending: [{ id: 'PRIVATE_REQUEST', command: 'PRIVATE_COMMAND', path: 'PRIVATE_PATH' }] },
    workspace_link: { ...active, id: 'PRIVATE_NONCE', log_folder: 'PRIVATE_LOG_PATH', expires: 1200,
      tools: ['read_text', 'client_only'], changed_files: 1, last_error: { status: 500, method: 'PRIVATE_METHOD' } },
  }, { base: 'PRIVATE_URL', tunnel: { mode: 'managed', error: 'PRIVATE_TUNNEL' },
    logs: [{ time: 'now', id: 'notes', event: '服务已启动' }] })
  assert.deepEqual(data.rows[0].issues.map(issue => issue.kind), ['approval', 'draft'])
  assert.equal(data.rows[0].expires, 1200)
  assert.deepEqual(data.rows[0].linkTools, ['read_text', 'client_only'])
  assert.doesNotMatch(JSON.stringify(data), /PRIVATE/)
})

test('expired requests are not actionable even if a stale poll still includes them', () => {
  const pending = [{ id: 'PAST', expires: 999 }, { id: 'BOUNDARY', expires: 1000 },
    { id: 'LIVE', expires: 1001, public: false }]
  const data = view({ workspace: { ...service.workspace, pending } })
  assert.equal(data.rows[0].action, '1 条待审批')
  assert.equal(view({ workspace: { ...service.workspace, pending: pending.slice(0, 2) } }).attention, 0)
  const closed = view({ public: false, workspace: { ...service.workspace, pending: [
    { public: true, expires: 1001 }, { public: false, expires: 1001 },
  ] } })
  assert.equal(closed.rows[0].action, '1 条待审批')
})

test('workspace detail projects available tools and safe status summaries only', () => {
  const workspace = {
    ...service.workspace, review_mode: 'full', full_access_target: 'link', full_access_id: 'PRIVATE_SESSION',
    write_tools: ['write_text', 'edit_text', 'missing_write'],
    agent_tools: ['request_shell', 'request_test_job', 'missing_agent'],
    history: [{ path: 'PRIVATE_HISTORY', diff: 'PRIVATE_DIFF' }], command_count: 4,
    recovery: { active: true, unreadable: false, count: 2, error: 'PRIVATE_RECOVERY' },
    pending: [
      { id: 'PRIVATE_REMOTE', public: true, expires: 1001, command: 'PRIVATE_COMMAND' },
      { id: 'PRIVATE_LOCAL', public: false, expires: 1002, path: 'PRIVATE_PENDING_PATH' },
      { id: 'PRIVATE_EXPIRED', public: true, expires: 999 },
    ],
  }
  const row = view({
    workspace,
    tools: [{ name: 'read_text', description: 'PRIVATE_DESC' }, { name: 'write_text' }, { name: 'edit_text' },
      { name: 'request_shell' }, { name: 'request_test_job' }],
    allowed: ['read_text', 'write_text', 'request_shell', 'request_test_job', 'removed'],
    workspace_link: { ...active, expires: 1200, changed_files: 2 },
  }).rows[0]
  assert.equal(row.workspace.mode, 'full')
  assert.equal(row.workspace.fullAccess, 'link')
  assert.deepEqual(row.workspace.modes, ['ask', 'auto', 'full'])
  assert.deepEqual(row.workspace.writeTools, [
    { name: 'write_text', enabled: true }, { name: 'edit_text', enabled: false },
  ])
  assert.deepEqual(row.workspace.capabilities, [
    { name: 'request_shell', enabled: true }, { name: 'request_test_job', enabled: true },
  ])
  assert.deepEqual(row.workspace.pending, { total: 2, local: 1, remote: 1 })
  assert.equal(row.workspace.draftFiles, 2)
  assert.equal(row.workspace.history, 1)
  assert.equal(row.workspace.commands, 4)
  assert.deepEqual(row.workspace.recovery, { status: 'active', count: 2 })
  assert.doesNotMatch(JSON.stringify(row), /PRIVATE|missing_write|missing_agent/)
})

test('workspace modes and optional summaries follow the current snapshot without private fallbacks', () => {
  const row = view({ workspace: {
    ...service.workspace, review_mode: 'auto', write_tools: ['removed'], agent_tools: ['removed'],
    command_count: -2, recovery: { active: false, count: 'PRIVATE_COUNT' },
  } }).rows[0].workspace
  assert.equal(row.mode, 'auto')
  assert.deepEqual(row.modes, ['ask', 'auto'])
  assert.deepEqual(row.writeTools, [])
  assert.deepEqual(row.capabilities, [])
  assert.equal(row.history, null)
  assert.equal(row.commands, null)
  assert.deepEqual(row.recovery, { status: 'none', count: null })
  assert.equal(row.fullAccess, null)
  assert.doesNotMatch(JSON.stringify(row), /PRIVATE/)
  const local = view({ workspace: { ...service.workspace, review_mode: 'full', full_access_target: 'local' } }).rows[0].workspace
  assert.equal(local.mode, 'ask')
  assert.equal(local.fullAccess, 'local')
  assert.deepEqual(local.modes, ['ask', 'auto', 'full'])
})

test('global gateway, source permission and workspace projections keep secrets and native tools separate', () => {
  const library = { revision: 1, gateway: 'all',
    services: [{ id: 'demo', title: 'Demo', running: true, count: 1, enabled: true, path: 'PRIVATE_PATH' }],
    skills: [{ name: 'intro', description: '简介', enabled: false, sealed: 'PRIVATE_SEALED', text: 'PRIVATE_BODY' }],
    overrides: { notes: { 'mcp:demo': 'off', 'skill:intro': 'on', 'skill:PRIVATE': 'on' }, PRIVATE: {} } }
  const summary = view({ extensions: ['list_skills', 'read_skill'] }, { library })
  assert.deepEqual(summary.rows[0].tools, ['read_text', 'list_skills', 'read_skill'])
  assert.deepEqual(summary.library.overrides, { notes: { 'mcp:demo':'off', 'skill:intro':'on' } })
  assert.doesNotMatch(JSON.stringify(summary), /PRIVATE/)
  const leaf = { workspace: null, public: false, extensions: ['read_skill'], tools_revision: 4, shared_public: true }
  assert.deepEqual(view(leaf).rows[0].tools, ['read_text'])
  assert.equal(view(leaf).rows[0].permissions.published, true)
  const group = view({ ...leaf, aggregate:true, tools:[], allowed:[] }).rows[0]
  assert.equal(group.permissions, null)
  assert.deepEqual(group.tools, ['read_skill'])
})

test('fixed connection whitelists only saved, policy and phase without leaking secrets or affecting legacy rows', () => {
  const legacy = view().rows[0]
  assert.equal(legacy.fixed, null)
  assert.equal(legacy.fixedLink, false)

  const row = view({
    fixed: {
      saved: true,
      policy: 'forward',
      phase: 'active',
      revision: 9,
      tools: ['PRIVATE_FIXED_TOOL'],
      value: 'https://PRIVATE.example.invalid/session/PRIVATE_SECRET',
      token: 'PRIVATE_TOKEN',
      error: 'PRIVATE_FIXED_ERROR',
    },
    workspace_link: { ...active, fixed: true, tools: ['read_text'] },
  }).rows[0]
  assert.deepEqual(row.fixed, { saved: true, policy: 'forward', phase: 'active' })
  assert.equal(row.fixedLink, true)
  assert.equal(row.authorized, true)
  assert.doesNotMatch(JSON.stringify(row), /PRIVATE/)

  for (const invalid of [
    undefined,
    null,
    'PRIVATE',
    { saved: 'yes', policy: 'manual', phase: 'none' },
    { saved: true, policy: 'PRIVATE_POLICY', phase: 'active' },
    { saved: true, policy: 'auto', phase: 'PRIVATE_PHASE' },
  ]) {
    const out = view({ fixed: invalid }).rows[0]
    assert.equal(out.fixed, null)
    assert.doesNotMatch(JSON.stringify(out), /PRIVATE/)
  }
})

test('fixed waiting and expired links avoid misleading users to recreate temporary links', () => {
  const initial = view({
    fixed: { saved: true, policy: 'auto', phase: 'waiting' },
    workspace_link: { active: false, seen: false, expires: null, fixed: true, tools: ['read_text'] },
  }).rows[0]
  assert.equal(initial.remote, '等待 Gemini 读取清单')
  assert.deepEqual(initial.issues, [])
  const waiting = view({
    fixed: { saved: true, policy: 'forward', phase: 'waiting' },
    workspace_link: { active: false, seen: true, expires: 1200, progress: 'listed', fixed: true, tools: ['read_text'] },
  }).rows[0]
  assert.equal(waiting.fixedLink, true)
  assert.equal(waiting.remote, '等待本机批准')
  assert.deepEqual(waiting.issues.map(i => i.kind), ['connect'])
  assert.equal(waiting.issues[0].title, '允许本次访问')
  assert.match(waiting.issues[0].hint, /无需重建临时地址/)
  assert.doesNotMatch(waiting.issues[0].hint, /重新生成临时连接/)

  const waitingNoLink = view({
    fixed: { saved: true, policy: 'forward', phase: 'waiting' },
    workspace_link: null,
  }).rows[0]
  assert.equal(waitingNoLink.remote, '等待本机批准')
  assert.deepEqual(waitingNoLink.issues.map(i => i.kind), ['connect'])
  assert.match(waitingNoLink.issues[0].hint, /无需重建临时地址/)

  const expiredFixed = view({
    fixed: { saved: true, policy: 'manual', phase: 'offline' },
    workspace_link: { ...active, fixed: true, expires: 1000, tools: ['read_text'] },
  }).rows[0]
  assert.equal(expiredFixed.fixedLink, true)
  assert.deepEqual(expiredFixed.issues.map(i => i.kind), ['expired'])
  assert.equal(expiredFixed.issues[0].title, '恢复固定连接')
  assert.doesNotMatch(expiredFixed.issues[0].hint, /重新生成临时连接/)
  assert.match(expiredFixed.issues[0].hint, /无需重建临时地址/)
})

test('named addresses use a safe projection and independent public approval lifetimes', () => {
  const entry = { id: 'abc', name: '工作', slug: 'work', tail: '0123', key: 'PRIVATE_KEY', base: 'PRIVATE_URL',
    workspaces: ['notes'], services: [], skills: [], mode: 'full', policy: 'manual', remember: false,
    phase: 'active', full: true, count: 2, success: 1, elapsed: 5, last: 300, top: ['read_text · 2'] }
  const addresses = { revision: 3, items: [entry], services: [], skills: [], ticket: 'PRIVATE',
    workspaces: [{ id: 'notes', title: '笔记', running: true, path: 'PRIVATE_PATH' }] }
  const data = view({ public: false, workspace_link: { ...active, expires: 900 },
    workspace: { ...service.workspace, pending: [{ public: true, address: '工作', expires: 1100 },
      { public: true, address: '工作', expires: 999 }, { public: true }] } }, { addresses })
  assert.equal(data.addresses.items[0].tail, '0123')
  assert.equal(data.rows[0].authorized, true)
  assert.deepEqual(data.rows[0].workspace.pending, { total: 1, local: 0, remote: 1 })
  assert.doesNotMatch(JSON.stringify(data), /PRIVATE/)
  assert.equal(view().addresses, null)
  assert.equal(view({}, { addresses: { ...addresses, revision: -3 } }).addresses, null)
})

test('a stopped or unverified secondary stays associated but never counts as authorized', () => {
  const item = { id: 'pair', name: '双项目', slug: 'dev', tail: '1234', workspaces: ['main', 'notes'],
    services: [], skills: [], top: [], phase: 'active', mode: 'ask', full: false }
  const viewWith = (state, unavailable) => view({ public: false, state }, { addresses: {
    revision: 1, workspaces: [], services: [], skills: [], items: [{ ...item, unavailable }],
  } })
  for (const data of [viewWith('stopped'), viewWith('running', ['notes', 'PRIVATE_UNKNOWN'])]) {
    assert.equal(data.rows[0].authorized, false)
    assert.deepEqual(data.rows[0].attached, ['双项目'])
    assert.doesNotMatch(JSON.stringify(data), /PRIVATE/)
  }
  assert.equal(viewWith('running', []).rows[0].authorized, true)
})

test('native Skill bindings require a Skill row and a public base for public status', () => {
  const entry = { id: 'solo', name: 'Skill only', slug: 'solo', tail: '1234', workspaces: [], services: [],
    skills: ['notes'], mode: 'ask', policy: 'manual', phase: 'active', top: [], full: false }
  const addresses = { revision: 1, workspaces: [], services: [], skills: [], items: [entry] }
  const skill = { workspace: null, public: false, skill: true }
  const local = view(skill, { addresses, localAddressesOnly: true, base: null })
  assert.deepEqual(local.rows[0].attached, ['Skill only'])
  assert.equal(local.rows[0].remote, '仅本机地址')
  assert.equal(local.authorized, 0)
  assert.equal(view(skill, { addresses }).authorized, 1)
  assert.deepEqual(view({ public: false }, { addresses }).rows[0].attached, [])
})

test('native fixed routes do not claim remote authorization before managed forwarding is ready', () => {
  const item = { id:'a', name:'work', slug:'folder', tail:'abcd', services:[], skills:[], workspaces:['notes'], phase:'active', mode:'ask', top:[], full:false }
  const addresses = { revision:3, workspaces:[], services:[], skills:[], items:[item] }
  const data = mode => view({public:false}, {addresses, base:'configured', managedBase:true, tunnel:{mode}})
  assert.equal(data('idle').authorized, 0)
  assert.equal(data('idle').rows[0].remote, '等待转发')
  assert.equal(data('starting').authorized, 0)
  assert.equal(data('managed').authorized, 1)
})
