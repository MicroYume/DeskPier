'use strict';
const $ = (selector) => document.querySelector(selector);
const icons = {
  folder: 'M3 5h7l2 3h9v12H3zM3 11h18',
  history: 'M3 11a9 9 0 1 1 2 7M3 4v7h6M12 7v5l3 2',
  help: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M9 9a3 3 0 1 1 5 2.3c-1.5 1.2-2 1.1-2 2.7m0 3v.2',
  plus: 'M5 12h14M12 5v14',
  x: 'M6 6l12 12M18 6 6 18',
  box: 'm12 2 9 5v10l-9 5-9-5V7l9-5Zm0 10 9-5m-9 5L3 7m9 5v10M7.5 4.5l9 5',
  school: 'm2 9 10-5 10 5-10 5L2 9Zm4 2v6q6 5 12 0v-6m4-2v7',
  server: 'M3 4h18v6H3zM3 14h18v6H3zM6 7h1m-1 10h1',
  restart: 'M3 11a9 9 0 1 1 2.7 7.5M3 4v7h7',
  stop: 'M6 6h12v12H6z',
  play: 'M6 4v16l13-8z',
  link: 'M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2m3 4a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2',
  copy: 'M9 9h11v12H9zM5 15H3V3h11v2',
  key: 'M21 7a5 5 0 1 1-10 0 5 5 0 0 1 10 0Zm-9 4L3 20v1h4l2-2v-2h2l3-4',
  globe: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M2 12h20M12 2Q3 12 12 22 21 12 12 2',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 6 6',
  code: 'm7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16',
};
const icon = (name) =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${icons[name]}"/></svg>`;
document.querySelectorAll('[data-icon]').forEach((el) => (el.innerHTML = icon(el.dataset.icon)));
const escapeText = (text) =>
  String(text).replace(
    /[&<>"']/g,
    (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch],
  );
const states = {
  running: '运行中',
  stopped: '已停止',
  starting: '启动中',
  stopping: '正在停止',
  error: '连接失败',
};
const risky = new Set([
  'login',
  'logout',
  'start_studying',
  'stop_studying',
  'study_chapter',
  'answer_video_quiz',
  'save_homework',
  'archive_completed_notice',
]);
const dialog = $('#dialog');
let state,
  selected,
  timer,
  busy = false,
  previous = '',
  search = '',
  previews = [];
let auth = sessionStorage.getItem('admin');
let unloading = false;
window.addEventListener('pagehide', () => {
  unloading = true;
});
window.addEventListener('pageshow', () => {
  unloading = false;
});
const current = () => state?.servers.find((b) => b.id === selected);
const allowed = (b) => b.tools.filter((t) => b.allowed.includes(t.name)).map((t) => t.name);
const endpoint = (b, remote = false) =>
  remote ? `${state.base}/mcp/${b.public_id ?? b.id}` : `${state.local}/mcp/${b.id}`;

function toast(message) {
  const el = $('#toast');
  el.textContent = message;
  el.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (el.hidden = true), 3600);
}
function modal(title, body, owner = null) {
  if (draftView && owner !== draftView) clearDraftView(false);
  if (reviewView && owner !== reviewView) clearReviewView(false);
  if (recoveryView && owner !== recoveryView) clearRecoveryView(false);
  $('#modal-title').textContent = title;
  $('#content').innerHTML = body;
  if (!dialog.open) dialog.showModal();
}
function lock() {
  $('#workspace').hidden = true;
  $('#locked').hidden = false;
  $('#network').className = 'status error';
  $('#network').textContent = '未连接';
  auth = null;
  if (!unloading) sessionStorage.removeItem('admin');
  dialog.close();
}
async function api(action, data = {}, token = auth) {
  const response = await fetch('/api/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token },
    body: JSON.stringify(data),
  });
  if (response.status === 401) {
    lock();
    throw Error('请从本机重新打开面板。');
  }
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '操作失败，请重试。');
  return result;
}
function toggle(op, name, checked, disabled = false, index = '') {
  return `<label class="switch"><input role="switch" type="checkbox" aria-label="${escapeText(name)}" data-toggle="${op}" data-index="${escapeText(index)}" ${checked ? 'checked' : ''} ${disabled ? 'disabled' : ''}><span></span></label>`;
}
function tools(b) {
  const running = b.state === 'running';
  const count = allowed(b).length;
  const allOn = count === b.tools.length;
  const bulk = running && b.tools.length
    ? `<div class="row between tool-master">
        <div><h3>开启全部工具</h3><p>仅此服务，包含搜索隐藏的工具。</p></div>
        <div class="row">${count && !allOn ? '<button class="plain" data-op="clear-tools">全部关闭</button>' : ''}
        ${toggle('all-tools', '开启全部工具', allOn)}</div></div>`
    : '';
  return `<section class="card"><div class="permission-head"><div><h2>工具权限 ${running ? `<span class="badge">${count} / ${b.tools.length} 已开放</span>` : ''}</h2>
    <p>${b.public ? '调整权限会撤销当前公网连接。' : '开启后，持有凭证的客户端即可发现并调用该工具。'}</p></div>
    ${running && b.tools.length ? `<label class="search">${icon('search')}<input type="search" id="search" placeholder="搜索工具" aria-label="搜索工具" value="${escapeText(search)}"></label>` : ''}</div>
    ${bulk}
    ${
      !running
        ? `<div class="empty">${icon('server')}<h3>启动后加载工具清单</h3><p>${b.allowed.length ? '已保存的权限为 ' + b.allowed.map(escapeText).join('、') : '首次导入时，所有工具默认关闭。'}</p></div>`
        : b.tools
            .map(
              (t, i) =>
                `<div class="tool">${icon('code')}<div class="details"><code>${escapeText(t.name)}</code><p>${escapeText(t.description)}</p>${risky.has(t.name) ? '<span class="warning">涉及账号、提交或修改数据</span>' : ''}</div>${toggle('tool', t.name, b.allowed.includes(t.name), false, i)}</div>`,
            )
            .join('')
    }
    <div class="empty" id="no-results" hidden>${b.tools.length ? '没有匹配的工具' : '该服务未提供工具'}</div></section>`;
}
function filter() {
  let count = 0;
  document.querySelectorAll('.tool').forEach((el) => {
    el.hidden = !el.textContent.toLowerCase().includes(search.trim().toLowerCase());
    if (!el.hidden) count++;
  });
  $('#no-results').hidden = current().state !== 'running' || count > 0;
}
function pairingWarning(b) {
  const others = state.servers.filter((s) => s.public && s.id !== b.id).map((s) => s.id);
  if (!others.length) return '';
  return `「${others.join('、')}」也已开启公网访问。若 Gemini 提示验证网址，请只保留待配对服务的公网开关，再用原地址重试。关闭其他服务的公网访问会撤销其授权，下次使用需重新配对。`;
}
// Keep only the ID between steps. Manual selection is scoped to a short-lived dialog.
let manualClient = null;
let manualTimer;
function clearManualField() {
  clearTimeout(manualTimer);
  const field = $('#manual-value');
  if (!field) return;
  field.value = '';
  field.remove();
  dialog.close();
}
window.addEventListener('pagehide', clearManualField);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearManualField();
    clearDraftView();
    clearReviewView();
    clearRecoveryView();
  }
});
function selectManualValue(label, value) {
  modal(
    label,
    `<p>按 Ctrl+C 复制，只粘贴到 Gemini 的「其他設定」。请勿截图或分享。切换标签页、关闭弹窗或 30 秒后会清空此处。</p>
     <input id="manual-value" aria-label="${label}" readonly autocomplete="off" spellcheck="false">
     <div class="row actions"><button data-op="close">完成</button></div>`,
  );
  const field = $('#manual-value');
  field.value = value;
  field.focus();
  field.select();
  manualTimer = setTimeout(clearManualField, 30000);
}
function manualSetup(b) {
  if (!b.public || b.linked) return '';
  return `<details class="manual"><summary>手动配置 OAuth（可选）</summary>
    <p>网关支持自动注册，通常留空。仅在需要指定客户端时展开 Gemini 的「其他設定」，依次复制下方两项。请在 15 分钟内完成配对。</p>
    <div class="row"><button data-op="manual-id">${icon('copy')}复制客户端 ID</button><button data-op="manual-secret" ${manualClient?.id === b.id ? '' : 'disabled'}>${icon('copy')}复制客户端密码</button></div>
    <div class="row"><button class="plain" data-op="select-id">显示 ID 手动复制</button><button class="plain" data-op="select-secret" ${manualClient?.id === b.id ? '' : 'disabled'}>显示密码手动复制</button></div>
    <p id="manual-status" role="status">${manualClient?.id === b.id ? '把 ID 粘贴到「用戶端 ID」，再复制密码。' : '先复制客户端 ID。请勿填写本机密钥、账号密码或配对码。'}</p>
  </details>`;
}
// Keep the address only in the dialog that issued it, never in shared state or markup.
let pendingCopy = null;
function clearLinkCopy() {
  if (!pendingCopy) return;
  clearTimeout(pendingCopy.timer);
  pendingCopy = null;
  $('#content').replaceChildren();
  dialog.close();
}
dialog.addEventListener('close', () => {
  // The previous confirmation's close event can arrive after the next dialog opens.
  if (!dialog.open) {
    clearManualField();
    clearLinkCopy();
    clearJson();
    clearReview();
    clearDraftView(false);
    clearRecoveryView(false);
  }
});
window.addEventListener('pagehide', clearLinkCopy);
window.addEventListener('pagehide', clearJson);
window.addEventListener('pagehide', () => clearDraftView());
window.addEventListener('pagehide', () => clearRecoveryView());
const sessionLink = (b) => b?.workspace_link ?? b?.course_link;
const draftTools = (b) => b.workspace_link_tools.filter((name) => ['read_text', 'write_text', 'edit_text'].includes(name));
const advancedDraftTools = (b) => {
  const base = ['read_text', 'write_text', 'edit_text'];
  const available = draftTools(b);
  return base.every((name) => available.includes(name))
    ? [...base, 'draft_status', 'draft_batch']
    : [];
};
const hybridTools = (b) => Array.isArray(b.workspace_hybrid_link_tools)
  ? b.workspace_hybrid_link_tools
  : [];
function workspaceConnection(b) {
  const unified = hybridTools(b);
  return unified.length
    ? { mode: 'hybrid', tools: unified }
    : { mode: 'standard', tools: b.workspace_link_tools ?? [] };
}
function ordinaryWorkspaceBehavior(b, tools) {
  const requests = b.workspace?.write_tools.some((name) => tools.includes(name));
  return requests
    ? '普通模式：修改仍需逐条审批，不进入内存草稿，不能运行测试。'
    : '只读普通连接：只开放列出的读取工具，不提供文本修改、文件操作申请或运行测试。';
}
function hybridWorkspaceBehavior(tools) {
  const direct = [
    ['list_directory', '目录'],
    ['search_text', '搜索'],
    ['stat_path', '属性'],
  ].filter(([name]) => tools.includes(name)).map(([, label]) => label);
  const additions = [];
  if (direct.length) additions.push(`${direct.join('、')}直接查磁盘`);
  if (['make_directory', 'copy_file', 'move_file', 'trash_file'].some((name) => tools.includes(name)))
    additions.push('普通文件操作逐条审批');
  return `统一模式：文本修改可回读，本机预览后整组写入，授权结束丢弃未应用草稿${additions.length ? '；' + additions.join('；') : ''}。`;
}
function legacyHybridNotice(b) {
  return !Array.isArray(b.workspace_hybrid_link_tools) && advancedDraftTools(b).length === 5
    ? '当前后台未提供统一草稿清单，重启网关后才能启用统一内存草稿；本次仍可使用普通访问。'
    : '';
}
function workspaceGuide(b) {
  if (b.linked) return '当前工作区已完成 OAuth 配对，沿用已保存的应用即可，无需生成临时地址。';
  if (!b.public) return '请先在上方开启「Gemini 公网访问」并等待转发就绪，再按实际显示的连接方式操作。';
  if (b.workspace_link) return '当前已有工作区临时连接，请在下方查看状态、实际工具或撤销地址。';
  const connection = workspaceConnection(b);
  if (!connection.tools.length)
    return '当前权限没有可用于临时地址的工具，不会显示生成按钮。可使用「高级兼容连接」中的 OAuth，或调整权限后再连接。';
  const behavior = connection.mode === 'hybrid'
    ? hybridWorkspaceBehavior(connection.tools)
    : ordinaryWorkspaceBehavior(b, connection.tools);
  return `工作区推荐使用「生成 Gemini 连接地址」，无需额外增权。${behavior}${legacyHybridNotice(b)}保存应用后回本机选择访问时长。`;
}
function compatibilityGuide(b) {
  if (!b?.workspace) return '旧普通、基础草稿和批量草稿入口位于「兼容连接」；工作区 OAuth 地址和配对码位于「高级兼容连接」';
  const entries = [];
  if (!b.workspace_link && b.workspace_link_tools?.length)
    entries.push('旧普通、基础草稿和批量草稿入口位于「兼容连接」');
  if (b.public && !sessionLink(b))
    entries.push(b.linked
      ? '当前工作区已完成 OAuth 配对，地址和配对码直接显示在连接区域'
      : '工作区 OAuth 地址和配对码位于「高级兼容连接」');
  return entries.join('；');
}
const hasDraft = (link) => ['draft', 'hybrid'].includes(link?.mode);
let draftView = null;
let draftSequence = 0;
function draftRequestValid(request) {
  const backend = current();
  const link = backend?.workspace_link;
  return Boolean(
    backend?.id === request.id &&
    backend.state === 'running' &&
    backend.public &&
    hasDraft(link) &&
    link.active &&
    link.id === request.nonce &&
    (link.expires === null || link.expires * 1000 > Date.now())
  );
}
function clearDraftView(close = true) {
  const active = draftView || $('#draft-files') || $('.draft-diff');
  draftView = null;
  ++draftSequence;
  if (!active) return;
  $('#content').replaceChildren();
  if (close && dialog.open) dialog.close();
}
let recoveryView = null;
let recoverySequence = 0;
function recoveryRequestValid(request) {
  const backend = current();
  return Boolean(backend?.id === request.id && backend.workspace?.recovery?.active);
}
function clearRecoveryView(close = true) {
  const active = recoveryView || $('#recovery-files');
  recoveryView = null;
  ++recoverySequence;
  if (!active) return;
  $('#content').replaceChildren();
  if (close && dialog.open) dialog.close();
}
function temporaryLinkGuidance(link) {
  if (!link || link.active || link.seen || !link.progress) return '';
  const status = Number.isInteger(link.last_error?.status) ? link.last_error.status : null;
  const method = link.last_error?.method === 'HEAD' ? 'HEAD' : 'POST';
  if (status === 403)
    return `${method} 请求返回 HTTP 403。仅在 MCP 服务器网址栏粘贴完整地址，其他设置留空，再用原地址重试。`;
  const error = status ? `最近 ${method} 返回 HTTP ${status}。` : '';
  if (link.progress === 'waiting')
    return '尚未收到有效请求。核对完整临时地址和转发，在 Gemini 仅填写 MCP 服务器网址，其他设置留空。';
  if (link.progress === 'reached')
    return `${error}已到达临时地址，尚未收到初始化。请在 Gemini 用原地址重新连接。`;
  if (link.progress === 'initialize')
    return `${error}已收到初始化请求，正在等待读取工具清单。若长时间没有变化，请在 Gemini 用原地址重新连接。`;
  if (link.progress === 'initialized')
    return `${error}已收到初始化完成通知，正在等待工具清单。若长时间没有变化，请在 Gemini 用原地址重新连接。`;
  return '';
}
function linkDialogStatus(b, link) {
  if (link.seen)
    return b.workspace
      ? '收到工具清单请求。确认是你刚保存的应用后，再允许访问。'
      : '已收到工具清单请求。确认是你刚保存的应用后，再允许查询。';
  const guidance = temporaryLinkGuidance(link);
  return guidance
    ? guidance + '请在 15 分钟内完成授权。'
    : '等待 Gemini 读取工具清单。请在 15 分钟内完成授权。';
}
async function issueLink(id, autoCopy, tools, mode = 'standard', advanced = false) {
  const workspace = Boolean(tools);
  const { value, nonce } = await api(workspace ? 'workspace-link' : 'course-link', {
    id,
    confirm: tools ?? ['get_courses'],
    ...(workspace ? { mode, ...(advanced ? { advanced: true } : {}) } : {}),
  });
  let message = '点「显示地址」后按 Ctrl+C 手动复制。';
  if (autoCopy) {
    try {
      await navigator.clipboard.writeText(value);
      message = '已复制。如果粘贴后为空，请点「显示地址」手动复制。';
    } catch {
      message = '自动复制失败。' + message;
    }
  }
  await refresh();
  const link = sessionLink(current());
  if (!link || link.active || current().id !== id || (nonce && link.id !== nonce))
    throw Error('临时地址已失效，请重新生成。');
  const title = workspace
    ? (mode === 'hybrid' ? 'Gemini 工作区连接地址' : mode === 'draft' ? (advanced ? '批量草稿临时地址' : '内存草稿临时地址') : '工作区临时地址')
    : '学习通临时地址';
  const check = workspace
    ? `这 ${tools.length} 个工具 <code>${escapeText(tools.join('、'))}</code>`
    : '只有 <code>get_courses</code>';
  modal(
    title,
    `<p>${message}仅粘贴到 Gemini 的 MCP 服务器网址栏。关闭窗口后无法再次查看，请勿截图或分享。</p>
     <p>${geminiLink}，核对${check} 后保存应用，再回这里授权。</p>
     <p class="help-note" role="status" id="course-progress">${escapeText(linkDialogStatus(current(), link))}</p>
     <input id="course-address" aria-label="${title}" readonly autocomplete="off" spellcheck="false" hidden>
     <div class="row actions"><button id="reveal-address">显示地址</button><button data-op="close">完成</button><button class="primary" data-op="${workspace ? 'workspace-approve' : 'course-dialog-approve'}" id="link-approve" hidden>${workspace ? '选择访问时长' : '允许查询 1 小时'}</button></div>`,
  );
  pendingCopy = {
    nonce: link.id,
    timer: setTimeout(clearLinkCopy, link.expires * 1000 - Date.now()),
  };
  $('#reveal-address').onclick = (event) => {
    if (Date.now() >= link.expires * 1000) return clearLinkCopy();
    const field = $('#course-address');
    field.hidden = false;
    field.value = value;
    field.select();
    event.currentTarget.textContent = '全选地址';
  };
}
function updateLinkDialog() {
  if (!pendingCopy || !dialog.open) return;
  const link = sessionLink(current());
  if (!link || link.id !== pendingCopy.nonce) return;
  const progress = $('#course-progress');
  if (progress) progress.textContent = linkDialogStatus(current(), link);
  if (!link.seen || link.active) return;
  const approve = $('#link-approve');
  if (approve) approve.hidden = false;
}
function adapterOption(b) {
  if (!b.adapter_editable) return '';
  const on = b.adapter === 'xuexitong';
  return `<div class="row between gate"><div><h3>学习通模式</h3><p>${on ? '只开启 get_courses 后，可在公网连接中生成临时地址。' : '仅用于学习通课程查询。其他 MCP 请保持关闭。'}</p></div>${toggle('adapter', '学习通模式', on)}</div>`;
}
function approveWorkspaceLink(b) {
  const link = b.workspace_link;
  if (!link?.seen || link.active || (pendingCopy && pendingCopy.nonce !== link.id)) return;
  clearLinkCopy();
  const draft = hasDraft(link);
  const actual = link.tools ?? (link.mode === 'hybrid' ? hybridTools(b) : draft ? draftTools(b) : b.workspace_link_tools);
  // Static assets may update before the running gateway is restarted.
  if (!link.max_minutes)
    return confirmChange(
      '允许访问工作区 15 分钟？',
      `当前后台仅支持 15 分钟，重启网关后可选其他时长。持有完整地址的人都能访问 ${b.workspace.path} 的这些工具。${b.workspace_link_tools.join('、')}。修改仍需审批。`,
      '确认允许',
      () => api('workspace-approve', { id: b.id, nonce: link.id, confirm: b.workspace_link_tools }),
    );
  modal(
    '允许访问工作区？',
    `<div id="access-form">
      <strong>${escapeText(b.title)}</strong><code>${escapeText(b.workspace.path)}</code>
      <label for="access-duration">访问时长</label>
      <select id="access-duration">
        <option value="15" selected>15 分钟（默认）</option>
        <option value="60">1 小时</option><option value="240">4 小时</option><option value="480">8 小时</option>
        <option value="custom">自定义</option><option value="until_stop">直到服务停止</option>
      </select>
      <div id="custom-duration" hidden>
        <label for="access-minutes">自定义分钟数</label>
        <input id="access-minutes" type="number" inputmode="numeric" required min="1" max="${escapeText(link.max_minutes)}" step="1" autocomplete="off" placeholder="1 至 ${escapeText(link.max_minutes)}">
      </div>
      <p class="help-note" role="status" id="access-hint"></p>
      <p>请确认是你刚在 Gemini 保存的应用。任何持有完整地址的人都能使用以下工具，读取的内容可能发送给 Google。${link.mode === 'hybrid' ? hybridWorkspaceBehavior(actual) : draft ? '内存草稿可连续编辑和回读；在本机预览并确认后才会整组写入，授权结束会丢失未应用的草稿。' : ordinaryWorkspaceBehavior(b, actual)}</p>
      <code>${escapeText(actual.join('、'))}</code>
      <div class="row actions"><button data-op="close">取消</button><button class="primary" id="confirm">确认允许</button></div>
    </div>`,
  );
  const choice = $('#access-duration');
  const minutes = $('#access-minutes');
  const hint = $('#access-hint');
  const confirm = $('#confirm');
  function update() {
    const custom = choice.value === 'custom';
    const untilStop = choice.value === 'until_stop';
    $('#custom-duration').hidden = !custom;
    const duration = custom ? minutes.valueAsNumber : Number(choice.value);
    confirm.disabled = !untilStop && (!Number.isInteger(duration) || duration < 1 || duration > link.max_minutes);
    confirm.textContent = untilStop ? '允许到服务停止' : '确认允许';
    hint.classList.toggle('warning', untilStop || confirm.disabled);
    hint.textContent = untilStop
      ? '关闭网页不会撤销授权。停止或重启服务、关闭公网、改变工具权限或撤销地址后，访问立即失效。'
      : confirm.disabled
        ? `请输入 1 至 ${link.max_minutes} 之间的整数分钟。`
        : `从确认时开始计时，${duration} 分钟后自动失效。可随时撤销地址。`;
    return untilStop ? 'until_stop' : duration;
  }
  choice.onchange = update;
  minutes.oninput = update;
  update();
  confirm.onclick = () => {
    const duration = update();
    if (confirm.disabled) return;
    dialog.close();
    run(() => api('workspace-approve', {
      id: b.id,
      nonce: link.id,
      confirm: actual,
      mode: link.mode ?? 'standard',
      ...(link.advanced === true ? { advanced: true } : {}),
      duration,
    }));
  };
}
function workspaceLink(b) {
  const tools = b.workspace_link_tools;
  if (!b.workspace || !tools?.length) return '';
  const link = b.workspace_link;
  const title = `<h3 class="row">${icon('link')}Gemini 工作区连接</h3>`;
  if (!link) {
    const available = draftTools(b);
    const advanced = advancedDraftTools(b);
    const connection = workspaceConnection(b);
    const enabled = b.allowed.includes('read_text') && available.some((name) => ['write_text', 'edit_text'].includes(name));
    const advancedEnabled = advanced.length === 5;
    const behavior = connection.mode === 'hybrid'
      ? hybridWorkspaceBehavior(connection.tools)
      : ordinaryWorkspaceBehavior(b, connection.tools) + '沿用当前权限，无需为连接开启其他权限。';
    const legacy = legacyHybridNotice(b);
    return `<section class="manual course">${title}
    <p class="connection-behavior">${behavior}</p>
    ${legacy ? `<p class="warning">${legacy}</p>` : ''}
    <div class="row"><button class="primary" data-op="workspace-hybrid-link">生成 Gemini 连接地址</button></div>
    <details class="manual connection-tools"><summary>查看本次 ${connection.tools.length} 个工具</summary><p><code>${escapeText(connection.tools.join('、'))}</code></p></details>
    <details class="manual"><summary>兼容连接</summary>
      <p>仅在旧流程需要时选择。普通模式逐条审批；基础草稿连续编辑；批量草稿按 revision 防重放并原子提交一批文本修改。三者都不会自动应用草稿或增加权限。</p>
      <p>基础草稿：${available.length ? `<code>${escapeText(available.join('、'))}</code>` : '无'}。批量草稿：${advancedEnabled ? `<code>${escapeText(advanced.join('、'))}</code>` : '需三项文本权限全部开启'}。</p>
      <div class="row"><button data-op="workspace-link">生成普通临时地址</button>
      <button data-op="workspace-draft-link" ${enabled ? '' : 'disabled'}>使用内存草稿并生成地址</button>
      <button data-op="workspace-advanced-draft-link" ${advancedEnabled ? '' : 'disabled'}>使用批量草稿并生成地址</button></div>
    </details></section>`;
  }
  const end = link.expires === null
    ? null
    : new Date(link.expires * 1000).toLocaleString('zh-CN', { hour12: false });
  const validity = end ? `到 ${end} 自动失效` : '直到服务停止。关闭网页不会撤销授权';
  const status = link.active
    ? `已允许访问，${validity}。持有完整地址的人都能使用下方工具，请用完立即撤销。`
    : link.seen
      ? `已收到工具清单请求。确认你刚在 Gemini 保存了对应应用后，在 ${end} 前允许访问。`
      : `请在 ${end} 前保存 Gemini 应用并回到这里授权。现在只能查看工具说明。`;
  const draft = hasDraft(link);
  const actual = link.tools ?? (link.mode === 'hybrid' ? hybridTools(b) : draft ? draftTools(b) : tools);
  const behavior = link.mode === 'hybrid'
    ? hybridWorkspaceBehavior(actual)
    : draft
      ? (link.advanced ? '批量草稿：可查询真实进度、按版本防重放并原子批量修改；预览确认后才整组写入。' : '内存草稿：可连续编辑和回读；预览确认后才整组写入，授权结束会丢失未应用的草稿。')
      : ordinaryWorkspaceBehavior(b, actual);
  const progress = !link.active && !link.seen ? temporaryLinkGuidance(link) : '';
  return `<section class="manual course">${title}<p role="status">${status}</p>
    ${progress ? `<p class="help-note connection-progress" role="status">${escapeText(progress)}</p>` : ''}
    <p class="connection-behavior">${behavior}</p>
    <details class="manual connection-tools"><summary>查看本次 ${actual.length} 个工具</summary><p><code>${escapeText(actual.join('、'))}</code></p></details>
    ${draft && link.active ? `<div class="row"><button data-op="draft-preview">预览全部改动${link.changed_files ? `（${link.changed_files} 个文件）` : ''}</button></div>` : ''}
    <div class="row">${link.seen && !link.active ? '<button class="primary" data-op="workspace-approve">选择访问时长</button>' : ''}
    <button class="danger" data-op="workspace-revoke">${draft ? '丢弃草稿并撤销临时地址' : '撤销临时地址'}</button></div></section>`;
}
async function previewDraft(b) {
  const link = b.workspace_link;
  if (!link?.active || !hasDraft(link)) return clearDraftView();
  const request = { id: b.id, nonce: link.id, sequence: ++draftSequence };
  draftView = request;
  modal(
    '预览全部改动',
    `<p>正在读取本次链接的内存草稿。磁盘文件尚未改变。</p>`,
    request,
  );
  try {
    const result = await api('draft-preview', { id: b.id, nonce: link.id });
    await refresh();
    if (!dialog.open || draftView?.sequence !== request.sequence || draftView.nonce !== request.nonce)
      return;
    if (result.nonce !== request.nonce || !draftRequestValid(request)) return clearDraftView();
    const rows = result.files.map((item, index) =>
      `<details class="draft-file" ${index === 0 ? 'open' : ''}><summary><strong>${item.kind === 'created' ? '新建' : '修改'} · <code>${escapeText(item.path)}</code></strong></summary><pre class="draft-diff" data-index="${index}" tabindex="0" aria-label="${escapeText(item.path)} 的完整差异"></pre></details>`,
    ).join('');
    modal(
      `预览全部改动 · ${result.count} 个文件`,
      `<p>这里显示本次链接从磁盘原文到当前草稿的全部差异。关闭会保留草稿；只有点「应用全部改动」才会整组写入。</p>
       <div id="draft-files">${rows || '<p>当前没有文件差异。可继续编辑，或关闭后保留这个空草稿。</p>'}</div>
       <div class="row actions"><button data-op="close">关闭并保留草稿</button><button class="danger" data-op="workspace-revoke">丢弃草稿并撤销访问</button>${result.count && result.confirm ? '<button class="primary" id="apply-draft">应用全部改动</button>' : ''}</div>`,
      request,
    );
    result.files.forEach((item, index) => {
      renderDiff(document.querySelector(`.draft-diff[data-index="${index}"]`), item.diff);
    });
    if ($('#apply-draft'))
      $('#apply-draft').onclick = () => {
        if (draftView?.sequence !== request.sequence || !draftRequestValid(request)) return;
        clearDraftView();
        run(async () => {
          const done = await api('draft-apply', { id: request.id, nonce: request.nonce, confirm: result.confirm });
          toast(`已应用全部改动，写入 ${done.count} 个文件`);
        });
      };
  } catch (error) {
    if (draftView?.sequence !== request.sequence) return;
    clearDraftView();
    toast(error.message);
  }
}
function courseLink(b) {
  if (!b.course_link_available) return '';
  const link = b.course_link;
  const title = `<h3 class="row">${icon('link')}学习通临时连接</h3>`;
  if (!link)
    return `<section class="manual course">${title}
    <p>只查课程时，先生成临时地址，再到 Gemini 保存应用。回到这里允许查询后，就能使用 <code>get_courses</code>。此方式无需配对码。</p>
    <button class="primary" data-op="course-link">生成并复制临时地址</button></section>`;
  const end = new Date(link.expires * 1000).toLocaleTimeString('zh-CN', { hour12: false });
  const status = link.active
    ? `已允许查询课程，到 ${end} 自动失效。持有完整地址的人都能查询，用完请立即撤销。`
    : link.seen
      ? `已收到工具清单请求。确认 Gemini 只列出 get_courses 并保存应用后，在 ${end} 前点「允许查询 1 小时」。`
      : `请在 ${end} 前将临时地址粘贴到 Gemini 的 MCP 服务器网址栏，其他设置留空。当前不能查课程。`;
  const progress = !link.active && !link.seen ? temporaryLinkGuidance(link) : '';
  return `<section class="manual course">${title}<p role="status">${status}</p>
    ${progress ? `<p class="help-note connection-progress" role="status">${escapeText(progress)}</p>` : ''}
    <p>请核对网址开头为 <code>${escapeText(state.base)}/session/</code>。不要分享完整地址。</p>
    <div class="row">${link.seen && !link.active ? '<button class="primary" data-op="course-approve">允许查询 1 小时</button>' : ''}
    <button class="danger" data-op="course-revoke">撤销临时地址</button></div></section>`;
}
const geminiLink =
  '<a class="gemini-link" href="https://gemini.google.com/customize/connectors" target="_blank" rel="noopener noreferrer">打开 Gemini 连接工具</a>';
let tested = false;
let testedCount = 0;
let testedSignature = '';
let dismissed = false;
try {
  dismissed = localStorage.getItem('gateway.guide.dismissed') === '1';
} catch {
  /* Private browsing. */
}
function clearProbeResult() {
  tested = false;
  testedCount = 0;
  testedSignature = '';
}
function demoSignature(b) {
  return JSON.stringify([b.id, b.state, allowed(b), b.tools.map((tool) => [tool.name, tool.description])]);
}
function syncProbeResult() {
  const demo = state.servers.length === 1 && state.servers[0].id === 'demo' ? state.servers[0] : null;
  if (tested && (!demo || testedSignature !== demoSignature(demo))) clearProbeResult();
}
function wizardEligible(b) {
  return state.servers.length === 1 && b?.id === 'demo' && !b.public;
}
function onboarding(b) {
  if (dismissed || !wizardEligible(b)) return '';
  const note = '登录 Tailscale 后，再由你手动开启公网。';
  if (tested)
    return `<section class="first-run first-run-ready" aria-label="首次使用"><div><h3>测试通过，本机可见 ${testedCount} 个工具</h3><p>文件夹默认只读。导入的 MCP 服务需要手动启动。${note}</p></div>
    <div class="first-run-options" aria-label="添加服务方式">
      ${state.workspaces ? `<button class="primary" data-op="first-folder">${icon('folder')}添加本地目录</button>` : ''}
      ${state.json_import ? '<button data-op="add-first">粘贴 JSON 添加 MCP</button>' : ''}
      <button data-op="first-codex">从 Codex 导入</button>
    </div><div class="first-run-footer"><span>可跳过，之后从接入指南找回</span><button class="plain" data-op="dismiss">跳过</button></div></section>`;
  const probeLabel = b.state === 'running' ? '开始检测' : b.state === 'starting' ? '等待服务启动…' : '启动服务后检测';
  return `<section class="first-run" aria-label="首次使用"><div><h3>先用模拟服务检查本机连接</h3><p>离线虚构数据，无需登录或开启公网；只核对工具清单，不调用业务工具。本地目录默认只读；${note}</p></div>
    <div class="row"><button class="plain" data-op="dismiss">跳过</button><button class="primary" data-op="first-probe" ${b.state === 'running' ? '' : 'disabled'}>${probeLabel}</button></div></section>`;
}
function networkStep(b) {
  if (!state.tunnel) return '';
  const { mode, error } = state.tunnel;
  let notice = '';
  if (!b.public && (error || !state.base)) {
    notice = `<div class="network-help"><span>${escapeText(error || '安装并登录 Tailscale 后，在这里重新检测。')}</span><button data-op="network">重新检测</button></div>`;
  }
  if (b.public && !b.linked && !b.course_link_available && !b.workspace_link && !b.workspace) {
    notice = `<div class="next-step"><p>把公网地址粘贴到 Gemini 自定义应用。看到授权页后，回来生成配对码。</p>${geminiLink}</div>`;
  }
  if (b.public && b.workspace && !b.linked && !b.workspace_link && workspaceConnection(b).tools.length) {
    notice = `<div class="next-step"><p>使用下方推荐的「生成 Gemini 连接地址」，保存应用后回本机授权。</p>${geminiLink}</div>`;
  }
  if (b.public && sessionLink(b) && !sessionLink(b).active && !sessionLink(b).seen)
    notice = `<div class="next-step">${geminiLink}</div>`;
  if (mode === 'external' && b.public)
    notice += '<p>正在复用已存在的转发，请保留原转发窗口。关闭公网访问只会撤销网关授权。</p>';
  return notice;
}
function oauthControls(b) {
  if (!b.public || sessionLink(b)) return '';
  const controls = `<div class="endpoint remote"><code>${escapeText(endpoint(b, true))}</code><button class="plain" data-op="remote">复制公网地址</button><button class="primary" data-op="pair">生成配对码</button></div>${manualSetup(b)}`;
  if (b.workspace && !b.linked) {
    const recommendation = workspaceConnection(b).tools.length
      ? '推荐使用上方「生成 Gemini 连接地址」。'
      : '';
    return `<details class="manual"><summary>高级兼容连接</summary><p>OAuth 配对仅供旧客户端或需要账号授权的流程。${recommendation}</p>${controls}</details>`;
  }
  return b.course_link_available && !b.linked && state.tunnel
    ? `<details class="manual"><summary>使用 OAuth 配对</summary>${controls}</details>`
    : controls;
}
function connectGemini(b, names) {
  const id = b.id;
  const base = state.base;
  const others = state.servers.filter((s) => s.public && s.id !== id).map((s) => s.id);
  const manual = state.tunnel?.mode === 'idle' && others.length > 0;
  const automatic = state.tunnel && !manual;
  const message = `服务「${b.title}」将开放 ${names.join('、')}。调用结果会发送给 Google。${b.workspace ? `这可能包含 ${b.workspace.path} 内的文件名、搜索片段和文件内容。` : ''}${pairingWarning(b)}`;
  const route = () => api('public', { id, confirm: names });
  if (!automatic) return confirmChange('允许 Gemini 连接？', message, '开启路由', route);
  confirmChange(
    '连接 Gemini？',
    `${message} 网关将检查 ${base}，自动启动或复用 Tailscale 转发。关闭最后一个公网服务后，网关会停止自己启动的转发。`,
    '确认连接',
    async () => {
      const hint = $('.gate p');
      hint.textContent = '正在核对 Tailscale 和转发目标…';
      try {
        await api('connect', { id, base, confirm: names, others });
        toast('转发已就绪，请在 Gemini 中完成连接');
      } finally {
        previous = '';
      }
    },
  );
  if (state.tunnel.mode === 'idle') {
    $('#confirm').insertAdjacentHTML('beforebegin', '<button id="manual-route">手动转发</button>');
    $('#manual-route').onclick = () =>
      confirmChange(
        '仅开启公网路由？',
        message + ' 请自行运行「临时公网联调.bat」。若已有转发，该路由将立即可达。',
        '开启路由',
        route,
      );
  }
}
const wsLabels = {
  write_text: '写入文件',
  edit_text: '替换文本',
  trash_file: '删除文件',
  copy_file: '复制文件',
  move_file: '移动文件',
  make_directory: '新建目录',
  request_tests: '运行 Python 测试',
  undo: '恢复文件',
  draft: '整组草稿',
  undo_draft: '恢复整组草稿',
};
const testRisk =
  '这会以当前 Windows 用户的权限运行项目代码，可能访问工作区外的文件和网络。仅批准你信任的项目和改动。';
function wsMode(b) {
  const write = b.workspace.write_tools.some((n) => b.allowed.includes(n));
  if (b.allowed.includes('request_tests')) return write ? '修改和测试需审批' : '测试需审批';
  if (write) return '修改需审批';
  return b.allowed.length ? '只读' : '未授权';
}
function wsPath(item) {
  const paths = item.source ? [item.source, ...item.paths] : item.paths;
  const moving = item.op === 'move_file' || (item.op === 'undo' && paths.length === 2);
  return paths.map((name) => `<bdi>${escapeText(name)}</bdi>`).join(moving ? ' → ' : '；');
}
function wsRecovery(b) {
  const recovery = b.workspace?.recovery;
  if (!recovery?.active && !recovery?.unreadable) return '';
  if (recovery.unreadable)
    return `<section class="card connect queue pending" id="recovery-panel" aria-label="中断恢复"><h2>${icon('history')}恢复记录无法读取</h2><p>网关不能确认是否有未决修改，已阻止写入和移除工作区。请检查加密历史是否可读取后再试；共享目录和配置均保留。</p></section>`;
  return `<section class="card connect queue pending" id="recovery-panel" aria-label="中断恢复"><h2>${icon('history')}上次修改未完成 · ${recovery.count} 项待处理</h2>
    <p>加密恢复依据独立于临时链接。先预览将恢复、移除或需要人工核对的相对路径；取消不会改动文件。</p>
    <div class="row"><button class="primary" data-op="recovery-preview">查看恢复内容</button></div></section>`;
}
function wsQueue(b, history = false) {
  if (!b.workspace || (!history && b.state !== 'running')) return '';
  const items = history ? b.workspace.history : b.workspace.pending;
  if (!items.length && !history) return '';
  const rows = items
    .map((item) => {
      const tests = item.op === 'request_tests';
      const when = history
        ? item.time
        : `${item.public ? '公网' : '本机'} · ${new Date(item.expires * 1000).toLocaleTimeString('zh-CN', { hour12: false })} 到期`;
      return `<div class="queue-item"><div><strong>${wsLabels[item.op]}</strong><small>${when}</small>
      <code>${tests ? 'unittest discover -s tests' : wsPath(item)}</code></div><div class="row">
      ${history ? '' : `<button class="plain danger" data-op="reject" data-key="${item.id}">拒绝</button>`}
      <button class="${history ? '' : 'primary'}" data-op="${history ? 'history-preview' : 'review'}" data-key="${item.id}">${history ? '预览恢复' : tests ? '核对测试' : '查看改动'}</button></div></div>`;
    })
    .join('');
  return history
    ? `<section class="card connect queue"><h2>${icon('history')}文件历史</h2>
    <p>最近 20 次文件操作加密保存在本机。恢复前会再次检查文件内容。</p>${rows || '<p>还没有已批准的改动。</p>'}</section>`
    : `<section class="card connect queue pending" aria-label="待审批"><h2>${icon('history')}待审批 · ${items.length}</h2>${rows}</section>`;
}
function wsPermissions(b) {
  const ws = b.workspace;
  const enabledWrites = ws.write_tools.filter((k) => b.allowed.includes(k));
  const connection = workspaceConnection(b);
  const unified = b.workspace_link?.mode === 'hybrid' || (!b.workspace_link && connection.mode === 'hybrid');
  const writeHint = unified
    ? hybridWorkspaceBehavior(b.workspace_link?.tools ?? connection.tools)
    : !enabledWrites.length
      ? '打开总开关可申请全部修改。只需要其中几项时，展开下方的「修改工具」单独开启。'
      : enabledWrites.length === ws.write_tools.length
        ? '已开放全部修改申请。每次改动都要在本机查看并批准。'
        : `仅可申请${enabledWrites.map((key) => wsLabels[key]).join('、')}。关闭总开关会停用全部修改申请。`;
  const writers = ws.write_tools
    .map((name) => {
      const label = wsLabels[name];
      return `<div class="gate"><div><strong>${escapeText(label)}</strong><p><code>${escapeText(name)}</code></p></div>${toggle('write', label, b.allowed.includes(name), false, name)}</div>`;
    })
    .join('');
  const readers = b.tools
    .map((t, i) =>
      wsLabels[t.name] || t.name === 'request_status'
        ? ''
        : `<div class="gate"><div><code>${escapeText(t.name)}</code><p>${escapeText(t.description)}</p></div>${toggle('tool', t.name, b.allowed.includes(t.name), false, i)}</div>`,
    )
    .join('');
  return `<section class="card connect ws-perms"><h2>${icon('key')}工作区权限 <span class="badge">${allowed(b).length} / ${b.tools.length} 已开放</span></h2>
    <p>修改权限会清空待审批申请${b.public ? '，并断开当前公网连接' : ''}。</p>
    <div class="gate"><div><h3>允许申请修改</h3><p>${escapeText(writeHint)}</p></div>${toggle('writes', '允许申请修改', enabledWrites.length > 0)}</div>
    <details class="readers" id="write-tools"><summary>修改工具 · ${enabledWrites.length} / ${ws.write_tools.length}</summary>${writers}</details>
    <div class="gate"><div><h3>允许申请运行测试</h3><p>仅运行预设的 Python unittest，需单独审批。测试代码可访问目录外的资源。</p></div>${toggle('tests', '允许申请运行测试', b.allowed.includes('request_tests'))}</div>
    <details class="readers" id="read-tools"><summary>只读工具 · ${allowed(b).filter((n) => !wsLabels[n] && n !== 'request_status').length} / 4</summary>${readers}</details></section>`;
}
function folderDialog() {
  modal(
    '添加本地目录',
    `<p>只选择愿意分享的项目文件夹。添加后默认只读，公网访问关闭。</p>
    <div id="folder-form"><label for="folder-path">文件夹路径</label><div class="row"><input id="folder-path" placeholder="填写完整路径" autocomplete="off" spellcheck="false"><button data-op="pick-folder">${icon('folder')}选择文件夹</button></div>
    <label for="folder-title">显示名称（选填）</label><input id="folder-title" placeholder="默认使用文件夹名" maxlength="64" autocomplete="off">
    <p class="muted">可在目录里放置 .mcpignore，逐行列出要隐藏的文件和目录。请先移走密码、密钥和个人资料。</p>
    <span id="folder-error" class="warning" role="alert"></span><div class="row actions"><button data-op="close">取消</button><button data-op="add-folder" class="primary">添加为只读工作区</button></div></div>`,
  );
  $('#folder-path').focus();
}
async function folderAction(op, el) {
  const field = $('#folder-path');
  const error = $('#folder-error');
  error.textContent = '';
  el.disabled = true;
  try {
    if (op === 'pick-folder') {
      error.textContent = '请在 Windows 窗口中选择文件夹。';
      const { path } = await api(op);
      if (path) field.value = path;
      error.textContent = '';
      return;
    }
    const { id } = await api(op, {
      path: field.value.trim(),
      title: $('#folder-title').value.trim(),
    });
    selected = id;
    search = '';
    dialog.close();
    toast('已添加工作区，默认只读');
  } catch (e) {
    error.textContent = e.message;
  } finally {
    el.disabled = false;
  }
}
let reviewView = null;
let reviewSequence = 0;
function clearReviewView(close = true) {
  const active = reviewView || $('#file-diff') || $('#history-files');
  reviewView = null;
  ++reviewSequence;
  if (!active) return;
  $('#content').replaceChildren();
  if (close && dialog.open) dialog.close();
}
function clearReview() {
  clearReviewView(false);
  if ($('#folder-form')) $('#content').replaceChildren();
}
window.addEventListener('pagehide', clearReview);
function renderDiff(view, diff, task = false) {
  // Render untrusted file contents as text, grouping consecutive lines to bound DOM size.
  const text = diff.replace(
    /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]/gu,
    (ch) => `⟨U+${ch.codePointAt(0).toString(16).toUpperCase().padStart(4, '0')}⟩`,
  );
  let group,
    start = 0;
  const append = (end) => {
    const span = document.createElement('span');
    span.className = group;
    span.textContent = text.slice(start, end);
    view.append(span);
    start = end;
  };
  for (let i = 0; i < text.length;) {
    const color = task
      ? 'command'
      : text[i] === '+'
        ? 'insert'
        : text[i] === '-'
          ? 'delete'
          : 'context';
    if (group && group !== color) append(i);
    group = color;
    const next = text.indexOf('\n', i);
    if (next < 0) break;
    i = next + 1;
  }
  append(text.length);
}
async function reviewChange(b, op, key) {
  const restore = op === 'history-preview';
  const params = { id: b.id, request_id: key };
  const request = { id: b.id, key, sequence: ++reviewSequence };
  reviewView = request;
  modal(restore ? '预览恢复' : '查看改动', '<p>正在读取本机差异，磁盘文件尚未改变。</p>', request);
  try {
    const change = await api(op, params);
    if (!dialog.open || reviewView?.sequence !== request.sequence || current()?.id !== request.id) return;
    const task = change.op === 'request_tests';
    const grouped = Array.isArray(change.files);
    const note = task
      ? testRisk + ' 运行上限 30 秒，Gemini 只能获取退出码。'
      : restore
        ? grouped
          ? '以下是逐文件反向差异。标记「将删除」的新建文件会在确认后移除；任一目标已变化都会取消整组恢复。'
          : '恢复到本次操作前的内容。如果文件已变化，网关会取消恢复。'
        : '请核对路径和全部改动。批准后会直接更改本机文件，删除的文件只在网关历史中保留。';
    const rows = grouped
      ? change.files.map((item, index) => {
          const label = item.kind === 'deleted' ? '将删除' : item.kind === 'created' ? '将新建' : '恢复原文';
          return `<details class="draft-file" ${index === 0 ? 'open' : ''}><summary><strong>${label} · <code>${escapeText(item.path)}</code></strong></summary><pre class="draft-diff history-diff" data-index="${index}" tabindex="0" aria-label="${escapeText(item.path)} 的反向差异"></pre></details>`;
        }).join('')
      : '';
    modal(
      restore
        ? `预览恢复${grouped ? ` · ${change.files.length} 个文件` : ''}`
        : `${wsLabels[change.op]} · ${b.workspace.pending.find((item) => item.id === key)?.public ? '公网' : '本机'}申请`,
      `<div class="review-path"><strong>${escapeText(b.title)}</strong><code>${escapeText(b.workspace.path)}</code>${grouped ? '' : `<code>${wsPath(change)}</code>`}</div>
      <p class="${task ? 'warning' : ''}">${note}</p>${grouped ? `<div id="history-files">${rows}</div>` : `<pre id="file-diff" tabindex="0" aria-label="${task ? '测试命令' : '文件差异'}"></pre>`}
      <div class="row actions"><button data-op="close">取消</button>${restore ? '' : `<button class="danger" data-op="reject" data-key="${key}">拒绝</button>`}<button class="primary" id="approve">${task ? '信任并运行测试' : restore ? '确认恢复' : change.op === 'trash_file' ? '批准删除' : '批准修改'}</button></div>`,
      request,
    );
    if (grouped)
      change.files.forEach((item, index) =>
        renderDiff(document.querySelector(`.history-diff[data-index="${index}"]`), item.diff),
      );
    else renderDiff($('#file-diff'), change.diff, task);
    $('#approve').onclick = () =>
      run(async () => {
        dialog.close();
        if (task) toast('正在运行测试，最长 30 秒');
        const done = await api(restore ? 'undo' : 'approve', { ...params, confirm: change.confirm });
        toast(
          task ? `测试已结束，退出码 ${done.exit_code}` : restore ? '已恢复' : '已批准并保存改动',
        );
      });
  } catch (error) {
    if (reviewView?.sequence !== request.sequence) return;
    clearReviewView();
    toast(error.message);
  }
}
async function previewRecovery(b) {
  if (!b.workspace?.recovery?.active) return clearRecoveryView();
  const request = { id: b.id, sequence: ++recoverySequence };
  recoveryView = request;
  modal('上次修改未完成', '<p>正在读取本机加密恢复记录，磁盘文件尚未改变。</p>', request);
  try {
    const result = await api('recovery-preview', { id: b.id });
    await refresh();
    if (!dialog.open || recoveryView?.sequence !== request.sequence || !recoveryRequestValid(request)) return;
    const labels = {
      restore: ['将恢复原文', '用本次操作前的内容替换网关写入的结果。'],
      remove: ['将移除新建文件', '删除本次操作新建的文件，不影响已有文件。'],
      review: ['需要人工核对', '保留外部文件和加密依据，不强制覆盖或静默丢弃。'],
    };
    const rows = result.files.map((item) => {
      const [label, explanation] = labels[item.action] ?? labels.review;
      return `<li class="recovery-item ${item.action === 'review' ? 'review' : ''}"><strong>${label}</strong><code><bdi>${escapeText(item.path)}</bdi></code><p>${explanation}</p></li>`;
    }).join('');
    const reviewCount = result.files.filter((item) => item.action === 'review').length;
    modal(
      `恢复上次修改 · ${result.count} 项待处理`,
      `<p>${reviewCount ? '安全项可以先恢复；需要人工核对的文件会继续保留未决提示。' : '确认后才按以上方向处理。'} 若文件被占用，可关闭窗口、释放占用后重新预览并重试。</p>
       <ul id="recovery-files" class="recovery-list">${rows || '<li><strong>路径已恢复或无需再写入</strong><p>确认后可清除已完成的本机未决记录。</p></li>'}</ul>
       <p class="help-note">遇到身份冲突时，请先在外部保留换入文件，再人工核对并恢复原路径内容。网关不会强制覆盖。所有项目处理完后才会清除提示。</p>
       <div class="row actions"><button data-op="close">取消</button><button class="primary" id="recovery-confirm">确认恢复</button></div>`,
      request,
    );
    $('#recovery-confirm').onclick = () => {
      if (recoveryView?.sequence !== request.sequence || !recoveryRequestValid(request)) return;
      clearRecoveryView();
      run(async () => {
        const done = await api('recovery-apply', { id: request.id, confirm: result.confirm });
        toast(`本次恢复 ${done.count} 个文件`);
      });
    };
  } catch (error) {
    if (recoveryView?.sequence !== request.sequence) return;
    clearRecoveryView();
    toast(error.message);
  }
}
function wsToggle(b, kind, checked, tool) {
  const tasks = kind === 'tests';
  const single = kind === 'write';
  if (single && !b.workspace.write_tools.includes(tool)) return;
  const changed = tasks ? ['request_tests'] : single ? [tool] : b.workspace.write_tools;
  const label = tasks ? '测试' : single ? `「${wsLabels[tool]}」` : '全部修改';
  const names = allowed(b).filter((k) => !changed.includes(k));
  if (checked) names.push(...changed);
  const commit = () => api('tools', { id: b.id, allowed: names });
  const warning =
    (b.public ? '当前公网授权将被撤销。' : '') +
    (b.workspace.pending.length ? '待审批申请会清空。' : '');
  if (checked || warning)
    return confirmChange(
      `${checked ? '开启' : '关闭'}${label}申请？`,
      (checked && !tasks && !single ? '将允许申请写入、替换、复制、移动、删除文件和新建目录。' : '') +
        (checked ? (tasks ? testRisk : '每次修改都要在本机查看改动并批准后才会执行。') : '') +
        warning,
      '确认修改',
      commit,
    );
  return run(commit);
}
function releaseLabel(version) {
  const value = typeof version === 'string' ? version : '';
  const match = /^(\d+\.\d+\.\d+)-preview\.(\d+)$/.exec(value);
  return match ? `${match[1]} Preview ${match[2]}` : value;
}
function draw(force = false) {
  syncProbeResult();
  const openGroups = $('#folder-list .active')?.dataset.sid === selected
    ? Array.from(document.querySelectorAll('.ws-perms details[open]'), (group) => group.id)
    : [];
  const summary = JSON.stringify([
    state.servers,
    selected,
    state.base,
    state.tunnel,
    tested,
    testedCount,
    testedSignature,
    dismissed,
  ]);
  if (!force && previous === summary) return;
  previous = summary;
  const all = state.servers;
  $('[data-op=json]').hidden = !state.json_import;
  $('#disconnect-all').hidden = !state.tunnel || !all.some((s) => s.public);
  const release = releaseLabel(state.version);
  $('#release').textContent = release;
  $('#release').hidden = !release;
  $('#version').textContent = state.version ? `v${state.version}` : '';
  const servers = all.filter((s) => !s.workspace);
  const folders = all.filter((s) => s.workspace);
  $('#count').textContent =
    `${servers.filter((s) => s.state === 'running').length} / ${servers.length} 运行中`;
  const nav = (s) => {
    const pending = s.workspace?.pending.length;
    const recovery = s.workspace?.recovery;
    const sub = s.workspace
      ? recovery?.unreadable
        ? '恢复记录不可读'
        : recovery?.active
          ? `${recovery.count} 项待恢复`
          : pending
            ? `${pending} 条待审批`
            : wsMode(s)
      : s.id;
    const glyph = s.workspace
      ? 'folder'
      : s.adapter === 'xuexitong' || (!s.adapter && s.id === 'superstar_checker')
        ? 'school'
        : s.id === 'demo'
          ? 'box'
          : 'server';
    return `<button data-op="select" data-sid="${s.id}" class="service ${s.id === selected ? 'active' : ''}" aria-pressed="${s.id === selected}">
      <span class="glyph">${icon(glyph)}</span><span><strong>${escapeText(s.title)}</strong><code class="${pending || recovery?.active || recovery?.unreadable ? 'awaiting' : ''}">${sub}</code></span><span class="dot ${s.state}" title="${states[s.state]}"></span></button>`;
  };
  $('#servers').innerHTML = servers.map(nav).join('');
  $('#folders').hidden = !state.workspaces;
  $('#folder-list').innerHTML = folders.map(nav).join('');
  $('#folder-count').textContent = folders.length ? `${folders.length} 个目录` : '';
  const b = current();
  if (!b) {
    $('#main').innerHTML =
      '<h1>添加第一个服务</h1><p>粘贴 JSON 或从 Codex 选择本机的 stdio 服务。</p>';
    return;
  }
  const running = b.state === 'running';
  const canStart = b.state === 'stopped' || b.state === 'error';
  let hint = !state.base
    ? '未读取到 Tailscale 域名。检查连接后重启网关。'
    : !running
      ? '服务启动后可设置公网访问。'
      : !allowed(b).length
        ? '请先选择允许调用的工具。'
        : '当前仅允许本机连接。';
  if (b.public)
    hint = b.linked
      ? '已完成 OAuth 授权。关闭后立即撤销。'
      : b.workspace
        ? workspaceConnection(b).tools.length
          ? '路由已开启。使用下方「生成 Gemini 连接地址」，保存应用后回本机授权。'
          : '路由已开启。当前权限不提供临时地址，可使用下方高级兼容 OAuth。'
        : '路由已开启。若临时转发已在运行，直接在 Gemini 配对。否则先运行「临时公网联调.bat」。';
  if (state.tunnel) {
    if (!state.base) hint = '本机可以正常使用。连接 Gemini 需要 Tailscale。';
    else if (b.public && !b.linked && state.tunnel.mode !== 'idle')
      hint = b.course_link_available
        ? '转发已就绪，可以生成学习通临时地址。'
        : b.workspace
          ? workspaceConnection(b).tools.length
            ? '转发已就绪，可以生成 Gemini 连接地址。'
            : '转发已就绪，当前权限请使用下方高级兼容 OAuth。'
          : '转发已就绪，等待 Gemini 配对。';
    else if (!b.public && running && allowed(b).length)
      hint = '打开后核对工具，网关会自动处理转发。';
  }
  if (b.course_link)
    hint = b.course_link.active
      ? '临时连接已授权，仅可查询课程。'
      : b.course_link.seen
        ? 'Gemini 已读取工具清单，请在下方确认授权。'
        : '等待 Gemini 读取工具清单。';
  if (b.workspace_link)
    hint = b.workspace_link.active
      ? b.workspace_link.mode === 'hybrid'
        ? '统一连接已开启；未应用的文本草稿尚未写入磁盘。'
        : b.workspace_link.mode === 'draft'
          ? '内存草稿已开启；未应用的修改尚未写入磁盘。'
          : ordinaryWorkspaceBehavior(b, b.workspace_link.tools ?? b.workspace_link_tools)
      : '工作区临时连接等待本机授权。';
  const warning = b.public && !b.linked && !sessionLink(b) && !b.workspace ? pairingWarning(b) : '';
  $('#main').innerHTML =
    `<div class="row between title"><div><div class="row"><h1>${escapeText(b.title)}</h1><span class="status ${b.state}">${states[b.state]}</span></div><code>${b.workspace ? escapeText(b.workspace.path) : `${b.id} · stdio`}</code></div>
      <div class="row">${
        running
          ? `<button data-op="restart">${icon('restart')}重启</button><button data-op="stop">${icon('stop')}停止</button>`
          : `${b.imported && canStart ? `<button class="plain danger" data-op="remove">${b.workspace ? '移除工作区' : b.origin === 'json' ? '移除服务' : '移除引用'}</button>` : ''}<button class="primary" data-op="start" ${canStart ? '' : 'disabled'}>${icon('play')}${canStart ? '启动服务' : states[b.state]}</button>`
      }</div></div>
    ${onboarding(b)}${wsRecovery(b)}${wsQueue(b)}
    ${b.origin === 'json' && canStart ? '<p class="help-note">程序将以当前 Windows 账户运行。请确认你信任配置中的程序和参数，再启动服务。</p>' : ''}
    ${b.error ? `<p class="warning">${escapeText(b.error)}</p>` : ''}
    <section class="card connect"><div class="row between"><h2>${icon('link')}本机连接</h2><button class="plain check" data-op="probe" ${running ? '' : 'disabled'}>测试连接</button></div>
    <div class="endpoint"><code>${endpoint(b)}</code><button class="plain" data-op="copy">${icon('copy')}复制地址</button><button data-op="credentials" class="plain" ${running ? '' : 'disabled'}>${icon('key')}密钥</button></div>
    <div class="row between auto"><span>随网关启动</span>${toggle('autostart', '随网关启动', b.enabled)}</div>
    <div class="gate"><div><h3 class="row">${icon('globe')}Gemini 公网访问</h3><p>${hint}</p>${warning ? `<p class="warning" role="status">${escapeText(warning)}</p>` : ''}</div>${toggle('public', 'Gemini 公网访问', b.public, !b.public && (!running || !state.base || !allowed(b).length))}</div>
    ${networkStep(b)}${courseLink(b)}${workspaceLink(b)}${oauthControls(b)}${adapterOption(b)}</section>${b.workspace ? (running ? wsPermissions(b) : '') + wsQueue(b, true) : tools(b)}`;
  if (!b.workspace) filter();
  else if (running) for (const id of openGroups) document.getElementById(id).open = true;
}
let revision = 0;
async function refresh(force = false) {
  const seq = ++revision;
  const next = await api('state');
  if (seq !== revision) return;
  state = next;
  if (
    pendingCopy &&
    (sessionLink(current())?.id !== pendingCopy.nonce || sessionLink(current()).active)
  )
    clearLinkCopy();
  if (draftView && !draftRequestValid(draftView)) clearDraftView();
  if (recoveryView && !recoveryRequestValid(recoveryView)) clearRecoveryView();
  updateLinkDialog();
  if (manualClient && !state.servers.some((s) => s.id === manualClient.id && s.public && !s.linked))
    manualClient = null;
  if (!current())
    selected =
      state.servers.find((s) => s.workspace?.recovery?.active || s.workspace?.recovery?.unreadable)?.id ??
      state.servers.find((s) => s.workspace?.pending.length)?.id ??
      state.servers.find((s) => sessionLink(s)?.seen && !sessionLink(s).active)?.id ??
      state.servers.find((s) => sessionLink(s) && !sessionLink(s).active)?.id ??
      state.servers.find((s) => s.workspace_link?.active)?.id ??
      state.servers.find((s) => s.public && !s.linked && !sessionLink(s))?.id ??
      state.servers[0]?.id;
  $('#network').className = 'status running';
  $('#network').textContent = '本机在线';
  $('#locked').hidden = true;
  $('#workspace').hidden = false;
  draw(force);
}
function confirmChange(title, message, label, action) {
  modal(
    title,
    `<p>${escapeText(message)}</p><div class="row actions"><button data-op="close">取消</button><button class="primary" id="confirm">${label}</button></div>`,
  );
  $('#confirm').onclick = () => {
    dialog.close();
    run(action);
  };
}
async function run(fn) {
  if (busy) return;
  busy = true;
  ++revision;
  $('#workspace').inert = true;
  try {
    await fn();
  } catch (error) {
    previous = '';
    dialog.close();
    toast(error.message);
  } finally {
    if (auth)
      try {
        await refresh();
      } catch {
        lock();
      }
    busy = false;
    $('#workspace').inert = false;
  }
}
async function copy(text, message) {
  await navigator.clipboard.writeText(text);
  dialog.close();
  toast(message);
}
function guide() {
  const compatibility = compatibilityGuide(current());
  const troubleshooting = current()?.workspace && (!current().public || sessionLink(current()))
    ? '当前连接以页面实际状态和工具清单为准。'
    : '若 Gemini 提示验证网址，查看「操作记录」。HEAD 401 表示需要授权，initialize 200 表示握手成功。若始终没有授权页，可尝试「手动配置 OAuth」。';
  modal(
    '接入指南',
    `<h3>1. 在本机试用</h3><p>选「模拟服务」，点「测试连接」。首次启动应显示 2 个可见工具。本机测试无需 Tailscale。</p>
    <h3>2. 添加自己的 MCP</h3><p>${state?.json_import ? '点「粘贴 JSON 添加」，可先试用内置示例。也可以' : '可以'}从 Codex 导入本机 stdio 服务。确认程序可信后点「启动服务」，只打开需要的工具，再测试连接。</p>
    ${state?.workspaces ? '<p>也可以点「添加本地目录」，为单个文件夹建立只读工作区。需要编辑时先打开「允许申请修改」，再连接 Gemini。回到工作区查看待审批改动。</p>' : ''}
    <h3>3. 连接 Gemini</h3><p>${state?.tunnel ? '在本机登录 Tailscale。若没有检测到域名，点「重新检测」。打开目标服务的「Gemini 公网访问」，核对工具和域名后点「确认连接」，等面板显示转发已就绪。' : '在本机登录 Tailscale 后重启网关。开启目标服务的公网路由，再双击「临时公网联调.bat」，核对工具并输入 OPEN，保留转发窗口。'}</p>
    ${current()?.adapter === 'xuexitong' ? '<p>只查学习通课程时，仅开启 get_courses，生成临时地址，粘贴到 Gemini 的服务器网址栏。保存应用后，回到本机点「允许查询 1 小时」。这条流程无需配对码。</p>' : ''}
    ${current()?.workspace ? `<p class="workspace-guide">${workspaceGuide(current())}</p>` : '<p>使用 OAuth 时，复制公网地址。在 <a href="https://gemini.google.com/customize/connectors" target="_blank" rel="noopener noreferrer">Gemini 连接工具</a> 中创建自定义应用，把地址粘贴到 MCP 服务器网址栏。显示授权页后，核对服务和回调地址，回面板点「生成配对码」，5 分钟内粘贴到授权页。</p>'}
    <p>${compatibility}${compatibility ? '。' : ''}${troubleshooting}</p>
    <p class="help-note">关闭「Gemini 公网访问」会撤销授权。手动转发另需在转发窗口按 Ctrl+C。${state?.tray ? '双击系统托盘图标可重开面板，右键可关闭全部公网访问或退出。' : ''}</p>
    ${dismissed && wizardEligible(current()) ? '<p class="help-note">已跳过首次向导，不会自动添加服务或开启公网。<button class="plain" data-op="resume-first">重新显示首次向导</button></p>' : ''}`,
  );
}
function clearJson() {
  const field = $('#json-text');
  if (!field) return;
  field.value = '';
  $('#content').replaceChildren();
  dialog.close();
}
function jsonDialog() {
  modal(
    '粘贴 MCP 配置',
    `<p>粘贴含 ${state.import_formats ? '<code>mcpServers</code>、<code>servers</code> 或 <code>mcp_servers</code>' : '<code>mcpServers</code>'} 的 JSON。每次选择一个本机 stdio 服务，启动配置由当前 Windows 账户加密保存。</p>
    <div id="json-editor">
      <label for="json-text">JSON 配置</label>
      <textarea id="json-text" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" rows="9" placeholder='{"mcpServers": { … }}'></textarea>
      <div class="row actions"><button class="plain" id="sample">填入离线示例</button><button class="primary" data-op="preview-json">预览服务</button></div>
    </div>
    <div id="json-preview" hidden><p>导入后程序保持停止，工具和公网访问默认关闭。请只运行可信的程序。</p><div id="json-list"></div>
      <div class="row actions"><button id="edit-json">返回修改</button></div>
    </div>
    <p id="json-error" role="alert" class="warning" hidden></p>`,
  );
  const field = $('#json-text');
  const sample = $('#sample');
  sample.onclick = () => {
    if (field.value) return;
    field.value = `{
  "mcpServers": {
    "my-demo": {
      "command": "{python}",
      "args": ["-m", "gateway.demo"]
    }
  }
}`;
    field.setSelectionRange(0, 0);
    field.scrollTop = 0;
    sample.disabled = true;
    field.focus();
  };
  field.oninput = () => {
    sample.disabled = Boolean(field.value);
    $('#json-error').hidden = true;
  };
  $('#edit-json').onclick = () => {
    $('#json-list').replaceChildren();
    $('#json-preview').hidden = true;
    $('#json-error').hidden = true;
    $('#json-editor').hidden = false;
    field.focus();
  };
  field.focus();
}
async function jsonAction(el) {
  const field = $('#json-text');
  const error = $('#json-error');
  const data = { text: field.value };
  if (el.dataset.key) data.key = el.dataset.key;
  error.hidden = true;
  field.readOnly = true;
  $('#sample').disabled = true;
  el.disabled = true;
  try {
    if (new TextEncoder().encode(JSON.stringify(data)).length > 65536)
      throw Error('配置超过 64 KB，请分批粘贴。');
    const result = await api(el.dataset.op, data);
    if (result.id) {
      selected = result.id;
      search = '';
      clearJson();
      toast('已导入，工具和公网访问默认关闭');
    } else if (dialog.open && field.isConnected) {
      $('#json-list').innerHTML = result.items
        .map(
          (i) =>
            `<div class="import-row between"><div><strong>${escapeText(i.key)}</strong><small>${i.reason ? escapeText(i.reason) : `已隐藏 ${i.args} 个参数和 ${i.env} 个环境变量`}</small></div>${i.reason ? '' : `<button class="primary" data-op="import-json" data-key="${escapeText(i.key)}">导入</button>`}</div>`,
        )
        .join('');
      $('#json-editor').hidden = true;
      $('#json-preview').hidden = false;
      $('#json-preview button').focus();
    }
  } catch (err) {
    error.textContent = err.message;
    error.hidden = false;
  } finally {
    field.readOnly = false;
    if (field.isConnected) $('#sample').disabled = Boolean(field.value);
    el.disabled = false;
  }
}
async function operate(el) {
  const op = el.dataset.op;
  const b = current();
  const id = b?.id;
  switch (op) {
    case 'folder':
    case 'first-folder':
      return folderDialog();
    case 'pick-folder':
    case 'add-folder':
      return folderAction(op, el);
    case 'review':
    case 'history-preview':
      return reviewChange(b, op, el.dataset.key);
    case 'reject':
      dialog.close();
      await api('reject', { id, request_id: el.dataset.key });
      toast('已拒绝申请');
      return;
    case 'close':
      dialog.close();
      return;
    case 'select':
      clearDraftView();
      clearReviewView();
      clearRecoveryView();
      selected = el.dataset.sid;
      search = '';
      draw();
      return;
    case 'help':
      guide();
      return;
    case 'logs':
      await refresh();
      modal(
        '操作记录',
        `<p>最近 100 条记录，最新的在上方。首次 401 表示需要授权。看到「配对页面 200」后再生成配对码。</p>${state.logs.map((l) => `<div class="event"><code>${escapeText(l.time)}</code><span>${escapeText(l.event)}</span><small>${escapeText(l.id)}</small></div>`).join('') || '<p>暂无操作记录</p>'}`,
      );
      return;
    case 'disconnect-all':
      return confirmChange(
        '关闭全部公网访问？',
        '所有公网授权和临时地址将立即失效，本机服务继续运行。',
        '全部关闭',
        () => api('disconnect-all'),
      );
    case 'resume-first':
      dismissed = false;
      try {
        localStorage.removeItem('gateway.guide.dismissed');
      } catch {
        /* Session only. */
      }
      dialog.close();
      draw(true);
      return;
    case 'dismiss':
      dismissed = true;
      try {
        localStorage.setItem('gateway.guide.dismissed', '1');
      } catch {
        /* Session only. */
      }
      draw(true);
      return;
    case 'network': {
      el.disabled = true;
      el.textContent = '正在检测…';
      try {
        const net = await api('network');
        toast(net.base ? '已检测到 Tailscale，可以开启公网访问' : '请确认 Tailscale 已登录并连接');
      } finally {
        previous = '';
      }
      return;
    }
    case 'first-probe':
    case 'probe': {
      const hadResult = id === 'demo' && tested;
      if (id === 'demo') {
        clearProbeResult();
        if (hadResult) {
          draw(true);
          el = document.querySelector(`[data-op="${op}"]`) || el;
        }
      }
      el.disabled = true;
      el.textContent = '检测中…';
      try {
        const result = await api('probe', { id });
        if (id === 'demo') {
          tested = true;
          testedCount = result.count;
          testedSignature = demoSignature(b);
        }
        if (op === 'first-probe') return toast(`测试通过，本机可见 ${result.count} 个工具`);
        modal(
          '本机连接正常',
          `<p>已通过 Streamable HTTP 完成握手，协议版本 ${escapeText(result.protocol)}。客户端可见 ${result.count} 个工具，与面板设置一致。</p><p>本次仅核对工具清单，未调用业务工具。</p>`,
        );
      } finally {
        previous = '';
      }
      return;
    }
    case 'add-first':
    case 'json':
      return jsonDialog();
    case 'preview-json':
    case 'import-json':
      return jsonAction(el);
    case 'first-codex':
    case 'preview': {
      previews = (await api('preview')).items;
      modal(
        '从 Codex 导入',
        `<p>导入只保存配置引用，程序不会自动启动。启动前请确认你信任这个程序。</p>${previews.map((i, n) => `<div class="import-row between"><div><strong>${escapeText(i.key)}</strong><small>${i.reason ? escapeText(i.reason) : `已隐藏 ${i.args} 个参数和 ${i.env} 个环境变量`}</small></div>${i.reason ? '' : `<button data-op="import" data-index="${n}">导入</button>`}</div>`).join('') || '<p>未找到服务。</p>'}`,
      );
      return;
    }
    case 'import': {
      const { key, fingerprint } = previews[el.dataset.index];
      selected = (await api('import', { key, fingerprint })).id;
      search = '';
      dialog.close();
      toast('已导入，工具默认关闭');
      return;
    }
    case 'copy':
    case 'remote':
      return copy(endpoint(b, op === 'remote'), '已复制连接地址');
    case 'workspace-hybrid-link': {
      const connection = workspaceConnection(b);
      if (!connection.tools.length) return toast('当前权限没有可用于临时地址的工具。');
      const behavior = connection.mode === 'hybrid'
        ? hybridWorkspaceBehavior(connection.tools)
        : ordinaryWorkspaceBehavior(b, connection.tools);
      return confirmChange(
        '生成 Gemini 连接地址？',
        `此地址相当于临时密钥，只粘贴到 Gemini 服务器网址栏，其他设置留空。确认访问前只能查看工具说明。${legacyHybridNotice(b)}${behavior}实际共 ${connection.tools.length} 个工具：${connection.tools.join('、')}。`,
        '生成并复制',
        () => issueLink(id, true, connection.tools, connection.mode),
      );
    }
    case 'workspace-link':
      return confirmChange(
        '生成工作区临时地址？',
        `此地址相当于临时密钥，只粘贴到 Gemini 服务器网址栏，其他设置留空。确认访问前只能查看工具说明。确认后任何持有地址的人都能使用这 ${b.workspace_link_tools.length} 个工具。修改需审批，不能运行测试。`,
        '生成并复制',
        () => issueLink(id, true, b.workspace_link_tools),
      );
    case 'workspace-draft-link':
      return confirmChange(
        '使用内存草稿生成临时地址？',
        `明确选择内存草稿。Gemini 可连续编辑并直接回读；在本机预览并确认后才整组写入，授权结束会丢失未应用的草稿。实际工具为 ${draftTools(b).join('、')}，不会自动增加权限。`,
        '生成草稿地址',
        () => issueLink(id, true, draftTools(b), 'draft'),
      );
    case 'workspace-advanced-draft-link':
      return confirmChange(
        '使用批量草稿生成临时地址？',
        `明确选择批量草稿。五项工具为 ${advancedDraftTools(b).join('、')}；高级单条修改和每批 1 至 16 项操作都按 revision 防止旧请求重放。仍须在本机预览并整组应用，不会自动落盘或增加权限。`,
        '生成批量草稿地址',
        () => issueLink(id, true, advancedDraftTools(b), 'draft', true),
      );
    case 'workspace-approve':
      return approveWorkspaceLink(b);
    case 'draft-preview':
      return previewDraft(b);
    case 'recovery-preview':
      return previewRecovery(b);
    case 'workspace-revoke': {
      clearDraftView();
      const draft = hasDraft(b.workspace_link);
      if (!draft) return api(op, { id, nonce: b.workspace_link.id });
      return confirmChange(
        '丢弃本次内存草稿并结束访问？',
        `本次链接尚未应用的内存修改将丢失。${b.workspace_link.changed_files ? `当前有 ${b.workspace_link.changed_files} 个文件差异。` : ''}已应用的改动仍保留在文件历史中。`,
        '丢弃并撤销',
        () => api(op, { id, nonce: b.workspace_link.id }),
      );
    }
    case 'course-link':
      confirmChange(
        '生成学习通临时地址？',
        '生成后 15 分钟内可查看工具说明。仅粘贴到 Gemini 服务器网址栏，使用后清理剪贴板。允许查询后，持有地址的人都能获取课程列表。',
        '生成并复制',
        () => issueLink(id, true),
      );
      $('#confirm').insertAdjacentHTML(
        'beforebegin',
        '<button data-op="course-manual">生成后手动复制</button>',
      );
      return;
    case 'course-manual':
      dialog.close();
      return issueLink(id, false);
    case 'course-dialog-approve':
    case 'course-approve':
      clearLinkCopy();
      return confirmChange(
        '允许查询学习通课程 1 小时？',
        '请确认刚刚在 Gemini 保存了只有 get_courses 的应用。所有持有此地址的人都能查询你的课程。Gemini 调用时，课程信息会发给 Google。',
        '确认允许',
        () => api('course-approve', { id, nonce: b.course_link.id }),
      );
    case 'course-revoke':
      return api(op, { id, nonce: b.course_link.id });
    case 'select-id':
    case 'select-secret':
    case 'manual-id':
    case 'manual-secret': {
      const secret = op.endsWith('-secret');
      if (secret && manualClient?.id !== id) return;
      const { value } = secret
        ? await api('manual-secret', manualClient)
        : await api('manual-id', { id });
      if (!secret) {
        manualClient = { id, client_id: value };
        $('[data-op=manual-secret]').disabled = false;
        $('[data-op=select-secret]').disabled = false;
      }
      const status = $('#manual-status');
      const label = secret ? '用戶端密碼' : '用戶端 ID';
      const next = secret ? '，点「下一步」。看到授权页后再生成配对码。' : '，再回来复制密码。';
      if (op.startsWith('select-')) {
        status.textContent = `请粘贴到 Gemini 的「${label}」${next}`;
        selectManualValue(label, value);
      } else {
        try {
          await navigator.clipboard.writeText(value);
          status.textContent = `已复制。请粘贴到 Gemini 的「${label}」${next}`;
        } catch {
          status.textContent = `自动复制失败，请点「显示${secret ? '密码' : ' ID '}手动复制」。`;
        }
      }
      return;
    }
    case 'credentials':
      modal(
        '本机密钥',
        `<p>密钥仅供 ${escapeText(b.title)} 的本机客户端使用。更换后，旧密钥立即失效。请妥善保管剪贴板内容。</p><div class="row actions"><button data-op="rotate">更换密钥</button><button data-op="key" class="primary">复制密钥</button></div>`,
      );
      return;
    case 'key':
      return copy((await api('key', { id })).value, '已复制本机密钥');
    case 'pair':
      return copy((await api('pair', { id })).value, '已复制一次性配对码，5 分钟内有效');
    case 'rotate':
      return confirmChange('更换本机密钥？', '已有的本机客户端需要重新配置密钥。', '确认更换', () =>
        api(op, { id }),
      );
    case 'remove':
      if (b.workspace?.recovery?.active || b.workspace?.recovery?.unreadable)
        return modal(
          '暂不能移除工作区',
          `<p>${b.workspace.recovery.unreadable ? '加密历史无法读取，网关不能确认恢复依据是否为空。' : '仍有未完成修改，唯一加密恢复依据必须保留。'} 未删除配置或历史。${b.workspace.recovery.active ? '请先预览并完成恢复；冲突项可保留外部文件后人工核对。' : '请先恢复加密历史的可读取状态。'}</p>
           <div class="row actions"><button data-op="close">关闭</button>${b.workspace.recovery.active ? '<button class="primary" data-op="recovery-preview">查看恢复内容</button>' : ''}</div>`,
        );
      if (b.workspace)
        return confirmChange(
          '移除工作区？',
          `将清除「${b.title}」的授权和加密历史。共享目录及其中的文件会保留。`,
          '移除工作区',
          () => api(op, { id }),
        );
      if (b.origin === 'json')
        return confirmChange(
          '移除服务？',
          '这会删除网关保存的加密配置和工具权限。原程序仍保留在电脑上。',
          '移除服务',
          () => api(op, { id }),
        );
      return confirmChange(
        '移除引用？',
        '仅从网关移除此服务，保留 Codex 原配置。',
        '移除引用',
        () => api(op, { id }),
      );
    case 'start':
    case 'stop':
    case 'restart': {
      const action = async () => {
        el.disabled = true;
        el.textContent = { start: '启动中…', restart: '重启中…', stop: '停止中…' }[op];
        await api(op, { id });
        search = '';
        previous = '';
      };
      if (b.public)
        return confirmChange(
          '将撤销公网授权',
          '停止或重启后，需要重新连接 Gemini。',
          '继续',
          action,
        );
      return action();
    }
  }
}
function bulkTools(b, enable) {
  if (b.workspace || b.state !== 'running' || !b.tools.length) return;
  const names = enable ? b.tools.map((t) => t.name) : [];
  const commit = () => api('tools', { id: b.id, allowed: names });
  if (!enable && !b.public) return run(commit);
  const added = names.filter((name) => !b.allowed.includes(name));
  const warning = added.filter((name) => risky.has(name));
  return confirmChange(
    enable ? `开启全部 ${names.length} 个工具？` : '关闭全部工具？',
    `仅修改「${b.title}」的权限，包含搜索隐藏的工具。` +
      (enable ? `将新增 ${added.length} 项：${added.join('、')}。请确认你信任这些工具，它们可能修改文件或账号数据。` : '') +
      (warning.length ? `涉及账号、提交或修改数据：${warning.join('、')}。` : '') +
      (b.public ? '当前公网授权将被撤销。' : ''),
    enable ? '确认全部开启' : '确认全部关闭',
    commit,
  );
}
function switchChanged(el) {
  const b = current(),
    id = b.id;
  const checked = el.checked;
  el.checked = !checked;
  if (el.dataset.toggle === 'all-tools') return bulkTools(b, checked);
  if (['tests', 'writes', 'write'].includes(el.dataset.toggle))
    return wsToggle(b, el.dataset.toggle, checked, el.dataset.index);
  if (el.dataset.toggle === 'autostart')
    return run(() => api('autostart', { id, enabled: checked }));
  if (el.dataset.toggle === 'adapter') {
    return confirmChange(
      checked ? '启用学习通模式？' : '恢复标准模式？',
      checked
        ? '请确认这是你信任的学习通服务。网关会合并课程记录，并提供临时连接选项。工具权限和公网开关保持原样。'
        : '将按原样转发工具结果，并关闭学习通临时连接选项。',
      checked ? '启用学习通模式' : '恢复标准模式',
      () => api('adapter', { id, adapter: checked ? 'xuexitong' : 'standard' }),
    );
  }
  if (el.dataset.toggle === 'public') {
    if (!checked) return run(() => api('private', { id }));
    return connectGemini(b, allowed(b));
  }
  const name = b.tools[el.dataset.index].name;
  const names = allowed(b).filter((n) => n !== name);
  if (checked) names.push(name);
  const commit = () => api('tools', { id, allowed: names });
  if (b.workspace?.pending.length)
    return confirmChange(
      '修改读取权限？',
      `修改会清空待审批申请。${b.public ? '当前公网授权将被撤销。' : ''}`,
      '确认修改',
      commit,
    );
  if (b.public || (checked && risky.has(name)))
    return confirmChange(
      '确认修改工具权限',
      `${checked ? '开启' : '关闭'} ${name}。${checked && risky.has(name) ? '此工具可能更改账号或平台数据。' : ''}${b.public ? '当前公网授权将被撤销。' : ''}`,
      '确认修改',
      commit,
    );
  return run(commit);
}
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-op]');
  if (!el) return;
  if (el.dataset.op === 'close') {
    dialog.close();
    return;
  }
  if (el.dataset.op === 'help') {
    guide();
    return;
  }
  if (el.dataset.op === 'clear-tools' && auth && current() && !busy) return bulkTools(current(), false);
  if (auth && state) run(() => operate(el));
});
document.addEventListener('change', (e) => {
  if (e.target.dataset.toggle && !busy) switchChanged(e.target);
});
document.addEventListener('input', (e) => {
  if (e.target.id === 'search') {
    search = e.target.value;
    filter();
  }
});
async function init() {
  const ticket = location.hash.slice(1);
  history.replaceState(null, '', '/');
  try {
    if (ticket && ticket !== 'main') {
      auth = (await api('redeem', {}, ticket)).value;
      sessionStorage.setItem('admin', auth);
    }
    if (!auth) return lock();
    await refresh();
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && auth && !busy && (!dialog.open || pendingCopy || draftView || recoveryView)) refresh().catch(lock);
    });
    setInterval(async () => {
      if (!auth || busy || document.hidden || (dialog.open && !pendingCopy && !draftView && !recoveryView)) return;
      try {
        await refresh();
      } catch {
        lock();
      }
    }, 4000);
  } catch {
    lock();
  }
}
init();
