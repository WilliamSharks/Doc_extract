// Shared DOM and browser storage fixture for offline and loopback UI tests.
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = readFileSync(path.join(__dirname, '..', 'demo.html'), 'utf8');
const scripts = Array.from(html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi), match => match[1]);
const elementIds = new Set(Array.from(html.matchAll(/\bid="([\w-]+)"/g), match => match[1]));
const cacheKey = 'a23.llm.gateway.config';
const languageKey = 'a23.ui.language';
const resumeKey = 'a23.batch.resume.v1';
const sessionPath = '/auth/local-session';
const statusPath = '/llm/config/status';
const tick = () => new Promise(resolve => setImmediate(resolve));

class Control extends EventTarget {
  value = '';
  dataset = {};
  style = {};
  querySelector() { return null; }
  querySelectorAll() { return []; }
  attributes = new Map();
  setAttribute(name, value) { this.attributes.set(name, value); this[name] = value; }
  getAttribute(name) { return this.attributes.get(name); }
  disabled = false;
  classes = new Set();
  classList = {
    contains: name => this.classes.has(name),
    add: name => this.classes.add(name), remove: name => this.classes.delete(name),
    toggle: (name, active) => active ? this.classes.add(name) : this.classes.delete(name)
  };
  add() {}
  appendChild() {}
  focus() {}
}

function storage(entries) {
  const data = new Map(entries);
  const writes = [];
  return {
    get length() { return data.size; },
    key(index) { return Array.from(data.keys())[index] ?? null; },
    writes, getItem: key => data.get(key) ?? null, removeItem: key => data.delete(key),
    setItem(key, value) { writes.push([key, value]); data.set(key, value); }
  };
}

function model() {
  const item = { provider_type: 'cloud', provider: 'kimi', base_url: 'https://api.moonshot.cn/v1',
                 model: 'offline-model', label: 'Kimi', has_api_key: true };
  return { ...item, internal_only: true, provider_configs: { kimi: { ...item, internal_only: true } } };
}

async function openPage(url, { config = model(), bootstrap = true, cookies = true, savedStorage,
                               savedSession, readTask, readBatch, beforeGateway } = {}) {
  const elements = new Map();
  function field(id) {
    if (!elementIds.has(id)) return null;
    if (!elements.has(id)) elements.set(id, new Control());
    return elements.get(id);
  }
  const body = new Control();
  const markup = html.split('<script id="ui-language">')[0];
  for (const match of markup.matchAll(/<input id="(sourceInput\w+)"[^>]+accept="([^"]+)"/g)) {
    field(match[1]).accept = match[2];
  }
  for (const match of markup.matchAll(/<\w+ [^>]*id="([\w-]+)"[^>]*data-zh="([^"]+)">([^<]+)</g)) {
    const element = field(match[1]);
    element.setAttribute('data-zh', match[2]);
    element.textContent = match[3];
  }
  for (const match of markup.matchAll(/<\w+\s+[^>]*id="([\w-]+)"[^>]*\s(placeholder|data-placeholder)="([^"]+)" data-zh-\2="([^"]+)"/g)) {
    field(match[1]).setAttribute(match[2], match[3]);
    field(match[1]).setAttribute(`data-zh-${match[2]}`, match[4]);
  }
  body.classList.add('llm-gateway-active');
  const location = new URL(url);
  const manualToken = randomUUID(), modelKey = randomUUID();
  const local = savedStorage || storage([[cacheKey, JSON.stringify({ provider: 'obsolete', api_key: modelKey })]]);
  const session = savedSession || storage([['a23.access.token', manualToken]]);
  const calls = [];
  let cookieIssued = false;
  const ready = () => Boolean(config && (config.provider_type === 'local' || config.has_api_key));
  const reply = (status, data) => ({ ok: status === 200, status, json: async () => data });

  async function fetch(input, options) {
    const endpoint = new URL(input, location);
    const bearer = new Headers(options.headers).get('Authorization');
    const route = endpoint.pathname;
    calls.push({ route, method: options.method || 'GET', hasBearer: Boolean(bearer),
                 hasBody: Boolean(options.body), credentials: options.credentials });
    if (route === sessionPath) {
      assert.equal(endpoint.origin, location.origin);
      cookieIssued = bootstrap && cookies && options.credentials === 'include';
      return reply(bootstrap ? 200 : 401, { session_established: bootstrap, model_ready: ready() });
    }
    if (!(cookieIssued && options.credentials === 'include') && bearer !== 'Bearer ' + manualToken) {
      return reply(401, { detail: 'A valid access token is required.' });
    }
    if (route === statusPath) return reply(200, { exists: !!config, model_ready: ready(), config });
    if (readBatch && /^\/batches\/[^/]+$/.test(route)) return reply(200, await readBatch(route.split('/')[2]));
    if (readTask && /^\/task\/[^/]+\/result$/.test(route)) return reply(200, await readTask(route.split('/')[2]));
    if (route === '/llm/test') return reply(200, { ok: true });
    if (route === '/llm/config/save') {
      const input = JSON.parse(options.body);
      assert.ok(input.api_key === modelKey || (config && !input.api_key));
      const saved = { provider: input.provider, provider_type: input.provider_type, model: input.model,
                      base_url: input.base_url, has_api_key: true };
      config = { ...saved, provider_configs: { [saved.provider]: saved } };
      return reply(200, { ok: true, exists: true, model_ready: true, config });
    }
    if (route === '/llm/config' && options.method === 'DELETE') {
      config = null;
      return reply(200, { ok: true });
    }
    throw new Error('未预期的请求路径 ' + route);
  }

  const document = {
    querySelector: () => null,
    body, documentElement: {}, getElementById: field, createElement: () => new Control(),
    querySelectorAll: selector => [...elements.values()].filter(control => control.attributes.has(selector.slice(1, -1))),
    get cookie() { throw new Error('页面不应读取会话 Cookie'); },
    set cookie(value) { throw new Error('页面不应写入会话 Cookie'); }
  };
  class DataTransfer {
    files = [];
    items = { add: file => this.files.push(file) };
  }
  const dialogs = [];
  const page = { URL, URLSearchParams, Headers, Blob, Option: Control, DataTransfer, fetch, location, localStorage: local, sessionStorage: session, document,
    alert: message => dialogs.push(message), confirm: message => { dialogs.push(message); return false; } };
  page.window = page;
  const events = new EventTarget();
  page.addEventListener = events.addEventListener.bind(events);
  page.dispatchEvent = events.dispatchEvent.bind(events);
  vm.createContext(page);
  for (const symbol of ['const resultQuality = (', 'const ui = (', 'function apiFetch(', 'function refreshProgress(', 'function bindGateway(']) {
    const script = scripts.find(code => code.includes(symbol));
    assert.ok(script);
    if (symbol === 'function bindGateway(') beforeGateway?.(page);
    vm.runInContext(script, page);
  }
  await tick();
  return {
    apiFetch: page.apiFetch, field, calls, local, session, manualToken, modelKey, document, dialogs,
    evaluate: code => vm.runInContext(code, page),
    select(id, value) { field(id).value = value; field(id).dispatchEvent(new Event('change')); },
    inGateway: () => body.classes.has('llm-gateway-active'),
    async click(id) { field(id).dispatchEvent(new Event('click')); await tick(); },
    type(id, value) { field(id).value = value; field(id).dispatchEvent(new Event('input')); },
    checkStorage() {
      assert.equal(session.getItem('a23.access.token'), null);
      for (const [key, value] of [...local.writes, ...session.writes]) {
        if (key === languageKey) {
          assert.ok(value === 'en' || value === 'zh');
          continue;
        }
        if (key.startsWith('a23.revision.draft.v1:')) {
          assert.ok(local.writes.some(([k, v]) => k === key && v === value));
          const draft = JSON.parse(value);
          assert.deepEqual(Object.keys(draft).sort(), ['at','item']);
          assert.match(key, /:\d+:[\w-]+$/);
          assert.ok(Array.isArray(draft.item.changes));
          assert.doesNotMatch(value, /"source_document"|"trace_items"|"quote"|"file_path"/);
        } else assert.equal(key, cacheKey);
        for (const privateValue of [manualToken, modelKey, '"api_key"', 'internal_only']) {
          assert.ok(!value.includes(privateValue));
        }
      }
      const cached = local.getItem(cacheKey) || '{}';
      assert.ok(!cached.includes('obsolete') && !cached.includes('"api_key"'));
    }
  };
}

async function reviewEditor(items, options = {}) {
  const p = await openPage(options.origin || 'http://localhost/', options);
  const editor = p.field('docEditor');
  const rows = [], headers = [], selected = [];
  const cell = value => Object.assign(new Control(), {textContent: String(value ?? '')});
  function fill(columns, values) {
    headers.splice(0, headers.length, ...columns.map(cell));
    rows.splice(0, rows.length, ...values.map(values => Object.assign(new Control(), {cells: values.map(cell)})));
    rows.forEach((tr, i) => {
      tr.rowIndex = i + 1;
      tr.cells.forEach((c, j) => {
        c.parentElement = tr;
        c.cellIndex = j;
        Object.defineProperty(c, 'innerHTML', {
          get() { return this.textContent; }, set(value) { this.textContent = value; }
        });
      });
    });
  }
  const table = {
    querySelectorAll(selector) { return selector === 'tbody tr' ? rows : selector === 'thead th' ? headers : []; },
    querySelector(selector) { return rows.find(row => selector === 'tbody tr[data-qorigin="' + row.dataset.qorigin + '"]'); }
  };
  editor.querySelector = selector => selector === 'table' ? table : editor.querySelectorAll(selector)[0];
  editor.querySelectorAll = selector => {
    if (selector.includes('data-qorigin')) return rows;
    if (selector === '[data-qmark]') return rows.flatMap(row => row.cells).filter(cell => cell.dataset.qmark);
    return [];
  };
  editor.cloneNode = () => {
    const copy = structuredClone(rows.map(row => ({
      dataset:row.dataset, cells: row.cells.map(c => ({dataset:c.dataset, value:c.textContent}))
    })));
    return {
      querySelectorAll: selector => selector.includes('data-qorigin') ? copy.flatMap(row => [row, ...row.cells]) : [],
      get innerHTML() { return JSON.stringify(copy); }
    };
  };
  Object.assign(p.evaluate('window'), {
    samples: items, setTimeout(callback) { callback(); }, clearTimeout() {},
    renderRowsTable(columns, data) { fill(columns, data.map(row => columns.map(col => row[col]))); },
    renderFieldsTable(data) { fill(['field','value','source','location'], data.map(r => [r.field,r.value,r.source,r.location])); },
    startCellDirectEdit(cell) { selected.push(cell); }
  });
  p.evaluate('currentResults = samples; renderResults()');
  function action(dataset) {
    const list = p.field('qualityIssues');
    list.dataset = dataset;
    list.dispatchEvent(new Event('click'));
  }
  return {...p, rows, headers, selected,
    only(value) { p.field('qualityOnly').checked = value; p.select('qualityOnly', ''); },
    edit(row, col, value) {
      rows[row].cells[col].textContent = value;
      p.evaluate('window').getSelection = () => ({anchorNode:{closest: () => rows[row]}});
      editor.dispatchEvent(new Event('input'));
    },
    confirmRow(index) { action({qconfirm:String(index)}); },
    locate(index) { action({qfocus:String(index)}); },
    list: () => p.field('qualityIssues').innerHTML
  };
}

function revisionPage(p, api) {
  Object.assign(p.evaluate('window'), {apiJson:api, confirm:()=>true});
  p.evaluate('currentTaskIds = currentResults.map(i => i.task_id); runState="done"; activeRun={jobs:currentResults.map(item=>({...item}))};');
}

function draftItems(store) {
  const entries = [];
  for (let i=0; i < store.length; i++) {
    const key=store.key(i);
    if (key.startsWith('a23.revision.draft.v1:')) entries.push(JSON.parse(store.getItem(key)).item);
  }
  return entries;
}

module.exports = {html, cacheKey, resumeKey, sessionPath, statusPath, tick, model, storage, openPage,
  reviewEditor, revisionPage, draftItems};
