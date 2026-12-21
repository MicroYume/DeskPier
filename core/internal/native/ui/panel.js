'use strict';
(() => {
  const $ = (sel) => document.querySelector(sel);
  const dialog = $('#dialog'), notice = $('#notice');
  let view, selected, settingsVersion;
  const [ticket, destination] = location.hash.slice(1).split('/');
  history.replaceState(null, '', '/');
  // An external launch can reuse this tab. Fragment-only navigation does
  // not run the bootstrap again, so redeem the new one-time ticket on load.
  window.addEventListener('hashchange', () => {
    if (/^#[A-Za-z0-9_-]{43}(?:\/settings)?$/.test(location.hash)) location.reload();
  });
  let key = '',
    state,
    page = destination === 'settings' ? 'settings' : 'home',
    busy = false,
    stopped = false,
    refreshing = false,
    version = 0,
    toastTimer;
  const pages = {home:'连接总览',folders:'本地工作区',mcp:'MCP 服务',skills:'Skill',addresses:'固定地址',library:'全局扩展',pending:'待处理',events:'操作记录',settings:'连接设置'};
  function el(tag, cls, ...children) {
    const item = document.createElement(tag);
    if (cls) item.className = cls;
    item.append(...children.flat().filter((c) => c !== undefined && c !== null && c !== false));
    return item;
  }
  const row = (...items) => el('div', 'row', ...items);
  const sub = (text) => el('p', 'sub', text);
  const title = (text) => el('h2', '', text);
  function btn(text, action, cls = '') {
    const b = el('button', cls, text);
    b.type = 'button';
    b.onclick = () => {
      if (!busy) action();
    };
    return b;
  }
  function field(caption, control) {
    return el('label', 'field', el('span', '', caption), control);
  }
  function folderField(caption, control, name) {
    const label = el('label', '', caption);
    label.htmlFor = control.id = 'folder-path';
    let suggested = '';
    const browse = btn('选择文件夹', async () => {
      if (control.disabled) return;
      const previous = control.value;
      browse.disabled = true;
      browse.textContent = '选择中…';
      try {
        const { path } = await api('action', { action: 'pick-folder', revision: state.revision });
        if (!path || !dialog.open || !control.isConnected || control.value !== previous || control.disabled) return;
        control.value = path;
        if (name && (!name.value.trim() || name.value === suggested)) {
          suggested = path.split(/[\\/]/).filter(Boolean).pop() || '';
          name.value = suggested;
        }
        control.dispatchEvent(new Event('input', { bubbles: true }));
        control.focus();
      } catch (e) {
        if (control.isConnected) dialog.querySelector('[role=alert]').textContent = e.message;
      } finally {
        browse.disabled = false;
        browse.textContent = '选择文件夹';
      }
    });
    return el('div', 'field', label, el('div', 'path-picker', control, browse));
  }
  function input(value = '', placeholder = '', type = 'text') {
    const i = el('input');
    i.type = type;
    i.value = value;
    i.placeholder = placeholder;
    i.autocomplete = 'off';
    return i;
  }
  function check(value, text) {
    const i = input('', '', 'checkbox');
    i.checked = !!value;
    return [i, el('label', 'check', i, text)];
  }
  function toast(text, warning = false) {
    notice.className = warning ? 'error' : '';
    notice.hidden = false;
    notice.textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (notice.hidden = true), 4500);
  }
  let returnToParent;
  function show(name, body, okText, submit, danger = false, back) {
    returnToParent = back;
    const cancel = btn(okText ? '取消' : '关闭', back || (() => dialog.close()));
    const error = el('p', 'error');
    error.setAttribute('role', 'alert');
    const ok =
      okText &&
      btn(
        okText,
        async () => {
          ok.disabled = true;
          try {
            await submit();
          } catch (e) {
            error.textContent = e.message;
          } finally {
            ok.disabled = false;
          }
        },
        danger ? 'danger' : 'primary',
      );
    const h = title(name);
    h.id = 'modal-title';
    dialog.setAttribute('aria-labelledby', h.id);
    dialog.replaceChildren(h, body, error, el('div', 'actions', cancel, ok));
    if (!dialog.open) dialog.showModal();
    cancel.focus();
  }
  dialog.onclose = () => {
    if (!dialog.open) {
      returnToParent = undefined;
      dialog.replaceChildren();
      delete dialog.dataset.review;
      delete dialog.dataset.files;
      delete dialog.dataset.command;
    }
  };
  dialog.oncancel = (e) => {
    if (busy || returnToParent) e.preventDefault();
    if (!busy && returnToParent) returnToParent();
  };
  async function api(path, payload, token = key) {
    const response = await fetch('/api/' + path, {
      method: payload ? 'POST' : 'GET',
      headers: { 'X-DeskPier': token, 'Content-Type': 'application/json' },
      body: payload ? JSON.stringify(payload) : undefined,
      cache: 'no-store',
      redirect: 'error',
    });
    if (response.status === 403) throw Error('面板凭证已失效。请双击原生版程序重新打开。');
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(data.error || '操作失败，请重新检查。');
    return data;
  }
  function offline(text) {
    stopped = true;
    key = '';
    state = null;
    dialog.close();
    dialog.replaceChildren();
    view?.destroy();
    view = undefined;
    const container = $('#overview');
    container.replaceChildren();
    (container.shadowRoot || container).replaceChildren(title(text));
  }
  async function refresh(force = false) {
    if (stopped || (!force && (refreshing || busy))) return;
    const serial = ++version;
    refreshing = true;
    try {
      const next = await api('state');
      if (serial !== version || stopped) return;
      if (
        dialog.open &&
        dialog.dataset.command &&
        !next.history.some((h) => h.detail === dialog.dataset.command)
      )
        dialog.close();
      if (
        dialog.open &&
        dialog.dataset.review &&
        !next.pending.some((p) => p.id === dialog.dataset.review)
      )
        dialog.close();
      if (
        dialog.open &&
        dialog.dataset.files &&
        ![...next.drafts, ...next.historyFiles].some((p) => p.id === dialog.dataset.files)
      )
        dialog.close();
      const same = state && JSON.stringify(state) === JSON.stringify(next);
      state = next;
      if (force || !same) render();
    } catch (e) {
      if (serial === version && !stopped)
        offline(e.message.includes('凭证') ? e.message : '网关连接已断开。请重新打开原生版。');
    } finally {
      if (serial === version) refreshing = false;
    }
  }
  async function run(action, data = {}, revision = state.revision) {
    if (busy || stopped) return;
    busy = true;
    view?.setBusy(true);
    ++version;
    try {
      const r = await api('action', { action, revision, ...data });
      if (action === 'shutdown') {
        offline('网关已退出，可以关闭此页。');
        return;
      }
      await refresh(true);
      if (dialog.open) dialog.close();
      return r;
    } catch (e) {
      if (dialog.open) {
        refreshing = false;
        throw e;
      }
      toast(e.message, true);
      await refresh(true);
    } finally {
      busy = false;
      view?.setBusy(false);
    }
  }
  function confirmAction(text, more, action, data, danger = false) {
    const rev = state.revision;
    show(text, sub(more), '确认', () => run(action, data, rev), danger);
  }
  async function copy(value) {
    try {
      await navigator.clipboard.writeText(value);
      toast('已复制');
      return true;
    } catch {
      const v = input(value);
      v.readOnly = true;
      show('手动复制', v);
      v.select();
      return false;
    }
  }
  async function credentials(s) {
    const rev = state.revision;
    const c = await api('action', { action: 'copy', id: s.id, revision: rev });
    if (stopped || state.revision !== rev) return;
    const url = input(c.url);
    url.readOnly = true;
    const pass = input(c.token, '', 'password');
    pass.readOnly = true;
    show(
      s.name + ' · 本机连接',
      el(
        'div',
        'stack',
        sub('在本机 MCP 客户端中使用 Streamable HTTP。凭证请单独填入 Bearer Token。'),
        field('服务地址', url),
        btn('复制地址', () => copy(c.url)),
        field('Bearer Token', pass),
        row(
          btn('复制令牌', () => copy(c.token)),
          btn(
            '重置令牌',
            () =>
              confirmAction(
                '重置本机令牌',
                '所有使用旧令牌的本机客户端都需要重新配置。',
                'rotate',
                { id: s.id },
                true,
              ),
            'warn',
          ),
        ),
      ),
    );
  }
  function editTools(s) {
    const rev = state.revision,
      search = input('', '查找工具', 'search'),
      list = el('div', 'tool-list'),
      count = el('strong');
    const choices = s.tools.map((t) => {
      const [i, label] = check(t.enabled, el('span', '', el('b', '', t.name), sub(t.description)));
      list.append(label);
      return { t, i, label };
    });
    function update() {
      count.textContent = choices.filter((c) => c.i.checked).length + ' / ' + choices.length;
      for (const c of choices)
        c.label.hidden = !(c.t.name + ' ' + c.t.description)
          .toLowerCase()
          .includes(search.value.toLowerCase());
    }
    search.oninput = list.onchange = update;
    update();
    const toggle = (value) => {
      for (const c of choices) c.i.checked = value;
      update();
    };
    const body = el(
      'div',
      'stack',
      row(
        count,
        btn('全部启用', () => toggle(true)),
        btn('全部关闭', () => toggle(false)),
      ),
      search,
      list,
      sub('全选含搜索结果以外的工具。保存变更会暂停所有关联固定地址，需重新启用。'),
    );
    show('工具权限 · ' + s.name, body, '检查并保存', () => {
      const names = choices.filter((c) => c.i.checked).map((c) => c.t.name);
      show(
        '确认授权 · ' + s.name,
        el(
          'div',
          'stack',
          sub('启用 ' + names.length + ' 个工具。第三方工具按自身权限执行。'),
          names.includes('request_shell') &&
            el('p', 'warn', 'PowerShell 命令可访问工作区外的文件和网络。'),
          el('pre', '', names.join('\n') || '全部关闭'),
        ),
        '保存权限',
        () => run('tools', { id: s.id, names }, rev),
      );
    });
  }
  const badge = (on, name) =>
    el('span', on ? 'badge live' : 'badge', name || (on ? '运行中' : '已停止'));
  async function inspectFiles(record, undo = false) {
    const revision = state.revision,
      id = record.id;
    try {
      const { files } = await api('action', { action: 'draft-preview', id, revision });
      if (stopped || state.revision !== revision || dialog.open) return;
      const body = el(
        'div',
        'stack',
        sub(
          undo
            ? '撤销会恢复原文，并移除本次新建的文件。外部改动会阻止覆盖。'
            : '应用整组改动到磁盘。每个工作区只保留最近一组写入的撤销记录。',
        ),
      );
      for (const f of files) {
        const details = el(
          'details',
          '',
          el('summary', '', (f.before.exists ? '修改 · ' : '新建 · ') + f.path),
          sub('原文'),
          el('pre', '', f.before.exists ? f.before.text : '文件尚不存在'),
          sub('写入后'),
          el('pre', '', f.after.text),
        );
        details.open = files.length === 1;
        body.append(details);
      }
      dialog.dataset.files = id;
      show(
        undo ? '检查上次写入' : '检查草稿 · ' + record.source,
        body,
        undo ? '恢复原文' : '应用到磁盘',
        () => run(undo ? 'undo-write' : 'draft-apply', { id }, revision),
        undo,
      );
    } catch (e) {
      toast(e.message, true);
    }
  }
  function fileControls(s) {
    const body = el('div', 'stack');
    for (const d of state.drafts.filter((d) => d.service === s.id)) {
      body.append(
        row(
          el('b', '', '草稿 · ' + d.source + ' · ' + d.count + ' 个文件'),
          btn('预览草稿', () => inspectFiles(d)),
          btn(
            '丢弃',
            () =>
              confirmAction(
                '丢弃草稿',
                '仅清空本连接的内存草稿，磁盘文件不变。',
                'draft-discard',
                { id: d.id },
                true,
              ),
            'warn',
          ),
        ),
      );
    }
    for (const h of state.historyFiles.filter((h) => h.service === s.id)) {
      body.append(
        row(
          el(
            'b',
            h.recovery ? 'warn' : '',
            h.recovery ? '上次写入中断，请处理恢复记录' : '上次写入 · ' + h.count + ' 个文件',
          ),
          btn('检查和撤销', () => inspectFiles(h, true)),
          btn(
            '清除记录',
            () =>
              confirmAction(
                '清除撤销记录',
                '清除后将保留磁盘上的当前内容，无法再恢复原文。',
                'forget-undo',
                { id: h.id },
                true,
              ),
            'warn',
          ),
        ),
      );
    }
    return body;
  }
  function chooseSkillFolder() {
    const rev = state.revision,
      file = input('', '', 'file');
    file.setAttribute('webkitdirectory', '');
    const details = el('pre', '', '请选择目录');
    file.onchange = () => {
      const files = Array.from(file.files);
      details.textContent =
        files.length +
        ' 个文件 · ' +
        Math.ceil(files.reduce((n, f) => n + f.size, 0) / 1024) +
        ' KiB\n' +
        files
          .slice(0, 128)
          .map((f) => f.webkitRelativePath)
          .join('\n');
    };
    const body = el(
      'div',
      'stack',
      field('选择含 SKILL.md 的文件夹', file),
      details,
      sub(
        '将导入列表中的文件并加密保存快照。每个文件最多 512 KiB，共 2 MiB、128 个文件。请先移除无关文件、密钥和隐藏目录。授权后，客户端能读取包内文本。',
      ),
      sub(
        '导入不执行脚本。运行 .py 需要本机 Python 3，并同时授权工作区 request_shell 和 run_skill_script。脚本可以访问工作区外的文件和网络。',
      ),
    );
    show('导入 Skill 目录', body, '确认导入', async () => {
      const current = file.files,
        items = Array.from(current);
      if (
        !items.length ||
        items.length > 128 ||
        items.some((f) => f.size > 524288) ||
        items.reduce((n, f) => n + f.size, 0) > 2097152
      )
        throw Error('请选择满足大小和数量限制的单个 Skill 目录。');
      const files = Object.create(null);
      for (const item of items) {
        const path = item.webkitRelativePath.split('/').slice(1).join('/');
        if (!path || Object.hasOwn(files, path) || path.split('/').some((name) => name.startsWith('.')))
          throw Error('目录中有隐藏文件或路径重复，请先检查。');
        const bytes = new Uint8Array(await item.arrayBuffer());
        let binary = '';
        for (let i = 0; i < bytes.length; i += 16384)
          binary += String.fromCharCode(...bytes.subarray(i, i + 16384));
        files[path] = btoa(binary);
      }
      if (!files['SKILL.md']) throw Error('请直接选择含 SKILL.md 的目录。');
      if (file.isConnected && dialog.open && current === file.files)
        await run('add-package', { files }, rev);
    });
  }
  async function previewMCP(source = 'codex', text) {
    const rev = state.revision;
    const config = text?.value;
    const codex = source === 'codex';
    const caption = codex ? '从 Codex 导入' : '选择 JSON 中的服务';
    const loading = sub('正在检查本机 Codex 配置…');
    if (codex) show(caption, loading);
    let preview;
    try {
      preview = await api('action', { action: 'preview-' + source, revision: rev, config });
      if (!dialog.open || !(text || loading).isConnected || text?.value !== config) return;
      if (rev !== state.revision) throw Error('配置已变化，请重新检查。');
    } catch (e) {
      if (!codex) throw e;
      if (loading.isConnected) loading.textContent = e.message;
      return;
    }
    const search = input('', '搜索服务名称', 'search');
    const list = el('div', 'tool-list');
    const summary = el('p', 'import-summary');
    const choices = preview.items.map((item) => {
      const box = input('', '', 'checkbox');
      box.disabled = !!item.reason;
      box.setAttribute('aria-label', item.name);
      const hint = item.reason || `已隐藏 ${item.args} 个参数和 ${item.env} 个环境变量`;
      const card = el('label', 'import-row', box, el('div', '', el('b', '', item.name), sub(hint)));
      list.append(card);
      return { item, box, card };
    });
    const available = choices.filter((c) => !c.box.disabled);
    const checked = () => available.filter((c) => c.box.checked);
    function update() {
      const names = new Set(checked().map((c) => c.item.name.toLowerCase()));
      for (const { item, box } of available) box.disabled = !box.checked && names.has(item.name.toLowerCase());
      const q = search.value.trim().toLowerCase();
      for (const c of choices) c.card.hidden = !c.item.name.toLowerCase().includes(q);
      summary.textContent = `共 ${choices.length} 项 · 可导入 ${available.length} 项 · 已选 ${checked().length} 项`;
    }
    function select(on) {
      const names = new Set(checked().map((c) => c.item.name.toLowerCase()));
      for (const c of available) {
        const name = c.item.name.toLowerCase();
        if (!on) c.box.checked = false;
        else if (!c.card.hidden && !names.has(name)) {
          c.box.checked = true;
          names.add(name);
        }
      }
      update();
    }
    list.onchange = search.oninput = update;
    update();
    const body = el('div', 'stack',
      choices.length ? field('查找服务', search) : sub('没有找到 MCP 服务，请检查 Codex 的 config.toml。'),
      choices.length > 0 && row(summary, btn('全选可用', () => select(true)), btn('清空选择', () => select(false))),
      list,
      sub(codex ? '只保存对本机配置的引用。启动时会重新核对配置，不会复制密钥或修改 Codex。' : '所选配置将由当前 Windows 账户加密保存。'),
      sub('只导入你信任的服务。导入后默认停止，启动后再选择工具权限。'),
      !codex && btn('返回修改', () => add('stdio', config)),
    );
    show(caption, body, available.length ? '确认导入' : null, async () => {
      const ids = checked().map((c) => c.item.id);
      if (!ids.length) throw Error('请勾选要导入的服务。');
      const result = await run('import-' + source, { ids, ticket: preview.ticket, config }, rev);
      if (result) {
        go('stdio');
        toast(`已添加 ${result.ids.length} 个 MCP 服务，按需启动后再启用工具。`);
      }
    });
  }
  function add(kind, initial = '', added, back) {
    const rev = state.revision,
      name = input('', '名称'),
      path = input('', '本机文件夹的绝对路径'),
      text = el('textarea');
    text.spellcheck = false;
    if (kind === 'workspace')
      show(
        '添加工作区',
        el(
          'div',
          'stack',
          field('名称', name),
          folderField('目录', path, name),
          sub('默认只开放读取、查找和日志工具。写入和终端需单独开启。'),
        ),
        '添加',
        async () => {
          if (!path.value.trim()) throw Error('请选择工作区文件夹。');
          const result = await run('add-workspace', { name: name.value.trim(), path: path.value.trim() }, rev);
          if (result && added && state) added(result.ids[0], result.revision);
        },
        false,
        back,
      );
    if (kind === 'stdio') {
      text.value = initial;
      text.placeholder = '{"mcpServers":{"my-server":{"command":"node","args":["D:/mcp/index.js"]}}}';
      show(
        '导入 MCP 服务',
        el(
          'div',
          'stack',
          btn('从 Codex 导入', () => previewMCP()),
          field('粘贴 JSON 配置', text),
          sub('仅支持 stdio。导入后默认停止，启动后再选择授权工具。'),
        ),
        '检查配置',
        () => previewMCP('json', text),
      );
    }
    if (kind === 'skill') {
      const file = input('', '', 'file');
      file.accept = '.md';
      file.onchange = async () => {
        const f = file.files[0];
        if (!f) return;
        if (f.size > 49152) {
          toast('文件超过 48 KiB', true);
          return;
        }
        text.value = await f.text();
        if (!name.value) name.value = text.value.match(/^name:\s*(.+)$/m)?.[1]?.trim() || '';
      };
      show(
        '添加 Skill',
        el(
          'div',
          'stack',
          btn('导入 Skill 目录', chooseSkillFolder),
          field('选择 SKILL.md 或粘贴原文', file),
          field('名称', name),
          field('技能文本', text),
          sub('导入文本快照。已授权的调用方可读取全文，请勿包含密码。'),
        ),
        '添加',
        () => run('add-skill', { name: name.value, content: text.value }, rev),
      );
    }
  }
  function review(p) {
    const rev = state.revision;
    dialog.dataset.review = p.id;
    show(
      p.service + ' · ' + p.tool,
      el('pre', '', p.detail),
      '批准一次',
      () => run('approve', { id: p.id }, rev),
      true,
    );
  }
  function chooseLegacy() {
    const rev = state.revision,
      file = input('', '', 'file');
    file.accept = '.json';
    const body = el(
      'div',
      'stack',
      field('选择旧版 servers.json', file),
      sub(
        '仅在当前 Windows 账户下读取所选文件，不修改旧版，也不启动服务。先检查可用的工作区、标准 MCP、Skill 和组合固定地址。',
      ),
    );
    show('迁移旧版配置', body, '检查配置', async () => {
      const f = file.files[0];
      if (!f || f.size > 8 * 1024 * 1024) throw Error('请选择不超过 8 MiB 的 servers.json。');
      const config = await f.text();
      const info = await api('action', { action: 'legacy-preview', revision: rev, config });
      if (!file.isConnected || !dialog.open || file.files[0] !== f) return;
      const summary = el(
        'div',
        'stack',
        title('可导入 ' + info.items.length + ' 项'),
        el('pre', '', info.items.join('\n') || '无'),
        info.skipped.length > 0 &&
          el(
            'details',
            '',
            el('summary', '', '跳过 ' + info.skipped.length + ' 项'),
            el('pre', '', info.skipped.join('\n')),
          ),
        info.base && sub('固定地址域名：' + info.base),
        sub(
          '只添加新项目。旧授权、完整访问、自动启动和转发均不会恢复。工作区初始只读，MCP 工具需重新勾选。旧组合固定地址保留原密钥，重新启用前请核对持有人和资源。',
        ),
      );
      show('检查迁移结果', summary, info.items.length ? '确认导入' : null, async () => {
        const added = await run('legacy-import', { config }, rev);
        if (added) {
          go('overview');
          toast('已导入 ' + added.items.length + ' 项，按需启动服务。');
        }
      });
    });
  }
  function settings() {
    const base = input(state.publicBase, 'https://…');
    const target = 'http://127.0.0.1:' + state.mcpPort;
    const active = state.tunnel === 'running' || state.tunnel === 'starting';
    const status = {
      idle: '未启动',
      starting: '正在检测端口与转发…',
      running: '正在转发',
      failed: '转发未就绪，已暂停地址。请检查 Tailscale 登录、Funnel 权限与 8443 占用。',
    };
    const detect = btn('检测 Tailscale', async () => {
      detect.disabled = true;
      try {
        const r = await api('action', { action: 'tunnel-detect', revision: state.revision });
        base.value = r.url;
        if (state.publicBase === r.url) toast('当前域名匹配，可以启动转发');
        else
          confirmAction(
            '使用检测到的域名？',
            r.url + ' · 更换域名会暂停所有地址，并使原链接失效。',
            'public',
            { url: r.url },
          );
      } catch {
        toast('检测失败，请先安装并登录 Tailscale。', true);
      } finally {
        detect.disabled = false;
      }
    });
    const tunnel = el(
      'article',
      'card stack',
      title('Tailscale Funnel'),
      sub(status[state.tunnel]),
      sub(state.publicBase || '先检测本机域名，再启动转发。启动前会检查 8443 端口，不接管其他转发。'),
      row(
        !active && detect,
        active
          ? btn(
              '断开转发',
              () =>
                confirmAction(
                  '断开转发',
                  '关闭此进程创建的转发，同时暂停全部固定地址。',
                  'tunnel-stop',
                  {},
                  true,
                ),
              'warn',
            )
          : state.publicBase &&
              btn(
                '启动转发',
                () =>
                  confirmAction(
                    '启用 Tailscale Funnel',
                    '将向公网转发固定地址端口，包括所有已启用地址。服务随此次网关退出而关闭。',
                    'tunnel-start',
                    {},
                  ),
                'primary',
              ),
      ),
    );
    const manual = el(
      'article',
      'card stack',
      title('自定义转发'),
      sub('使用自己的 HTTPS 入口时，转发到以下地址。切勿转发管理面板或本机服务端口。'),
      row(
        el('code', '', target),
        btn('复制目标', () => copy(target)),
      ),
      field('外部 HTTPS 根地址', base),
      sub('这里只设置链接域名，不会自动联网。留空使用本机回环链接。更换域名会暂停并重置所有固定地址。'),
      row(
        btn(
          '保存域名',
          () =>
            confirmAction(
              '更改域名',
              '所有旧地址即刻失效。请重新启用并复制新链接。',
              'public',
              { url: base.value.trim() },
              true,
            ),
          'primary',
        ),
      ),
    );
    const migration = el(
      'article',
      'card stack',
      title('从旧版迁移'),
      sub('从本机选择旧版配置。原生版独立保存，原配置可以继续使用。'),
      row(btn('导入旧配置', chooseLegacy)),
    );
    return el('div', 'stack', migration, tunnel, manual);
  }
  async function inspectCommand(h) {
    const from = page;
    const revision = state.revision;
    try {
      const info = await api('action', { action: 'command-detail', id: h.detail, revision });
      if (
        stopped ||
        dialog.open ||
        page !== from ||
        state.revision !== revision ||
        !state.history.some((item) => item.detail === h.detail)
      )
        return;
      dialog.dataset.command = h.detail;
      show(
        'PowerShell · ' + h.service,
        el(
          'div',
          'stack',
          sub(h.source + ' · ' + h.time + ' · ' + h.ms + ' ms · 退出码 ' + info.exit_code),
          el('pre', '', info.command),
        ),
      );
    } catch (e) {
      toast(e.message, true);
    }
  }
  function callRow(h) {
    return el('div', 'line call-row', el('code', '', h.tool), sub(h.time + ' · ' + h.source),
      row(badge(h.status === '成功', h.status), el('span', 'muted', h.ms + ' ms'),
        h.detail && btn('查看命令', () => inspectCommand(h))));
  }
  function renderFooter() {
    const release = 'v' + state.version.replace('-preview.', ' Preview ');
    const footer = $('#foot');
    footer.replaceChildren(el('div', 'status', el('i'), '在线 · ' + release));
    if (state.tunnel === 'running' || state.tunnel === 'starting' || state.addresses.some((r) => r.active)) {
      footer.append(
        btn('断开全部公网', () => confirmAction('断开全部公网', '停止网关管理的转发并暂停所有固定地址，本机服务继续运行。', 'tunnel-stop', {}, true)),
      );
    }
    footer.append(
      btn(
        '紧急停止',
        () =>
          confirmAction(
            '紧急停止',
            '停止全部服务，取消任务、随网关启动和固定地址授权。',
            'emergency',
            {},
            true,
          ),
        'warn',
      ),
      btn('退出网关', () =>
        confirmAction('退出网关', '断开所有连接并退出原生进程。', 'shutdown', {}, true),
      ),
    );
  }
  // Project only display data into Vue. Tickets, endpoints, approval bodies,
  // local paths and the unmasked URLs stay in the authenticated host.
  const service = (id) => state.servers.find((s) => s.id === id);
  const extKey = (s) => s.kind === 'skill' ? 'skill:' + s.name : 'mcp:' + s.id;
  const calls = (id) => state.history.filter((h) => h.sid === id);
  const writeTools = ['write_file', 'create_directory', 'write_text', 'edit_text', 'draft_batch'];
  const agentTools = ['request_tool_check', 'request_shell', 'run_skill_script', 'task_checkpoint'];
  // The old one-service card must never select a multi-service route or
  // silently choose between two addresses. Those live in the addresses tab.
  function dedicated(id) {
    const matches = state.addresses.filter((r) => r.services?.includes(id));
    if (!matches.length) return null;
    if (matches.length === 1 && matches[0].services.length === 1) return matches[0];
    return undefined;
  }
  function addressSummary(r) {
    const members = (r.services || []).map(service).filter(Boolean);
    const workspaces = members.filter((s) => s.kind === 'workspace').map((s) => s.id);
    if (workspaces.includes(r.primary)) workspaces.unshift(...workspaces.splice(workspaces.indexOf(r.primary), 1));
    const entries = state.history.filter((h) => h.address === r.id && h.status !== '运行中');
    const counts = new Map();
    for (const h of entries) counts.set(h.tool, (counts.get(h.tool) || 0) + 1);
    return {
      id: r.id, name: r.name, slug: r.slug, tail: r.suffix.slice(-4), workspaces,
      services: members.filter((s) => ['stdio', 'demo'].includes(s.kind)).map((s) => s.id),
      skills: members.filter((s) => s.kind === 'skill').map((s) => s.id),
      unavailable: members.filter((s) => !s.running).map((s) => s.id),
      phase: !members.length || (workspaces.length && !r.primary) ? 'changed' : r.active ? 'active' : r.paused ? 'paused' : 'offline',
      mode: r.mode === 'full' ? 'full' : r.review || r.mode, full: r.active && r.mode === 'full',
      remember: r.remember, policy: r.auto ? 'auto' : 'manual', count: entries.length,
      success: entries.filter((h) => h.status === '成功').length,
      elapsed: entries.reduce((sum, h) => sum + h.ms, 0), last: entries.length ? entries[0].started / 1000 : null,
      top: [...counts].sort((a,b) => b[1] - a[1]).slice(0,5).map(([name,n]) => name + ' × ' + n),
    };
  }
  function projectPanel() {
    const { servers, revision } = state;
    const options = (...kinds) => servers.filter((s) => kinds.includes(s.kind))
      .map(({ id, name, running }) => ({ id, title: name, running }));
    const overrides = {};
    const rows = servers.map((s) => {
      const tools = s.tools.map(({name}) => ({name}));
      const allowed = s.tools.filter((t) => t.enabled).map((t) => t.name);
      const route = dedicated(s.id);
      const fixed = route === undefined ? undefined : {
        saved: !!route, policy: route?.auto ? 'auto' : 'manual',
        phase: !route ? 'none' : route.active ? 'active' : route.paused ? 'paused' : 'offline',
      };
      const folder = s.kind === 'workspace';
      const entries = calls(s.id);
      const files = state.historyFiles.filter((h) => h.service === s.id);
      const recovery = files.find((h) => h.recovery);
      if (folder) overrides[s.id] = Object.fromEntries(Object.entries(s.overrides || {})
        .filter(([id]) => service(id)).map(([id,mode]) => [extKey(service(id)),mode]));
      return {
        id: s.id, title: s.name, fixed, skill: s.kind === 'skill', public: false, linked: false,
        state: s.running ? 'running' : s.starting ? 'starting' : s.error ? 'error' : 'stopped',
        tools, allowed, tools_revision: revision, call_count: entries.length, call_revision: state.historyVersion,
        call_running: entries.some((h) => h.status === '运行中'),
        draftCount: state.drafts.filter((d) => d.service === s.id).reduce((sum,d) => sum + d.count, 0),
        workspace: !folder ? null : {
          review_mode: s.mode, write_tools: writeTools, agent_tools: agentTools,
          pending: state.pending.filter((p) => p.sid === s.id).map((p) => ({public:p.remote, address:p.remote ? 'bound' : undefined})),
          history: files.map(() => ({})), command_count: entries.filter((h) => h.detail).length,
          recovery: {active: !!recovery, count: recovery?.count || 0},
        },
      };
    });
    return {
      localAddressesOnly: !state.publicBase, managedBase: state.managedBase, version: state.version, base: state.publicBase ? 'configured' : '',
      tunnel: {mode: state.tunnel === 'running' ? 'managed' : state.tunnel, error: state.tunnel === 'failed'},
      servers: rows,
      addresses: {revision, workspaces: options('workspace'), services: options('stdio','demo'), skills: options('skill'),
        items: state.addresses.map(addressSummary)},
      library: {revision, overrides, gateway: null,
        services: options('stdio').map((o) => ({...o, enabled: service(o.id).global, count: service(o.id).tools.filter(t => t.enabled).length})),
        skills: servers.filter((s) => s.kind === 'skill').map((s) => ({name:s.name, enabled:s.global,
          description:s.description || '未填写说明', package:s.package, python:s.python})),
      },
      logs: state.history.map((h) => ({ time:h.time, id:h.sid, event:`${h.tool} · ${h.source} · ${h.status} · ${h.ms} ms` })),
    };
  }
  const modeInfo = {
    ask: '写入、开发工具检测和 PowerShell 逐次在本机审核。',
    auto: '自动放行开发工具检测和三条固定的 PowerShell 只读查询，其他命令和写入仍需批准。',
    full: '完整访问可免审使用已启用的写入和 PowerShell 工具。命令以你的 Windows 用户身份运行，可访问工作区外的文件和网络，输出直接发送给调用方。只授权给你信任的客户端。重启后须重新确认。',
  };
  function confirmRun(label, explanation, action, data, revision, danger = false, optionalSkills = []) {
    return new Promise((resolve) => {
      const body = el('div', 'stack', sub(explanation));
      const choices = optionalSkills.map((s) => {
        const [input, label] = check(false, `同时启动 Skill 文件服务「${s.name}」（不执行脚本）`);
        body.append(label);
        return {input, id:s.id};
      });
      show(label, body, '确认', async () => {
        if (choices.length) data.startSkills = choices.filter((c) => c.input.checked).map((c) => c.id);
        const result = await run(action, data, revision);
        resolve(!!result);
      }, danger);
      dialog.addEventListener('close', () => resolve(false), {once:true});
    });
  }
  function go(name) {
    view.navigate(({stdio:'mcp',overview:'home'})[name] || name);
  }
  // The switch controls the route, not the network. Check the same fixed
  // endpoint the connector will use, keeping the secret out of diagnostics.
  function connectionSettings(message) {
    show('固定地址连接', sub(message), '打开连接设置', () => { dialog.close(); go('settings'); });
  }
  function offerTunnel(id, revision, summary, contact) {
    const routes = state.addresses.filter((r) => r.active).map((r) => r.name);
    const body = el('div', 'stack', sub(summary), sub(contact), sub('Tailscale 转发未开启。启动后，持有对应链接的人可访问本机所有已启用的固定地址：' + routes.join('、') + '。退出网关会停止转发。'));
    show('启动 Tailscale 转发？', body, '启动转发并复制', async () => {
      if (!await run('tunnel-start', {}, revision) || stopped) return;
      const message = sub('等待 Tailscale 就绪。关闭此窗口将取消复制，不会停止转发。');
      show('正在启动转发', message);
      const until = Date.now() + 25000;
      while (!stopped && dialog.open && message.isConnected && state.tunnel === 'starting' && Date.now() < until) {
        await new Promise((resolve) => setTimeout(resolve, 450));
        if (!stopped && dialog.open && message.isConnected) await refresh();
      }
      if (stopped || !dialog.open || !message.isConnected) return;
      if (state.tunnel !== 'running') {
        connectionSettings(state.tunnel === 'starting' ? '转发仍在启动，请稍后重新检查。' : '转发未就绪。请检查 Tailscale 登录、Funnel 授权、8443 端口和固定地址开关。');
        return;
      }
      // Only the start and ready events may have advanced the revision.
      if (state.revision !== revision + 2) {
        show('连接状态已变化', sub('请重新核对固定地址后复制。'));
        return;
      }
      dialog.close();
      await copyAddress(id, state.revision, false);
    });
  }
  let checkingAddress = false;
  async function checkAddress(id, revision, forCopy = false) {
    if (busy || stopped || checkingAddress || revision !== state.revision || dialog.open) return false;
    const record = state.addresses.find((r) => r.id === id);
    if (!record) return false;
    if (!record.active) {
      if (!record.services.length || (!record.primary && record.services.some((sid) => service(sid)?.kind === 'workspace'))) {
        show('固定地址需要复核', sub('请在编辑器中选择资源并核对主要工作区。'), '编辑地址', () => { dialog.close(); view.editAddress(id); });
      } else if (record.primary && !service(record.primary)?.running) {
        show('主要工作区未运行', sub('请先启动主要工作区，再检查固定地址。'), '查看工作区', () => { dialog.close(); view.select(record.primary); });
      } else {
        show('固定地址已暂停', sub('暂停的地址无法接入。启用后请重新复制公网 HTTPS 地址。'), '前往启用', () => {
          if (revision !== state.revision) throw Error('地址状态已变化，请重新检查。');
          return address({action:'resume', id, revision});
        });
      }
      return false;
    }
    const from = page, focus = selected;
    const current = () => !stopped && !busy && !dialog.open && page === from && selected === focus && revision === state.revision;
    checkingAddress = true;
    try {
      const {count, forward, last} = await api('action', {action:'probe-address', id, revision});
      if (!current()) return false;
      const summary = `本机固定地址握手成功，可见 ${count} 个工具。`;
      const contact = last ? `最近的客户端请求：${last}。` : '本次启用后还没有客户端通过这个地址接入。';
      if (forward === 'idle' || forward === 'failed') {
        offerTunnel(id, revision, summary, contact);
        return false;
      }
      if (forward === 'starting') {
        toast('Tailscale 转发正在启动，请就绪后重试。');
        return false;
      }
      if (forward === 'local') {
        connectionSettings(summary + '尚未设置公网 HTTPS 域名。');
        return false;
      }
      if (forCopy) return true;
      const detail = forward === 'running' ? 'Tailscale 正在转发。' : '请确认自定义 HTTPS 转发指向当前网关的固定地址端口。';
      show('固定地址检查', el('div','stack',title(summary),sub(contact),sub(detail + '本次检查未访问公网。'),
        sub(count ? '请把完整的公网 HTTPS 地址粘贴到连接器，保留路径和密钥。' : '请启动绑定的服务并启用工具。')));
    } catch (e) {
      if (current()) show('固定地址检查失败', sub(e.message));
    } finally {
      checkingAddress = false;
    }
    return false;
  }
  async function copyAddress(id, revision, local) {
    if (busy || stopped || checkingAddress || revision !== state.revision) return false;
    if (!local && !state.publicBase) {
      show('尚未设置公网 HTTPS 地址', sub('进入连接设置，检测 Tailscale 域名或填写自定义 HTTPS 根地址。更换域名后旧链接失效，请重新启用并复制。'),
        '打开连接设置', () => { dialog.close(); go('settings'); });
      return false;
    }
    if (!local && !await checkAddress(id, revision, true)) return false;
    try {
      const action = local ? 'copy-local-address' : 'copy-public-address';
      const {url} = await api('action', {action,id,revision});
      if (stopped || revision !== state.revision || dialog.open) return false;
      if (!url.startsWith(local ? 'http://127.0.0.1:' : 'https://')) throw Error('地址类型不匹配，请检查连接设置。');
      const ok = await copy(url);
      if (ok && !local && state.tunnel !== 'running') toast('已复制 HTTPS 地址。请确认自定义转发已运行。');
      return ok;
    } catch (e) { toast(e.message,true); return false; }
  }
  function addWorkspace() {
    return new Promise((resolve) => {
      add('workspace', '', resolve);
      dialog.addEventListener('close', () => resolve(false), {once:true});
    });
  }
  async function address(change) {
    const {action,id,revision} = change;
    if (busy || stopped || state.revision !== revision) return false;
    if (action === 'copy') return copyAddress(id,revision,false);
    if (action === 'add-workspace') return addWorkspace();
    const record = state.addresses.find((r) => r.id === id);
    if (action !== 'create' && !record) return false;
    if (action === 'create' || action === 'edit') {
      const {name, slug, mode, remember, policy, workspaces} = change;
      const primary = workspaces[0] || '';
      const services = [...workspaces, ...change.services, ...change.skills];
      const auto = policy === 'auto';
      const startup = services.filter((sid) => auto && !service(sid).auto && (!record?.auto || !record.services?.includes(sid)));
      const activate = !record?.paused && (!primary || service(primary).running);
      if (!activate && mode === 'full' && !remember) {
        toast('请先启动主要工作区并启用地址，或选择记住完整访问偏好。',true);
        return false;
      }
      const startSkills = change.skills.filter((sid) => activate && !service(sid).running && !record?.services.includes(sid));
      const data = {id,name,slug:record?.slug === slug ? '' : slug,mode,remember,services,primary,auto,startup,activate,startSkills};
      if (!record && change.key) data.key = change.key;
      const notes = [activate ? '保存后立即启用。持有完整地址的人可以使用已授权的资源。' : '保存后保持暂停，需手动启用。',
        '绑定资源：' + services.map((sid) => service(sid).name).join('、') + '。'];
      if (primary) notes.push('主要工作区：' + service(primary).name + '。' + modeInfo[mode]);
      if (workspaces.length > 1) notes.push('其他工作区仍使用要求审核。');
      if (startSkills.length) notes.push('同时启动 Skill 文件服务：' + startSkills.map((sid) => service(sid).name).join('、') + '。不执行脚本。');
      const idle = services.filter((sid) => !service(sid).running && !startSkills.includes(sid));
      if (idle.length) notes.push('未运行：' + idle.map((sid) => service(sid).name).join('、') + '。请在连接总览启动后使用。');
      if (record && slug && record.slug !== slug) notes.push('更换短路径会重置密钥，旧链接立即失效。');
      if (startup.length) notes.push('将随网关启动：' + startup.map((sid) => service(sid).name).join('、') + '。');
      return confirmRun('确认保存固定地址 · ' + name, notes.join('\n'), 'save-address', data, revision, mode === 'full');
    }
    const operations = {
      pause: ['暂停固定地址','暂停后保留地址与配置，可手动启用。'],
      resume: ['启用固定地址','持有此地址的客户端可以访问已绑定资源。完整访问需要另行确认。'],
      reset: ['重置密钥','旧链接立即失效，地址将暂停，需重新启用并复制。'],
      delete: ['删除固定地址','旧链接永久失效。保留关联的工作区、服务和 Skill。'],
      full: ['确认完整访问', modeInfo.full],
    };
    const [label,description] = operations[action];
    const optionalSkills = action === 'resume' ? record.services.map(service).filter((s) => s?.kind === 'skill' && !s.running) : [];
    return confirmRun(label + ' · ' + record.name, description, action === 'full' ? 'mode' : action + '-address',
      action === 'full' ? {id,mode:'full'} : {id}, revision, ['reset','delete','full'].includes(action), optionalSkills);
  }
  async function library(change, workspace, revision) {
    if (busy || stopped || revision !== state.revision) return false;
    if (change.action === 'create') {
      view.navigate('addresses',state.servers.filter((s) => s.global).map((s) => s.id));
      return true;
    }
    if (change.action === 'import') {
      const content = change.text;
      const head = content.replace(/^\uFEFF/, '').replaceAll('\r\n','\n').split('\n---\n');
      const name = head.length > 1 && head[0].startsWith('---\n') && head[0].match(/^name:[ \t]*(.+)$/m)?.[1]?.trim().replace(/^(['"])(.*)\1$/, '$2');
      if (!name) {toast('请在 SKILL.md 的开头说明区填写 name，或使用「添加自定义 Skill」。',true); return false;}
      return !!await run('add-skill',{name,content},revision);
    }
    const target = state.servers.find((s) => ['skill','stdio'].includes(s.kind) && extKey(s) === change.key);
    if (!target) return false;
    if (change.action === 'remove') return !!await run('remove',{id:target.id},revision);
    const {mode} = change;
    const ok = await run(workspace ? 'override' : 'global',workspace ? {id:workspace,primary:target.id,mode} : {id:target.id,mode},revision);
    if (ok && mode === 'on' && !target.running && target.kind === 'stdio') toast('已启用扩展，请先启动对应服务。');
    return !!ok;
  }
  let skipped = false, tested;
  function firstRun() {
    return state.servers.length === 1 && state.servers[0].kind === 'demo' && !state.addresses.length;
  }
  async function probe(id) {
    const revision = state.revision;
    if (id === 'demo') tested = undefined;
    const result = await run('probe', {id}, revision);
    if (!result || stopped || state.revision !== revision || !service(id)?.running) return;
    if (id === 'demo') {
      tested = {revision, count:result.count};
      renderWelcome();
    }
    toast(`测试通过，本机可见 ${result.count} 个工具`);
  }
  function renderWelcome() {
    const welcome = $('#welcome');
    welcome.replaceChildren();
    if (!firstRun() || skipped || page !== 'home') return;
    const ready = tested?.revision === state.revision && service('demo').running;
    const skip = btn('跳过', () => { skipped = true; renderWelcome(); }, 'plain');
    const block = el('section', ready ? 'first-run first-run-ready' : 'first-run');
    block.setAttribute('aria-label', '首次使用');
    if (ready) {
      block.append(el('div','',el('h3','',`测试通过，本机可见 ${tested.count} 个工具`),
        sub('文件夹默认只读。导入的 MCP 服务需要手动启动。公网访问请在连接设置中配置。')),
        el('div','first-run-options',btn('添加本地目录', () => perform('folder'), 'primary'),
          btn('粘贴 JSON 添加 MCP', () => perform('json')), btn('从 Codex 导入', () => perform('import'))),
        el('div','first-run-footer','可跳过，之后从接入指南找回',skip));
    } else {
      const active = service('demo').running;
      const check = btn(active ? '开始检测' : '启动服务后检测', () => probe('demo'), 'primary');
      check.disabled = !active;
      block.append(el('div','',el('h3','','先用模拟服务检查本机连接'),
        sub('使用离线示例，只核对工具清单，不调用业务工具。你可以稍后再开启公网。')),row(skip,check));
    }
    welcome.append(block);
  }
  function guide() {
    const body = el('div','stack',
      title('1. 验证本机连接'), sub('展开运行中的服务，点「测试连接」检查本机客户端可见的工具数量。'),
      title('2. 添加工作区和 MCP'), sub('点击「添加服务」，选择本地目录、从 Codex 导入或粘贴 JSON。启动可信的 MCP 服务并勾选工具。工作区初始只读，审核模式不限制第三方 MCP。'),
      title('3. 启用 Skill'), sub('在 Skill 页扫描并导入本机目录。全局启用后本机工作区默认继承，也可在工作区扩展中逐项覆盖。公网地址中的资源单独选择。'),
      title('4. 连接 Gemini'), sub('在连接设置中检测 Tailscale 域名并启动转发，或配置自己的 HTTPS 入口。添加固定地址，核对资源和审核方式，启用后将「复制公网 HTTPS」得到的完整链接填入连接器。请妥善保管链接，暂停地址可撤销访问。'),
      row(btn('连接设置', () => { dialog.close(); go('settings'); }),btn('固定地址', () => { dialog.close(); go('addresses'); })));
    if (skipped && firstRun()) body.append(btn('重新显示首次向导', () => {
      dialog.close(); skipped = false; go('home'); renderWelcome();
    }));
    show('接入指南',body);
  }
  function controls(id) {
    if (!id) return ['network','folder','json','import','help'];
    const s = service(id);
    if (!s) return [];
    const actions = ['remove','service','approval','recovery','draft'];
    const route = dedicated(id);
    if (route === null) actions.push('fixed-create');
    else if (route) {
      actions.push('fixed-copy','fixed-settings','fixed-reset','fixed-forget',route.active ? 'fixed-pause' : 'fixed-resume');
      if (route.primary) actions.push('fixed-switch');
    }
    if (s.starting) actions.push('stop');
    else if (!s.running) actions.push('start');
    else {
      actions.push('restart','stop','probe');
      if (s.kind === 'workspace') actions.push(...Object.keys(modeInfo).map((m) => 'workspace-mode:' + m),
        ...s.tools.map((t) => 'workspace-tool:' + t.name));
    }
    return actions;
  }
  async function perform(action,id) {
    if (busy || stopped) return;
    if (action === 'help') return guide();
    if (action === 'network') return go('settings');
    if (action === 'json') return add('stdio');
    if (action === 'import') return previewMCP();
    if (action === 'skill') return add('skill');
    if (action === 'package') return chooseSkillFolder();
    if (action === 'folder') {
      const added = await addWorkspace();
      if (added) view.select(added);
      return;
    }
    if (action === 'manage-skill') {
      const skill = state.servers.find((s) => s.kind === 'skill' && s.name === id);
      if (skill) view.select(skill.id);
      return;
    }
    const s = service(id);
    if (!s || !controls(id).includes(action)) return;
    if (action.startsWith('fixed-')) {
      const record = dedicated(id);
      if (action === 'fixed-create') return view.navigate('addresses',[id]);
      if (!record) return;
      if (action === 'fixed-settings' || action === 'fixed-switch') return view.editAddress(record.id);
      const op = action.slice(6);
      return address({id:record.id, action:op === 'forget' ? 'delete' : op, revision:state.revision});
    }
    if (action === 'probe') return probe(id);
    if (action === 'remove') return confirmAction('删除 ' + s.name, '从网关和关联地址中移除。保留磁盘原文件与 Codex 配置。','remove',{id},true);
    if (action === 'service') return show('服务状态 · ' + s.name, sub(s.error || '请查看服务启停状态。'));
    if (action === 'approval') {
      const items = state.pending.filter((p) => p.sid === s.id);
      if (items.length === 1) return review(items[0]);
      return go('pending');
    }
    if (action === 'draft' || action === 'recovery') {
      const item = (action === 'draft' ? state.drafts : state.historyFiles).find((d) => d.service === id);
      if (item) return inspectFiles(item,action === 'recovery');
      return;
    }
    if (action.startsWith('workspace-mode:')) {
      const mode = action.split(':')[1];
      return confirmAction('切换本机审核 · ' + s.name,modeInfo[mode],'mode',{id, mode},mode === 'full');
    }
    if (action.startsWith('workspace-tool:')) {
      const name = action.slice('workspace-tool:'.length);
      const target = s.tools.find((t) => t.name === name);
      if (!target) return;
      const names = s.tools.filter((t) => t.enabled !== (t === target)).map((t) => t.name);
      return confirmAction((target.enabled ? '关闭 ' : '启用 ') + name, target.description + ' 变更权限将暂停关联固定地址。', 'tools',{id,names}, !target.enabled);
    }
    if (['stop','restart','start'].includes(action)) {
      if (action !== 'stop' && s.kind === 'stdio') return confirmAction('运行 MCP · ' + s.name,'以当前 Windows 用户身份运行此服务。仅启动你信任的程序。',action,{id});
      await run(action,{id});
    }
  }

  function renderSections() {
    const sections = $('#service-sections');
    const s = service(selected);
    const open = sections.querySelector('details[open]') !== null;
    sections.replaceChildren();
    if (!s) return;
    if (s.error) sections.append(el('p','warn',s.error));
    const actions = row(
      dedicated(s.id) !== null && btn('添加固定地址', () => view.navigate('addresses',[s.id])),
      s.running && btn('本机连接', () => credentials(s).catch((e) => toast(e.message,true))),
      s.running && s.kind === 'workspace' && btn('工具权限',() => editTools(s)),
      btn('随网关启动 · ' + (s.auto ? '开' : '关'), () => confirmAction('随网关启动',
        s.auto ? '下次需手动启动此服务。' : '以后启动网关时自动运行此服务。','auto',{id:s.id})),
    );
    if (s.kind === 'skill' || s.kind === 'workspace') {
      actions.append(btn('复制 Skill 提示词', () => copy('请先查看连接器提供的工具清单，使用名称为 list_skills 或以 __list_skills 结尾的工具查询 Skill。根据任务选择合适的 Skill，用同一服务的 read_skill 读取说明；需要配套文本时使用 read_skill_file。仅在我要求的任务范围内使用可信文件和脚本。')));
    }
    sections.append(actions);
    if (s.kind === 'workspace') {
      const files = fileControls(s);
      if (files.childElementCount) sections.append(files);
      const entries = calls(s.id);
      if (entries.length) {
        const details = el('details','',el('summary','','工具调用 ' + entries.length + ' 次'),entries.map(callRow));
        details.open = open;
        sections.append(details);
      }
    }
  }
  function renderExtras() {
    renderWelcome();
    const pending = $('#pending');
    const events = $('#events');
    const settingsPage = $('#settings');
    pending.replaceChildren();
    const historyOpen = !!events.querySelector('details[open]');
    events.replaceChildren();
    if (page === 'pending') {
      for (const p of state.pending) pending.append(el('div','card line',title(p.service + ' · ' + p.tool),
        row(btn('拒绝', () => run('reject',{id:p.id}),'warn'),btn('查看详情',() => review(p),'primary'))));
    }
    if (page === 'events' && state.history.length) {
      events.append(row(btn('清空记录', () => confirmAction('清空记录',
        '删除本次运行中的调用记录和命令原文。已执行的操作不受影响。','clear-history',{},true))));
      const commands = state.history.filter((h) => h.detail);
      if (commands.length) {
        const history = el('details','',el('summary','','已执行命令 · ' + commands.length),commands.map(callRow));
        history.open = historyOpen;
        events.append(history);
      }
    }
    if (page !== 'settings') settingsPage.replaceChildren();
    else {
      const version = JSON.stringify([state.publicBase,state.mcpPort,state.tunnel]);
      if (!settingsPage.firstChild || version !== settingsVersion) {
        settingsPage.replaceChildren(settings());
        settingsVersion = version;
      }
    }
  }
  const host = {
    native:true, logo: $('link[rel=icon]').href, controls, perform, library, address,
    page(name) {
      page = name;
      renderExtras();
      document.title = 'DeskPier v' + state.version.replace('-preview.', ' Preview ') + ' · ' + pages[page];
    },
    focus(id) {
      selected = id;
      if (state) renderSections();
    },
    async probeAddress(id, revision) { await checkAddress(id,revision); },
    async copyLocal(id, revision) { await copyAddress(id,revision,true); },
    scanSkills(path) { return api('action', {action:'scan-local',path,revision:state.revision}); },
    async installSkills(ticket,ids,revision) {
      const result = await run('import-local',{ticket,ids},revision);
      return !!result;
    },
    async pickFolder() {
      try { return (await api('action',{action:'pick-folder',revision:state.revision})).path || ''; }
      catch(e) { toast(e.message,true); return ''; }
    },
    async setTools(id,names,revision) { await run('tools',{id,names},revision); },
    async clearCalls(id,historyVersion) { await run('clear-calls',{id,historyVersion}); },
    async listCalls(id) {
      return { revision:state.historyVersion, rows:calls(id).map((h) => ({
        id:String(h.sequence), name:h.tool, started:h.started/1000, source:h.address ? 'address' : 'local',
        status: h.status === '运行中' ? 'running' : h.status === '成功' ? 'completed' : h.status === '中断' ? 'interrupted' : 'error',
        duration_ms:h.status === '运行中' ? null : h.ms, argument_count:h.arguments, argument_names:h.argumentNames || [], result_count:h.status === '运行中' ? null : h.results, structured:h.structured,
      })) };
    },
  };
  function render() {
    const projection = projectPanel();
    if (!view) {
      view = DeskPierOverview.mount($('#overview'),projection,host);
      if (destination === 'settings') go('settings');
      else host.page('home');
    } else view.update(projection);
    renderFooter();
    renderSections();
    renderExtras();
  }

  (async () => {
    if (!ticket) {
      offline('请双击 DeskPier 原生版重新打开面板。');
      return;
    }
    try {
      key = (await api('session', {}, ticket)).key;
      await refresh();
      setInterval(() => refresh(), 2200);
    } catch (e) {
      offline('授权链接已失效。请双击原生版重新打开面板。');
    }
  })();
})();
