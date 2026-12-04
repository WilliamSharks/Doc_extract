// Exercise the two inline gateway scripts from the shipped page without a network or a model.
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
const sessionPath = '/auth/local-session';
const statusPath = '/llm/config/status';
const tick = () => new Promise(resolve => setImmediate(resolve));

class Control extends EventTarget {
  value = '';
  disabled = false;
  classes = new Set();
  classList = {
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

async function openPage(url, { config = model(), bootstrap = true, cookies = true } = {}) {
  const elements = new Map();
  function field(id) {
    if (!elementIds.has(id)) return null;
    if (!elements.has(id)) elements.set(id, new Control());
    return elements.get(id);
  }
  const body = new Control();
  body.classList.add('llm-gateway-active');
  const location = new URL(url);
  const manualToken = randomUUID(), modelKey = randomUUID();
  const local = storage([[cacheKey, JSON.stringify({ provider: 'obsolete', api_key: modelKey })]]);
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
      return reply(401, { detail: '需要有效的访问令牌' });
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
    body, getElementById: field, createElement: () => new Control(),
    get cookie() { throw new Error('页面不应读取会话 Cookie'); },
    set cookie(value) { throw new Error('页面不应写入会话 Cookie'); }
  };
  const page = { URL, Headers, Option: class {}, fetch, location, localStorage: local, sessionStorage: session, document };
  page.window = page;
  vm.createContext(page);
  for (const symbol of ['function apiFetch(', 'function bindGateway(']) {
    const script = scripts.find(code => code.includes(symbol));
    assert.ok(script);
    vm.runInContext(script, page);
  }
  await tick();
  return {
    apiFetch: page.apiFetch, field, calls, local, manualToken, modelKey,
    inGateway: () => body.classes.has('llm-gateway-active'),
    async click(id) { field(id).dispatchEvent(new Event('click')); await tick(); },
    type(id, value) { field(id).value = value; field(id).dispatchEvent(new Event('input')); },
    checkStorage() {
      assert.equal(session.getItem('a23.access.token'), null);
      for (const [key, value] of [...local.writes, ...session.writes]) {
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
    await assert.rejects(p.apiFetch('/llm/parse', { method: 'POST' }), /令牌/);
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
    await assert.rejects(p.apiFetch('/llm/parse', { method: 'POST' }), /令牌/);
    assert.ok(!p.calls.some(call => call.route === '/llm/parse'));
    p.type('a23AccessToken', p.manualToken);
    await p.click('a23Connect');
    assert.equal(p.inGateway(), false);
    p.checkStorage();
  }
});
