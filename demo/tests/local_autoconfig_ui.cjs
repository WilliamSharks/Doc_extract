// Exercise the shipped page scripts without a network or a model.
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = readFileSync(path.join(__dirname, '..', 'demo.html'), 'utf8');
const scripts = Array.from(html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi), match => match[1]);
const elementIds = new Set(Array.from(html.matchAll(/\bid="([\w-]+)"/g), match => match[1]));
const cacheKey = 'a23.llm.gateway.config';
const languageKey = 'a23.ui.language';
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
    writes, getItem: key => data.get(key) ?? null, removeItem: key => data.delete(key),
    setItem(key, value) { writes.push([key, value]); data.set(key, value); }
  };
}

function model() {
  const item = { provider_type: 'cloud', provider: 'kimi', base_url: 'https://api.moonshot.cn/v1',
                 model: 'offline-model', label: 'Kimi', has_api_key: true };
  return { ...item, internal_only: true, provider_configs: { kimi: { ...item, internal_only: true } } };
}

async function openPage(url, { config = model(), bootstrap = true, cookies = true, savedStorage } = {}) {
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
  const session = storage([['a23.access.token', manualToken]]);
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
  vm.createContext(page);
  for (const symbol of ['const ui = (', 'function apiFetch(', 'function refreshProgress(', 'function bindGateway(']) {
    const script = scripts.find(code => code.includes(symbol));
    assert.ok(script);
    vm.runInContext(script, page);
  }
  await tick();
  return {
    apiFetch: page.apiFetch, field, calls, local, manualToken, modelKey, document, dialogs,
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
        assert.equal(key, cacheKey);
        for (const privateValue of [manualToken, modelKey, '"api_key"', 'internal_only']) {
          assert.ok(!value.includes(privateValue));
        }
      }
      const cached = local.getItem(cacheKey) || '{}';
      assert.ok(!cached.includes('obsolete') && !cached.includes('"api_key"'));
    }
  };
}

test('model setup defaults to English and remembers both language choices across reloads', async () => {
  assert.match(html, /<html lang="en">/);
  assert.match(html, /<title>Smart Document Extraction<\/title>/);
  const gateway = html.split('<section id="llmGatewayPage"')[1].split('</section>')[0];
  assert.match(gateway, /<select id="llmGatewayLanguageSelect"[\s\S]*?>English<[\s\S]*?>中文</);
  const url = 'http://localhost/';
  const first = await openPage(url, { config: null });
  assert.ok(first.inGateway());
  assert.equal(first.document.documentElement.lang, 'en');
  assert.equal(first.field('llmGatewayLanguageSelect').value, 'en');
  assert.equal(first.field('llmGatewayTitle').textContent, 'Configure your model');
  assert.equal(first.field('llmGatewayStatus').textContent, 'Connected. Configure your model to continue.');
  first.type('llmGatewayModel', '模型-123');
  first.type('llmGatewayApiKey', first.modelKey);
  first.select('llmGatewayLanguageSelect', 'zh');
  assert.equal(first.field('llmGatewayTitle').textContent, '配置大模型');
  assert.equal(first.field('llmGatewayModel').value, '模型-123');
  assert.equal(first.field('llmGatewayApiKey').value, first.modelKey);
  assert.equal(first.field('llmGatewayStatus').textContent, '配置已变更，请重新真实测试。');
  assert.equal(first.document.title, '文档智能提取');
  assert.equal(first.local.getItem(cacheKey), null);
  assert.deepEqual(first.calls.map(call => call.route), [sessionPath, statusPath]);
  const second = await openPage(url, { config: null, savedStorage: first.local });
  assert.equal(second.document.documentElement.lang, 'zh-CN');
  assert.equal(second.field('llmGatewayLanguageSelect').value, 'zh');
  assert.equal(second.field('llmGatewaySaveBtn').textContent, '保存');
  second.select('llmGatewayLanguageSelect', 'en');
  assert.equal(second.field('llmGatewayTitle').textContent, 'Configure your model');
  assert.equal(second.field('llmGatewaySaveBtn').textContent, 'Save');
  assert.equal(second.field('a23AccessToken').placeholder, 'Local session established');
  const third = await openPage(url, { savedStorage: second.local });
  assert.equal(third.document.documentElement.lang, 'en');
  assert.equal(third.field('languageSelect').value, 'en');
  const cached = third.local.getItem(cacheKey);
  third.select('languageSelect', 'zh');
  assert.equal(third.field('llmReconfigureBtn').textContent, '重新配置大模型');
  assert.equal(third.local.getItem(cacheKey), cached);
  await third.click('llmReconfigureBtn');
  assert.equal(third.field('llmGatewayLanguageSelect').value, 'zh');
  third.select('llmGatewayLanguageSelect', 'en');
  assert.equal(third.field('languageSelect').value, 'en');
  assert.equal(third.field('llmGatewayModel').value, 'offline-model');
  third.checkStorage();
});

test('switching languages preserves running progress, user content and extracted rows', async () => {
  const page = await openPage('http://localhost/');
  const prompt = '请提取“保存”和“历史文件”';
  page.type('promptInputPro', prompt);
  page.evaluate(`
    state.pro.sourceFiles = [{ name: '保存.pdf', size: 12 }];
    renderSourceFiles('pro', proRefs);
    currentResultMode = 'rows';
    currentRowColumns = ['提取值'];
    currentRowData = [{ 提取值: '保存' }];
    runState = 'running';
    progress = 42;
    refreshProgress();
  `);
  const results = page.evaluate('buildCurrentResultEditorHtml()');
  assert.match(results, /<th>提取值<\/th>/);
  assert.match(results, /<td>保存<\/td>/);
  assert.equal(page.field('sourceMetaPro').textContent, '1 file added');
  assert.equal(page.field('progressStatus').textContent, 'In progress 42%');
  assert.equal(page.field('step3').textContent, 'Processing');
  assert.match(page.field('promptInputPro').placeholder, /^Example:/);
  await page.click('deleteAllHistoryBtn');
  assert.equal(page.dialogs.pop(), 'Delete all files in test_file?');
  page.select('languageSelect', 'zh');
  assert.equal(page.field('progressStatus').textContent, '进行中 42%');
  assert.equal(page.field('step3').textContent, '处理中');
  assert.equal(page.field('sourceMetaPro').textContent, '已加入 1 个文件');
  assert.equal(page.field('promptInputPro').value, prompt);
  assert.match(page.field('promptInputPro').placeholder, /^例如：/);
  assert.match(page.field('sourceFileListPro').innerHTML, /保存\.pdf/);
  assert.equal(page.evaluate('buildCurrentResultEditorHtml()'), results);
  page.evaluate('progress = 75; refreshProgress();');
  assert.equal(page.field('step4').textContent, '处理中');
  await page.click('deleteAllHistoryBtn');
  assert.equal(page.dialogs.pop(), '确定删除 test_file 目录下的全部历史文件？');
  page.select('languageSelect', 'en');
  assert.equal(page.field('progressStatus').textContent, 'In progress 75%');
  assert.equal(page.field('step4').textContent, 'Processing');
  assert.equal(page.evaluate('buildCurrentResultEditorHtml()'), results);
  assert.equal(page.field('promptInputPro').value, prompt);
  assert.deepEqual(page.calls.map(call => call.route), [sessionPath, statusPath]);
});

// Drive the page's real upload, polling and export handlers with a manual clock.
async function extractionPage(mode = 'pro') {
  const page = await openPage('http://localhost/');
  const timers = new Set(), requests = [], downloads = [], rendered = [];
  Object.assign(page.evaluate('window'), {
    FormData, URLSearchParams,
    setInterval(callback) { timers.add(callback); return callback; },
    clearInterval(callback) { timers.delete(callback); },
    apiJson(url, { body } = {}) {
      return new Promise((resolve, reject) => requests.push({ path: new URL(url).pathname, body, resolve, reject }));
    },
    renderResults() { rendered.push(page.evaluate('currentTaskIds.join(",")')); },
    downloadResult(url) { downloads.push(new URL(url).pathname); }
  });
  if (mode === 'simple') await page.click('simpleModeBtn');
  page.evaluate('state[currentMode()].sourceFiles = [{ name: "in.txt" }]');
  async function reply(path, result) {
    const request = requests.shift();
    assert.equal(request?.path, path);
    if (result instanceof Error) request.reject(result);
    else request.resolve(result);
    await tick();
  }
  return {
    ...page, timers, requests, downloads, rendered, reply,
    async start(id) {
      await page.click('startBtn');
      await reply('/upload', { task_id: id });
      await reply('/llm/parse', { status: 'processing' });
    },
    poll() {
      assert.equal(timers.size, 1);
      for (const callback of timers) callback();
    }
  };
}

test('stopping during upload prevents parsing and duplicate starts', async () => {
  const p = await extractionPage('simple');
  await p.click('startBtn');
  await p.click('startBtn');
  assert.equal(p.requests.length, 1);
  assert.ok(p.field('startBtn').disabled && p.field('pauseResumeBtn').disabled);
  await p.click('simpleStopBtn');
  await p.reply('/upload', { task_id: 'old' });
  assert.equal(p.requests.length, 0);
  assert.equal(p.timers.size, 0);
  assert.equal(p.field('progressStatus').textContent, 'Stopped');
  assert.ok(!p.field('startBtn').disabled && p.field('simpleExportBtn').disabled);
});

test('polling cannot overlap or apply stale responses after pause, stop and restart', async () => {
  const p = await extractionPage();
  await p.start('a');
  p.poll();
  p.poll();
  assert.equal(p.requests.length, 1);
  await p.click('pauseResumeBtn');
  p.poll();
  assert.equal(p.field('pauseResumeBtn').textContent, 'Resume');
  await p.click('pauseResumeBtn');
  await p.reply('/task/a/result', { status: 'completed' });
  assert.equal(p.field('progressStatus').textContent, 'In progress 5%');
  p.poll();
  const late = p.requests.shift();
  await p.click('stopBtn');
  await p.start('b');
  late.reject(new Error('late result'));
  await tick();
  p.poll();
  await p.reply('/task/b/result', { status: 'processing' });
  assert.ok(p.field('simpleExportBtn').disabled);
  p.poll();
  await p.reply('/task/b/result', { status: 'parsed' });
  assert.deepEqual(p.dialogs, []);
  assert.deepEqual(p.rendered, ['b']);
  assert.equal(p.timers.size, 0);
  assert.equal(p.field('progressStatus').textContent, 'Completed');
  assert.ok(p.field('stopBtn').disabled && !p.field('startBtn').disabled);
});

test('cancelled batches stop and partial batches only export after explicit selection', async () => {
  const p = await extractionPage('simple');
  p.select('languageSelect', 'zh');
  p.evaluate('state.simple.sourceFiles.push({ name: "two.txt" })');
  for (const status of ['cancelled', 'error']) {
    await p.click('startBtn');
    await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
    p.poll();
    await p.reply('/task/a/result', { status: 'parsed' });
    await p.reply('/task/b/result', { status, details: { error: 'bad file' } });
    assert.equal(p.timers.size, 0);
    assert.equal(p.field('simpleProgressStatus').textContent, status === 'cancelled' ? '已终止' : '部分文件失败');
    assert.equal(p.field('batchFeedback').classes.has('hidden'), status === 'cancelled');
    assert.ok(p.field('simpleExportBtn').disabled);
    await p.click('simpleExportBtn');
    assert.deepEqual(p.downloads, []);
    assert.deepEqual(p.rendered, []);
  }
  assert.deepEqual(p.dialogs, []);
  assert.match(p.field('batchFailures').textContent, /two\.txt.*bad file/);
  assert.match(p.field('exportSuccessfulBtn').textContent, /仅导出成功的 1 个文件/);
  await p.click('exportSuccessfulBtn');
  await p.click('exportSuccessfulBtn');
  assert.deepEqual(p.rendered, ['a']);
  assert.deepEqual(p.downloads, ['/export/excel']);
  assert.match(p.evaluate('currentDownloadUrl'), /\?task_id=a$/);
  assert.equal(p.evaluate('currentTaskFilenames().join(",")'), 'in.txt');
  assert.match(p.field('batchSummary').textContent, /已排除 1 个失败文件/);
  p.evaluate('state.simple.sourceFiles.pop()');
  await p.start('single');
  assert.equal(p.field('batchSummary').textContent, '');
  assert.equal(p.field('batchFailures').textContent, '');
  assert.ok(p.field('batchFeedback').classes.has('hidden'));
  p.poll();
  await p.reply('/task/single/result', { status: 'error', details: { error: 'bad file' } });
  assert.deepEqual(p.dialogs, ['解析失败：bad file']);
  assert.ok(p.field('retryFailedBtn').disabled);
});

test('batch retry preserves order, template and instructions without resubmitting completed files', async () => {
  const p = await extractionPage();
  p.evaluate(`
    function localFile(name) {
      const fd = new FormData();
      fd.append("file", new Blob([name]), name);
      return fd.get("file");
    }
    state.pro.sourceFiles = ["first.txt", "retry.txt", "last.txt"].map(localFile);
    state.pro.styleFile = localFile("original.xlsx");
  `);
  p.type('promptInputPro', 'original prompt');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { batch_id: 'old', tasks: ['a', 'b', 'c'].map(task_id => ({ task_id })) });
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', { status: 'error', details: '{"error":"bad data"}' });
  await p.reply('/task/c/result', { status: 'processing' });
  assert.match(p.field('batchSummary').textContent, /1 succeeded.*1 failed.*1 pending/);
  assert.match(p.field('batchFailures').textContent, /retry\.txt.*bad data/);
  assert.ok(p.field('retryFailedBtn').disabled);
  p.poll();
  assert.equal(p.requests.length, 1);
  await p.reply('/task/c/result', { status: 'completed' });
  assert.ok(!p.field('retryFailedBtn').disabled);
  assert.equal(p.requests.length, 0);
  p.select('languageSelect', 'zh');
  assert.match(p.field('batchSummary').textContent, /成功 2 个，失败 1 个/);
  await p.click('simpleModeBtn');
  assert.ok(!p.field('simpleProgressPanel').classes.has('hidden'));
  p.type('promptInputPro', 'changed prompt');
  p.evaluate('state.pro.sourceFiles.length = 0; state.pro.styleFile = localFile("other.xlsx")');
  await p.click('retryFailedBtn');
  await p.click('retryFailedBtn');
  assert.equal(p.requests.length, 1);
  const retry = p.requests[0].body;
  assert.deepEqual(retry.getAll('files').map(file => file.name), ['retry.txt']);
  assert.equal(retry.get('user_requirement'), 'original prompt');
  assert.equal(retry.get('template_file').name, 'original.xlsx');
  await p.reply('/llm/parse/batch', { batch_id: 'retry', tasks: [{ task_id: 'b2' }] });
  await p.click('proModeBtn');
  assert.ok(p.field('progressPanel').classes.has('show'));
  p.poll();
  assert.equal(p.requests.length, 1);
  await p.reply('/task/b2/result', { status: 'parsed' });
  assert.deepEqual(p.rendered, ['a,b2,c']);
  assert.equal(p.evaluate('currentBatchId'), '');
  assert.equal(p.evaluate('currentTaskFilenames().join(",")'), 'first.txt,retry.txt,last.txt');
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b2,c');
  assert.equal(p.requests[0].body.get('template_file').name, 'original.xlsx');
  await p.reply('/autofill/batch', { download_url: '/download/results.xlsx' });
  await p.reply('/table/edit/source', { html: '<table></table>' });
  assert.equal(p.timers.size, 0);
  assert.equal(p.requests.length, 0);
  assert.ok(p.field('retryFailedBtn').disabled);
});

test('a failed retry submission remains retryable and stopping ignores a late retry response', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({ name: "two.txt" })');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', new Error('unreachable'));
  await p.reply('/task/b/result', { status: 'error', details: 'bad file' });
  assert.match(p.field('batchFailures').textContent, /in\.txt.*unreachable\ntwo\.txt.*bad file/);
  assert.ok(p.field('exportSuccessfulBtn').disabled);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.getAll('files').length, 1);
  await p.reply('/llm/parse/batch', { tasks: [] });
  assert.match(p.dialogs.pop(), /invalid batch task IDs/);
  assert.ok(!p.field('retryFailedBtn').disabled);
  await p.click('retryFailedBtn');
  await p.click('simpleStopBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'b2' }] });
  assert.equal(p.timers.size, 0);
  assert.equal(p.field('progressStatus').textContent, 'Stopped');
  assert.deepEqual(p.rendered, []);
});

test('retrying a result read failure only checks the original task and does not re-upload', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({ name: "two.txt" })');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', new Error('interrupted'));
  await p.click('retryFailedBtn');
  assert.equal(p.requests.length, 0);
  p.poll();
  await p.reply('/task/b/result', { status: 'parsed' });
  assert.deepEqual(p.rendered, ['a,b']);
  assert.equal(p.requests.length, 0);
});

test('a missing task needs a new ID while successful files retain theirs', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({ name: "two.txt" })');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', Object.assign(new Error('missing'), { status: 404 }));
  assert.match(p.field('batchFailures').textContent, /two\.txt.*Task not found/);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.getAll('files').length, 1);
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'c' }] });
  p.poll();
  await p.reply('/task/c/result', { status: 'parsed' });
  assert.deepEqual(p.rendered, ['a,c']);
  assert.equal(p.requests.length, 0);
});

test('partial template exports identify skipped files and preserve edits made during preview loading', async () => {
  const p = await extractionPage();
  p.evaluate('state.pro.sourceFiles.push({ name: "two.txt" }); state.pro.styleFile = { name: "form.xlsx" }');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', { status: 'parsed' });
  const response = {
    download_url: '/download/results.xlsx',
    export_summary: { requested: 2, exported: 1, skipped: 1, reasons: { empty_result: 1 },
                      items: [{ index: 2, reason: 'empty_result' }] }
  };
  await p.reply('/autofill/batch', response);
  p.evaluate('docUndoStack.push({}); docEditor.innerHTML = "edited"');
  await p.reply('/table/edit/source', { html: '<table>old</table>' });
  assert.match(p.field('exportNotice').textContent, /Partial export.*\nNo data to export \(1\) two\.txt/);
  assert.equal(p.field('docEditor').innerHTML, 'edited');
  await p.click('proExportBtn');
  await p.reply('/autofill/batch', response);
  assert.deepEqual(p.downloads, ['/download/results.xlsx']);
  assert.equal(p.field('docEditor').innerHTML, 'edited');
  assert.equal(p.requests.length, 0);
});

test('template feedback combines skipped tasks and missing values, then clears after a complete fill', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({ name: "two.txt" }); state.simple.styleFile = { name: "form.xlsx" }');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', { status: 'completed' });
  await p.reply('/task/b/result', { status: 'completed' });
  await p.reply('/autofill/batch', {
    download_url: '/download/result.xlsx',
    export_summary: { requested: 2, exported: 1, skipped: 1, reasons: { template_mismatch: 1 },
                      items: [{ index: 2, reason: 'template_mismatch' }] },
    fill_summary: { written_rows: 8, incomplete_rows: 2, skipped_rows: 3, protected_cells: 1, missing_fields: ['Qty', 'City'] }
  });
  const notice = p.field('exportNotice');
  assert.match(notice.textContent, /No matching writable fields \(1\) two.txt/);
  assert.match(notice.textContent, /Partial template fill.*8 records.*Skipped 3/);
  p.select('languageSelect', 'zh');
  assert.match(notice.textContent, /模板部分填充。已写入 8 条记录，跳过 3 条/);
  assert.match(notice.textContent, /未填字段（2） Qty、City/);
  assert.match(notice.textContent, /保留了模板中 1 处/);
  assert.match(p.evaluate('documentErrorText("The Word template is damaged or cannot be read. Save a new .docx copy and try again.")'), /Word 模板损坏/);
  await p.click('simpleExportBtn');
  await p.reply('/autofill/batch', { download_url: '/download/all.xlsx', fill_summary: { written_rows: 11 } });
  assert.ok(notice.classes.has('hidden'));
  assert.deepEqual(p.downloads, ['/download/all.xlsx']);
});

test('partial single Word template fill is visible even without a batch summary', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.styleFile = { name: "report.docx" }');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', { status: 'completed' });
  await p.reply('/autofill', { download_url: '/download/filled.docx',
                              fill_summary: { written_rows: 1, missing_fields: ['City'] } });
  assert.match(p.field('exportNotice').textContent, /Unfilled fields \(1\) City/);
  assert.deepEqual(p.dialogs, []);
});

test('template export failure keeps completed results available for retry', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.styleFile = { name: "out.xlsx" }');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  assert.ok(p.field('simpleExportBtn').disabled);
  await p.reply('/autofill', new Error('busy'));
  assert.match(p.dialogs.pop(), /Extraction complete.*busy/);
  assert.equal(p.field('progressStatus').textContent, 'Completed');
  assert.ok(!p.field('simpleExportBtn').disabled);
  await p.click('simpleExportBtn');
  await p.click('simpleExportBtn');
  await p.reply('/autofill', { download_url: '/download/out.xlsx' });
  assert.deepEqual(p.downloads, ['/download/out.xlsx']);
  assert.equal(p.requests.length, 0);
});

test('late preview from the previous extraction leaves the new editor empty', async () => {
  const p = await extractionPage();
  p.evaluate('state.pro.styleFile = { name: "out.xlsx" }');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/autofill', { download_url: '/download/out.xlsx' });
  p.evaluate('currentTraceItems = [{ value: "old" }]; currentTraceSourceHtml = "old"');
  await p.click('startBtn');
  await p.reply('/table/edit/source', { html: '<table>stale</table>' });
  assert.equal(p.field('docEditor').innerHTML, '');
  assert.equal(p.evaluate('currentTraceItems.length'), 0);
  assert.equal(p.evaluate('currentTraceSourceHtml'), '');
  assert.equal(p.evaluate('currentDownloadUrl'), '');
  assert.ok(p.field('docSaveServerBtn').disabled);
  assert.deepEqual(p.dialogs, []);
});

test('local model setup can switch languages after testing without another test or changing credentials', async () => {
  const page = await openPage('http://localhost/', { config: null });
  await page.click('llmGatewayLocalBtn');
  assert.equal(page.field('llmGatewayProviderTitle').textContent, 'Local model services');
  page.type('llmGatewayApiKey', page.modelKey);
  await page.click('llmGatewayTestBtn');
  assert.match(page.field('llmGatewayStatus').textContent, /^Connection successful: local \/ ollama/);
  page.select('llmGatewayLanguageSelect', 'zh');
  assert.equal(page.field('llmGatewayProviderTitle').textContent, '本地模型服务');
  assert.match(page.field('llmGatewayStatus').textContent, /^真实测试通过：local \/ ollama/);
  await page.click('llmGatewaySaveBtn');
  assert.equal(page.field('llmGatewayStatus').textContent, '模型配置已保存。');
  page.select('llmGatewayLanguageSelect', 'en');
  assert.equal(page.field('llmGatewayStatus').textContent, 'Model settings saved.');
  assert.deepEqual(page.calls.map(call => call.route), [sessionPath, statusPath, '/llm/test', '/llm/config/save']);
  page.checkStorage();
});

test('download uses an English fallback and preserves server file names', async () => {
  const page = await openPage('http://localhost/');
  const anchor = { click() {}, remove() {} };
  page.document.createElement = () => anchor;
  page.evaluate('setTimeout = callback => callback()');
  for (const [disposition, expected] of [
    ['', 'Extraction_Results'],
    ['attachment; filename="report.xlsx"', 'report.xlsx'],
    ["attachment; filename*=UTF-8''" + encodeURIComponent('报表.xlsx'), '报表.xlsx']
  ]) {
    page.evaluate(`apiFetch = async () => ({ ok: true, headers: new Headers({
      'Content-Disposition': ${JSON.stringify(disposition)}
    }), blob: async () => new Blob() })`);
    await page.evaluate('downloadResult("/export/excel")');
    assert.equal(anchor.download, expected);
  }
});

test('mixed selection skips empty and unsupported sources and rejects an empty template', async () => {
  const p = await openPage('http://localhost/');
  p.evaluate(`addSourceFiles("pro", proRefs, [
    { name: "ok.XLSX", size: 12 }, { name: "bad.xls", size: 8 }, { name: "empty.pdf", size: 0 }
  ])`);
  assert.deepEqual(Array.from(p.field('sourceInputPro').files, file => file.name), ['ok.XLSX']);
  assert.match(p.dialogs.pop(), /Unsupported file type: bad.xls\nEmpty file: empty.pdf/);
  p.select('languageSelect', 'zh');
  const input = p.field('styleInputPro');
  for (const size of [10, 0]) {
    input.files = [{ name: size ? 'valid.docx' : 'empty.docx', size }];
    input.dispatchEvent(new Event('change'));
  }
  assert.equal(p.dialogs.pop(), '模板为空：empty.docx');
  assert.equal(input.files[0].name, 'valid.docx');
  assert.match(p.evaluate('documentErrorText("No readable text or tables found in the PDF. Run OCR on scanned pages and upload it again.")'), /文字识别/);
});

test('a batch rejected during upload identifies the failed file and explains rollback', async () => {
  const p = await openPage('http://localhost/');
  p.select('languageSelect', 'zh');
  p.evaluate(`apiFetch = async () => ({ ok: false, text: async () => JSON.stringify({
    detail: { message: 'The file contents do not match the PDF format.', file_index: 2, submitted: 0 }
  }) })`);
  await assert.rejects(p.evaluate(`apiJson("/llm/parse/batch", {
    body: { getAll: () => [{name: "ok.xlsx"}, {name: "broken.pdf"}] }
  })`), /broken.pdf.*PDF.*未提交任何文件/);
});

test('professional export displays skipped files and reasons, clears the notice after a complete export', async () => {
  const p = await openPage('http://localhost/');
  const notice = p.field('exportNotice');
  const downloads = [];
  p.document.createElement = () => ({ click() { downloads.push(this.download); }, remove() {} });
  const summary = { requested: 3, exported: 1, skipped: 2, reasons: { not_ready: 1, invalid_result: 1 },
                    items: [{ index: 2, reason: 'not_ready' }, { index: 3, reason: 'invalid_result' }] };
  const window = p.evaluate('window');
  window.apiFetch = async url => {
    assert.equal(new URL(url).searchParams.get('task_ids'), 'A,B,C');
    return { ok: true, headers: new Headers({ 'X-A23-Export-Summary': JSON.stringify(summary) }),
             blob: async () => new Blob() };
  };
  p.evaluate(`
    setTimeout = callback => callback();
    currentTaskIds = ["A", "B", "C"];
    activeRun = { jobs: currentTaskIds.map(task_id => ({
      task_id, file: { name: task_id + ".xlsx" }, result: { status: "parsed" }
    })) };
    runState = "done";
    refreshProgress();
  `);
  await p.click('proExportBtn');
  assert.deepEqual(p.dialogs, []);
  assert.equal(downloads.length, 1);
  assert.ok(!notice.classList.contains('hidden'));
  assert.match(notice.textContent, /Partial export.*1 of 3.*Skipped 2/);
  assert.match(notice.textContent, /Not ready \(1\) B.xlsx/);
  p.select('languageSelect', 'zh');
  assert.match(notice.textContent, /部分导出.*跳过 2 个/);
  assert.match(notice.textContent, /结果损坏（1） C.xlsx/);
  Object.assign(summary, { exported: 3, skipped: 0, reasons: {}, items: [] });
  await p.click('proExportBtn');
  assert.equal(downloads.length, 2);
  assert.ok(notice.classList.contains('hidden'));
  assert.equal(notice.textContent, '');
  assert.deepEqual(p.dialogs, []);
});

test('all-skipped and preview-only exports give actionable errors without downloading', async () => {
  const p = await openPage('http://localhost/');
  p.document.createElement = () => assert.fail('failed exports must not download a file');
  const summary = { requested: 2, exported: 0, skipped: 2, reasons: { missing: 2 },
                    items: [{ index: 1, reason: 'missing' }, { index: 2, reason: 'missing' }] };
  const window = p.evaluate('window');
  window.apiFetch = async () => ({
    ok: false, status: 404, headers: new Headers({ 'X-A23-Export-Summary': JSON.stringify(summary) }),
    json: async () => ({ detail: { summary } })
  });
  await assert.rejects(p.evaluate('downloadResult("/export/word/batch")'), /Nothing exported.*Skipped 2/);
  assert.match(p.field('exportNotice').textContent, /Task not found \(2\) #1, #2/);
  p.select('languageSelect', 'zh');
  window.apiFetch = async () => ({
    ok: false, status: 409, headers: new Headers(),
    json: async () => ({ detail: { message: 'The results contain only preview_rows. Parse the source file again and save all rows before exporting or filling a template.' } })
  });
  await assert.rejects(p.evaluate('downloadResult("/export/excel/batch")'), /预览数据.*重新解析/);
});

test('server messages and location labels switch between English and Chinese', async () => {
  const page = await openPage('http://localhost/');
  const message = 'ui.text("Task not found.")';
  assert.equal(page.evaluate(message), 'Task not found.');
  page.select('languageSelect', 'zh');
  assert.equal(page.evaluate(message), '任务不存在或已丢失');
  assert.equal(page.evaluate('ui.text("Formatting applied to 3 targets.")'), '已按命令完成格式调整，共应用到 3 个目标。');
  assert.match(page.evaluate('ui.span("No supporting source evidence found")'), /data-zh="未找到可用原文证据"/);
  page.select('languageSelect', 'en');
  assert.equal(page.evaluate('ui.text("任务不存在或已丢失")'), 'Task not found.');
});

test('only generated headings are localized, and submission preserves edited headings', async () => {
  const page = await openPage('http://localhost/');
  const editor = page.field('docEditor');
  const generated = { dataset: { uiHeading: '提取值' }, textContent: 'Extracted value' };
  const edited = { dataset: { uiHeading: '来源文件' }, textContent: '已编辑的标题' };
  const userCell = { dataset: {}, textContent: '输入' };
  const cells = [generated, edited, userCell];
  const table = entries => ({
    querySelectorAll: selector => entries.filter(cell => selector === '[data-ui-heading]' && cell.dataset.uiHeading),
    get innerHTML() { return entries.map(cell => cell.textContent).join('|'); }
  });
  editor.querySelectorAll = table(cells).querySelectorAll;
  editor.querySelector = selector => editor.querySelectorAll(selector)[0];
  editor.cloneNode = () => table(structuredClone(cells));
  page.select('languageSelect', 'zh');
  assert.equal(generated.textContent, '提取值');
  assert.equal(edited.textContent, '已编辑的标题');
  page.select('languageSelect', 'en');
  assert.equal(generated.textContent, 'Extracted value');
  assert.equal(page.evaluate('editorHtmlForSubmission()'), 'Extracted value|已编辑的标题|输入');
  assert.equal(generated.textContent, 'Extracted value');
  assert.equal(userCell.textContent, '输入');
  const pager = page.evaluate(`renderTraceDataPager([{ title: '提取值', englishTitle: '提取值', totalCount: 2 }], 0)`);
  assert.match(pager, />提取值 \(2 rows\)<\/option>/);
  assert.match(pager, />Previous<\/button>/);
  assert.match(pager, /data-zh="下一表格">Next<\/button>/);
});

test('configured loopback home enters using the cookie and restores only public model fields', async () => {
  for (const url of ['http://localhost:8123/', 'http://127.0.0.1:8000/index.html', 'http://[::1]:9999/']) {
    const p = await openPage(url);
    assert.deepEqual(p.calls.map(call => call.route), [sessionPath, statusPath]);
    assert.ok(p.calls.every(call => !call.hasBearer && !call.hasBody && call.credentials === 'include'));
    assert.equal(p.inGateway(), false);
    assert.equal(p.field('modelSelect').value, 'kimi');
    assert.ok(p.field('modelSelect').title.includes('offline-model'));
    await p.click('llmReconfigureBtn');
    assert.equal(p.inGateway(), true);
    assert.equal(p.field('llmGatewayModel').value, 'offline-model');
    assert.ok(!p.field('a23AccessToken').value && !p.field('llmGatewayApiKey').value);
    await p.click('llmGatewayEnterBtn');
    assert.equal(p.inGateway(), false);
    assert.deepEqual(p.calls.map(call => call.route), [sessionPath, statusPath, statusPath]);
    p.checkStorage();
  }
});

test('first configuration, editing, saving and reset stay usable with just the local session', async () => {
  const p = await openPage('http://localhost/', { config: null });
  assert.ok(p.inGateway() && p.field('a23AccessToken').disabled);
  assert.equal(p.local.getItem(cacheKey), null);
  p.type('llmGatewayApiKey', p.modelKey);
  await p.click('llmGatewaySaveBtn');
  assert.deepEqual(p.calls.map(x => x.route), [sessionPath, statusPath]);
  await p.click('llmGatewayTestBtn');
  await p.click('llmGatewaySaveBtn');
  await p.click('llmGatewayEnterBtn');
  assert.equal(p.inGateway(), false);
  assert.ok(!p.field('llmGatewayApiKey').value);
  assert.deepEqual(p.calls.map(x => x.route), [sessionPath, statusPath, '/llm/test', '/llm/config/save', statusPath]);
  await p.click('llmReconfigureBtn');
  p.type('llmGatewayModel', 'second-offline-model');
  await p.click('llmGatewayEnterBtn');
  assert.deepEqual(p.calls.slice(-2).map(x => x.route), ['/llm/test', '/llm/config/save']);
  await p.click('llmReconfigureBtn');
  await p.click('llmGatewayResetBtn');
  assert.ok(p.inGateway() && p.field('a23AccessToken').disabled);
  assert.equal(p.local.getItem(cacheKey), null);
  p.checkStorage();
});

test('incomplete cloud settings prefill the public fields and keep the configuration page open', async () => {
  const config = model();
  config.has_api_key = config.provider_configs.kimi.has_api_key = false;
  const p = await openPage('http://localhost/', { config });
  assert.ok(p.inGateway() && p.field('a23AccessToken').disabled);
  assert.equal(p.field('llmGatewayModel').value, 'offline-model');
  assert.ok(!p.field('llmGatewayApiKey').value);
  p.checkStorage();
});

test('LAN, file and other pages require manual credentials and ignore stale storage', async () => {
  for (const url of ['http://192.168.1.50:8123/', 'file:///tmp/demo.html', 'https://localhost/',
                     'http://localhost:8000/another-page', 'http://localhost.example/']) {
    const p = await openPage(url);
    assert.ok(p.inGateway() && !p.field('a23AccessToken').disabled);
    assert.equal(p.local.getItem(cacheKey), null);
    await assert.rejects(p.apiFetch('/llm/parse', { method: 'POST' }), /Enter the service access token first/);
    p.select('llmGatewayLanguageSelect', 'zh');
    await assert.rejects(p.apiFetch('/llm/parse', { method: 'POST' }), /请先输入服务访问令牌/);
    p.select('llmGatewayLanguageSelect', 'en');
    assert.equal(p.calls.length, 0);
    if (url.startsWith('file:')) {
      assert.ok(p.field('llmGatewayStatus').textContent.includes('http://127.0.0.1:8000/'));
    } else {
      p.type('a23AccessToken', p.manualToken);
      await p.click('a23Connect');
      assert.equal(p.inGateway(), false);
      assert.ok(p.calls.length === 1 && p.calls[0].hasBearer);
    }
    p.checkStorage();
  }
});

test('refused bootstrap or dropped cookie returns to manual authentication', async () => {
  for (const options of [{ bootstrap: false }, { cookies: false }]) {
    const p = await openPage('http://localhost/', options);
    assert.ok(p.inGateway() && !p.field('a23AccessToken').disabled);
    await assert.rejects(p.apiFetch('/llm/parse', { method: 'POST' }), /Enter the service access token first/);
    assert.ok(!p.calls.some(call => call.route === '/llm/parse'));
    p.type('a23AccessToken', p.manualToken);
    await p.click('a23Connect');
    assert.equal(p.inGateway(), false);
    p.checkStorage();
  }
});
