// Use the served page's session and API scripts. No external scripts or model calls.
const assert = require('node:assert/strict');
const vm = require('node:vm');

const port = Number(process.argv[2]);
assert.ok(Number.isInteger(port) && port > 0 && port <= 65535);
const origin = 'http://127.0.0.1:' + port;

async function localFetch(input, options = {}) {
  const url = new URL(input, origin);
  assert.equal(url.origin, origin);
  return fetch(url, { ...options, redirect: 'error', signal: AbortSignal.timeout(8000) });
}

async function loadApi() {
  const response = await localFetch('/');
  assert.equal(response.status, 200);
  const html = await response.text();
  const scripts = Array.from(html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi), match => match[1]);
  assert.match(html, /id="a23AccessToken"/);
  const field = { value: '', setAttribute() {} };
  let cookie = '';
  const page = vm.createContext({
    location: new URL(origin), Headers, URL,
    document: { getElementById(id) { assert.equal(id, 'a23AccessToken'); return field; } },
    ui: { set() {}, text: value => value },
    window: {
      // Node fetch has no browser cookie jar. Keep the session outside the VM
      // and send it only when the actual page client requests credentials.
      async fetch(url, options) {
        assert.equal(options.credentials, 'include');
        assert.equal(options.redirect, 'error');
        const headers = new Headers(options.headers);
        assert.ok(!headers.has('authorization') && !headers.has('cookie'));
        headers.set('Origin', origin);
        headers.set('Sec-Fetch-Site', 'same-origin');
        if (cookie) headers.set('Cookie', cookie);
        const reply = await localFetch(url, { ...options, headers });
        if (!cookie) {
          assert.equal(new URL(url, origin).pathname, '/auth/local-session');
          const issued = reply.headers.get('set-cookie') || '';
          assert.ok(issued.startsWith('a23_local_session=') && /;\s*HttpOnly/i.test(issued));
          cookie = issued.split(';')[0];
        }
        return reply;
      }
    }
  });
  const script = scripts.find(source => source.includes('function apiFetch('));
  assert.ok(script);
  vm.runInContext(script, page, { filename: 'demo.html' });
  await vm.runInContext('localSessionSetup', page);
  assert.equal(field.disabled, true);
  return async (path, options, status = 200) => {
    const result = await page.apiFetch(path, options);
    assert.equal(result.status, status, path + ' returned HTTP ' + result.status);
    return result.json();
  };
}

async function run() {
  const denied = await localFetch('/llm/config/status');
  assert.equal(denied.status, 401);
  await denied.json();
  const api = await loadApi();
  const form = new FormData();
  form.append('file', new Blob(['document'], { type: 'text/plain' }), 'smoke.txt');
  const { task_id: id } = await api('/upload', { method: 'POST', body: form });
  assert.ok(id);
  const task = '/task/' + encodeURIComponent(id);
  assert.equal((await api(task + '/cancel', { method: 'POST' })).status, 'cancelled');
  assert.equal((await api(task + '/result')).cancelled, true);

  const preview = await api('/storage/preview');
  assert.equal(preview.count, 1);
  assert.equal(preview.usage.history.count, 2);
  assert.equal(preview.usage.other.count, 1);
  assert.ok(preview.usage.database.bytes > 0);
  assert.equal(preview.retention_days, 40);
  assert.equal(preview.temporary_hours, 8);
  assert.deepEqual(preview.candidates.map(file => file.name), [process.argv[3]]);
  assert.ok(preview.token);
  const cleanup = (token, status) => api('/storage/cleanup', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token })
  }, status);
  await cleanup('invalid', 409);
  const confirmed = await api('/storage/preview');
  assert.equal(confirmed.count, 1);
  const result = await cleanup(confirmed.token, 200);
  assert.equal(result.deleted, 1);
  assert.equal(result.bytes, preview.bytes);
  assert.equal(result.failed, 0);
  await cleanup(confirmed.token, 409);
  const after = await api('/storage/preview');
  assert.equal(after.count, 0);
  const {created_at, action, ...stats} = after.recent_cleanups[0];
  assert.equal(action, 'cleanup');
  assert.ok(Number.isFinite(Date.parse(created_at)));
  assert.deepEqual(stats, result);

  // Real HTTP clients can read a queued response while the ASGI background task is still alive.
  async function submit(name) {
    const upload = new FormData();
    upload.append('file', new Blob(['offline'], { type: 'text/plain' }), name);
    const {task_id} = await api('/upload', { method: 'POST', body: upload });
    const body = new URLSearchParams({task_id, user_requirement:'city'});
    const receipt = await api('/llm/parse', { method: 'POST', body });
    assert.equal(receipt.status, 'queued');
    return '/task/' + encodeURIComponent(task_id);
  }
  const first = await submit('first.txt');
  const until = Date.now() + 4000;
  while ((await api(first + '/result')).status === 'queued' && Date.now() < until) {
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  const running = await api(first + '/result');
  assert.equal(running.status, 'processing');
  assert.ok(Number.isFinite(running.elapsed_seconds) && running.elapsed_seconds >= 0);
  const second = await submit('second.txt');
  let queued = await api(second + '/result');
  // The receipt can reach the browser before the background coroutine joins the FIFO.
  while (queued.queue_scope === 'unknown' && Date.now() < until) {
    await new Promise(resolve => setTimeout(resolve, 25));
    queued = await api(second + '/result');
  }
  assert.equal(queued.status, 'queued');
  assert.equal(queued.queue_scope, 'process');
  assert.equal(queued.queue_position, 1);
  assert.ok(!Object.hasOwn(queued, 'elapsed_seconds'));
  const queuedOnly = path => api(path + '/cancel?queued_only=true', {method: 'POST'});
  assert.equal((await queuedOnly(first)).status, 'processing');
  assert.equal((await queuedOnly(second)).status, 'cancelled');
  assert.equal((await api(first + '/cancel', {method: 'POST'})).status, 'cancelled');
  const stopped = await api(first + '/result');
  const skipped = await api(second + '/result');
  assert.equal(stopped.error_category, 'cancelled');
  assert.ok(stopped.elapsed_seconds >= running.elapsed_seconds);
  assert.equal(skipped.error_category, 'cancelled');
  assert.ok(!Object.hasOwn(skipped, 'queue_position') && !Object.hasOwn(skipped, 'elapsed_seconds'));
}

run().catch(error => { console.error(error); process.exitCode = 1; });
