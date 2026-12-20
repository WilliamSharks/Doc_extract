// Use the served page's session and API scripts. The server mocks the model transport.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {openPage, reviewEditor, revisionPage, storage, draftItems} = require('./review_fixture.cjs');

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
  const markers = html.match(/<meta\b[^>]*name="a23-draft-policy"[^>]*>/g);
  assert.equal(markers?.length, 1);
  const policy = markers[0].match(/^<meta name="a23-draft-policy" data-days="(\d+)" data-kib="(\d+)">$/);
  assert.ok(policy);
  const draftPolicy = {days: policy[1], kib: policy[2]};
  assert.deepEqual(draftPolicy, {days: '11', kib: '512'});
  assert.match(response.headers.get('cache-control') || '', /\bno-store\b/i);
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
        if (['/results/revisions', '/results/revisions/plan'].includes(new URL(url, origin).pathname)) {
          const body = JSON.parse(options.body);
          assert.deepEqual(Object.keys(body), ['items']);
          for (const item of body.items) {
            if (item.review_delta) {
              assert.ok(Object.keys(item).every(key => ['changes', 'review_delta', 'rules_key', 'task_id', 'version'].includes(key)));
              assert.ok(Object.keys(item.review_delta).every(key => ['confirmed', 'pending', 'cleared'].includes(key)));
              assert.ok((item.changes || []).every(change => Object.keys(change).sort().join() === 'field,row,value'));
              continue;
            }
            assert.deepEqual(Object.keys(item).sort(),
              ['changes', 'confirmed', 'pending', 'rules_key', 'task_id', 'version']);
            assert.ok(item.changes.every(change => Object.keys(change).sort().join() === 'field,row,value'));
          }
        }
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
  const rules = scripts.find(source => /\bconst\s+resultQuality\s*=/.test(source));
  assert.ok(rules, 'The served page must contain its quality checker');
  // The data checks run in a separate context with no network, DOM or storage.
  const {quality, business} = vm.runInContext(rules + '\n({quality: resultQuality, business: businessRules})',
    vm.createContext({}), {filename: 'demo.html'});
  async function api(path, options, status = 200) {
    const result = await page.apiFetch(path, options);
    assert.equal(result.status, status, path + ' returned HTTP ' + result.status);
    if (status === 200 && (['/storage/preview', '/storage/vacuum', '/results/revisions/plan'].includes(path) ||
        /\/(versions|diff|result\/page)(\/export)?(\?|$)/.test(path))) {
      assert.match(result.headers.get('cache-control') || '', /\bno-store\b/i);
    }
    if (status === 200 && path.startsWith('/export/')) {
      assert.match(result.headers.get('content-disposition') || '', /^attachment;/);
      const summary = JSON.parse(result.headers.get('x-a23-export-summary'));
      assert.equal(summary.skipped, 0);
      assert.ok(summary.exported > 0);
    }
    return result.headers.get('content-type').startsWith('text/csv') ? result.text() : result.json();
  }
  return {api, quality, business, apiFetch:page.apiFetch, draftPolicy};
}

async function waitUntilSettled(api, path) {
  const until = Date.now() + 8000;
  do {
    const result = await api(path);
    const tasks = result.tasks || [result];
    if (tasks.every(task => !['queued', 'processing'].includes(task.status))) return result;
    await new Promise(resolve => setTimeout(resolve, 40));
  } while (Date.now() < until);
  assert.fail(path + ' did not finish');
}

async function checkUsageAndRetry(api, submit) {
  const before = await api('/usage/today');
  assert.match(before.date, /^\d{4}-\d{2}-\d{2}$/);
  assert.equal(before.blocked, false);
  assert.equal(before.token_limit, null);
  const form = new FormData();
  for (const name of ['network-a.txt', 'format.txt', 'ok.txt', 'network-b.txt']) {
    form.append('files', new Blob([name], { type: 'text/plain' }), name);
  }
  const batch = await api('/llm/parse/batch', { method: 'POST', body: form });
  const url = '/batches/' + encodeURIComponent(batch.batch_id);
  const initial = await waitUntilSettled(api, url);
  const [first, format, success, last] = initial.tasks;
  assert.deepEqual(initial.tasks.map(job => job.status), ['error', 'error', 'parsed', 'error']);
  assert.equal(format.error_category, 'file_format');
  assert.equal(success.usage.total_tokens, 7);
  assert.equal(initial.usage.requests, 3);
  assert.equal(initial.usage.unreported_requests, 2);
  const entry = (await api('/batches')).batches.find(item => item.batch_id === batch.batch_id);
  assert.deepEqual(entry.usage, initial.usage);
  assert.deepEqual(entry.tasks.map(t => t.usage), initial.tasks.map(t => t.usage));

  const query = '/tasks?status=error&error_category=network';
  const filtered = await api(query + '&limit=20&offset=0');
  assert.equal(filtered.total, 2);
  assert.equal(filtered.daily_usage.requests, before.requests + 3);
  assert.equal(filtered.daily_usage.blocked, false);
  assert.deepEqual(filtered.daily_usage.warnings, ['requests']);
  assert.equal(filtered.has_active, false);
  const match = await api(query + '&q=NETWORK-A');
  assert.deepEqual(match.tasks.map(t => t.filename), ['network-a.txt']);
  const selected = filtered.tasks.filter(t => t.batch_id === batch.batch_id && t.retryable);
  const ids = selected.map(job => job.task_id);
  assert.deepEqual(ids.slice().sort(), [first.task_id, last.task_id].sort());
  for (const task of selected) {
    assert.equal(task.status, 'error');
    assert.equal(task.error_category, 'network');
    assert.equal(task.usage.requests, 1);
    assert.equal(task.usage.total_tokens, null);
    assert.deepEqual(task.batch_usage, initial.usage);
  }
  const page = await api(query + '&limit=1&offset=1');
  assert.equal(page.total, filtered.total);
  assert.deepEqual(page.tasks.map(t => t.task_id), ids.slice(1));

  const retry = status => api(url + '/retry', {
    method: 'POST', body: new URLSearchParams({task_ids: ids.join(',')})
  }, status);
  await retry(200);
  const updated = await waitUntilSettled(api, url);
  assert.deepEqual(updated.tasks.map(job => job.status), ['parsed', 'error', 'parsed', 'parsed']);
  assert.deepEqual(updated.tasks.slice(1, 3).map(job => job.task_id), [format.task_id, success.task_id]);
  assert.ok(updated.tasks.every(job => !ids.includes(job.task_id)));
  assert.equal(updated.usage.requests, 5); // Includes both superseded attempts.
  assert.equal(updated.usage.total_tokens, 21);
  const old = await api(query);
  assert.deepEqual(old.tasks.map(t => t.task_id), ids);
  assert.ok(old.tasks.every(t => !t.retryable && t.batch_id === null));
  const firstRetry = (await api('/tasks?q=' + updated.tasks[0].task_id)).tasks[0];
  assert.equal(firstRetry.retry_of, first.task_id);
  assert.equal(old.tasks.find(t => t.task_id === first.task_id).retried_as, firstRetry.task_id);
  await retry(409); // The same selection is stale after the server assigns replacement IDs.
  const parsed = await api('/task/' + updated.tasks[0].task_id + '/result');
  assert.deepEqual(parsed.usage, updated.tasks[0].usage);
  assert.equal(parsed.usage.reported_requests, 1);
  assert.equal(parsed.usage.total_tokens, 7);

  const spent = await api('/usage/today');
  assert.equal(spent.requests, before.requests + 5);
  assert.equal(spent.request_limit, spent.requests);
  assert.equal(spent.blocked, true);
  assert.equal(spent.blocked_by, 'requests');
  assert.deepEqual(spent.warnings, []);
  const history = await api('/usage/history?days=7');
  assert.equal(history.daily.length, 7);
  assert.equal(history.models.length, 1);
  assert.deepEqual(history.models[0], {model: 'offline:smoke', ...history.summary});
  assert.equal(history.summary.total_tokens, 21);
  assert.deepEqual(await api('/usage/export?days=7&format=json'), history);
  const csv = await api('/usage/export?days=30&format=csv');
  assert.match(csv, /,offline:smoke,5,0,3,2,12,9,21/);
  assert.ok(!csv.includes('network-a.txt'));
  const extra = await submit('budget.txt');
  const denied = await waitUntilSettled(api, extra + '/result');
  assert.equal(denied.status, 'error');
  assert.equal(denied.error_category, 'budget_exceeded');
  assert.equal(denied.usage.requests, 0);
  const blocked = await api('/tasks?status=failed&error_category=budget_exceeded');
  assert.deepEqual(blocked.tasks.map(t => t.filename), ['budget.txt']);
  assert.deepEqual(blocked.daily_usage, spent);
  return [updated.tasks[0].task_id, updated.tasks[3].task_id];
}

function jsonPost(payload) {
  return {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)};
}

async function checkQuality(api, quality, business, ids) {
  const jobs = await Promise.all(ids.map(async task_id => ({
    task_id, result: await api('/task/' + task_id + '/result')
  })));
  const original = structuredClone(jobs);
  const issues = quality.check(jobs);
  assert.deepEqual(jobs, original);
  assert.deepEqual(Array.from(issues, issue => [issue.taskId, issue.row, issue.code, issue.matchTaskId, issue.matchRow]), [
    [ids[1], 0, 'duplicate', ids[0], 0], [ids[1], 1, 'duplicate', ids[0], 1]
  ]);
  const path = '/task/' + ids[1] + '/result';
  // Start from a legacy save, then revise just the existing cells.
  const columns = ['city', 'amount'];
  const rows = [{city: 'East', amount: '1,2'}, {city: 'West', amount: 0}];
  const legacy = jsonPost({task_id: ids[1], mode: 'rows', columns, rows});
  await api('/save', legacy);
  jobs[1].result = await api(path);
  assert.equal(jobs[1].result.status, 'completed');
  assert.deepEqual(jobs[1].result.rows, rows);
  assert.deepEqual(Array.from(quality.check(jobs), issue => [issue.taskId, issue.row, issue.column, issue.code]),
    [[ids[1], 0, 'amount', 'amount']]);
  // Zero is a valid number, but the local business rule sets a minimum of one.
  const rules = business.validate({version: 1, name: 'Local threshold', rules: [
    {type: 'range', column: 'amount', min: 1, max: 100}
  ]}).rules;
  const rules_key = business.key(rules);
  assert.match(rules_key, /^[A-Za-z0-9_-]+$/);
  function businessFindings() {
    const records = quality.records([jobs[1]]);
    const review = business.create(records, rules);
    return Array.from(records, (_, index) => Array.from(review.issues(index), issue => [issue.column, issue.code]));
  }
  assert.deepEqual(businessFindings(), [[['amount', 'business']], [['amount', 'business']]]);
  const version = jobs[1].result.revision.version;
  assert.equal(version, 1);
  const edit = jsonPost({items: [{task_id: ids[1], version, rules_key, confirmed: [0], pending: [1], changes: [
    {row: 0, field: 'amount', value: '1.20'}, {row: 1, field: 'city', value: '=West'}
  ]}]});
  const saved = await api('/results/revisions', edit);
  const revision = saved.items[0].revision;
  assert.equal(revision.version, version + 1);
  assert.equal(revision.rules_key, rules_key);
  assert.deepEqual(revision.confirmed, [0]);
  assert.deepEqual(revision.pending, [1]);
  await api('/results/revisions', edit, 409); // A stale tab cannot undo the new values.
  await api('/save', legacy, 409);
  rows[0].amount = '1.20';
  rows[1].city = '=West';
  jobs[1].result = await api(path);
  assert.deepEqual(jobs[1].result.rows, rows);
  assert.deepEqual(jobs[1].result.revision, revision);
  assert.deepEqual((await api(path + '?original=true')).rows, original[1].result.rows);
  assert.equal(quality.check(jobs).length, 0);
  assert.deepEqual(businessFindings(), [[], [['amount', 'business']]]);
  assert.deepEqual(await api('/export/json?task_id=' + ids[1]), {columns, rows});
  const csv = await api('/export/csv?task_ids=' + ids.join(','));
  assert.match(csv, /"North",""/);
  assert.match(csv, /"East","1.20"/);
  assert.match(csv, /"'=West","0"/);
  return {path, rows, revision, task_id: ids[1], original: original[1].result.rows};
}

async function checkRestore(api, saved) {
  const {task_id, revision: {version}, path, original} = saved;
  const restore = await api('/results/restore', jsonPost({items: [{task_id, version}]}));
  const revision = restore.items[0].revision;
  assert.equal(revision.version, version + 1);
  assert.deepEqual(revision.confirmed, []);
  assert.deepEqual(revision.pending, []);
  assert.deepEqual((await api(path)).rows, original);
  assert.deepEqual(await api('/export/json?task_id=' + task_id), {columns: ['city'], rows: original});
  await api('/results/diff/export?task_ids=' + task_id, undefined, 404);
}

async function checkHistory(api, saved) {
  const {task_id, path, rows} = saved;
  const task = '/task/' + task_id;
  const history = await api(task + '/versions');
  assert.deepEqual(history.versions.map(v => v.version), [2, 1, 0]);
  const compare = task + '/diff?from_version=1&to_version=2';
  const page = await api(compare + '&changed_only=true&limit=1&offset=1');
  assert.deepEqual(page, {from_version: 1, to_version: 2, total: 2, changed: 2,
    cells: [{row: 1, field: 'city', before: 'West', after: '=West', changed: true}]});
  const complete = await api(compare + '&changed_only=false');
  assert.equal(complete.total, 4);
  assert.ok(complete.cells.some(cell => !cell.changed && cell.before === 0 && cell.after === 0));
  const download = '/results/diff/export?task_ids=' + task_id + '&from_version=1&to_version=2&format=';
  assert.deepEqual(await api(download + 'json'), {changes: [
    {task: 1, row: 0, field: 'amount', before: '1,2', after: '1.20'},
    {task: 1, row: 1, field: 'city', before: 'West', after: '=West'}
  ]});
  const csv = await api(download + 'csv');
  assert.match(csv, /"West","'=West"/);
  assert.ok(!csv.includes(task_id));

  const delta = await api('/results/revisions', jsonPost({items: [
    {task_id, version: 2, review_delta: {confirmed: [1]}}
  ]}));
  assert.deepEqual(delta.items[0].revision.confirmed, [0, 1]);
  assert.deepEqual(delta.items[0].revision.pending, []);
  assert.equal((await api(task + '/diff?from_version=2')).changed, 0);
  const rollback = (version, target_version, status) => api('/results/rollback',
    jsonPost({items: [{task_id, version, target_version}]}), status);
  await rollback(3, 1);
  assert.equal((await api(path)).rows[0].amount, '1,2');
  await rollback(3, 2, 409);
  const result = await rollback(4, 2);
  saved.revision = result.items[0].revision;
  assert.equal(saved.revision.version, 5);
  assert.deepEqual(saved.revision.confirmed, [0]);
  assert.deepEqual(saved.revision.pending, [1]);
  assert.deepEqual((await api(path)).rows, rows);
}

async function checkCompaction(api, saved) {
  await api('/storage/vacuum?force=true', {method: 'POST'}, 400);
  const before = (await api('/storage/preview')).database_health;
  assert.equal(before.can_vacuum, true);
  assert.ok(before.reclaimable_bytes > 0);
  const spent = await api('/usage/today');
  const {vacuum, database_health: health} = await api('/storage/vacuum', {method: 'POST'});
  assert.equal(vacuum.before_bytes, before.page_count * before.page_size);
  assert.ok(vacuum.before_bytes > vacuum.after_bytes && vacuum.after_bytes > 0);
  assert.equal(vacuum.reclaimed_bytes, vacuum.before_bytes - vacuum.after_bytes);
  assert.equal(health.freelist_count, 0);
  assert.equal(health.reclaimable_bytes, 0);
  const after = await api('/storage/preview');
  const audit = after.recent_cleanups[0];
  assert.equal(audit.action, 'vacuum');
  assert.equal(audit.bytes, vacuum.reclaimed_bytes);
  assert.deepEqual([audit.deleted, audit.skipped, audit.failed], [0, 0, 0]);
  assert.deepEqual((await api(saved.path)).rows, saved.rows);
  assert.deepEqual(await api('/usage/today'), spent);
}

async function checkCrossFile(api, apiFetch, task_id, preview, rows) {
  const result = '/task/'+task_id+'/result';
  // Drive the page's real duplicate controls over HTTP. The summary exposes
  // coordinates only, and selecting a match fetches one bounded result page.
  const other = new FormData();
  other.append('file', new Blob(['other'], {type:'text/plain'}), 'other.txt');
  const id = (await api('/upload', {method:'POST',body:other})).task_id;
  await api('/save', jsonPost({task_id:id,mode:'rows',columns:['amount','city'],rows:rows.slice().reverse()}));
  const tab = await openPage(origin);
  const calls = [];
  async function request(input, options) {
    const url = new URL(input,origin);
    calls.push(url.pathname);
    const reply = await apiFetch(input,options);
    assert.match(reply.headers.get('cache-control'),/no-store/);
    assert.equal(reply.headers.get('x-content-type-options'),'nosniff');
    if (url.pathname === '/results/duplicates' && reply.ok) {
      const body = await reply.clone().json();
      assert.equal(body.total,450);
      assert.equal(body.rows.length,10);
      assert.doesNotMatch(JSON.stringify(body),/City |amount|\.txt|result_json/);
    }
    return reply;
  }
  const samples = [{task_id,result:preview},{task_id:id,result:await api('/task/'+id+'/result',{headers:{'X-A23-Preview':'1'}})}];
  Object.assign(tab.evaluate('window'),{samples,apiFetch:request,setTimeout,clearTimeout});
  tab.evaluate('currentResults = samples');
  revisionPage(tab,tab.evaluate('apiJson'));
  tab.evaluate('renderResults()');
  await clickAndSettle(tab,'resultPageDuplicates',()=>tab.field('duplicateRange').textContent === '1–10 / 450');
  await clickAndSettle(tab,'duplicateNext',()=>tab.field('duplicateRange').textContent === '11–20 / 450');
  tab.field('duplicateRows').dataset={pair:'0',side:'first'};
  await tab.click('duplicateRows');
  const deadline = Date.now()+5000;
  while (!tab.field('resultPageGrid').innerHTML.includes('data-located="1"')) {
    if (Date.now() > deadline) assert.fail('duplicate location not loaded');
    await new Promise(resolve=>setTimeout(resolve,10));
  }
  assert.match(tab.field('resultPageGrid').innerHTML,/data-located="1".*City 439/);
  assert.deepEqual(calls,['/results/duplicates','/results/duplicates',result+'/page']);
  return {tab,id};
}

async function checkLargeResult(api, apiFetch, draftPolicy) {
  // Seed a real uploaded task without spending model requests. Both tabs start
  // from the same version and edit cells on two different pages.
  const upload = new FormData();
  upload.append('file', new Blob(['rows'], {type: 'text/plain'}), 'large.txt');
  const {task_id} = await api('/upload', {method: 'POST', body: upload});
  const path = '/task/' + task_id;
  const result = path + '/result';
  const rows = Array.from({length: 450}, (_, i) => ({city: 'City ' + i, amount: i}));
  await api('/save', jsonPost({task_id, mode: 'rows', columns: ['city', 'amount'], rows}));
  const preview = await api(result, {headers: {'X-A23-Preview': '1'}});
  assert.equal(preview.result_page.total, rows.length);
  assert.equal(preview.result_page.version, 0);
  assert.ok(preview.rows.length > 0 && preview.rows.length <= 200);
  assert.deepEqual(preview.rows, rows.slice(0, preview.rows.length));
  const page = result + '/page?offset=298&limit=4&version=';
  assert.deepEqual((await api(page + '0')).rows, rows.slice(298, 302));

  const {tab: summary, id} = await checkCrossFile(api, apiFetch, task_id, preview, rows);

  const first = {task_id, version: 0, review_delta: {confirmed: [3, 299]}, changes: [
    {row: 3, field: 'city', value: 'Server edit'}, {row: 299, field: 'amount', value: 4242}
  ]};
  const second = {task_id, version: 0, review_delta: {confirmed: [300]}, changes: [
    {row: 299, field: 'amount', value: 999}, {row: 300, field: 'city', value: 'Local edit'}
  ]};
  const post = (item, status) => api('/results/revisions', jsonPost({items: [item]}), status);
  await post(first);
  await clickAndSettle(summary,'duplicateRefresh',()=>summary.field('duplicatePanel').classes.has('hidden'));
  assert.match(summary.field('resultPageStatus').textContent,/changed on the server/);
  const updated = await api('/results/duplicates',jsonPost({items:[{task_id,version:1},{task_id:id,version:0}],limit:1}));
  assert.equal(updated.total,448);
  assert.equal(updated.rows.length,1);
  await post(second, 409);
  await api(page + '0', undefined, 409);
  const plan = (await api('/results/revisions/plan', jsonPost({items: [second]}))).items[0];
  assert.equal(plan.version, 1);
  assert.deepEqual(plan.conflicts, [{row: 299, field: 'amount', local: 999, server: 4242}]);
  assert.deepEqual(plan.changes, [second.changes[1]]);
  assert.deepEqual(plan.review_delta.confirmed, [300]);
  const latest = await api(result);
  assert.equal(latest.rows.length, rows.length);
  assert.equal(latest.revision.version, plan.version);
  assert.equal(latest.rows[299].amount, 4242);
  assert.equal(latest.rows[300].city, rows[300].city);

  const changes = plan.changes.concat(plan.conflicts.map(({row, field, local}) => ({row, field, value: local})));
  await post({task_id, version: plan.version, changes, review_delta: plan.review_delta});
  const merged = await api(result);
  assert.equal(merged.revision.version, 2);
  assert.deepEqual(merged.revision.confirmed, [3, 300]);
  assert.deepEqual(merged.revision.pending, [299]);
  assert.equal(merged.rows[3].city, 'Server edit');
  assert.equal(merged.rows[299].amount, 999);
  assert.equal(merged.rows[300].city, 'Local edit');
  const slice = await api(page + '2');
  assert.deepEqual(slice.rows, merged.rows.slice(298, 302));
  assert.deepEqual(slice.revision.confirmed, [300]);
  assert.deepEqual(slice.revision.pending, [299]);
  assert.deepEqual((await api(page + '2&original=true')).rows, rows.slice(298, 302));

  const diff = path + '/diff?window=true&to_version=2&limit=2';
  const leading = await api(diff);
  assert.equal(leading.has_more, true);
  assert.equal(leading.total, null);
  assert.equal(leading.changed, null);
  assert.deepEqual(leading.cells.map(cell => cell.row), [3, 299]);
  const tail = await api(diff + '&offset=2');
  assert.equal(tail.has_more, false);
  assert.equal(tail.total, 3);
  assert.equal(tail.changed, 3);
  assert.deepEqual(tail.cells.map(cell => cell.row), [300]);
  const all = await api(diff + '&changed_only=false&offset=599');
  assert.equal(all.total, rows.length * 2);
  assert.equal(all.changed, null);
  assert.deepEqual(all.cells.map(cell => cell.after), [999, 'Local edit']);

  // Reopen the editor with the same browser store, then race a real server
  // write. Use the served client's authenticated transport for the UI actions.
  const local = storage([]);
  async function editor() {
    const p = await reviewEditor([{task_id, result:await api(result)}], {origin, savedStorage:local});
    revisionPage(p, p.evaluate('apiJson'));
    p.evaluate('window').apiFetch = apiFetch;
    await p.click('qualityOpen');
    return p;
  }
  const before = await editor();
  before.edit(1, 0, 'Draft city');
  before.edit(2, 1, '20');
  assert.equal(draftItems(local).length, 1);
  const tab = await editor();
  assert.ok(tab.evaluate('revisionDrafts.pending()'));
  await tab.click('revisionDraftRestore');
  assert.equal(tab.rows[1].cells[0].textContent, 'Draft city');
  assert.equal((await api(result)).revision.version, 2);
  await post({task_id, version:2, review_delta:{pending:[1,10]}, changes:[
    {row:1, field:'city', value:'Server city'}, {row:10, field:'city', value:'Concurrent city'}
  ]});
  await clickAndSettle(tab, 'revisionSave');
  assert.match(tab.field('revisionMergeCells').innerHTML,/Draft city.*Server city/s);
  await tab.click('revisionMergeServer');
  await clickAndSettle(tab, 'revisionMergeApply');
  const final = await api(result);
  assert.equal(final.revision.version, 4);
  assert.equal(final.rows[1].city, 'Server city');
  assert.equal(final.rows[2].amount, '20');
  assert.equal(final.rows[10].city, 'Concurrent city');
  assert.deepEqual(final.revision.confirmed, [3,300]);
  assert.deepEqual(draftItems(local),[]);
  await checkPagedEditor(task_id, final.revision.version, api, apiFetch, draftPolicy);
}

async function clickAndSettle(tab, id, ready = () => true) {
  assert.equal(tab.field(id).disabled, false, id + ' is disabled');
  await tab.click(id);
  const until = Date.now() + 5000;
  while (tab.evaluate('resultRevisions.busy()') || !ready()) {
    if (Date.now() >= until) assert.fail(id + ' timed out');
    await new Promise(resolve => setTimeout(resolve, 10));
  }
}

async function checkPagedEditor(task_id, version, api, apiFetch, draftPolicy) {
  const result = '/task/' + task_id + '/result';
  const revisions = '/results/revisions';
  const local = storage([['other-app', 'untouched']]);
  const calls = [];
  const checks = [];
  // Record each attempted URL before the UI can catch a rejected request.
  // Every editor read stays bounded, including quality filters and conflict resolution.
  async function request(input, options = {}) {
    const url = new URL(input, origin);
    const path = url.pathname;
    const call = {path, query: url.searchParams, preview: new Headers(options.headers).get('X-A23-Preview')};
    calls.push(call);
    assert.ok([result, result + '/page', result + '/quality', revisions, revisions + '/plan'].includes(path), path);
    if (path === result || path === revisions) assert.equal(call.preview, '1', path);
    const reply = await apiFetch(input, options);
    assert.match(reply.headers.get('cache-control') || '', /\bno-store\b/i);
    if (reply.ok) {
      const data = await reply.clone().json();
      if (path === result || path === result + '/page') {
        assert.equal(data.result_page.total, 450);
        assert.ok(data.rows.length <= 100);
        // Visiting two pages must not fetch the rest of the file in a loop.
        assert.ok(data.result_page.offset + data.rows.length <= 200);
      } else if (path === result + '/quality') {
        assert.equal(options.method,'POST');
        assert.equal(data.limit,5);
        assert.ok(data.rows.length <= 5);
        assert.doesNotMatch(JSON.stringify(data), /City \d|Remote only|trace_items|bad amount/);
        checks.push({body:JSON.parse(options.body),data});
      } else if (path === revisions) {
        const revision = data.items[0].revision;
        assert.deepEqual(Object.keys(revision).sort(), ['has_original', 'rules_key', 'version']);
        call.version = revision.version;
      }
    }
    call.status = reply.status;
    return reply;
  }
  async function editor() {
    const tab = await openPage(origin, {savedStorage: local});
    const page = await request(result, {headers: {'X-A23-Preview': '1'}});
    const query = tab.document.querySelector;
    tab.document.querySelector = selector => selector === 'meta[name="a23-draft-policy"]'
      ? {dataset: draftPolicy} : query(selector);
    Object.assign(tab.evaluate('window'), {
      apiFetch: request, samples: [{task_id, result: await page.json()}],
      setTimeout(callback) { callback(); }, clearTimeout() {}
    });
    tab.evaluate('currentResults = samples');
    revisionPage(tab, tab.evaluate('apiJson'));
    tab.evaluate('renderResults()');
    assert.ok(tab.evaluate('resultPager.active()'));
    return tab;
  }
  const writer = await editor();
  await clickAndSettle(writer, 'resultPageEdit');
  assert.ok(writer.evaluate('resultPager').edit(5, 'city', 'Local city'));
  await clickAndSettle(writer, 'resultPageNext', () => writer.field('resultPageJump').value === '2');
  assert.ok(writer.evaluate('resultPager').edit(145, 'amount', '251'));
  writer.evaluate('revisionDrafts.flush()');
  assert.equal(draftItems(local).length, 1);
  assert.equal(draftItems(local)[0].version, version);
  assert.deepEqual(draftItems(local)[0].changes.map(change => change.row).sort((a,b) => a-b), [5, 145]);
  const tab = await editor();
  await clickAndSettle(tab, 'resultPageEdit');
  assert.ok(tab.evaluate('revisionDrafts.pending()'));
  const beforeRestore = calls.length;
  await clickAndSettle(tab, 'revisionDraftRestore');
  assert.ok(tab.evaluate('resultRevisions.dirty()'));
  assert.equal(calls.length, beforeRestore);
  assert.equal(draftItems(local).length, 1);
  assert.match(tab.field('resultPageGrid').innerHTML, /Local city/);
  await clickAndSettle(tab, 'resultPageNext', () => tab.field('resultPageJump').value === '2');
  assert.match(tab.field('resultPageGrid').innerHTML, /data-page-cell="145:amount"[^>]*>251</);
  await clickAndSettle(tab, 'resultPagePrev', () => tab.field('resultPageJump').value === '1');
  assert.ok(calls.some(call => call.path === result + '/page' && call.query.get('offset') === '100'));
  assert.ok(calls.every(call => !call.path.startsWith(revisions)));

  await api(revisions, jsonPost({items: [{task_id, version, review_delta: {confirmed: [313]}, changes: [
    {row: 5, field: 'city', value: 'Other tab'}, {row: 313, field: 'city', value: 'Remote only'}
  ]}]}));
  await clickAndSettle(tab, 'revisionSave');
  assert.match(tab.field('revisionMergeCells').innerHTML, /Local city.*Other tab/s);
  assert.equal(draftItems(local).length, 1);
  const beforeMerge = calls.length;
  await tab.click('revisionMergeLocal');
  await clickAndSettle(tab, 'revisionMergeApply');
  assert.deepEqual(calls.filter(call => call.path.startsWith(revisions)).map(call => [call.path, call.status]),
    [[revisions, 409], [revisions + '/plan', 200], [revisions, 200]]);
  assert.equal(calls.find(call => call.version)?.version, version + 2);
  const [refresh, write] = calls.slice(beforeMerge);
  assert.equal(refresh.path, result + '/page');
  assert.equal(refresh.query.get('offset'), '0');
  assert.equal(refresh.query.get('version'), String(version + 1));
  assert.equal(write.path, revisions);
  assert.equal(tab.evaluate('resultPager.version()'), version + 2);
  assert.deepEqual(draftItems(local), []);
  const read = offset => api(result + '/page?limit=1&offset=' + offset + '&version=' + (version + 2));
  const first = await read(5), second = await read(145);
  assert.equal(first.rows[0].city, 'Local city');
  assert.equal(second.rows[0].amount, '251');
  assert.deepEqual(first.revision.pending, [5]);
  assert.deepEqual(second.revision.pending, [145]);
  const remote = await read(313);
  assert.equal(remote.rows[0].city, 'Remote only');
  assert.deepEqual(remote.revision.confirmed, [313]);

  const fresh = await editor();
  await clickAndSettle(fresh, 'resultPageEdit');
  assert.ok(fresh.evaluate('resultPager').edit(8, 'city', 'Direct save'));
  const start = calls.length;
  await clickAndSettle(fresh, 'revisionSave');
  assert.deepEqual(calls.slice(start).map(call => [call.path, call.version]), [[revisions, version + 3]]);
  assert.equal(fresh.evaluate('resultPager.version()'), version + 3);
  const stored = await api(result + '/page?offset=8&limit=1&version=' + (version + 3));
  assert.equal(stored.rows[0].city, 'Direct save');
  assert.deepEqual(draftItems(local), []);

  // A second editor can manage drafts owned by the first. Use a 12-day-old
  // copy to distinguish the served 11-day policy from the default 30 days.
  const owner = await editor();
  await clickAndSettle(owner, 'resultPageEdit');
  assert.ok(owner.evaluate('resultPager').edit(6, 'city', 'Discard me'));
  owner.evaluate('revisionDrafts.flush()');
  const key = Array.from({length: local.length}, (_, i) => local.key(i))
    .find(name => name.startsWith('a23.revision.draft.v1:'));
  const data = JSON.parse(local.getItem(key));
  const expired = key.replace(/:[^:]+$/, ':expired');
  local.setItem(expired, JSON.stringify({...data, at: Date.now() - 12 * 86400000}));
  const manager = await editor();
  const requests = calls.length;
  await manager.click('revisionDraftManagerToggle');
  await manager.click('revisionDraftManagerRefresh');
  assert.match(manager.field('revisionDraftManagerPolicy').textContent, /11/);
  assert.match(manager.field('revisionDraftManagerQuota').textContent, /512 KiB/);
  assert.doesNotMatch(manager.field('revisionDraftManagerPick').innerHTML, /Discard me/);
  await manager.click('revisionDraftManagerExpired');
  assert.equal(local.getItem(expired), null);
  assert.ok(local.getItem(key));
  manager.select('revisionDraftManagerPick', '0');
  await manager.click('revisionDraftManagerDelete');
  assert.deepEqual(draftItems(local), []);
  assert.equal(local.getItem('other-app'), 'untouched');
  assert.equal(calls.length, requests);
  manager.checkStorage();

  // Prepare six findings on two value pages. Recheck the editor's local
  // corrections without writing them, then reopen the draft in another tab.
  const invalid = [10,11,12,13,14,145].map(row=>({row,field:'amount',value:'bad amount'}));
  await api(revisions,jsonPost({items:[{task_id,version:version+3,changes:invalid,review_delta:{}}]}));
  const qa = await editor();
  const settled = tab => () => !tab.field('pageReviewRefresh').disabled;
  const action = async (tab, finding, action) => {
    assert.ok(finding >= 0);
    tab.field('pageReviewRows').dataset = {action,finding:String(finding)};
    await clickAndSettle(tab,'pageReviewRows',settled(tab));
  };
  const filter = async (tab, code) => {
    tab.field('pageReviewCode').value = code;
    tab.field('pageReviewCode').dispatchEvent(new Event('change'));
    const deadline = Date.now()+5000;
    while (!settled(tab)() && Date.now()<deadline) await new Promise(resolve=>setTimeout(resolve,10));
    assert.equal(checks.at(-1).body.code,code);
  };
  await clickAndSettle(qa,'resultPageReview',settled(qa));
  await filter(qa,'amount');
  assert.equal(checks.at(-1).data.total,6);
  assert.equal(checks.at(-1).body.pending_only,true);
  await clickAndSettle(qa,'pageReviewNext',settled(qa));
  assert.deepEqual(checks.at(-1).data.rows.map(r=>r.row),[145]);
  await action(qa,0,'locate');
  assert.equal(qa.field('resultPageJump').value,'2');
  assert.match(qa.field('resultPageGrid').innerHTML,/data-located="1".*bad amount/s);
  assert.ok(qa.evaluate('resultPager').edit(145,'amount','725'));
  await filter(qa,'manual');
  await action(qa,checks.at(-1).data.rows.findIndex(r=>r.row===145),'toggle');
  assert.deepEqual(checks.at(-1).body.review_delta.confirmed,[145]);
  assert.equal((await api(result+'/page?offset=145&limit=1&version='+(version+4))).rows[0].amount,'bad amount');
  qa.evaluate('revisionDrafts.flush()');
  assert.deepEqual(draftItems(local)[0].review_delta.confirmed,[145]);

  const restored = await editor();
  await clickAndSettle(restored,'resultPageEdit');
  await clickAndSettle(restored,'revisionDraftRestore');
  assert.equal(restored.field('resultPageJump').value,'2');
  assert.match(restored.field('resultPageGrid').innerHTML,/>725</);
  // An independent row changed while the draft was away. Keep both edits
  // and the explicit confirmation, then reopen the review without a value edit.
  await api(revisions,jsonPost({items:[{task_id,version:version+4,changes:[{row:313,field:'city',value:'Kept'}],review_delta:{}}]}));
  await clickAndSettle(restored,'resultPageSave');
  assert.ok(restored.evaluate('revisionMerge.active()'));
  await clickAndSettle(restored,'revisionMergeApply');
  const after = await api(result+'/page?offset=145&limit=1&version='+(version+6));
  assert.deepEqual(after.revision.confirmed,[145]);
  assert.equal(after.rows[0].amount,'725');
  assert.deepEqual(draftItems(local),[]);
  await clickAndSettle(restored,'resultPageReview',settled(restored));
  restored.field('pageReviewOnly').checked=false;
  await filter(restored,'manual');
  assert.equal(checks.at(-1).body.pending_only,false);
  await clickAndSettle(restored,'pageReviewNext',settled(restored));
  const pos = checks.at(-1).data.rows.findIndex(r=>r.row===145 && r.confirmed);
  await action(restored,pos,'toggle');
  assert.deepEqual(checks.at(-1).body.changes,[]);
  assert.deepEqual(checks.at(-1).body.review_delta.pending,[145]);
  await clickAndSettle(restored,'resultPageSave',settled(restored));
  assert.equal(checks.at(-1).data.version,version+7);
  assert.deepEqual((await api(result+'/page?offset=145&limit=1')).revision.pending,[145]);
  assert.equal((await api(result+'/page?offset=313&limit=1')).rows[0].city,'Kept');
  assert.deepEqual(draftItems(local),[]);
  assert.ok(calls.every(call => call.status === 200 || call.status === 409));
}

async function run() {
  for (const path of ['/llm/config/status', '/usage/today', '/usage/history', '/usage/export', '/tasks', '/storage/preview',
                      '/export/csv', '/export/json', '/task/missing/versions', '/task/missing/diff', '/results/diff/export',
                      '/task/missing/result/page']) {
    const denied = await localFetch(path);
    assert.equal(denied.status, 401);
    await denied.json();
  }
  for (const path of ['/storage/vacuum', '/results/revisions', '/results/revisions/plan', '/results/restore', '/results/rollback', '/results/duplicates']) {
    const unauthorized = await localFetch(path, {method: 'POST'});
    assert.equal(unauthorized.status, 401);
    await unauthorized.json();
  }
  const {api, quality, business, apiFetch, draftPolicy} = await loadApi();
  const privateValue = 'C:\\private\\test.txt';
  const invalid = await api('/batches?offset='+encodeURIComponent(privateValue),undefined,422);
  assert.deepEqual(invalid,{detail:'Invalid request parameters.'});
  const deep = await api('/results/duplicates',{method:'POST',body:'['.repeat(65)+']'.repeat(65)},400);
  assert.equal(deep.detail,'Invalid or excessively nested JSON.');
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
  const health = preview.database_health;
  assert.equal(health.supported, true);
  assert.equal(health.can_vacuum, true);
  assert.equal(health.reason, null);
  assert.ok(health.page_size > 0 && health.page_count > health.freelist_count && health.freelist_count > 0);
  assert.equal(health.reclaimable_bytes, health.page_size * health.freelist_count);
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
    upload.append('file', new Blob([name], { type: 'text/plain' }), name);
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
  const active = (await api('/storage/preview')).database_health;
  assert.equal(active.can_vacuum, false);
  assert.equal(active.reason, 'active');
  const refused = await api('/storage/vacuum', {method: 'POST'}, 409);
  assert.equal(refused.detail, 'Stop or finish all parsing tasks before compacting the database.');
  const blocked = await api('/storage/preview');
  assert.ok(blocked.database_health.reclaimable_bytes > 0);
  const audit = blocked.recent_cleanups[0];
  assert.equal(audit.action, 'vacuum');
  assert.deepEqual([audit.deleted, audit.bytes, audit.skipped, audit.failed], [0, 0, 1, 0]);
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
  const ids = await checkUsageAndRetry(api, submit);
  const saved = await checkQuality(api, quality, business, ids);
  await checkHistory(api, saved);
  await checkLargeResult(api, apiFetch, draftPolicy);
  await checkCompaction(api, saved);
  await checkRestore(api, saved);
}

run().catch(error => { console.error(error); process.exitCode = 1; });
