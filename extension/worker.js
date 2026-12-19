'use strict';

// No permanent host permissions. Both document grants come from toolbar clicks.
// Session storage holds routing identifiers only, never a URL, image or chat.
const PANEL = 'http://127.0.0.1:18767';
const CHAT = 'https://gemini.google.com';

function bindChat(pair) {
  if (location.origin !== 'https://gemini.google.com' ||
      !/^(?:\/u\/\d+)?\/app\/[A-Za-z0-9_-]+\/?$/.test(location.pathname)) return false;
  const path = location.pathname + location.search;
  const current = () => location.pathname + location.search === path && !document.prerendering;
  const unbind = () => {
    chrome.runtime.onMessage.removeListener(receive);
    window.removeEventListener('pagehide', unbind);
    window.navigation?.removeEventListener('navigate', navigate);
  };
  const navigate = event => {
    const next = new URL(event.destination.url);
    if (next.origin !== location.origin || next.pathname + next.search !== path) unbind();
  };
  function receive(msg, sender, reply) {
    if (sender.id !== chrome.runtime.id || msg.pair !== pair) return;
    if (!current()) return reply('expired');
    if (msg.op === 'ping') return reply('ready');
    if (msg.op !== 'png') return;
    const editors = document.querySelectorAll('rich-textarea .ql-editor, input-area-v2 .ql-editor');
    const editor = editors[0];
    if (editors.length !== 1 || !editor.isContentEditable || !editor.getClientRects().length ||
        editor.closest('[aria-disabled="true"], [inert]') || editor.textContent.replace(/[\u200B\uFEFF]/g, '').trim() ||
        editor.querySelector('img, [contenteditable="false"]')) return reply('busy');
    const area = editor.closest('input-area-v2, input-container, form') || editor.closest('rich-textarea');
    if (area.querySelector('uploader-file-preview, file-preview, .file-preview, .attachment-chip') ||
        [...area.querySelectorAll('input[type=file]')].some(input => input.files.length)) return reply('busy');
    // Use only the composer. No send button, Enter key, private endpoint or system clipboard.
    const bytes = Uint8Array.from(atob(msg.data), c => c.charCodeAt(0));
    if (!current() || !editor.isConnected || bytes.length > 2097152) return reply('expired');
    const transfer = new DataTransfer();
    transfer.items.add(new File([bytes], 'DeskPier.png', {type: 'image/png'}));
    // Select a single route up front. A handled drop may start an async upload
    // without acknowledging it, so never follow it with a speculative paste.
    const drop = editor.closest('[xap-dropzone]') || area.querySelector('[xap-dropzone]');
    if (drop) {
      let handled = false;
      for (const type of ['dragenter', 'dragover', 'drop']) {
        if (!current() || !editor.isConnected || !drop.isConnected) return reply('expired');
        const event = new DragEvent(type, {dataTransfer: transfer, bubbles: true, cancelable: true, composed: true});
        drop.dispatchEvent(event);
        handled ||= event.defaultPrevented;
      }
      return reply(handled ? 'attempted' : 'unconfirmed');
    }
    const event = new ClipboardEvent('paste', {clipboardData: transfer, bubbles: true, cancelable: true, composed: true});
    editor.dispatchEvent(event);
    // preventDefault only means the app handled the paste. The thumbnail is the user's check.
    reply(event.defaultPrevented ? 'attempted' : 'unconfirmed');
  }
  globalThis.deskPierUnbind?.();
  globalThis.deskPierUnbind = unbind;
  chrome.runtime.onMessage.addListener(receive);
  window.addEventListener('pagehide', unbind, {once: true});
  window.navigation?.addEventListener('navigate', navigate);
  return true;
}

function bindPanel(pair, origin) {
  if (location.origin !== origin || location.pathname !== '/' || !document.querySelector('#access-alert [data-op="screen-copy"]')) return false;
  globalThis.deskPierAbort?.abort();
  const controller = globalThis.deskPierAbort = new AbortController();
  const {signal} = controller;
  window.addEventListener('pagehide', () => controller.abort(), {once: true, signal});
  window.addEventListener('deskpier:png', async event => {
    const {pair: id, key, data} = event.detail ?? {};
    if (id !== pair || typeof key !== 'string' || !/^[a-f0-9-]{36}$/.test(key) ||
        !document.querySelector(`[data-op="screen-pair"][data-pair="${pair}"]`)) return;
    let status = 'expired';
    try { status = await chrome.runtime.sendMessage({pair, data}); } catch { /* Pairing ended. */ }
    if (!signal.aborted) window.dispatchEvent(new CustomEvent('deskpier:result:' + key, {detail: status}));
  }, {signal});
  window.dispatchEvent(new CustomEvent('deskpier:offer', {detail: pair}));
  return !!document.querySelector(`[data-op="screen-pair"][data-pair="${pair}"]`);
}

function badge(tabId, text, title) {
  return Promise.all([chrome.action.setBadgeText({tabId, text}), chrome.action.setTitle({tabId, title})]);
}
async function selectTab(tab) {
  const url = new URL(tab.url);
  const tabId = tab.id;
  const target = {tabId};
  if (url.origin === CHAT) {
    await chrome.storage.session.remove('link');
    const pair = crypto.randomUUID();
    const [chat] = await chrome.scripting.executeScript({target, func: bindChat, args: [pair]});
    if (!chat?.result || !chat.documentId) return badge(tabId, '!', '请先打开一个已有消息的 Gemini 对话');
    await chrome.storage.session.set({link: {pair, tabId, doc: chat.documentId, until: Date.now() + 120000}});
    return badge(tabId, '1', '两分钟内，在已共享窗口的 DeskPier 面板点击扩展图标');
  }
  if (url.origin !== PANEL || url.pathname !== '/') return badge(tabId, '!', '请在 Gemini 对话或 DeskPier 本机面板中使用');
  const {link} = await chrome.storage.session.get('link');
  if (!link || link.source || Date.now() > link.until ||
      await chrome.tabs.sendMessage(link.tabId, {op: 'ping', pair: link.pair}, {documentId: link.doc}) !== 'ready')
    return badge(tabId, '!', '请先在 Gemini 对话中点击扩展图标');
  const [panel] = await chrome.scripting.executeScript({target, func: bindPanel, args: [link.pair, PANEL]});
  if (!panel?.result || !panel.documentId) return badge(tabId, '!', '请先在此面板开启窗口共享');
  await chrome.storage.session.set({link: {...link, source: tabId, sourceDoc: panel.documentId}});
  return badge(tabId, '2', '请在本机面板点击「开启自动附图」');
}
let selecting = Promise.resolve();
chrome.action.onClicked.addListener(tab => {
  selecting = selecting.then(() => selectTab(tab)).catch(() => badge(tab.id, '!', '请重新选择 Gemini 对话和面板')).catch(() => {});
});

async function deliver(message, sender) {
  const {link} = await chrome.storage.session.get('link');
  if (!link?.sourceDoc || sender.id !== chrome.runtime.id || sender.origin !== PANEL ||
      sender.tab?.id !== link.source || sender.documentId !== link.sourceDoc || sender.frameId !== 0 ||
      message.pair !== link.pair || typeof message.data !== 'string' || message.data.length > 2796204 ||
      !message.data.startsWith('iVBORw0KGgo')) return 'expired';
  return chrome.tabs.sendMessage(link.tabId, {op: 'png', pair: link.pair, data: message.data}, {documentId: link.doc});
}
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  deliver(message, sender).then(status => reply(status || 'expired'), () => reply('expired'));
  return true;
});
