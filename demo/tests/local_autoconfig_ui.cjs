// Exercise the shipped page scripts without a network or a model.
const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {html, cacheKey, resumeKey, sessionPath, statusPath, tick, model, storage, openPage,
  reviewEditor, revisionPage, draftItems} = require('./review_fixture.cjs');

test('all inline scripts compile independently and the page has no remote script dependencies', () => {
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
  assert.ok(scripts.length > 0);
  assert.equal(scripts.length, [...html.matchAll(/<script\b/gi)].length);
  for (const match of scripts) {
    const [, attributes, code] = match;
    const lineOffset = html.slice(0, match.index).split('\n').length - 1;
    assert.doesNotMatch(attributes, /\ssrc\s*=\s*["']?\s*(?:[a-z][\w+.-]*:)?\/\//i);
    if (!/\ssrc\s*=/i.test(attributes)) new vm.Script(code, {filename:'demo/demo.html',lineOffset});
  }
  assert.doesNotMatch(html, /data-cf-beacon|static\.cloudflareinsights\.com/i);
});

// Control is an EventTarget without DOM propagation. Deliver the capture phase
// to the page, then the same event to its editor and optional enclosing panel.
function inputEvent(p, target, type, props = {}, ...hosts) {
  const event = Object.assign(new Event(type, {cancelable:true}), props);
  Object.defineProperty(event, 'target', {value:target});
  p.evaluate('window').dispatchEvent(event);
  for (const host of hosts.length ? hosts : [target]) host.dispatchEvent(event);
  return event.defaultPrevented;
}

function focusTracker(p, ...ids) {
  let current;
  for (const id of ids) p.field(id).focus = () => { current = id; };
  return () => current;
}

test('model dialog wraps Tab, cancels only voluntary setup and restores focus without saving credentials', async () => {
  const p = await openPage('http://localhost/');
  const panel = p.field('llmGatewayPage'), opener = p.field('llmReconfigureBtn');
  const first = p.field('llmGatewayLanguageSelect'), last = p.field('llmGatewayCancelBtn');
  const model = p.field('llmGatewayModel');
  const focus = focusTracker(p,'llmGatewayLanguageSelect','llmGatewayCancelBtn','llmReconfigureBtn');
  panel.querySelectorAll = () => [first,model,last];
  for (const node of panel.querySelectorAll()) {
    node.tabIndex = 0;
    node.getClientRects = () => node.hidden ? [] : [{}];
  }
  await p.click('llmReconfigureBtn');
  assert.equal(focus(),'llmGatewayLanguageSelect');
  assert.equal(opener.getAttribute('aria-expanded'),'true');
  assert.equal(inputEvent(p,first,'keydown',{key:'Tab',shiftKey:true},panel),true);
  assert.equal(focus(),'llmGatewayCancelBtn');
  assert.equal(inputEvent(p,last,'keydown',{key:'Tab'},panel),true);
  assert.equal(focus(),'llmGatewayLanguageSelect');
  p.type('llmGatewayApiKey',p.modelKey);
  p.select('llmGatewayLanguageSelect','zh');
  assert.equal(last.textContent,'返回工作区');
  for (const flags of [{isComposing:true},{keyCode:229}]) {
    inputEvent(p,model,'keydown',{key:'Escape',...flags},panel);
    assert.ok(p.inGateway());
  }
  inputEvent(p,model,'compositionstart');
  for (const key of ['Enter','Escape','Tab']) {
    assert.ok(inputEvent(p,model,'keydown',{key},panel));
    assert.ok(p.inGateway());
  }
  inputEvent(p,model,'compositionend');
  assert.ok(inputEvent(p,model,'keydown',{key:'Escape'},panel));
  assert.equal(p.inGateway(),false);
  assert.equal(focus(),'llmReconfigureBtn');
  assert.equal(opener.getAttribute('aria-expanded'),'false');
  assert.equal(p.field('llmGatewayApiKey').value,'');
  assert.deepEqual(p.calls.map(c=>c.route),[sessionPath,statusPath]);
  p.checkStorage();
  await p.click('llmReconfigureBtn');
  await p.click('llmGatewayResetBtn');
  inputEvent(p,model,'keydown',{key:'Escape'},panel);
  assert.ok(last.hidden && p.inGateway());
});

test('modal focus follows dynamic controls, recovers outside focus and releases the page after close', async () => {
  const p = await openPage('http://localhost/');
  const ids = ['llmGatewayPage','llmGatewayLanguageSelect','llmGatewayCloudBtn','llmGatewayModel',
    'llmGatewayResetBtn','llmGatewayCancelBtn','llmReconfigureBtn'];
  const [panel,lang,cloud,model,reset,back,outside] = ids.map(id=>p.field(id));
  const focus = focusTracker(p,...ids);
  const controls = [lang,cloud,model,reset,back];
  panel.querySelectorAll = () => controls;
  panel.contains = node => controls.includes(node);
  for (const node of controls) {
    node.tabIndex = 0;
    node.getClientRects = () => node.hidden ? [] : [{}];
  }
  const tab = (target,flags={}) => inputEvent(p,target,'keydown',{key:'Tab',...flags},panel);
  await p.click('llmReconfigureBtn');
  lang.disabled = true;
  back.hidden = true;
  model.closest = () => panel; // An inert subsection.
  assert.ok(tab(cloud,{shiftKey:true}));
  assert.equal(focus(),'llmGatewayResetBtn');
  assert.ok(tab(reset));
  assert.equal(focus(),'llmGatewayCloudBtn');
  assert.equal(tab(cloud,{ctrlKey:true}),false);
  assert.ok(tab(cloud,{keyCode:229}));
  assert.equal(focus(),'llmGatewayCloudBtn');
  assert.ok(tab(cloud));
  assert.equal(focus(),'llmGatewayResetBtn');
  inputEvent(p,reset,'focusin');
  assert.equal(focus(),'llmGatewayResetBtn');
  inputEvent(p,outside,'focusin');
  assert.equal(focus(),'llmGatewayCloudBtn');
  cloud.disabled = true;
  assert.ok(tab(cloud));
  assert.ok(tab(reset,{shiftKey:true}));
  assert.equal(focus(),'llmGatewayResetBtn');
  reset.disabled = true;
  assert.ok(tab(reset));
  assert.equal(focus(),'llmGatewayPage');
  assert.match(html,/<section id="llmGatewayPage"[^>]+tabindex="-1"/);
  back.hidden = false;
  assert.ok(tab(panel,{shiftKey:true}));
  assert.equal(focus(),'llmGatewayCancelBtn');
  await p.click('llmGatewayCancelBtn');
  inputEvent(p,outside,'focusin');
  assert.equal(tab(outside),false);
  assert.equal(focus(),'llmReconfigureBtn');
});

test('mandatory gateway blocks IME submissions and cannot be dismissed after a 401', async () => {
  const p = await openPage('http://localhost/',{bootstrap:false});
  const token = p.field('a23AccessToken'), panel = p.field('llmGatewayPage');
  const enter = flags => inputEvent(p,token,'keydown',{key:'Enter',...flags},token,panel);
  p.type('a23AccessToken',p.manualToken);
  enter({isComposing:true});
  enter({keyCode:229});
  inputEvent(p,token,'compositionstart');
  enter();
  inputEvent(p,token,'keydown',{key:'Escape'},panel);
  await tick();
  assert.deepEqual(p.calls.map(c=>c.route),[sessionPath]);
  assert.ok(p.inGateway());
  inputEvent(p,token,'focusout');
  enter();
  await tick();
  assert.equal(p.inGateway(),false);
  await p.click('llmReconfigureBtn');
  p.type('a23AccessToken','expired');
  await assert.rejects(p.apiFetch(statusPath));
  inputEvent(p,token,'keydown',{key:'Escape'},panel);
  await p.click('llmGatewayCancelBtn');
  assert.ok(p.inGateway() && p.field('llmGatewayCancelBtn').hidden);
});

test('draft manager returns to either opener and inactive composition on another input cannot trap focus', async () => {
  const p = await openPage('http://localhost/');
  const toggle = 'revisionDraftManagerToggle', other = 'revisionDraftManage', refresh = 'revisionDraftManagerRefresh';
  const focus = focusTracker(p,toggle,other,refresh,'llmReconfigureBtn');
  const panel = p.field('revisionDraftManagerPanel');
  inputEvent(p,p.field('promptInputPro'),'compositionstart');
  for (const id of [toggle,other]) {
    p.field(id).classList.remove('hidden');
    await p.click(id);
    assert.equal(focus(),refresh);
    assert.equal(p.field(id).getAttribute('aria-expanded'),'true');
    if (id === toggle) inputEvent(p,p.field(refresh),'keydown',{key:'Escape'},panel);
    else await p.click('revisionDraftManagerClose');
    assert.equal(focus(),id);
    assert.equal(p.field(id).getAttribute('aria-expanded'),'false');
  }
  await p.click(other);
  p.field(other).classList.add('hidden');
  await p.click('revisionDraftManagerClose');
  assert.equal(focus(),toggle);
});

test('composition guards page jumps, trace searches, command execution and live status descriptions', async () => {
  const p = await openPage('http://localhost/');
  for (const id of ['docEditorStatus','progressStatus','simpleProgressStatus','llmGatewayStatus','resultPageStatus',
    'traceStatus','storageVacuumResult']) {
    const tag = html.match(new RegExp('<[^>]+id="'+id+'"[^>]*>'))[0];
    assert.match(tag,/role="status"/);
    assert.match(tag,/aria-live="polite"/);
  }
  const calls = [];
  Object.assign(p.evaluate('window'),{
    runAiTableCommand:()=>calls.push('command'),
    runTraceLocatorSearch:({locateFirst})=>calls.push(locateFirst ? 'locate' : 'filter')
  });
  for (const id of ['docAiCommandInput','traceSearchInput','resultPageJump','qualityTablePage']) {
    const node = p.field(id);
    inputEvent(p,node,'compositionstart');
    if (id === 'traceSearchInput') p.type(id,'zhong');
    for (const key of ['Tab','Enter','Escape']) assert.ok(inputEvent(p,node,'keydown',{key}));
    assert.deepEqual(calls,[]);
    inputEvent(p,node,'compositionend');
    inputEvent(p,node,'keydown',{key:'Enter',keyCode:229});
    inputEvent(p,node,'keydown',{key:'Enter',isComposing:true});
    if (id === 'traceSearchInput') assert.deepEqual(calls.splice(0),['filter']);
  }
  inputEvent(p,p.field('docAiCommandInput'),'keydown',{key:'Enter'});
  inputEvent(p,p.field('traceSearchInput'),'keydown',{key:'Enter'});
  assert.deepEqual(calls,['command','locate']);
});

test('a dynamic trace input ignores IME keys and returns focus on keyboard exit without capturing a blur', async () => {
  const p = await openPage('http://localhost/');
  const win = p.evaluate('window'), create = p.document.createElement;
  const saved = [], focused = [];
  let child;
  const parent = {querySelector:()=>null,replaceChild(node) { child = node; node.parentElement = this; }};
  p.document.createElement = name => Object.assign(create(name),{select() {}});
  Object.assign(win,{
    shouldAllowTraceCellLocate:()=>true,
    createTraceValueButtonElement:()=>({focus:()=>focused.push('button')}),
    updateTraceItemValue:(i,text)=>{ saved.push(text); return false; }
  });
  win.traceButton = Object.assign(create('button'),{parentElement:parent,
    dataset:{traceEditable:'value',traceIndex:'0',tracePreviewValue:'初值'}});
  for (const key of ['Escape','Enter','blur']) {
    p.evaluate('currentTraceItems=[{value:"初值"}]; beginTraceCellEdit(traceButton)');
    const input = child;
    inputEvent(p,input,'compositionstart');
    input.value = 'zhong';
    for (const key of ['Enter','Escape','Tab']) inputEvent(p,input,'keydown',{key});
    assert.equal(child,input);
    input.value = '中文';
    inputEvent(p,input,'compositionend');
    if (key === 'blur') inputEvent(p,input,'blur');
    else inputEvent(p,input,'keydown',{key});
    assert.notEqual(child,input);
  }
  assert.deepEqual(saved,['中文','中文']);
  assert.deepEqual(focused,['button','button']);
});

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
  await page.evaluate('deleteHistoryFile("保存.pdf")');
  assert.equal(page.dialogs.pop(), 'Permanently delete “保存.pdf” from file history?');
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
  await page.evaluate('deleteHistoryFile("保存.pdf")');
  assert.equal(page.dialogs.pop(), '永久删除历史文件“保存.pdf”？');
  page.select('languageSelect', 'en');
  assert.equal(page.field('progressStatus').textContent, 'In progress 75%');
  assert.equal(page.field('step4').textContent, 'Processing');
  assert.equal(page.evaluate('buildCurrentResultEditorHtml()'), results);
  assert.equal(page.field('promptInputPro').value, prompt);
  assert.deepEqual(page.calls.map(call => call.route), [sessionPath, statusPath]);
});

// Drive the page's real upload, polling and export handlers with a manual clock.
async function extractionPage(mode = 'pro', savedStorage) {
  const page = await openPage('http://localhost/', { savedStorage });
  const timers = new Set(), requests = [], downloads = [], rendered = [];
  Object.assign(page.evaluate('window'), {
    FormData, URLSearchParams,
    setInterval(callback) { timers.add(callback); return callback; },
    clearInterval(callback) { timers.delete(callback); },
    apiJson(url, { body, method = 'GET' } = {}) {
      const { pathname, searchParams } = new URL(url);
      return new Promise((resolve, reject) => requests.push({ path: pathname, searchParams, method, body, resolve, reject }));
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

async function confirmTemplate(p, previewOnly = false) {
  await p.reply('/autofill/preview', { sources: ['City'], targets: [{ target: 'City', source: 'City', status: 'exact' }] });
  assert.equal(p.requests.length, 0);
  assert.ok(!p.field('mappingDownload').disabled);
  await p.click(previewOnly ? 'mappingPreviewFilled' : 'mappingDownload');
}

async function savedBatch(mode = 'pro', template = false) {
  const p = await extractionPage(mode);
  p.evaluate(`
    const files = new FormData();
    for (const name of ["one.txt", "two.txt", "guide.xlsx"]) {
      files.append("file", new Blob(["private document contents"]), name);
    }
    const [one, two, guide] = files.getAll("file");
    state[currentMode()].sourceFiles = [one, two];
    state[currentMode()].styleFile = ${template} ? guide : null;
  `);
  p.type(mode === 'simple' ? 'promptInputSimple' : 'promptInputPro', 'private instructions ' + p.modelKey);
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', { batch_id: 'batch', tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  return p;
}

async function reloadBatch(savedSession, readTask, bootstrap = true, readBatch) {
  const timers = new Set(), rendered = [], downloads = [], previews = [];
  const p = await openPage('http://localhost/', {
    savedSession, readTask, bootstrap, readBatch,
    beforeGateway(scope) {
      scope.setInterval = callback => { timers.add(callback); return callback; };
      scope.clearInterval = callback => timers.delete(callback);
      scope.renderResults = () => rendered.push(vm.runInContext('currentTaskIds.join(",")', scope));
      scope.downloadResult = async url => downloads.push(url);
      scope.previewTemplateMapping = async () => previews.push(vm.runInContext('activeOutputTemplateFile.name', scope));
    }
  });
  return { ...p, timers, rendered, downloads, previews, async poll() {
    for (const callback of timers) await callback();
  } };
}

const archivedBatch = {
  batch_id: 'archived', mode: 'simple', recoverable: true, template_name: '', created_at: '2026-12-20T10:30:00Z',
  tasks: [{task_id:'a', filename:'first&co.txt', status:'parsed', retryable:false},
          {task_id:'b', filename:'second.txt', status:'error', retryable:true}]
};

const modelUsage = {requests:3, retries:1, total_tokens:212, input_tokens:110, output_tokens:102,
  reported_requests:2, unreported_requests:1};
const dailyUsage = {...modelUsage, date:'2026-12-21', request_limit:3, token_limit:0, blocked:true, blocked_by:'requests'};
const budgetTask = {...archivedBatch.tasks[1], error_category:'budget_exceeded', usage:modelUsage};
const otherFailure = {task_id:'c',filename:'third.txt',status:'timed_out',error_category:'timeout',retryable:true};

function taskPage(tasks, total = tasks.length) {
  return {total, tasks:tasks.map(task => ({batch_id:'archived',created_at:archivedBatch.created_at,...task})),
    daily_usage:dailyUsage};
}

function checkCenterRow(p, index, checked = true) {
  const list = p.field('taskCenterList');
  list.dataset.index = String(index);
  list.checked = checked;
  list.dispatchEvent(new Event('change'));
}

function usagePeriod(days) {
  const empty = {requests:0,retries:0,reported_requests:0,unreported_requests:0,
    total_tokens:null,input_tokens:null,output_tokens:null};
  const daily = Array.from({length:days}, (_, i) => ({
    date:new Date(Date.UTC(2026,11,21 - days + i + 1)).toISOString().slice(0,10),
    ...(i === days - 1 ? modelUsage : empty)
  }));
  return {days,start_date:daily[0].date,end_date:daily.at(-1).date,summary:modelUsage,daily,models:[
    {model:'Model <local>&', ...modelUsage,requests:2,unreported_requests:0},
    {...empty,model:null,requests:1,unreported_requests:1}
  ]};
}

test('usage history is opt-in, renders recorded daily and model totals, and exports only the reviewed period', async () => {
  const p = await extractionPage('simple');
  await p.click('taskCenterToggle');
  await p.reply('/tasks', taskPage([]));
  assert.equal(p.requests.length,0);
  await p.click('taskCenterUsageToggle');
  await p.click('taskCenterUsageRefresh');
  assert.equal(p.requests.length,1);
  assert.equal(p.requests[0].searchParams.get('days'),'7');
  assert.ok(p.field('taskCenterCsv').disabled);
  await p.reply('/usage/history',usagePeriod(7));
  assert.match(p.field('taskCenterUsageSummary').textContent,/2026-12-15 – 2026-12-21.*Requests 3.*Tokens 212/);
  const trend = p.field('taskCenterTrend');
  const models = p.field('taskCenterModels');
  assert.match(trend.innerHTML,/Daily trend.*2026-12-15.*<td>—<\/td>.*2026-12-21.*max="212" value="212"/);
  assert.match(models.innerHTML,/Usage by model.*Model &lt;local&gt;&amp;.*Unclassified/);
  assert.doesNotMatch(models.innerHTML,/<local>/);
  p.select('languageSelect','zh');
  assert.match(trend.innerHTML,/每日趋势.*未上报总量/);
  assert.match(models.innerHTML,/模型用量.*未归类/);
  assert.equal(p.requests.length,0);
  p.select('taskCenterDays','30');
  assert.equal(p.requests[0].searchParams.get('days'),'30');
  assert.equal(trend.innerHTML,'');
  assert.ok(p.field('taskCenterJson').disabled);
  await p.reply('/usage/history',usagePeriod(30));
  assert.equal(trend.innerHTML.match(/scope="row"/g).length,30);
  let finish;
  const urls = [];
  p.evaluate('window').downloadResult = url => new Promise(resolve => {urls.push(new URL(url)); finish = resolve;});
  for (const format of ['csv','json']) {
    const id = format === 'csv' ? 'taskCenterCsv' : 'taskCenterJson';
    await p.click(id);
    await p.click(id);
    assert.equal(urls.length,1);
    assert.equal(urls[0].pathname,'/usage/export');
    assert.deepEqual(Object.fromEntries(urls.shift().searchParams),{days:'30',format});
    assert.ok(p.field('taskCenterDays').disabled);
    finish();
    await tick();
    assert.match(p.field('taskCenterUsageStatus').textContent,/已发起用量下载/);
  }
  p.evaluate('window').downloadResult = async () => { throw new Error('offline'); };
  await p.click('taskCenterJson');
  assert.match(p.field('taskCenterUsageStatus').textContent,/导出失败.*offline/);
  assert.ok(!p.field('taskCenterCsv').disabled);
  assert.equal(p.evaluate('currentTaskIds.length'),0);
  p.checkStorage();
});

test('closing the center invalidates usage responses and errors never leave stale exports enabled', async () => {
  const p = await extractionPage();
  await p.click('taskCenterToggle');
  await p.reply('/tasks',taskPage([budgetTask]));
  await p.click('taskCenterUsageToggle');
  await p.click('taskCenterToggle');
  await p.reply('/usage/history',usagePeriod(7));
  assert.equal(p.field('taskCenterTrend').innerHTML,'');
  assert.ok(p.field('taskCenterJson').disabled);
  await p.click('taskCenterToggle');
  await p.reply('/tasks',taskPage([]));
  await p.click('taskCenterUsageToggle');
  await p.reply('/usage/history',new Error('offline'));
  assert.match(p.field('taskCenterUsageStatus').textContent,/Could not load usage.*offline/);
  await p.click('taskCenterUsageRefresh');
  await p.reply('/usage/history',usagePeriod(30));
  assert.match(p.field('taskCenterUsageStatus').textContent,/Invalid usage data/);
  await p.click('taskCenterCsv');
  assert.deepEqual(p.downloads,[]);
  await p.click('taskCenterUsageRefresh');
  await p.reply('/usage/history',{...usagePeriod(7),models:[]});
  assert.match(p.field('taskCenterModels').innerHTML,/No usage recorded/);
});

test('budget warnings are nonblocking, localized, disabled at zero, and superseded by a hard limit', async () => {
  const p = await extractionPage();
  const banner = p.field('taskCenterDaily');
  const warning = {...dailyUsage,request_limit:4,token_limit:250,blocked:false,blocked_by:null,
    warning_percent:75,warnings:['requests','tokens']};
  await p.click('taskCenterToggle');
  await p.reply('/tasks',{...taskPage([budgetTask]),daily_usage:warning});
  assert.match(banner.textContent,/Budget warning.*requests and Tokens.*75%.*requests are allowed/);
  assert.ok(banner.classes.has('warning') && !banner.classes.has('blocked'));
  await p.click('taskCenterSelect');
  assert.ok(!p.field('taskCenterReview').disabled);
  p.select('languageSelect','zh');
  assert.match(banner.textContent,/预算预警.*请求次数、Tokens.*75%.*可继续请求模型/);
  await p.click('taskCenterRefresh');
  await p.reply('/tasks',{...taskPage([budgetTask]),daily_usage:{...warning,warning_percent:0}});
  assert.ok(!banner.classes.has('warning'));
  assert.doesNotMatch(banner.textContent,/预警/);
  await p.click('taskCenterRefresh');
  await p.reply('/tasks',{...taskPage([budgetTask]),daily_usage:{...warning,...dailyUsage}});
  assert.ok(banner.classes.has('blocked') && !banner.classes.has('warning'));
  assert.doesNotMatch(banner.textContent,/预警|可继续/);
  assert.match(banner.textContent,/已达预算上限/);
});

test('task search sends literal query text, keeps filters through pagination, and follows retry neighbors', async () => {
  const p = await extractionPage();
  const old = {...budgetTask,filename:'报价%_&.txt',retry_of:'prior',retried_as:'next',batch_id:null};
  await p.click('taskCenterToggle');
  await p.reply('/tasks',taskPage([old]));
  p.select('taskCenterState','failed');
  await p.reply('/tasks',taskPage([old]));
  p.type('taskCenterSearch','  报价%_&  ');
  const enter = new Event('keydown');
  Object.assign(enter,{key:'Enter',isComposing:true});
  p.field('taskCenterSearch').dispatchEvent(enter);
  assert.equal(p.requests.length,0);
  enter.isComposing = false;
  p.field('taskCenterSearch').dispatchEvent(enter);
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{limit:'20',offset:'0',status:'failed',q:'报价%_&'});
  await p.reply('/tasks',taskPage([old],21));
  await p.click('taskCenterNext');
  assert.equal(p.requests[0].searchParams.get('q'),'报价%_&');
  await p.reply('/tasks',taskPage([old],21));
  const list = p.field('taskCenterList');
  assert.match(list.innerHTML,/Retry of prior.*Retried as next/);
  assert.doesNotMatch(list.innerHTML,/type="checkbox"/);
  p.select('languageSelect','zh');
  assert.match(list.innerHTML,/上次尝试 prior.*重试后的任务 next/);
  list.dataset.related = 'next';
  await p.click('taskCenterList');
  assert.equal(p.field('taskCenterSearch').value,'next');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{limit:'20',offset:'0',q:'next'});
  await p.reply('/tasks',taskPage([{...budgetTask,retry_of:'b',task_id:'next'}]));
  assert.match(list.innerHTML,/上次尝试 b/);
  await p.click('taskCenterReset');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{limit:'20',offset:'0'});
  await p.reply('/tasks',taskPage([]));
  assert.equal(p.field('taskCenterSearch').value,'');
  p.checkStorage();
});

test('task refresh follows global activity, never overlaps and ignores results after closing', async () => {
  const p = await extractionPage();
  await p.click('taskCenterToggle');
  await p.reply('/tasks',{...taskPage([]),has_active:false});
  assert.equal(p.timers.size,0);
  p.type('taskCenterSearch','report');
  await p.click('taskCenterFind');
  await p.reply('/tasks',{...taskPage([]),has_active:true});
  const first = [...p.timers][0];
  assert.match(p.field('taskCenterAuto').textContent,/5 seconds/);
  p.type('taskCenterSearch','draft');
  first();
  first();
  await p.click('taskCenterRefresh');
  assert.equal(p.requests.length,1);
  assert.equal(p.requests[0].searchParams.get('q'),'report');
  await p.reply('/tasks',{...taskPage([otherFailure]),has_active:true});
  assert.equal(p.field('taskCenterSearch').value,'draft');
  first();
  assert.equal(p.requests.length,0);
  p.poll();
  await p.reply('/tasks',{...taskPage([]),has_active:false});
  assert.equal(p.timers.size,0);
  await p.click('taskCenterRefresh');
  await p.reply('/tasks',{...taskPage([]),has_active:true});
  p.poll();
  await p.click('taskCenterToggle');
  await p.reply('/tasks',{...taskPage([budgetTask]),has_active:true});
  assert.equal(p.timers.size,0);
  assert.equal(p.field('taskCenterList').innerHTML,'');
});

test('task refresh pauses while selecting or restoring and retains only still-retryable IDs on manual refresh', async () => {
  const p = await extractionPage();
  const page = {...taskPage([budgetTask,otherFailure]),has_active:true};
  await p.click('taskCenterToggle');
  await p.reply('/tasks',page);
  const oldTimer = [...p.timers][0];
  await p.click('taskCenterSelect');
  assert.equal(p.timers.size,0);
  assert.match(p.field('taskCenterAuto').textContent,/paused.*selection/);
  await p.click('taskCenterRefresh');
  await p.reply('/tasks',{...page,tasks:[page.tasks[0],{...page.tasks[1],retryable:false}]});
  assert.match(p.field('taskCenterReview').textContent,/\(1\)/);
  assert.match(p.field('taskCenterStatus').textContent,/no longer retryable/);
  await p.click('taskCenterClear');
  assert.equal(p.timers.size,1);
  checkCenterRow(p,0);
  await p.click('taskCenterReview');
  oldTimer();
  await p.click('taskCenterRefresh');
  assert.deepEqual(p.requests.map(r => r.path),['/batches/archived']);
  await p.reply('/batches/archived',{...archivedBatch,tasks:[archivedBatch.tasks[0],budgetTask]});
  await p.reply('/task/a/result',{status:'parsed'});
  await p.reply('/task/b/result',budgetTask);
  assert.equal(p.timers.size,0);
  assert.equal(p.field('batchStatusFilter').value,'selected');
  assert.equal(p.requests.length,0);
});

test('task center is on demand in both modes and refreshes pagination, filters and daily budgets', async () => {
  for (const mode of ['simple','pro']) {
    const p = await extractionPage(mode);
    assert.equal(p.requests.length, 0);
    await p.click('taskCenterToggle');
    assert.deepEqual(Object.fromEntries(p.requests[0].searchParams), {limit:'20',offset:'0'});
    const partial = {...modelUsage, total_tokens:null, input_tokens:37, output_tokens:null,
      reported_requests:0, unreported_requests:3};
    await p.reply('/tasks', taskPage([
      {...budgetTask, elapsed_seconds:1.2, batch_usage:{...modelUsage,requests:7,total_tokens:800}},
      {task_id:'q',filename:'<&>.txt',batch_id:null,status:'queued',queue_scope:'process',queue_position:2,usage:partial},
      {...otherFailure,retryable:false},
      {...otherFailure,task_id:'old',filename:'old.txt',batch_id:null,retryable:false}], 21));
    const daily = p.field('taskCenterDaily');
    const rows = p.field('taskCenterList');
    assert.match(daily.textContent, /Server day 2026-12-21.*Requests 3 \/ 3.*Retries 1.*Tokens 212 \/ unlimited/);
    assert.match(daily.textContent, /2\/3 totals reported, 1 not reported.*Only known totals.*request budget reached/);
    assert.ok(daily.classes.has('blocked'));
    assert.match(rows.innerHTML, /Processing time 1\.2 s.*Daily budget.*Task usage.*Tokens 212.*Batch total.*Tokens 800/);
    assert.match(rows.innerHTML, /&lt;&amp;&gt;\.txt.*Queue position 2.*Individual task.*Tokens —.*Reported input 37.*0\/3.*3 not reported/);
    assert.match(rows.innerHTML, /third\.txt.*Usage not reported or unavailable/);
    assert.doesNotMatch(rows.innerHTML, /<&>|data-index="2"/);
    assert.match(rows.innerHTML, /Retry unavailable here/);
    assert.match(rows.innerHTML, /old\.txt.*No current batch \(read-only\).*newer retry result/);
    assert.doesNotMatch(rows.innerHTML, /data-index="3"/);
    p.select('languageSelect','zh');
    assert.match(daily.textContent, /请求 3 \/ 3.*已报输入 110.*已报输出 102.*1 次未上报总量.*预算仅统计已知总量.*请求次数已达预算/);
    assert.match(rows.innerHTML, /检查每日预算配置.*队列第 2 位/);
    assert.match(rows.innerHTML, /old\.txt.*只读.*核对是否已有重试结果/);
    assert.equal(p.requests.length, 0);
    await p.click('taskCenterSelect');
    assert.equal(p.field('taskCenterReview').disabled, false);
    await p.click('taskCenterNext');
    assert.ok(p.field('taskCenterReview').disabled);
    assert.equal(p.requests[0].searchParams.get('offset'), '20');
    await p.reply('/tasks', {...taskPage([otherFailure],21),
      daily_usage:{...dailyUsage,token_limit:200,request_limit:null,blocked_by:'tokens'}});
    assert.equal(p.field('taskCenterPage').textContent, '21–21 / 21');
    assert.ok(p.field('taskCenterNext').disabled);
    assert.match(daily.textContent, /请求 3 \/ 不限.*Token 用量已达预算/);
    p.select('taskCenterState','failed');
    assert.deepEqual(Object.fromEntries(p.requests[0].searchParams), {limit:'20',offset:'0',status:'failed'});
    await p.reply('/tasks', taskPage([budgetTask,otherFailure]));
    p.select('taskCenterCategory','budget_exceeded');
    assert.deepEqual(Object.fromEntries(p.requests[0].searchParams), {
      limit:'20',offset:'0',status:'failed',error_category:'budget_exceeded'});
    await p.reply('/tasks', {...taskPage([budgetTask]),daily_usage:{...dailyUsage,blocked_by:'configuration'}});
    assert.match(daily.textContent, /预算配置无效/);
    p.select('languageSelect','en');
    assert.equal(p.field('taskCenterCategory').value, 'budget_exceeded');
    assert.match(daily.textContent, /Invalid daily model budget configuration/);
    await p.click('taskCenterRefresh');
    await p.click('taskCenterRefresh');
    assert.equal(p.requests.length, 1);
    await p.reply('/tasks', {...taskPage([]),daily_usage:{...dailyUsage,blocked:false,blocked_by:null,
      request_limit:100,requests:0,retries:0,total_tokens:null,reported_requests:0,unreported_requests:0}});
    assert.match(p.field('taskCenterStatus').textContent, /No matching tasks/);
    assert.match(daily.textContent, /Requests 0 \/ 100.*Tokens —.*requests are allowed/);
    assert.ok(!daily.classes.has('blocked'));
    assert.equal(rows.innerHTML, '');
    p.checkStorage();
  }
});

test('task center verifies a single batch and the original sheet before submitting only confirmed task IDs', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, template_name:'original.xlsx', sheet_name:'Rows',
    tasks:[archivedBatch.tasks[0],budgetTask,otherFailure]};
  await p.click('taskCenterToggle');
  await p.reply('/tasks', taskPage([{...budgetTask,template_name:'original.xlsx',sheet_name:'Rows'},otherFailure,
    {...otherFailure,batch_id:'other',task_id:'d'}]));
  assert.ok(p.field('taskCenterSelect').disabled);
  checkCenterRow(p,0);
  checkCenterRow(p,2);
  assert.match(p.field('taskCenterReview').textContent, /\(1\)/);
  await p.click('taskCenterSelect');
  assert.match(p.field('taskCenterReview').textContent, /\(2\)/);
  checkCenterRow(p,1,false);
  await p.click('taskCenterReview');
  await p.click('taskCenterReview');
  assert.deepEqual(p.requests.map(r => r.path), ['/batches/archived']);
  await p.reply('/batches/archived', batch);
  assert.ok(p.field('taskCenterPanel').classes.has('hidden'));
  assert.equal(p.field('taskCenterList').innerHTML, '');
  assert.equal(p.field('batchStatusFilter').value, 'selected');
  assert.ok(p.requests.every(r => r.method === 'GET'));
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {...budgetTask,message:'Daily model request budget reached.'});
  await p.reply('/task/c/result', otherFailure);
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchFailures').textContent, /second\.txt.*Tokens 212.*Daily model request budget/);
  assert.doesNotMatch(p.field('batchFailures').textContent, /first|third/);
  assert.ok(p.field('retryFilteredBtn').disabled && p.field('retryFailedBtn').disabled);
  assert.match(p.field('batchResumeStatus').textContent, /selected in the task center.*Rows.*original\.xlsx/);
  await chooseFile(p, 'resumeTemplateInput', 'original.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Rows']});
  assert.match(p.field('retryFilteredBtn').textContent, /Retry matches only \(1\)/);
  assert.match(p.field('retryFailedBtn').textContent, /Retry all available \(2\)/);
  await p.click('retryFilteredBtn');
  const prompt = p.dialogs.pop();
  assert.match(prompt, /archived.*original\.xlsx.*Rows\nsecond\.txt \(b\)/);
  assert.doesNotMatch(prompt, /third|first/);
  assert.equal(p.requests.length, 0);
  p.evaluate('window').confirm = () => true;
  await p.click('retryFilteredBtn');
  await p.click('retryFilteredBtn');
  await p.click('retryFailedBtn');
  assert.equal(p.requests.length, 1);
  assert.equal(p.requests[0].body.get('task_ids'), 'b');
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  assert.equal(p.requests[0].body.get('template_file').name, 'original.xlsx');
  assert.equal(p.field('batchStatusFilter').value, 'all');
  assert.doesNotMatch(p.field('batchFailures').textContent, /Tokens 212|Daily budget/);
  assert.doesNotMatch(p.session.getItem(resumeKey), /usage|retrySelection|budget_exceeded|total_tokens/);
  await p.reply('/batches/archived/retry', {...batch,tasks:[batch.tasks[0],
    {task_id:'b2',filename:'second.txt',status:'queued'},otherFailure]});
  assert.deepEqual(p.requests.map(r => r.path), ['/task/b2/result']);
  await p.reply('/task/b2/result', {status:'parsed'});
  assert.match(p.field('batchSummary').textContent, /2 succeeded.*1 timed out/);
  assert.equal(p.downloads.length, 0);
});

test('task center multiselect retries in original file order without submitting excluded failures', async () => {
  const p = await extractionPage('simple');
  const finalFailure = {...budgetTask,task_id:'d',filename:'fourth.txt'};
  const batch = {...archivedBatch,tasks:[archivedBatch.tasks[0],budgetTask,otherFailure,finalFailure]};
  await p.click('taskCenterToggle');
  await p.reply('/tasks', taskPage([finalFailure,budgetTask]));
  p.select('taskCenterCategory','budget_exceeded');
  await p.reply('/tasks', taskPage([finalFailure,budgetTask]));
  await p.click('taskCenterSelect');
  await p.click('taskCenterReview');
  await p.reply('/batches/archived', batch);
  for (const task of batch.tasks) await p.reply('/task/' + task.task_id + '/result', task);
  p.select('languageSelect','zh');
  assert.match(p.field('retryFilteredBtn').textContent, /仅重试筛选项（2）/);
  assert.match(p.field('retryFailedBtn').textContent, /重试全部可重试项（3）/);
  await p.click('retryFailedBtn');
  assert.match(p.dialogs.pop(), /重试全部[\s\S]*third\.txt/);
  assert.equal(p.requests.length, 0);
  p.evaluate('window').confirm = () => true;
  await p.click('retryFilteredBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'b,d');
  await p.reply('/batches/archived/retry', {...batch,tasks:batch.tasks.map(task =>
    ['b','d'].includes(task.task_id) ? {task_id:task.task_id + '2', filename:task.filename,status:'queued'} : task)});
  assert.deepEqual(p.requests.map(r => r.path), ['/task/b2/result','/task/d2/result']);
  await p.reply('/task/b2/result', {status:'parsed'});
  await p.reply('/task/d2/result', {status:'parsed'});
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchSummary').textContent, /成功 3 个.*超时 1 个/);
});

test('current results limit retries to the displayed status, category and search, restoring a rejected scope', async () => {
  const p = await extractionPage();
  const similar = {...budgetTask,task_id:'d',filename:'fourth.txt'};
  const batch = {...archivedBatch,usage:{...modelUsage,total_tokens:837},
    tasks:[archivedBatch.tasks[0],budgetTask,otherFailure,similar]};
  await openArchivedBatch(p,batch);
  assert.match(p.field('batchHistoryStatus').textContent, /Batch total including previous attempts.*Tokens 837/);
  for (const task of batch.tasks) await p.reply('/task/' + task.task_id + '/result', task);
  assert.ok(!p.field('retryFilteredBtn').classes.has('hidden') && p.field('retryFilteredBtn').disabled);
  p.select('batchStatusFilter','error');
  assert.doesNotMatch(p.field('batchFailures').textContent, /third\.txt/);
  p.select('batchStatusFilter','category:budget_exceeded');
  assert.match(p.field('retryFilteredBtn').textContent, /\(2\)/);
  p.type('batchFileSearch','fourth');
  assert.match(p.field('retryFilteredBtn').textContent, /\(1\)/);
  p.evaluate('window').confirm = () => true;
  await p.click('retryFilteredBtn');
  assert.equal(p.requests[0].body.get('task_ids'),'d');
  await p.reply('/batches/archived/retry', new Error('offline'));
  assert.equal(p.field('batchStatusFilter').value,'category:budget_exceeded');
  assert.equal(p.field('batchFileSearch').value,'fourth');
  assert.match(p.field('batchFailures').textContent, /fourth\.txt.*Tokens 212/);
  p.type('batchFileSearch','');
  p.select('batchStatusFilter','timed_out');
  await p.click('retryFilteredBtn');
  assert.equal(p.requests[0].body.get('task_ids'),'c');
  await p.reply('/batches/archived/retry', {...batch,tasks:[batch.tasks[0],budgetTask,
    {task_id:'c2',filename:'third.txt',status:'queued'},similar]});
  await p.reply('/task/c2/result', {status:'completed'});
  assert.ok(p.field('retryFilteredBtn').disabled);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'),'b,d');
});

test('task center rejects changed tasks and cannot replace an active run or revive a closed request', async () => {
  const p = await extractionPage();
  await p.click('taskCenterToggle');
  await p.click('taskCenterToggle');
  await p.click('taskCenterToggle');
  await p.reply('/tasks', taskPage([otherFailure]));
  assert.equal(p.field('taskCenterList').innerHTML, '');
  await p.reply('/tasks', taskPage([budgetTask]));
  await p.click('taskCenterSelect');
  await p.click('taskCenterReview');
  await p.reply('/batches/archived', {...archivedBatch,tasks:[archivedBatch.tasks[0],{...budgetTask,task_id:'new'}]});
  assert.match(p.field('taskCenterStatus').textContent, /changed.*Refresh/);
  assert.equal(p.evaluate('activeRun'), null);
  assert.equal(p.requests.length, 0);
  await p.start('active');
  assert.equal(p.field('taskCenterList').innerHTML, '');
  await p.click('taskCenterRefresh');
  await p.reply('/tasks', taskPage([budgetTask]));
  await p.click('taskCenterSelect');
  await p.click('pauseResumeBtn');
  await p.click('taskCenterReview');
  assert.match(p.field('taskCenterStatus').textContent, /stop tracking first/);
  assert.equal(p.evaluate('activeRun.jobs[0].task_id'), 'active');
  assert.equal(p.requests.length, 0);
});

test('a task center restore already in flight cannot replace a new extraction', async () => {
  const p = await extractionPage();
  await p.click('taskCenterToggle');
  await p.reply('/tasks', taskPage([budgetTask]));
  await p.click('taskCenterSelect');
  await p.click('taskCenterReview');
  await p.click('startBtn');
  await p.reply('/batches/archived', {...archivedBatch,tasks:[archivedBatch.tasks[0],budgetTask]});
  assert.deepEqual(p.requests.map(r => r.path), ['/upload']);
  await p.reply('/upload',{task_id:'live'});
  await p.reply('/llm/parse',{status:'queued'});
  assert.equal(p.evaluate('activeRun.jobs[0].task_id'), 'live');
  assert.ok(p.field('taskCenterReview').disabled);
  assert.equal(p.field('taskCenterList').innerHTML,'');
});

test('live task usage is displayed in both modes, cleared when absent and excluded from document data', async () => {
  for (const mode of ['simple','pro']) {
    const p = await extractionPage(mode);
    const label = p.field(mode === 'simple' ? 'simpleProgressUsage' : 'progressUsage');
    await p.start('live');
    p.poll();
    await p.reply('/task/live/result', {status:'processing',usage:modelUsage});
    assert.match(label.textContent, /Requests 3.*Retries 1.*Tokens 212/);
    p.poll();
    await p.reply('/task/live/result', {status:'processing'});
    assert.equal(label.textContent,'');
    const payload = {status:'parsed',fields:{usage:'as written',daily_usage:'source label'},
      rows:[{batch_usage:'retain'}]};
    p.poll();
    await p.reply('/task/live/result', {...payload,usage:modelUsage,batch_usage:modelUsage,daily_usage:dailyUsage});
    assert.deepEqual(JSON.parse(p.evaluate('JSON.stringify(currentResults[0].result)')),payload);
    p.select('languageSelect','zh');
    assert.match(label.textContent,/请求 3.*已报输入 110/);
    assert.match(p.field('traceElapsed').textContent,/Tokens 212/);
    await p.start('new');
    assert.equal(label.textContent,'');
    p.poll();
    await p.reply('/task/new/result',{status:'error',error_category:'budget_exceeded',
      details:{error:'Daily model token budget reached.'}});
    assert.match(p.dialogs.pop(),/每日预算限制.*Token 用量已达预算上限.*检查每日预算配置/);
  }
});

test('connection test reports budget configuration errors in both languages', async () => {
  const p = await openPage('http://localhost/', {config:null});
  p.evaluate('window').apiFetch = async () => ({ok:true,json:async () => ({
    ok:false,error:'Invalid daily model budget configuration.',error_category:'budget_exceeded'
  })});
  await p.click('llmGatewayLocalBtn');
  await p.click('llmGatewayTestBtn');
  assert.match(p.field('llmGatewayStatus').textContent,/Invalid daily model budget configuration/);
  p.select('llmGatewayLanguageSelect','zh');
  assert.match(p.field('llmGatewayStatus').textContent,/每日模型预算配置无效/);
});

async function openArchivedBatch(page, batch = archivedBatch) {
  assert.equal(page.session.getItem(resumeKey), null);
  await page.click('batchHistoryToggle');
  assert.equal(page.requests[0].searchParams.get('offset'), '0');
  await page.reply('/batches', {total:1,batches:[batch]});
  assert.match(page.field('batchHistorySelect').innerHTML, /first&amp;co.txt/);
  await page.click('batchHistoryRestore');
  await page.reply('/batches/archived', batch);
}

async function chooseFile(p, input, name) {
  const form = new FormData();
  form.append('file', new Blob([name]), name);
  p.field(input).files = [form.get('file')];
  p.field(input).dispatchEvent(new Event('change'));
  await tick();
}

const sourceSheetFixture = [
  {name:'Hidden', state:'hidden'}, {name:' <Private & "data"> ', state:'veryHidden'}, {name:'Open', state:'visible'}
];

async function pickSourceSheet(p, index, choice) {
  const list = p.field('sourceFileListPro');
  list.closest = selector => selector === '[data-load-sheets]' ? {dataset:{loadSheets:index}} : null;
  await p.click('sourceFileListPro');
  assert.equal(p.field('startBtn').disabled, true);
  assert.deepEqual([...p.requests[0].body.keys()], ['file']);
  await p.reply('/source/sheets', {sheet_info:sourceSheetFixture});
  assert.match(list.innerHTML, /very hidden/);
  assert.match(list.innerHTML, /极隐藏/);
  assert.doesNotMatch(list.innerHTML, /<Private/);
  list.dataset.sourceSheet = String(index);
  p.select('sourceFileListPro', String(choice));
}

test('source and template worksheets are independent and only the explicit source goes to parsing', async () => {
  const p = await extractionPage();
  p.evaluate('state.pro.sourceFiles = []');
  await chooseFile(p, 'sourceInputPro', 'sheet.xlsx');
  assert.match(p.field('sourceFileListPro').innerHTML, /Visible worksheets only by default/);
  assert.equal(p.requests.length, 0);
  await pickSourceSheet(p, 0, 1);
  await chooseFile(p, 'styleInputPro', 'guide.xlsx');
  await p.reply('/autofill/sheets', {sheets:sourceSheetFixture.map(s => s.name),
    sheet_info:sourceSheetFixture, sheet_name:'Open'});
  assert.equal(p.field('parseSheetPro').value, '2');
  assert.match(p.field('parseSheetStatusPro').textContent, /skipped by default/);
  p.select('languageSelect', 'zh');
  assert.match(p.field('parseSheetStatusPro').textContent, /跳过隐藏和极隐藏/);
  await p.click('startBtn');
  p.select('sourceFileListPro', '0');
  await p.reply('/upload', {task_id:'a'});
  assert.equal(p.requests[0].body.get('source_sheet_name'), sourceSheetFixture[1].name);
  assert.equal(p.requests[0].body.get('sheet_name'), 'Open');
  await p.reply('/llm/parse', {status:'queued'});
});

test('mixed source choices track file identity and batch retry sends only the failed worksheet', async () => {
  const p = await extractionPage();
  await chooseFile(p, 'sourceInputPro', 'sheet.xlsx');
  await chooseFile(p, 'sourceInputPro', 'other.xlsx');
  await pickSourceSheet(p, 1, 0);
  p.evaluate('removeSourceFile("pro", proRefs, 0)');
  await p.click('startBtn');
  assert.deepEqual(JSON.parse(p.requests[0].body.get('source_sheets')), ['Hidden','']);
  await p.reply('/llm/parse/batch', {tasks:[{task_id:'a'},{task_id:'b'}]});
  p.poll();
  await p.reply('/task/a/result', {status:'error'});
  await p.reply('/task/b/result', {status:'parsed',reading_notices:[{code:'excel_hidden',hidden:1,very_hidden:2}]});
  assert.match(p.field('readingNotice').textContent, /other.xlsx.*very hidden sheets \(2\)/s);
  await p.click('retryFailedBtn');
  assert.deepEqual(JSON.parse(p.requests[0].body.get('source_sheets')), ['Hidden']);
  assert.equal(p.requests[0].body.get('files').name, 'sheet.xlsx');
  assert.equal(p.field('readingNotice').textContent, '');
});

test('stale sheet responses do not affect replacements and missing choices never start a parse', async () => {
  const p = await extractionPage();
  await chooseFile(p, 'sourceInputPro', 'old.xlsx');
  p.evaluate('void loadSourceSheets("pro", proRefs, 1); removeSourceFile("pro", proRefs, 1)');
  await chooseFile(p, 'sourceInputPro', 'new.xlsx');
  await p.reply('/source/sheets', {sheet_info:sourceSheetFixture});
  assert.doesNotMatch(p.field('sourceFileListPro').innerHTML, /very hidden/);
  p.evaluate('void loadSourceSheets("pro", proRefs, 1)');
  await p.reply('/source/sheets', {sheet_info:[sourceSheetFixture[0]]});
  assert.ok(p.field('startBtn').disabled);
  p.field('sourceFileListPro').dataset.sourceSheet = '1';
  p.select('sourceFileListPro', '0');
  assert.ok(!p.field('startBtn').disabled);
});

test('PDF column order, uncertain columns, rotation and bilingual table notices switch languages with page numbers', async () => {
  const p = await extractionPage('simple');
  await p.start('layout');
  p.poll();
  const codes = ['pdf_columns', 'pdf_columns_uncertain', 'pdf_rotation', 'pdf_dense_table'];
  await p.reply('/task/layout/result', {status:'parsed',mode:'rows',columns:['城市'],rows:[{城市:'北京'}],
    reading_notices:codes.map((code,i) => ({code,total:4,count:1,pages:[i+1]}))});
  const box = p.field('readingNotice');
  const en = box.textContent;
  for (const [i, text] of ['Two text columns', 'Possible two-column layout', 'Rotated page or text',
    'Possible dense table with Chinese and English'].entries()) assert.ok(en.includes('Pages '+(i+1)+' (1/4) '+text));
  p.select('languageSelect','zh');
  for (const [i, text] of ['识别到双栏正文，已按先左栏、后右栏', '疑似双栏排版，分栏边界不明确',
    '检测到旋转页面或文字', '疑似中英文混排的密集表格'].entries())
    assert.ok(box.textContent.includes('第 '+(i+1)+' 页（1/4 页）'+text));
  p.select('languageSelect','en');
  assert.equal(box.textContent,en);
  assert.deepEqual([...p.evaluate('currentResults[0].result.columns')],['城市']);
});

test('PDF headings, captions, merged labels and ambiguous grids keep page ranges through language changes', async () => {
  const p = await extractionPage('simple');
  await p.start('headings');
  p.poll();
  const messages = [
    ['pdf_spanning_title','Spanning headings','已保留跨栏大标题'],
    ['pdf_figure_caption','Possible figure captions','已保留疑似图注'],
    ['pdf_table_caption','Possible table captions or notes','已保留疑似表题或表注'],
    ['pdf_multilevel_header','Multi-level headers were combined','已按层级组合多级表头'],
    ['pdf_header_uncertain','The merged header boundaries','多级表头的合并范围或列名不明确'],
    ['pdf_header_changed','Header levels, groups or column names changed','表头层级、分组范围或列名与上一页不同'],
    ['pdf_header_inherited','Multi-level headers were carried forward','已沿用多级表头'],
    ['pdf_rowspan','Group labels were carried down','已在纵向合并范围内沿用分组文字'],
    ['pdf_rowspan_uncertain','Some vertically merged values','纵向合并值不宜自动填入明细']
  ];
  const rows = [{'销售 / Tax':2}];
  await p.reply('/task/headings/result',{status:'parsed',mode:'rows',columns:Object.keys(rows[0]),rows,
    reading_notices:messages.map(([code],i)=>({code,total:12,count:2,pages:[i+1,12]}))});
  const notice = p.field('readingNotice'), en = notice.textContent;
  p.select('languageSelect','zh');
  messages.forEach(([,english,chinese],i)=>{
    assert.ok(en.includes('Pages '+(i+1)+', 12 (2/12) '+english));
    assert.ok(notice.textContent.includes('第 '+(i+1)+', 12 页（2/12 页）'+chinese));
  });
  p.select('languageSelect','en');
  assert.equal(notice.textContent,en);
  assert.equal(p.evaluate('JSON.stringify(currentResults[0].result.rows)'),JSON.stringify(rows));
});

test('reading notices are bilingual, per-file and outside business rows and markup', async () => {
  const p = await extractionPage('simple');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', {status:'parsed',mode:'rows',columns:['ID'],rows:[{ID:0}],reading_notices:[
    {code:'word_comments'}, {code:'word_revisions'}, {code:'word_depth'}, {code:'word_notes'}, {code:'word_repeated_header'},
    {code:'excel_hidden',hidden:2,very_hidden:1}, {code:'excel_uncached',sheet:'<b>X</b>',count:1,cells:['B3']},
    {code:'pdf_ocr',count:2,total:6,pages:[2,4]}, {code:'pdf_empty',count:1,total:6,pages:[5]},
    {code:'pdf_unreadable',count:1,total:6,pages:[6]}, {code:'pdf_limit',first:5,total:6},
    {code:'pdf_table_width',count:1,total:6,pages:[2]}, {code:'pdf_table_uncertain',count:1,total:6,pages:[3]},
    {code:'pdf_split_row',count:1,total:6,pages:[4]}, {code:'pdf_borderless',count:2,total:6,pages:[1,3]},
    {code:'layout_limit'}, {code:'not-a-diagnostic',message:'do not show'}
  ]});
  const box = p.field('readingNotice');
  const english = box.textContent;
  for (const label of ['Word comments','Inserted text','8 levels','very hidden sheets (1)','B3','<b>X</b>',
    'Pages 2, 4 (2/6)','OCR','blank pages','Could not read','text limit','first 32']) assert.ok(english.includes(label),label);
  assert.doesNotMatch(english, /do not show/);
  assert.match(english, /Word footnotes or endnotes detected/);
  assert.match(english, /Matching repeated Word header rows were skipped/);
  assert.match(english, /Pages 2 \(1\/6\) The column count differs from the previous page\. Tables were kept separate/);
  assert.match(english, /Pages 3 \(1\/6\) Table continuity across pages is unclear\. Tables were kept separate/);
  assert.match(english, /Pages 4 \(1\/6\) A row may span two pages\. The fragments were kept separate/);
  assert.match(english, /Pages 1, 3 \(2\/6\) Possible borderless table\. The text was retained/);
  assert.equal(box.innerHTML, undefined);
  p.select('languageSelect', 'zh');
  assert.match(box.textContent, /第 2 页（1\/6 页）表格列数与上一页不同，已按独立表格保留/);
  assert.match(box.textContent, /Word 脚注或尾注/);
  assert.match(box.textContent, /已跳过 Word 表格中标记明确且内容一致的重复表头/);
  assert.match(box.textContent, /第 3 页（1\/6 页）无法确认表格是否接续上一页，已按独立表格保留/);
  assert.match(box.textContent, /第 4 页（1\/6 页）疑似跨页断行，已分段保留。请对照上一页末行与本页首行核对/);
  assert.match(box.textContent, /第 1, 3 页（2\/6 页）疑似无边框表格，已保留原文/);
  for (const label of ['批注','插入内容','8 层','极隐藏','缓存值','第 2, 4 页','疑似扫描','空白页','读取异常','首次提取','前 32 条'])
    assert.ok(box.textContent.includes(label), label);
  assert.match(p.evaluate('ui.text("The Excel workbook has no visible worksheets. Select a worksheet explicitly.")'), /手动选择/);
  p.select('languageSelect', 'en');
  assert.equal(box.textContent, english);
  assert.deepEqual([...p.evaluate('currentResults[0].result.columns')], ['ID']);
});

test('the upload worksheet is frozen for parsing, preview and download in simple mode', async () => {
  const p = await extractionPage('simple');
  const sheets = ['Cover', " Order's & <Rows> "];
  await chooseFile(p, 'styleInputSimple', 'guide.xlsx');
  assert.ok(p.field('startBtn').disabled);
  assert.deepEqual([...p.requests[0].body.keys()], ['template_file']);
  await p.reply('/autofill/sheets', {sheets});
  assert.match(p.field('parseSheetSimple').innerHTML, /&amp; &lt;Rows&gt;/);
  assert.ok(!p.field('startBtn').disabled);
  p.select('parseSheetSimple', '1');
  await p.click('startBtn');
  p.select('parseSheetSimple', '0');
  await p.reply('/upload', {task_id:'t'});
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[1]);
  await p.reply('/llm/parse', {status:'processing'});
  p.poll();
  await p.reply('/task/t/result', {status:'parsed'});
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[1]);
  await p.reply('/autofill/preview', {...mappingFixture, sheets, sheet_name:sheets[1]});
  await p.click('mappingDownload');
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[1]);
  await p.reply('/autofill', {download_url:'/download/result.xlsx'});
  assert.deepEqual(p.downloads, ['/download/result.xlsx']);
});

test('worksheet lookup in Pro ignores stale requests, allows reload and clears on a Word template', async () => {
  const p = await extractionPage();
  await chooseFile(p, 'styleInputPro', 'old.xlsx');
  await chooseFile(p, 'styleInputPro', 'new.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Stale']});
  assert.equal(p.field('parseSheetPro').innerHTML, '');
  await p.reply('/autofill/sheets', new Error('broken'));
  assert.match(p.field('parseSheetStatusPro').textContent, /Could not read worksheets/);
  assert.ok(p.field('startBtn').disabled);
  assert.ok(!p.field('parseSheetRetryPro').classes.has('hidden'));
  await p.click('simpleModeBtn');
  assert.ok(!p.field('startBtn').disabled);
  await p.click('proModeBtn');
  assert.ok(p.field('startBtn').disabled);
  await p.click('parseSheetRetryPro');
  assert.equal(p.requests[0].body.get('template_file').name, 'new.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Current']});
  assert.match(p.field('parseSheetPro').innerHTML, /Current/);
  assert.ok(!p.field('startBtn').disabled);
  await chooseFile(p, 'styleInputPro', 'form.docx');
  assert.ok(p.field('parseSheetRowPro').classes.has('hidden'));
  await p.click('startBtn');
  await p.reply('/upload', {task_id:'t'});
  assert.equal(p.requests[0].body.get('sheet_name'), null);
  await p.reply('/llm/parse', {status:'processing'});
});

test('an interrupted batch stops polling and retries only that file with the original worksheet', async () => {
  const p = await extractionPage();
  p.evaluate('state.pro.sourceFiles = [{name:"a.txt"}, {name:"b.txt"}]');
  await chooseFile(p, 'styleInputPro', 'guide.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Cover', 'Rows']});
  p.select('parseSheetPro', '1');
  await p.click('startBtn');
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  const batch = {...archivedBatch, mode:'pro', template_name:'guide.xlsx', sheet_name:'Rows'};
  await p.reply('/llm/parse/batch', batch);
  assert.equal(JSON.parse(p.session.getItem(resumeKey)).sheetName, 'Rows');
  p.poll();
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'interrupted'});
  assert.equal(p.timers.size, 0);
  assert.match(p.field('batchSummary').textContent, /1 succeeded.*0 failed.*1 interrupted.*0 pending/);
  p.select('batchStatusFilter', 'interrupted');
  assert.match(p.field('batchFailures').textContent, /b\.txt.*Interrupted.*Retry/);
  assert.doesNotMatch(p.field('batchFailures').textContent, /a\.txt/);
  p.select('languageSelect', 'zh');
  assert.match(p.field('batchFailures').textContent, /已中断.*重试/);
  assert.match(p.field('batchSummary').textContent, /失败 0 个，中断 1 个/);
  p.select('parseSheetPro', '0');
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'b');
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  assert.equal(p.requests[0].body.get('template_file').name, 'guide.xlsx');
  await p.reply('/batches/archived/retry', {...batch, tasks:[batch.tasks[0],
    {...batch.tasks[1], task_id:'b2', status:'processing'}]});
  p.poll();
  await p.reply('/task/b2/result', {status:'parsed'});
  assert.deepEqual(p.rendered, ['a,b2']);
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  await p.reply('/autofill/preview', {...mappingFixture,sheets:['Cover','Rows'],sheet_name:'Rows'});
});

test('reopening interrupted history requires the original worksheet and never resubmits on restore', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, template_name:'guide.xlsx', sheet_name:'Rows',
    tasks:[archivedBatch.tasks[0], {...archivedBatch.tasks[1], status:'interrupted'}]};
  await openArchivedBatch(p, batch);
  assert.match(p.field('batchHistorySelect').innerHTML, /0 pending.*1 interrupted/);
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'interrupted'});
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchResumeStatus').textContent, /Original worksheet: Rows/);
  assert.ok(p.field('retryFailedBtn').disabled);
  await chooseFile(p, 'resumeTemplateInput', 'guide.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Cover']});
  assert.match(p.dialogs.pop(), /original worksheet.*Rows/);
  assert.ok(p.field('retryFailedBtn').disabled);
  await chooseFile(p, 'resumeTemplateInput', 'guide.xlsx');
  await p.reply('/autofill/sheets', {sheets:['Rows']});
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'b');
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  await p.reply('/batches/archived/retry', {...batch,tasks:[batch.tasks[0],
    {...batch.tasks[1],task_id:'b2',status:'processing'}]});
  await p.reply('/task/b2/result', {status:'completed'});
  assert.equal(p.requests[0].body.get('sheet_name'), 'Rows');
  await p.reply('/autofill/preview', {...mappingFixture,sheets:['Rows'],sheet_name:'Rows'});
  assert.deepEqual(p.rendered, ['a,b2']);
});

test('removing a history entry needs confirmation, protects active batches and keeps results visible', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, can_remove:true};
  await openArchivedBatch(p, batch);
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'error'});
  await p.click('batchHistoryToggle');
  const running = {...archivedBatch, batch_id:'running', can_remove:false};
  await p.reply('/batches', {total:2, batches:[running,batch]});
  assert.ok(p.field('batchHistoryRemove').disabled);
  p.select('batchHistorySelect', '1');
  await p.click('batchHistoryRemove');
  assert.match(p.dialogs.pop(), /archived.*Files and task results are kept/);
  assert.equal(p.requests.length, 0);
  p.evaluate('window').confirm = () => true;
  await p.click('batchHistoryRemove');
  assert.equal(p.requests[0].method, 'DELETE');
  await p.reply('/batches/archived', {removed:true});
  await p.reply('/batches', {total:1,batches:[running]});
  assert.equal(p.session.getItem(resumeKey), null);
  assert.ok(p.field('retryFailedBtn').disabled);
  assert.equal(p.evaluate('activeRun.jobs[0].result.status'), 'parsed');
  assert.doesNotMatch(p.field('batchHistoryStatus').textContent, /archived/);
});

function cleanupFixture(files = [{name:'old<&>.xlsx', kind:'history', bytes:2048}]) {
  const bytes = files.reduce((sum, item) => sum + item.bytes, 0);
  return {token:'single-use', candidates:files, count:files.length, bytes, protected:1, retention_days:30, temporary_hours:24,
    retention_fallbacks:[], recent_cleanups:[],
    usage:{uploads:{count:1,bytes:1024}, history:{count:files.length,bytes},
           temporary:{count:1,bytes:512}, other:{count:0,bytes:0}, database:{count:2,bytes:1024}}};
}

async function showCleanup(p, fixture = cleanupFixture()) {
  await p.click('refreshHistoryBtn');
  assert.ok(p.field('storageConfirmBtn').disabled);
  await p.reply('/test_file', {files:[]});
  await p.reply('/storage/preview', fixture);
}

function databaseFixture(health = {}) {
  const plan = cleanupFixture();
  plan.usage.database = {count:2,bytes:65536};
  plan.database_health = {supported:true,can_vacuum:true,reason:null,
    page_size:4096,page_count:16,freelist_count:4,reclaimable_bytes:16384,...health};
  return plan;
}

function vacuumAudit(skipped, failed, bytes = 0) {
  return {created_at:'2026-01-02T10:00:00Z',action:'vacuum',deleted:0,skipped,failed,bytes};
}

test('database maintenance needs a reviewed preview and a separate confirmation, then replaces the file cleanup preview', async () => {
  const p = await extractionPage();
  const focus = focusTracker(p,'storageReviewVacuumBtn','storageVacuumBtn');
  await showCleanup(p,databaseFixture());
  assert.equal(p.field('storagePageCount').textContent,'16');
  assert.equal(p.field('storagePageSize').textContent,'4.0 KB');
  assert.equal(p.field('storageFreePages').textContent,'4');
  assert.equal(p.field('storageReclaimable').textContent,'16.0 KB');
  assert.match(p.field('storageDatabaseStatus').textContent,/Actual savings may differ/);
  assert.ok(!p.field('storageReviewVacuumBtn').disabled && p.field('storageVacuumBtn').disabled);
  await p.click('storageVacuumBtn');
  assert.equal(p.dialogs.length,0);
  await p.click('storageReviewVacuumBtn');
  assert.ok(!p.field('storageVacuumReview').classes.has('hidden'));
  assert.equal(p.requests.length,0);
  await p.click('storageVacuumCancelBtn');
  assert.ok(p.field('storageVacuumBtn').disabled);
  assert.equal(focus(),'storageReviewVacuumBtn');
  await p.click('storageReviewVacuumBtn');
  assert.equal(focus(),'storageVacuumBtn');
  inputEvent(p,p.field('storageVacuumBtn'),'keydown',{key:'Escape'},p.field('storageVacuumReview'));
  assert.equal(focus(),'storageReviewVacuumBtn');
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  assert.match(p.dialogs.pop(), /Compact the SQLite database.*16\.0 KB.*backup/);
  assert.equal(p.requests.length,0);
  assert.ok(p.field('storageVacuumReview').classes.has('hidden'));
  p.select('languageSelect','zh');
  assert.match(p.field('storageDatabaseStatus').textContent,/按空闲页估算/);
  p.evaluate('window').confirm = message => { p.dialogs.push(message); return true; };
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  assert.match(p.dialogs.pop(),/压缩 SQLite 数据库.*16\.0 KB.*备份/);
  assert.ok(p.field('refreshHistoryBtn').disabled && p.field('storageConfirmBtn').disabled);
  await p.click('storageVacuumBtn');
  await p.click('storageConfirmBtn');
  await p.click('refreshHistoryBtn');
  assert.deepEqual(p.requests.map(r => [r.path,r.method,r.body]), [['/storage/vacuum','POST',undefined]]);
  await p.reply('/storage/vacuum',{...databaseFixture({page_count:13,freelist_count:0,reclaimable_bytes:0}),
    token:'replacement',vacuum:{before_bytes:65536,after_bytes:53248,reclaimed_bytes:12288},
    recent_cleanups:[vacuumAudit(0,0,12288)]});
  assert.equal(p.requests.length,0);
  assert.equal(p.field('storageFreePages').textContent,'0');
  assert.equal(p.field('storagePageCount').textContent,'13');
  assert.match(p.field('storageDatabaseStatus').textContent,/没有空闲页.*可能不会释放/);
  assert.match(p.field('storageVacuumResult').textContent,/压缩前 64\.0 KB.*压缩后 52\.0 KB.*实际回收 12\.0 KB/);
  assert.match(p.field('storageAudit').textContent,/数据库压缩.*已完成.*12\.0 KB/);
  p.select('languageSelect','en');
  assert.match(p.field('storageVacuumResult').textContent,/Database compacted.*Reclaimed 12\.0 KB/);
  assert.match(p.field('storageAudit').textContent,/Database compaction.*12\.0 KB reclaimed/);
  assert.doesNotMatch(p.field('storageAudit').textContent,/deleted/);
  assert.ok(!p.field('storageReviewVacuumBtn').disabled);
  await p.click('storageConfirmBtn');
  assert.equal(p.requests[0].path,'/storage/cleanup');
  assert.deepEqual(JSON.parse(p.requests[0].body),{token:'replacement'});
  p.checkStorage();
});

test('database actions stay separate from file cleanup on missing, inconsistent, unsupported or busy health data', async () => {
  const p = await extractionPage();
  p.evaluate('window').confirm = () => true;
  for (const [preview,notice] of [
    [cleanupFixture(),/status unavailable/],
    [databaseFixture({freelist_count:33}),/status unavailable/],
    [databaseFixture({reclaimable_bytes:1}),/status unavailable/],
    [databaseFixture({reason:'unavailable',page_size:null,can_vacuum:false}),/status unavailable/],
    [databaseFixture({reason:'unsupported',supported:false,can_vacuum:false}),/Only a local SQLite/],
    [databaseFixture({reason:'active',can_vacuum:false}),/running, queued/],
    [databaseFixture({reason:'busy',can_vacuum:false}),/maintenance is busy/]
  ]) {
    await showCleanup(p,preview);
    assert.match(p.field('storageDatabaseStatus').textContent,notice);
    assert.ok(p.field('storageReviewVacuumBtn').disabled && !p.field('storageConfirmBtn').disabled);
    await p.click('storageReviewVacuumBtn');
    await p.click('storageVacuumBtn');
    assert.equal(p.requests.length,0);
  }
  await showCleanup(p,databaseFixture());
  await p.click('storageReviewVacuumBtn');
  await showCleanup(p,databaseFixture());
  await p.click('storageVacuumBtn');
  assert.equal(p.requests.length,0);
  await p.click('storageReviewVacuumBtn');
  await p.start('active');
  await p.click('storageVacuumBtn');
  assert.equal(p.requests.length,0);
  assert.match(p.field('storageDatabaseStatus').textContent,/running, queued/);
});

test('database maintenance can run without cleanup candidates and cannot claim inconsistent savings', async () => {
  const p = await extractionPage();
  const empty = {...cleanupFixture([]),database_health:databaseFixture().database_health};
  p.evaluate('window').confirm = () => true;
  await showCleanup(p,empty);
  assert.ok(p.field('storageConfirmBtn').disabled);
  assert.ok(!p.field('storageReviewVacuumBtn').disabled);
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  await p.reply('/storage/vacuum',{...empty,vacuum:{before_bytes:65536,after_bytes:65536,reclaimed_bytes:16384}});
  await p.reply('/storage/preview',empty);
  assert.match(p.field('storageVacuumResult').textContent,/Incomplete maintenance result/);
  assert.doesNotMatch(p.field('storageVacuumResult').textContent,/Database compacted/);
  assert.ok(p.field('storageVacuumBtn').disabled);
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  await p.reply('/storage/vacuum',{...empty,vacuum:{before_bytes:65536,after_bytes:65536,reclaimed_bytes:0}});
  assert.match(p.field('storageVacuumResult').textContent,/Reclaimed 0 B/);
  assert.equal(p.requests.length,0);
});

test('database maintenance refreshes server-side blocks and distinguishes blocked and failed audits', async () => {
  const p = await extractionPage();
  p.evaluate('window').confirm = () => true;
  await showCleanup(p,databaseFixture());
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  await p.reply('/storage/vacuum',new Error('Stop or finish all parsing tasks before compacting the database.'));
  assert.ok(p.field('storageReviewVacuumBtn').disabled);
  await p.reply('/storage/preview',{...databaseFixture({can_vacuum:false,reason:'active'}),
    recent_cleanups:[vacuumAudit(1,0),vacuumAudit(0,1)]});
  assert.match(p.field('storageVacuumResult').textContent,/Stop or finish all parsing tasks/);
  assert.match(p.field('storageAudit').textContent,/Database compaction.*Blocked\n.*Database compaction.*Failed/);
  p.select('languageSelect','zh');
  assert.match(p.field('storageAudit').textContent,/已阻止\n.*失败/);
  assert.match(p.field('storageVacuumResult').textContent,/取消所有解析任务/);
  assert.ok(p.field('storageReviewVacuumBtn').disabled);
  await showCleanup(p,databaseFixture());
  await p.click('storageReviewVacuumBtn');
  await p.click('storageVacuumBtn');
  await p.reply('/storage/vacuum',new Error('Could not compact the database. Try again later.'));
  await p.reply('/storage/preview',new Error('offline'));
  assert.match(p.field('storageVacuumResult').textContent,/压缩失败.*稍后重试/);
  assert.ok(p.field('storageConfirmBtn').disabled && p.field('storageReviewVacuumBtn').disabled);
  assert.equal(p.field('storageFreePages').textContent,'—');
});

test('storage cleanup confirms the visible snapshot, submits only its token and refreshes counts', async () => {
  const p = await extractionPage();
  await showCleanup(p);
  assert.match(p.field('storageUsage').textContent, /Total 4.5 KB[\s\S]*Uploads \(1\)[\s\S]*Temporary files \(1\)/);
  assert.match(p.field('storageUsage').textContent, /Database and related files \(usage only\) \(2\).*1.0 KB/);
  assert.match(p.field('storageAudit').textContent, /No cleanups/);
  assert.equal(p.field('storageCandidates').textContent, 'old<&>.xlsx · 2.0 KB');
  assert.ok(!p.field('storageConfirmBtn').disabled);
  await p.click('storageConfirmBtn');
  assert.match(p.dialogs.pop(), /Permanently delete.*1 file.*2.0 KB/);
  assert.equal(p.requests.length, 0);
  p.select('languageSelect', 'zh');
  assert.match(p.field('storagePolicy').textContent, /24 小时.*30 天/);
  assert.match(p.field('storageCandidates').textContent, /old<&>/);
  p.evaluate('window').confirm = () => true;
  await p.click('storageConfirmBtn');
  await p.click('storageConfirmBtn');
  assert.equal(p.requests.length, 1);
  assert.equal(p.requests[0].method, 'POST');
  assert.deepEqual(JSON.parse(p.requests[0].body), {token:'single-use'});
  await p.reply('/storage/cleanup', {deleted:0,bytes:0,skipped:1,failed:0});
  await p.reply('/test_file', {files:[]});
  await p.reply('/storage/preview', {...cleanupFixture([]),recent_cleanups:[
    {created_at:'2026-01-02T10:00:00Z',action:'cleanup',deleted:0,bytes:0,skipped:1,failed:0}]});
  assert.match(p.field('storageAudit').textContent, /按预览清理.*删除 0 个.*跳过 1 个/);
  assert.match(p.field('storageResult').textContent, /已清理 0 个.*跳过 1 个/);
  assert.equal(p.field('storageCandidates').textContent, '');
  assert.ok(p.field('storageConfirmBtn').disabled);
  await p.click('storageConfirmBtn');
  assert.equal(p.requests.length, 0);
});

test('storage requires a fresh preview after concurrent cleanup and shows bilingual recovery counts', async () => {
  const p = await extractionPage();
  const audit = {created_at:'2026-01-02T10:00:00Z',action:'cleanup',deleted:3,skipped:3,failed:0,bytes:18};
  const preview = status => showCleanup(p, {...cleanupFixture(),recent_cleanups:[{...audit,status}]});
  await preview('running');
  assert.match(p.field('storageAudit').textContent, /Cleanup in progress.*3 deleted/);
  assert.ok(p.field('storageConfirmBtn').disabled);
  await p.click('storageConfirmBtn');
  assert.equal(p.requests.length, 0);
  p.select('languageSelect', 'zh');
  assert.match(p.field('storageAudit').textContent, /清理中.*已提交进度/);
  await preview('interrupted');
  assert.match(p.field('storageAudit').textContent, /清理已中断.*新预览.*删除 3 个.*跳过 3 个/);
  assert.equal(p.field('storageConfirmBtn').disabled, false);
  p.select('languageSelect', 'en');
  assert.match(p.field('storageAudit').textContent, /Cleanup interrupted.*new preview.*3 deleted.*3 skipped/);
  assert.equal(p.requests.length, 0);
  await preview('unknown');
  assert.ok(p.field('storageConfirmBtn').disabled);
});

test('storage shows retention defaults and localized audit totals, and refuses database candidates', async () => {
  const p = await extractionPage();
  await showCleanup(p, {...cleanupFixture(), retention_fallbacks:['temporary_hours'],recent_cleanups:[
    {created_at:'2026-01-02T10:00:00Z',action:'clear',deleted:3,skipped:1,failed:2,bytes:4096}]});
  assert.match(p.field('storageAudit').textContent, /2026.*History cleanup.*3 deleted.*1 skipped.*2 failed.*4.0 KB freed/);
  assert.match(p.field('storagePolicy').textContent, /defaults.*A23_TEMP_RETENTION_HOURS/);
  p.select('languageSelect', 'zh');
  assert.match(p.field('storageAudit').textContent, /清空历史文件.*删除 3 个.*跳过 1 个.*失败 2 个.*释放 4.0 KB/);
  assert.match(p.field('storagePolicy').textContent, /A23_TEMP_RETENTION_HOURS 配置无效/);
  assert.match(p.field('storageUsage').textContent, /数据库及附属文件（仅统计）/);
  await showCleanup(p, cleanupFixture([{name:'main.db',kind:'database',bytes:4096}]));
  assert.ok(p.field('storageConfirmBtn').disabled);
  assert.equal(p.field('storageCandidates').textContent, '');
});

test('cleanup blocks incomplete previews, used tokens and protected single-file deletes without a fallback', async () => {
  const p = await extractionPage();
  p.evaluate('window').confirm = () => true;
  await showCleanup(p, {...cleanupFixture(),count:2});
  assert.ok(p.field('storageConfirmBtn').disabled);
  assert.match(p.field('storageSummary').textContent, /Incomplete preview/);
  await showCleanup(p);
  await p.click('storageConfirmBtn');
  await p.reply('/storage/cleanup', new Error('The cleanup preview expired or is invalid. Preview the files again.'));
  assert.ok(p.field('storageConfirmBtn').disabled);
  await p.click('storageConfirmBtn');
  assert.equal(p.requests.length, 0);
  p.select('languageSelect', 'zh');
  assert.match(p.field('storageResult').textContent, /预览已过期/);
  const deletion = p.evaluate('deleteHistoryFile("saved.txt")');
  await p.reply('/test_file/saved.txt', new Error('This file is still in use or referenced by saved results.'));
  await deletion;
  assert.match(p.field('historyStatus').textContent, /引用/);
  assert.equal(p.requests.length, 0);
});

test('queued single tasks stay pollable and announce actual start in both modes', async () => {
  for (const mode of ['simple', 'pro']) {
    const p = await extractionPage(mode);
    await p.click('startBtn');
    await p.reply('/upload', {task_id:'single'});
    await p.reply('/llm/parse', {status:'queued'});
    const status = p.field(mode === 'simple' ? 'simpleProgressStatus' : 'progressStatus');
    assert.equal(status.textContent, 'Queued');
    p.poll();
    await p.reply('/task/single/result', {status:'queued'});
    assert.equal(p.evaluate('activeRun.jobs[0].result'), null);
    p.select('languageSelect', 'zh');
    assert.equal(status.textContent, '排队中');
    p.poll();
    await p.reply('/task/single/result', {status:'processing'});
    assert.match(status.textContent, /处理中/);
    p.poll();
    await p.reply('/task/single/result', {status:'parsed'});
    assert.deepEqual(p.rendered, ['single']);
    assert.equal(p.timers.size, 0);
  }
});

test('single task progress tracks live queue rank and processing time without changing extraction data', async () => {
  for (const mode of ['simple', 'pro']) {
    const p = await extractionPage(mode);
    const status = p.field(mode === 'simple' ? 'simpleProgressStatus' : 'progressStatus');
    const result = async data => {
      p.poll();
      await p.reply('/task/live/result', data);
    };
    await p.start('live');
    await result({status:'queued', queue_scope:'process', queue_position:3, batch_position:8, elapsed_seconds:100});
    assert.match(status.textContent, /Queued.*Queue position 3 in this process/);
    assert.doesNotMatch(status.textContent, /100|8/);
    p.select('languageSelect', 'zh');
    assert.match(status.textContent, /排队中.*本进程队列第 3 位/);
    await result({status:'queued', queue_scope:'unknown', queue_position:99});
    assert.match(status.textContent, /位置暂不可用/);
    assert.doesNotMatch(status.textContent, /99|第 3 位/);
    await result({status:'queued', queue_scope:'process', queue_position:0});
    assert.equal(status.textContent, '排队中');
    await result({status:'processing', elapsed_seconds:0});
    assert.match(status.textContent, /处理中.*处理耗时 0 秒/);
    await result({status:'processing', elapsed_seconds:1.234});
    p.select('languageSelect', 'en');
    assert.match(status.textContent, /Processing time 1\.234 s/);
    await result({status:'processing'});
    assert.doesNotMatch(status.textContent, /Processing time|Queue position/);
    const data = {status:'parsed', mode:'rows', columns:['elapsed_seconds', 'queue_position'],
      rows:[{elapsed_seconds:45, queue_position:'user data'}], fields:{error_category:'from the document'}};
    await result({...data, elapsed_seconds:2.75, queue_scope:'process', queue_position:5,
                  batch_position:6, error_category:'unknown'});
    assert.match(status.textContent, /Processing time 2\.75 s/);
    assert.equal(p.field('traceElapsed').textContent, 'Processing time 2.75 s');
    assert.deepEqual(JSON.parse(p.evaluate('JSON.stringify(currentResults[0].result)')), data);
    await p.start('next');
    assert.equal(p.field('traceElapsed').textContent, '');
    assert.doesNotMatch(status.textContent, /Processing time/);
  }
});

test('history distinguishes a batch file number from a queue position and refreshes on restore', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, tasks:[
    {...archivedBatch.tasks[0], status:'queued', queue_scope:'process', queue_position:4},
    {...archivedBatch.tasks[1], status:'queued', queue_scope:'batch', batch_position:2},
    {task_id:'c',filename:'third.txt',status:'error',error_category:'network',elapsed_seconds:0.05,retryable:true}
  ]};
  await p.click('batchHistoryToggle');
  await p.reply('/batches', {total:1,batches:[batch]});
  const history = p.field('batchHistoryStatus');
  assert.match(history.textContent, /first&co\.txt.*Queue position 4/);
  assert.match(history.textContent, /second\.txt.*Batch file 2.*Waiting for its turn/);
  assert.match(history.textContent, /third\.txt.*Processing time 0\.05 s.*Network error/);
  p.select('languageSelect', 'zh');
  assert.match(history.textContent, /批内第 2 个文件.*等待按批次顺序处理/);
  assert.match(history.textContent, /third\.txt.*网络错误/);
  await p.click('batchHistoryRestore');
  await p.reply('/batches/archived', batch);
  const lines = p.field('batchFailures');
  assert.match(lines.textContent, /队列第 4 位/);
  assert.match(lines.textContent, /批内第 2 个文件/);
  await p.reply('/task/a/result', {status:'parsed',elapsed_seconds:0});
  await p.reply('/task/b/result', {status:'queued',queue_scope:'process',queue_position:1,batch_position:2});
  await p.reply('/task/c/result', {status:'error', error_category:'network', elapsed_seconds:0.05,
    details:JSON.stringify({error:'service <offline>'})});
  assert.match(lines.textContent, /first&co\.txt.*处理耗时 0 秒/);
  assert.match(lines.textContent, /second\.txt.*队列第 1 位/);
  assert.doesNotMatch(lines.textContent, /批内第 2|队列第 4/);
  assert.match(lines.textContent, /third\.txt.*网络错误.*service <offline>.*检查网络/);
  p.poll();
  assert.deepEqual(p.requests.map(req => req.path), ['/task/b/result']);
  await p.reply('/task/b/result', {status:'parsed'});
  assert.doesNotMatch(lines.textContent, /队列第/);
  assert.doesNotMatch(p.session.getItem(resumeKey), /offline|metric|queue_position|elapsed_seconds|error_category/);
  p.select('batchStatusFilter', 'category:network');
  p.select('languageSelect', 'en');
  assert.equal(p.field('batchStatusFilter').value, 'category:network');
  assert.match(lines.textContent, /Network error.*service <offline>.*Check the network/);
  assert.doesNotMatch(lines.textContent, /first|second/);
  await p.click('retryFailedBtn');
  assert.doesNotMatch(lines.textContent, /offline|Network error|0\.05 s/);
  assert.equal(p.field('batchStatusFilter').value, 'all');
  assert.match(lines.textContent, /first&co\.txt.*Processing time 0 s/);
  assert.equal(p.requests[0].body.get('task_ids'), 'c');
  await p.reply('/batches/archived/retry', {...batch, tasks:[...batch.tasks.slice(0,2),
    {task_id:'c2',filename:'third.txt',status:'queued',queue_scope:'process',queue_position:2}]});
  assert.match(lines.textContent, /third\.txt.*Queue position 2/);
  p.poll();
  await p.reply('/task/c2/result', {status:'completed',elapsed_seconds:1});
  assert.deepEqual(p.rendered, ['a,b,c2']);
  assert.match(lines.textContent, /third\.txt.*Processing time 1 s/);
});

test('failure categories remain actionable and searchable in both languages alongside the raw cause', async () => {
  const p = await extractionPage();
  const cases = [
    ['rate_limit', 'Rate limit', 'Retry later', '请求限流', '稍后重试'],
    ['network', 'Network error', 'Check the network', '网络错误', '检查网络'],
    ['file_format', 'File format', 'upload it again', '文件格式问题', '重新上传'],
    ['template_mismatch', 'Template mismatch', 'Check the template', '模板不匹配', '检查模板'],
    ['cancelled', 'User cancellation', 'Retry manually', '用户取消', '手动重试', 'cancelled'],
    ['timeout', 'Timeout', 'split large files', '处理超时', '拆分大文件', 'timed_out'],
    ['interrupted', 'Service interruption', 'Retry manually', '服务中断', '服务恢复', 'interrupted'],
    ['model', 'Model error', 'model settings', '模型错误', '核对模型配置'],
    ['unknown', 'Unclassified error', 'service logs', '原因未分类', '服务日志']
  ];
  const jobs = cases.map(([error_category, , , , , status = 'error'], index) =>
    ({task_id:'j' + index, name:index + '.txt', result:{status, error_category, details:{error:'cause-' + index}}}));
  jobs.push({task_id:'old',name:'old.txt',result:{status:'error',error_category:'__proto__',details:'legacy reason'}});
  p.evaluate('window').testJobs = jobs;
  p.evaluate('activeRun = {jobs:testJobs}; runState = "error"; refreshBatchFeedback()');
  const categories = p.field('batchFailureCategories');
  const lines = p.field('batchFailures');
  assert.doesNotMatch(categories.innerHTML, /__proto__/);
  assert.match(lines.textContent, /old\.txt — Failed · legacy reason/);
  for (const [i, [key, en, action, zh, advice]] of cases.entries()) {
    assert.ok(categories.innerHTML.includes('category:' + key));
    p.select('batchStatusFilter', 'category:' + key);
    assert.equal(lines.textContent.split('\n').length, 1);
    for (const text of [en, action, 'cause-' + i]) assert.ok(lines.textContent.includes(text), text);
    p.select('languageSelect', 'zh');
    for (const text of [zh, advice, 'cause-' + i]) assert.ok(lines.textContent.includes(text), text);
    p.select('languageSelect', 'en');
  }
  p.select('batchStatusFilter', 'all');
  p.type('batchFileSearch', 'model settings');
  assert.match(lines.textContent, /^7\.txt.*Model error/);
  assert.equal(lines.textContent.split('\n').length, 1);
});

test('single retry restores the original failure only on submission error and ignores stale timings', async () => {
  const p = await extractionPage();
  const status = p.field('progressStatus');
  const lines = p.field('batchFailures');
  await p.start('old');
  p.poll();
  await p.reply('/task/old/result', {status:'processing', elapsed_seconds:3.5});
  assert.match(status.textContent, /3\.5 s/);
  p.poll();
  await p.click('pauseResumeBtn');
  await p.click('pauseResumeBtn');
  await p.reply('/task/old/result', {status:'processing', elapsed_seconds:7.5});
  assert.doesNotMatch(status.textContent, /Processing time/);
  p.poll();
  await p.reply('/task/old/result', {status:'error', elapsed_seconds:8, error_category:'rate_limit',
    details:{error:'HTTP 429'}});
  assert.match(p.dialogs.pop(), /Rate limit.*HTTP 429.*Retry later/);
  p.select('languageSelect', 'zh');
  assert.match(lines.textContent, /处理耗时 8 秒.*请求限流.*HTTP 429.*稍后重试/);
  await p.click('retryFailedBtn');
  assert.equal(lines.textContent, '');
  assert.doesNotMatch(status.textContent, /8 秒/);
  await p.reply('/upload', new Error('offline'));
  assert.match(lines.textContent, /处理耗时 8 秒.*请求限流.*HTTP 429/);
  assert.equal(p.field('retryFailedBtn').disabled, false);
  await p.click('retryFailedBtn');
  await p.reply('/upload', {task_id:'new'});
  await p.reply('/llm/parse', {status:'queued', queue_scope:'process', queue_position:1});
  assert.match(status.textContent, /本进程队列第 1 位/);
  assert.equal(p.field('batchFailureCategories').innerHTML, '');
  p.poll();
  await p.reply('/task/new/result', {status:'completed', elapsed_seconds:-1});
  assert.doesNotMatch(status.textContent, /队列|耗时/);
  assert.deepEqual(p.rendered, ['new']);
});

test('fresh queued batches can be cancelled before the first poll and retried by new IDs', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles = [{name:"first.txt"},{name:"second.txt"}]');
  const batch = {...archivedBatch, tasks:archivedBatch.tasks.map(t => ({...t, status:'queued'}))};
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', batch);
  assert.equal(p.field('simpleProgressStatus').textContent, 'Queued');
  assert.match(p.field('batchSummary').textContent, /2 queued, 0 processing/);
  p.evaluate('window').confirm = () => true;
  await p.click('cancelQueuedBtn');
  assert.equal(p.requests.length, 2);
  for (const id of ['a', 'b']) {
    assert.equal(p.requests[0].searchParams.get('queued_only'), 'true');
    await p.reply('/task/' + id + '/cancel', {status:'cancelled'});
  }
  for (const id of ['a', 'b']) await p.reply('/task/' + id + '/result', {status:'cancelled'});
  assert.equal(p.requests.length, 0);
  assert.equal(p.timers.size, 0);
  assert.match(p.field('batchSummary').textContent, /2 cancelled/);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b');
  await p.reply('/batches/archived/retry', {...batch,tasks:batch.tasks.map(t => ({...t,task_id:t.task_id + '2'}))});
  assert.match(p.field('batchSummary').textContent, /2 queued, 0 processing/);
  p.poll();
  assert.deepEqual(p.requests.map(r => r.path), ['/task/a2/result', '/task/b2/result']);
  await p.reply('/task/a2/result', {status:'parsed'});
  await p.reply('/task/b2/result', {status:'parsed'});
  assert.deepEqual(p.rendered, ['a2,b2']);
});

test('restored queue can be filtered and cancelled without stopping jobs that have started', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, tasks:archivedBatch.tasks.map((task, i) => ({
    ...task, status:i ? 'queued' : 'processing',retryable:false
  }))};
  await openArchivedBatch(p, batch);
  assert.match(p.field('batchHistorySelect').innerHTML, /1 queued, 1 processing/);
  await p.reply('/task/a/result', {status:'processing'});
  await p.reply('/task/b/result', {status:'queued'});
  assert.match(p.field('batchSummary').textContent, /2 pending.*1 queued, 1 processing/);
  p.select('batchStatusFilter','queued');
  assert.match(p.field('batchFailures').textContent, /second.txt.*Queued/);
  assert.doesNotMatch(p.field('batchFailures').textContent, /first&co\.txt/);
  p.select('batchStatusFilter','processing');
  assert.match(p.field('batchFailures').textContent, /first&co\.txt.*Processing/);
  p.select('languageSelect','zh');
  assert.match(p.field('batchSummary').textContent, /排队中 1 个，处理中 1 个/);
  await p.click('cancelQueuedBtn');
  assert.match(p.dialogs.pop(), /仅取消排队中的 1 个任务/);
  p.evaluate('window').confirm = () => true;
  await p.click('cancelQueuedBtn');
  assert.equal(p.requests.length, 1);
  assert.equal(p.requests[0].searchParams.get('queued_only'), 'true');
  await p.reply('/task/b/cancel', {status:'processing'});
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'processing'});
  assert.ok(p.field('cancelQueuedBtn').classes.has('hidden'));
  assert.match(p.field('batchFailures').textContent, /second.txt.*处理中/);
  p.poll();
  await p.reply('/task/b/result', {status:'parsed'});
  assert.deepEqual(p.rendered, ['a,b']);
  assert.equal(p.requests.length, 0);
});

test('cancelling a paused run targets only unfinished tasks, invalidates stale reads and preserves order on retry', async () => {
  const p = await extractionPage();
  p.evaluate('state.pro.sourceFiles = [{name:"first.txt"},{name:"second.txt"}]');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', archivedBatch);
  p.poll();
  await p.reply('/task/a/result', {status:'parsed',fields:{keep:true}});
  await p.reply('/task/b/result', {status:'processing'});
  p.poll();
  await p.click('pauseResumeBtn');
  await p.click('cancelBtn');
  assert.match(p.dialogs.pop(), /Cancel 1 unfinished task.*charges/);
  assert.equal(p.requests.length, 1);
  p.evaluate('window').confirm = () => true;
  await p.click('cancelBtn');
  await p.click('cancelBtn');
  assert.equal(p.requests.length, 2);
  await p.reply('/task/b/result', {status:'parsed'});
  assert.deepEqual(p.rendered, []);
  assert.equal(p.requests[0].method, 'POST');
  await p.reply('/task/b/cancel', {status:'cancelled'});
  await p.reply('/task/b/result', {status:'cancelled'});
  assert.equal(p.timers.size, 0);
  p.select('batchStatusFilter', 'cancelled');
  assert.match(p.field('batchFailures').textContent, /second.txt.*Cancelled/);
  assert.doesNotMatch(p.field('batchFailures').textContent, /first.txt/);
  assert.equal(p.requests.length, 0);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'b');
  await p.reply('/batches/archived/retry', {...archivedBatch, tasks:[archivedBatch.tasks[0],
    {...archivedBatch.tasks[1], task_id:'b2',status:'processing'}]});
  p.poll();
  await p.reply('/task/b2/result', {status:'parsed'});
  assert.deepEqual(p.rendered, ['a,b2']);
  assert.equal(p.evaluate('currentResults[0].result.fields.keep'), true);
});

test('an unconfirmed cancellation rechecks the original task and accepts completion without retrying', async () => {
  const p = await extractionPage('simple');
  await p.start('late');
  p.evaluate('window').confirm = () => true;
  await p.click('simpleCancelBtn');
  await p.reply('/task/late/cancel', new Error('offline'));
  assert.match(p.dialogs.pop(), /not confirmed/);
  await p.reply('/task/late/result', {status:'completed'});
  assert.deepEqual(p.rendered, ['late']);
  assert.equal(p.requests.length, 0);
  assert.equal(p.timers.size, 0);
});

test('a single timeout stops polling until manual upload with the same prompt and a fresh ID', async () => {
  const p = await extractionPage('simple');
  p.type('promptInputSimple', 'initial instructions');
  await p.start('old');
  p.poll();
  await p.reply('/task/old/result', {status:'timed_out'});
  assert.equal(p.timers.size, 0);
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchSummary').textContent, /1 timed out/);
  p.select('languageSelect', 'zh');
  assert.match(p.field('batchFailures').textContent, /已超时.*手动重试/);
  p.type('promptInputSimple', 'new instructions');
  await p.click('retryFailedBtn');
  await p.click('retryFailedBtn');
  assert.equal(p.requests.length, 1);
  await p.reply('/upload', {task_id:'fresh'});
  assert.equal(p.requests[0].body.get('user_requirement'), 'initial instructions');
  assert.equal(p.requests[0].body.get('task_id'), 'fresh');
  await p.reply('/llm/parse', {status:'processing'});
  p.poll();
  await p.reply('/task/fresh/result', {status:'completed'});
  assert.deepEqual(p.rendered, ['fresh']);
});

test('history recovers timeouts and cancellations, and retries available IDs only on request', async () => {
  const p = await extractionPage();
  const batch = {...archivedBatch, tasks:[
    {...archivedBatch.tasks[0], status:'timed_out',retryable:true},
    {...archivedBatch.tasks[1], status:'cancelled',retryable:true},
    {task_id:'c',filename:'missing.pdf',status:'cancelled',retryable:false}
  ]};
  await openArchivedBatch(p, batch);
  assert.match(p.field('batchHistorySelect').innerHTML, /0 pending.*1 timed out.*2 cancelled/);
  for (const t of batch.tasks) await p.reply('/task/' + t.task_id + '/result', {status:t.status});
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchResumeStatus').textContent, /missing.pdf/);
  p.select('batchStatusFilter', 'timed_out');
  assert.match(p.field('batchFailures').textContent, /first&co.txt.*Timed out/);
  assert.doesNotMatch(p.field('batchFailures').textContent, /missing.pdf/);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b');
  await p.reply('/batches/archived/retry', new Error('busy'));
  assert.ok(!p.field('retryFailedBtn').disabled);
});

test('fresh browser restores server history without a new upload, retries only failed IDs and preserves order', async () => {
  const p = await extractionPage();
  await openArchivedBatch(p);
  await p.reply('/task/a/result', {status:'parsed', fields:{Amount:42}});
  await p.reply('/task/b/result', {status:'error', message:'bad file'});
  assert.equal(p.requests.length, 0);
  assert.equal(p.field('retryFailedBtn').disabled, false);
  assert.match(p.field('batchResumeStatus').textContent, /retained files/);
  await p.click('retryFailedBtn');
  assert.deepEqual([...p.requests[0].body.entries()], [['mode','simple'],['task_ids','b']]);
  await p.click('retryFailedBtn');
  assert.equal(p.requests.length, 1);
  await p.reply('/batches/archived/retry', {...archivedBatch, tasks:[archivedBatch.tasks[0],
    {...archivedBatch.tasks[1],task_id:'b2',status:'processing',retryable:false}]});
  await p.reply('/task/b2/result', {status:'completed'});
  assert.deepEqual(p.rendered, ['a,b2']);
  assert.equal(p.evaluate('currentBatchId'), 'archived');
  assert.equal(p.evaluate('currentResults[0].result.fields.Amount'), 42);
  assert.equal(JSON.parse(p.session.getItem(resumeKey)).serverBatchId, 'archived');
  assert.deepEqual(p.downloads, []);
  assert.equal(p.requests.length, 0);
});

test('server history pages report counts, restore pending tasks and keep legacy batches read-only', async () => {
  const p = await extractionPage();
  await p.click('batchHistoryToggle');
  await p.reply('/batches', {total:21,batches:[archivedBatch]});
  assert.match(p.field('batchHistorySelect').innerHTML, /1 succeeded \/ 1 failed/);
  p.select('languageSelect','zh');
  assert.match(p.field('batchHistorySelect').innerHTML, /1 成功/);
  await p.click('batchHistoryNext');
  assert.equal(p.requests[0].searchParams.get('offset'), '20');
  const old = {...archivedBatch, recoverable:false, tasks:[archivedBatch.tasks[0],
    {...archivedBatch.tasks[1], status:'processing',retryable:false}]};
  await p.reply('/batches', {total:21,batches:[old]});
  assert.equal(p.field('batchHistoryNext').disabled, true);
  assert.match(p.field('batchHistoryStatus').textContent, /旧批次/);
  await p.click('batchHistoryRestore');
  await p.reply('/batches/archived', old);
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'processing'});
  assert.equal(p.evaluate('runState'), 'running');
  p.poll();
  await p.reply('/task/b/result', {status:'error'});
  assert.ok(p.field('retryFailedBtn').disabled);
  assert.match(p.field('batchResumeStatus').textContent, /重新选择失败文件.*second.txt/);
  assert.deepEqual(p.downloads, []);
});

test('history retry with a Word template waits for that template and identifies missing originals by name', async () => {
  const p = await extractionPage();
  const missing = {task_id:'c',filename:'lost.pdf',status:'error',retryable:false};
  const batch = {...archivedBatch, template_name:'guide.docx', tasks:[...archivedBatch.tasks,missing]};
  await openArchivedBatch(p, batch);
  await p.reply('/task/a/result', {status:'completed'});
  await p.reply('/task/b/result', {status:'error'});
  await p.reply('/task/c/result', {status:'error'});
  assert.ok(p.field('retryFailedBtn').disabled);
  assert.match(p.field('batchResumeStatus').textContent, /lost.pdf.*guide.docx/);
  const input = p.field('resumeTemplateInput');
  const form = new FormData();
  form.append('file', new Blob(['Word template']), 'guide.docx');
  input.files = [form.get('file')];
  input.dispatchEvent(new Event('change'));
  await tick();
  assert.equal(p.field('retryFailedBtn').disabled, false);
  await p.click('retryFailedBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'b');
  assert.equal(p.requests[0].body.get('template_file').name, 'guide.docx');
  await p.reply('/batches/archived/retry', {...batch,tasks:[batch.tasks[0],
    {...batch.tasks[1],task_id:'new',status:'processing'},missing]});
  await p.reply('/task/new/result', {status:'completed'});
  assert.ok(p.field('retryFailedBtn').disabled);
  await p.click('exportSuccessfulBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'a,new');
  await p.reply('/autofill/preview', mappingFixture);
  await p.click('mappingDownload');
  await p.reply('/autofill/batch', {download_url:'/download/letters.docx'});
  assert.deepEqual(p.downloads, ['/download/letters.docx']);
  assert.equal(JSON.parse(p.session.getItem(resumeKey)).serverBatchId, 'archived');
});

test('tab recovery refreshes server IDs replaced during a retry in another browser', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({ name: "second.txt" })');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', archivedBatch);
  const latest = {...archivedBatch, tasks:[archivedBatch.tasks[0], {...archivedBatch.tasks[1],
    task_id:'replacement', status:'completed', retryable:false}]};
  const restored = await reloadBatch(p.session, () => ({status:'completed'}), true, () => latest);
  assert.deepEqual(restored.calls.map(call => call.route),
    [sessionPath, statusPath, '/batches/archived', '/task/a/result', '/task/replacement/result']);
  assert.deepEqual(restored.rendered, ['a,replacement']);
  assert.deepEqual(restored.downloads, []);
  assert.ok(restored.calls.every(call => call.method === 'GET'));
});

test('a PDF extraction guide in history does not prevent restoring another batch or require a PDF export', async () => {
  const p = await extractionPage('simple');
  const guide = {...archivedBatch, batch_id:'guided', template_name:'instructions.pdf'};
  await p.click('batchHistoryToggle');
  await p.reply('/batches', {total:2,batches:[archivedBatch,guide]});
  p.select('batchHistorySelect','1');
  await p.click('batchHistoryRestore');
  await p.reply('/batches/guided', guide);
  await p.reply('/task/a/result', {status:'parsed'});
  await p.reply('/task/b/result', {status:'error'});
  assert.match(p.field('batchResumeStatus').textContent, /instructions.pdf/);
  assert.equal(p.field('retryFailedBtn').disabled, true);
  await p.click('exportSuccessfulBtn');
  assert.deepEqual(p.downloads, ['/export/excel']);
});

test('a successful subset of one file keeps batch Word form pagination', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({name:"two.docx"}); state.simple.styleFile = {name:"letter.docx"}');
  await p.click('startBtn');
  await p.reply('/llm/parse/batch', archivedBatch);
  p.poll();
  await p.reply('/task/a/result', { status:'parsed' });
  await p.reply('/task/b/result', { status:'error' });
  await p.click('exportSuccessfulBtn');
  assert.equal(p.requests[0].body.get('batch'), 'true');
  await p.reply('/autofill/preview', mappingFixture);
  await p.click('mappingDownload');
  assert.equal(p.requests[0].body.get('task_ids'), 'a');
  await p.reply('/autofill/batch', {download_url:'/download/one.docx'});
  assert.deepEqual(p.downloads, ['/download/one.docx']);
});

test('restoring a stale history selection never replaces an active extraction', async () => {
  const p = await extractionPage('simple');
  await p.click('batchHistoryToggle');
  await p.reply('/batches', {total:1,batches:[archivedBatch]});
  await p.click('batchHistoryRestore');
  await p.click('startBtn');
  await p.reply('/batches/archived', archivedBatch);
  await p.reply('/upload', {task_id:'fresh'});
  await p.reply('/llm/parse', {status:'processing'});
  assert.equal(p.evaluate('currentTaskIds.join(",")'), 'fresh');
  await p.click('batchHistoryRestore');
  assert.equal(p.requests.length, 0);
  assert.match(p.field('batchHistoryStatus').textContent, /stop tracking/);
});

test('reloading a batch restores progress and results through GETs only, keeping private contents out of storage', async () => {
  const p = await savedBatch('simple', true);
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed', fields: { private: 'private value' } });
  await p.reply('/task/b/result', { status: 'processing' });
  assert.deepEqual(JSON.parse(p.session.getItem(resumeKey)), {
    mode: 'simple', paused: false, progress: 50, batchId: 'batch', templateName: 'guide.xlsx',
    jobs: [{ task_id: 'a', name: 'one.txt' }, { task_id: 'b', name: 'two.txt' }], approved: null
  });
  for (const [key, value] of p.session.writes) {
    assert.equal(key, resumeKey);
    assert.ok(!value.includes('private') && !value.includes(p.modelKey) && !value.includes(p.manualToken));
  }
  assert.equal(p.local.getItem(resumeKey), null);
  let pending = true;
  const read = id => ({ status: id === 'b' && pending ? 'processing' : 'parsed' });
  const restored = await reloadBatch(p.session, read);
  assert.equal(restored.evaluate('currentMode()'), 'simple');
  assert.equal(restored.field('simpleProgressStatus').textContent, '50%');
  assert.equal(restored.evaluate('state.simple.sourceFiles.length'), 0);
  pending = false;
  await restored.poll();
  assert.deepEqual(restored.rendered, ['a,b']);
  assert.deepEqual(restored.calls.map(x => x.route), [sessionPath, statusPath, '/task/a/result', '/task/b/result', '/task/b/result']);
  assert.ok(restored.calls.every(x => x.method === 'GET' && !x.hasBody));
  const finished = await reloadBatch(p.session, read);
  assert.deepEqual(finished.rendered, ['a,b']);
  assert.deepEqual(finished.downloads, []);
  assert.deepEqual(finished.previews, []);
  assert.match(finished.field('batchResumeStatus').textContent, /guide\.xlsx/);
  await finished.click('simpleExportBtn');
  assert.match(finished.dialogs.pop(), /guide\.xlsx/);
  assert.deepEqual(finished.downloads, []);
  const input = finished.field('resumeTemplateInput');
  for (const name of ['wrong.xlsx', 'guide.xlsx']) {
    input.files = [Object.assign(new Blob(['template']), { name })];
    input.dispatchEvent(new Event('change'));
    await tick();
  }
  assert.match(finished.dialogs.pop(), /guide\.xlsx/);
  assert.deepEqual(finished.previews, ['guide.xlsx']);
  await finished.click('clearBatchResumeBtn');
  finished.evaluate('refreshProgress()');
  assert.equal(p.session.getItem(resumeKey), null);
  assert.equal(finished.evaluate('runState'), 'done');
});

test('reloaded partial failures cannot resubmit missing files and respect the confirmed export scope', async () => {
  const p = await savedBatch();
  const read = id => id === 'a' ? { status: 'parsed' } : { status: 'error', details: 'bad file' };
  const restored = await reloadBatch(p.session, read);
  restored.select('languageSelect', 'zh');
  assert.match(restored.field('batchResumeStatus').textContent, /重新选择失败文件/);
  assert.match(restored.field('batchFailures').textContent, /two\.txt.*bad file/);
  assert.ok(restored.field('retryFailedBtn').disabled);
  await restored.click('retryFailedBtn');
  assert.ok(restored.calls.every(call => call.method === 'GET'));
  await restored.click('exportSuccessfulBtn');
  assert.deepEqual(restored.rendered, ['a']);
  assert.equal(restored.downloads.length, 1);
  const again = await reloadBatch(p.session, read);
  assert.deepEqual(again.rendered, ['a']);
  assert.deepEqual(again.downloads, []);
  assert.equal(again.evaluate('currentTaskFilenames().join(",")'), 'one.txt');
});

test('restored partial exports with a template require reselection before a mapping preview', async () => {
  const p = await savedBatch('pro', true);
  const restored = await reloadBatch(p.session, id => ({ status: id === 'a' ? 'completed' : 'error' }));
  assert.ok(restored.field('exportSuccessfulBtn').disabled);
  const input = restored.field('resumeTemplateInput');
  input.files = [Object.assign(new Blob(['template']), { name: 'guide.xlsx' })];
  input.dispatchEvent(new Event('change'));
  await tick();
  assert.deepEqual(restored.previews, []);
  assert.ok(!restored.field('exportSuccessfulBtn').disabled);
  await restored.click('exportSuccessfulBtn');
  assert.deepEqual(restored.rendered, ['a']);
  assert.deepEqual(restored.previews, ['guide.xlsx']);
  assert.deepEqual(restored.downloads, []);
  assert.ok(restored.calls.every(call => call.method === 'GET'));
});

test('recovery waits for authentication and ignores outstanding reads after stop', async () => {
  const p = await savedBatch();
  let complete;
  const late = new Promise(resolve => { complete = resolve; });
  const restored = await reloadBatch(p.session, () => late, false);
  assert.deepEqual(restored.calls.map(call => call.route), [sessionPath]);
  restored.type('a23AccessToken', restored.manualToken);
  await restored.click('a23Connect');
  assert.deepEqual(restored.calls.map(call => call.route), [sessionPath, statusPath, '/task/a/result', '/task/b/result']);
  await restored.click('stopBtn');
  complete({ status: 'completed' });
  await tick();
  assert.equal(restored.timers.size, 0);
  assert.deepEqual(restored.rendered, []);
  assert.equal(p.session.getItem(resumeKey), null);
});

test('paused batches stay paused after reload and invalid recovery IDs never reach the server', async () => {
  const p = await savedBatch();
  await p.click('pauseResumeBtn');
  const restored = await reloadBatch(p.session, () => ({ status: 'processing' }));
  assert.equal(restored.evaluate('runState'), 'paused');
  assert.equal(restored.calls.length, 2);
  await restored.click('pauseResumeBtn');
  await restored.poll();
  assert.equal(restored.calls.length, 4);
  const invalid = JSON.parse(p.session.getItem(resumeKey));
  invalid.jobs[0].task_id = '../wrong';
  p.session.setItem(resumeKey, JSON.stringify(invalid));
  const fresh = await reloadBatch(p.session, () => assert.fail('Invalid ID'));
  assert.equal(fresh.calls.length, 2);
  assert.equal(p.session.getItem(resumeKey), null);
  assert.match(fresh.field('batchResumeStatus').textContent, /invalid/);
});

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
  assert.equal(p.field('progressStatus').textContent, 'Tracking stopped');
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
  assert.equal(p.field('progressStatus').textContent, 'Processing 5%');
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

test('cancelled files keep successful results and partial batches only export after explicit selection', async () => {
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
    assert.equal(p.field('simpleProgressStatus').textContent, status === 'cancelled' ? '有任务已取消' : '部分文件失败');
    assert.ok(!p.field('batchFeedback').classes.has('hidden'));
    assert.ok(!p.field('retryFailedBtn').disabled);
    assert.equal(p.evaluate('activeRun.jobs[0].result.status'), 'parsed');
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
  assert.ok(!p.field('retryFailedBtn').disabled);
  assert.equal(p.field('retryFailedBtn').textContent, '重新上传并提取');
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
  await confirmTemplate(p, true);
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
  assert.equal(p.field('progressStatus').textContent, 'Tracking stopped');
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
  await confirmTemplate(p, true);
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
  await confirmTemplate(p);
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
  assert.deepEqual(p.downloads, ['/download/result.xlsx', '/download/all.xlsx']);
});

test('partial single Word template fill is visible even without a batch summary', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.styleFile = { name: "report.docx" }');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', { status: 'completed' });
  await confirmTemplate(p);
  await p.reply('/autofill', { download_url: '/download/filled.docx',
                              fill_summary: { written_rows: 1, missing_fields: ['City'] } });
  assert.match(p.field('exportNotice').textContent, /Unfilled fields \(1\) City/);
  assert.deepEqual(p.dialogs, []);
});

const mappingFixture = {
  sources: ['城市', 'Total', 'QTY', 'Client', 'Internal <code>'],
  targets: [
    { target: 'City', source: '城市', status: 'synonym' },
    { target: 'Total', source: 'Total', status: 'exact' },
    { target: 'qty', source: 'QTY', status: 'normalized' },
    { target: 'Owner', source: '', status: 'ambiguous', candidates: ['Client', 'Internal <code>'] },
    { target: '<b>Ref</b>', source: '', status: 'unmatched' }
  ]
};

async function reviewPage(storage, template = 'report.xlsx', task = 'a') {
  const p = await extractionPage('simple', storage);
  p.evaluate('state.simple.styleFile = { name: ' + JSON.stringify(template) + ' }');
  await p.start(task);
  p.poll();
  await p.reply('/task/' + task + '/result', { status: 'parsed', fields: { '城市': 'private value' } });
  assert.equal(p.requests[0].path, '/autofill/preview');
  assert.equal(p.requests[0].body.get('task_ids'), task);
  return p;
}

function chooseMapping(p, index, value) {
  p.field('mappingRows').dataset.mapIndex = String(index);
  p.select('mappingRows', String(value));
}

test('custom mapping waits for confirmation, escapes labels and reuses only compatible local rules', async () => {
  const p = await reviewPage();
  await p.reply('/autofill/preview', mappingFixture);
  assert.equal(p.requests.length, 0);
  assert.deepEqual(p.downloads, []);
  const rows = () => p.field('mappingRows').innerHTML;
  for (const label of ['Exact', 'Normalized', 'Synonym', 'Ambiguous', 'Unmatched']) assert.ok(rows().includes(label));
  assert.ok(!rows().includes('<b>Ref</b>') && rows().includes('&lt;b&gt;Ref&lt;/b&gt;'));
  p.select('languageSelect', 'zh');
  assert.match(rows(), /同义匹配/);
  p.field('mappingReviewOnly').checked = true;
  p.select('mappingReviewOnly', 'on');
  assert.doesNotMatch(rows(), /同义匹配/);
  chooseMapping(p, 3, 3);
  chooseMapping(p, 4, 'skip');
  assert.match(p.field('mappingSummary').textContent, /0 个待确认/);
  await p.click('mappingSave');
  const stored = p.local.getItem('a23.template-rules.v1');
  for (const privateValue of [p.manualToken, p.modelKey, 'private value', 'in.txt', 'report.xlsx']) {
    assert.ok(!stored.includes(privateValue));
  }
  await p.click('mappingDownload');
  const expected = { Owner: 'Client', '<b>Ref</b>': '' };
  assert.deepEqual(JSON.parse(p.requests[0].body.get('mapping')), expected);
  await p.reply('/autofill', { download_url: '/download/manual.xlsx', fill_summary: { written_rows: 1, skipped_rows: 1 } });
  assert.deepEqual(p.downloads, ['/download/manual.xlsx']);
  assert.ok(p.field('mappingPreviewFilled').classes.has('hidden'));
  await p.click('proModeBtn');
  assert.ok(!p.field('mappingPreviewFilled').classes.has('hidden'));
  assert.match(p.evaluate('currentDownloadUrl'), /manual\.xlsx$/);
  assert.ok(!p.field('exportNotice').classes.has('hidden'));
  chooseMapping(p, 3, 'auto');
  assert.equal(p.evaluate('currentDownloadUrl'), '');
  assert.ok(p.field('exportNotice').classes.has('hidden'));
  await p.click('simpleModeBtn');
  assert.ok(p.field('mappingPreviewFilled').classes.has('hidden'));
  const next = await reviewPage(p.local, 'other.xlsx', 'b');
  await next.reply('/autofill/preview', mappingFixture);
  assert.equal(next.field('mappingReuse').disabled, false);
  await next.click('mappingReuse');
  await next.click('simpleExportBtn');
  assert.equal(next.requests[0].body.get('task_id'), 'b');
  assert.deepEqual(JSON.parse(next.requests[0].body.get('mapping')), expected);
  await next.reply('/autofill', { download_url: '/download/reused.xlsx' });
  const incompatible = await reviewPage(p.local, 'other.docx');
  await incompatible.reply('/autofill/preview', mappingFixture);
  assert.ok(incompatible.field('mappingReuse').disabled);
  const changed = await reviewPage(p.local);
  await changed.reply('/autofill/preview', { ...mappingFixture, sources: ['城市', 'Total', 'QTY'] });
  await changed.click('mappingReuse');
  assert.match(changed.field('mappingMessage').textContent, /未应用/);
  assert.equal(changed.evaluate('mappingReview.overrides.size'), 0);
  await changed.click('mappingForget');
  assert.equal(p.local.getItem('a23.template-rules.v1'), null);
});

test('a stale or failed preview cannot fill, retries work and source conflicts block submission', async () => {
  const p = await reviewPage();
  await p.reply('/autofill/preview', new Error('offline'));
  assert.match(p.field('mappingMessage').textContent, /offline/);
  assert.equal(p.requests.length, 0);
  await p.click('mappingRetry');
  await p.reply('/autofill/preview', mappingFixture);
  chooseMapping(p, 3, 1);
  assert.ok(p.field('mappingDownload').disabled && p.field('mappingSave').disabled);
  await p.click('simpleExportBtn');
  assert.equal(p.requests.length, 0);
  assert.match(p.dialogs.pop(), /source conflicts/);
  await p.click('mappingReset');
  assert.ok(!p.field('mappingDownload').disabled);
  p.evaluate('previewTemplateMapping()');
  await p.click('startBtn');
  await p.reply('/autofill/preview', mappingFixture);
  assert.ok(p.field('mappingPanel').classes.has('hidden'));
  assert.equal(p.evaluate('mappingReview'), null);
});

test('batch template mappings support pagination and unavailable local storage', async () => {
  const p = await savedBatch('simple', true);
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', { status: 'parsed' });
  const targets = Array.from({ length: 35 }, (_, i) => ({ target: 'Col' + i, source: '', status: 'unmatched' }));
  await p.reply('/autofill/preview', { sources: ['Owner'], targets, skipped_tasks: 1 });
  assert.equal((p.field('mappingRows').innerHTML.match(/<select /g) || []).length, 10);
  await p.click('mappingNext');
  assert.match(p.field('mappingRows').innerHTML, /Col10/);
  p.type('mappingSearch', 'Col29');
  assert.match(p.field('mappingRows').innerHTML, /Col29/);
  chooseMapping(p, 29, 0);
  p.local.setItem = () => { throw new Error('storage refused'); };
  await p.click('mappingSave');
  assert.match(p.field('mappingMessage').textContent, /unavailable/);
  await p.click('mappingDownload');
  assert.deepEqual(JSON.parse(p.requests[0].body.get('mapping')), { Col29: 'Owner' });
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b');
  await p.reply('/autofill/batch', { download_url: '/download/manual.xlsx' });
  assert.deepEqual(p.downloads, ['/download/manual.xlsx']);
});

test('Word batches preview first, retain manual choices for export retry and show partial results', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.sourceFiles.push({name:"two.pdf"}); state.simple.styleFile = {name:"letter.docx"}');
  await p.click('startBtn');
  assert.equal(p.requests[0].body.get('mode'), 'simple');
  await p.reply('/llm/parse/batch', { batch_id: 'words', recoverable: true, tasks: [{ task_id: 'a' }, { task_id: 'b' }] });
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  await p.reply('/task/b/result', { status: 'completed' });
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b');
  await p.reply('/autofill/preview', mappingFixture);
  chooseMapping(p, 3, 3);
  await p.click('mappingDownload');
  await p.reply('/autofill/batch', new Error('offline'));
  assert.equal(p.evaluate('runState'), 'done');
  await p.click('simpleExportBtn');
  assert.equal(p.requests[0].body.get('task_ids'), 'a,b');
  assert.equal(p.requests[0].body.get('sheet_name'), null);
  assert.deepEqual(JSON.parse(p.requests[0].body.get('mapping')), {Owner:'Client'});
  await p.reply('/autofill/batch', { download_url:'/download/letters.docx', fill_summary: { written_rows: 1, skipped_rows: 1 },
    export_summary: { requested: 2, exported: 1, skipped: 1, reasons: { template_mismatch: 1 },
      items: [{ index: 2, reason: 'template_mismatch' }] } });
  assert.deepEqual(p.downloads, ['/download/letters.docx']);
  assert.match(p.field('exportNotice').textContent, /Partial export.*two.pdf/s);
  p.select('languageSelect', 'zh');
  assert.match(p.field('exportNotice').textContent, /模板部分填充/);
});

test('the mapping picker retains hidden sheet labels while switching, on failure and during retry', async () => {
  const p = await reviewPage();
  const sheets = ['Summary', 'Data', 'Private'];
  const sheet_info = sheets.map((name, i) => ({name, state:['visible','hidden','veryHidden'][i]}));
  const labels = () => {
    const html = p.field('mappingSheet').innerHTML;
    assert.match(html, /data-zh="Data \(隐藏\)">Data \(hidden\)/);
    assert.match(html, /data-zh="Private \(极隐藏\)">Private \(very hidden\)/);
  };
  await p.reply('/autofill/preview', {sheets, sheet_info, sheet_name:'Summary', ...mappingFixture});
  labels();
  p.select('mappingSheet', '1');
  labels();
  assert.ok(p.field('mappingEditor').classes.has('hidden'));
  await p.reply('/autofill/preview', new Error('offline'));
  labels();
  assert.ok(!p.field('mappingRetry').classes.has('hidden'));
  await p.click('mappingRetry');
  labels();
  assert.equal(p.requests[0].body.get('sheet_name'), 'Data');
  await p.reply('/autofill/preview', {sheets, sheet_info, sheet_name:'Data', ...mappingFixture});
  labels();
  assert.ok(!p.field('mappingEditor').classes.has('hidden'));
});

test('sheet picker works on an empty cover and ignores late previews before export and editing', async () => {
  const p = await reviewPage();
  const sheets = ['Cover', 'First', 'Q1 & <Q2>'];
  await p.reply('/autofill/preview', { sheets, sheet_name: sheets[0], targets: [], sources: [] });
  assert.match(p.field('mappingMessage').textContent, /another worksheet/);
  assert.match(p.field('mappingSheet').innerHTML, /&amp; &lt;Q2&gt;/);
  p.select('mappingSheet', '1');
  p.select('mappingSheet', '2');
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[1]);
  await p.reply('/autofill/preview', { sheets, sheet_name:sheets[1], ...mappingFixture });
  assert.equal(p.evaluate('mappingReview.loading'), true);
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[2]);
  await p.reply('/autofill/preview', { sheets, sheet_name:sheets[2], ...mappingFixture });
  await p.click('proModeBtn');
  chooseMapping(p, 3, 3);
  await p.click('mappingPreviewFilled');
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[2]);
  await p.reply('/autofill', { download_url: '/download/report.xlsx' });
  assert.equal(p.requests[0].searchParams.get('sheet_name'), sheets[2]);
  await p.reply('/table/edit/source', { html:'<table><tr><td>selected</td></tr></table>' });
  assert.equal(p.evaluate('currentDocumentEdit.sheetName'), sheets[2]);
  p.select('mappingSheet', '1');
  await p.reply('/autofill/preview', { sheets, sheet_name:sheets[1], ...mappingFixture });
  assert.equal(p.evaluate('mappingReview.overrides.size'), 0);
  assert.equal(p.evaluate('currentDownloadUrl'), '');
  await p.click('mappingDownload');
  assert.equal(p.requests[0].body.get('sheet_name'), sheets[1]);
  await p.reply('/autofill', { download_url:'/download/first.xlsx' });
  assert.deepEqual(p.downloads, ['/download/first.xlsx']);
  assert.equal(p.evaluate('currentDocumentEdit.sourceFilename'), 'report.xlsx');
});

test('named rules export as data, import across browsers and never auto-apply or overwrite on conflict', async () => {
  const p = await reviewPage();
  await p.reply('/autofill/preview', mappingFixture);
  p.type('mappingRuleName', '东区 <A>');
  chooseMapping(p, 3, 3);
  await p.click('mappingSave');
  assert.match(p.field('mappingRules').innerHTML, /东区 &lt;A&gt;/);
  p.type('mappingRuleName', 'West');
  chooseMapping(p, 3, 4);
  await p.click('mappingSave');
  assert.equal(p.evaluate('mappingReview.rules.length'), 2);
  p.select('mappingRules', '0');
  const links = [];
  let exported;
  const scope = p.evaluate('window');
  scope.URL = class extends URL {
    static createObjectURL(blob) { exported = blob; return 'blob:local'; }
    static revokeObjectURL() {}
  };
  scope.setTimeout = callback => callback();
  p.document.createElement = () => ({ click() { links.push(this.download); }, remove() {} });
  await p.click('mappingExport');
  assert.match(links[0], /\.json$/);
  const text = await exported.text();
  const data = JSON.parse(text);
  assert.deepEqual(data.choices, [['Owner','Client']]);
  assert.equal(data.name, '东区 <A>');
  for (const privateValue of [p.manualToken, p.modelKey, 'private value', 'in.txt', 'report.xlsx']) {
    assert.ok(!text.includes(privateValue));
  }

  const other = await reviewPage();
  await other.reply('/autofill/preview', mappingFixture);
  async function importRule(blob) {
    const input = other.field('mappingImportFile');
    input.files = [blob];
    input.dispatchEvent(new Event('change'));
    await tick();
  }
  await importRule(exported);
  assert.equal(other.evaluate('mappingReview.overrides.size'), 0);
  assert.equal(other.field('mappingRuleName').value, data.name);
  await other.click('mappingReuse');
  assert.equal(other.evaluate('mappingReview.overrides.get("Owner")'), 'Client');
  const before = other.local.getItem('a23.template-rules.v1');
  for (const changes of [{ version: 2 }, { targets: ['different'] }, { choices: [['Owner','Missing']] },
    { choices: [['Owner','Client'],['Owner','']] }, { format: 'docx' }, { choices: [['Owner','']] }]) {
    await importRule(new Blob([JSON.stringify({ ...data, ...changes })]));
    assert.equal(other.local.getItem('a23.template-rules.v1'), before);
  }
  assert.match(other.dialogs.pop(), /Replace/);
  other.select('languageSelect', 'zh');
  await importRule(new Blob(['{']));
  assert.match(other.field('mappingMessage').textContent, /规则文件无效/);
  assert.equal(other.requests.length, 0);
});

test('unnamed rules saved before naming still load alongside named rules', async () => {
  const p = await reviewPage();
  const schema = JSON.stringify(['xlsx', mappingFixture.targets.map(t => t.target).sort()]);
  p.local.setItem('a23.template-rules.v1', JSON.stringify([{schema, choices:[['Owner','Client']]}]));
  await p.reply('/autofill/preview', mappingFixture);
  assert.match(p.field('mappingRules').innerHTML, /Default rule/);
  await p.click('mappingReuse');
  p.type('mappingRuleName', 'Named');
  await p.click('mappingSave');
  await p.click('mappingForget');
  assert.match(p.field('mappingRules').innerHTML, /Default rule/);
  assert.equal(p.evaluate('mappingReview.rules.length'), 1);
});

test('template export failure keeps completed results available for retry', async () => {
  const p = await extractionPage('simple');
  p.evaluate('state.simple.styleFile = { name: "out.xlsx" }');
  await p.start('a');
  p.poll();
  await p.reply('/task/a/result', { status: 'parsed' });
  assert.ok(p.field('simpleExportBtn').disabled);
  await confirmTemplate(p);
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
  await confirmTemplate(p, true);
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

test('English cloud presets route to OpenAI and Gemini while language changes preserve an explicit choice', async () => {
  const buttons = [];
  const p = await openPage('http://localhost/', { config: null, beforeGateway(scope) {
    const grid = scope.document.getElementById('llmGatewayProviderGrid');
    Object.defineProperty(grid, 'innerHTML', { set() { buttons.length = 0; } });
    grid.appendChild = button => buttons.push(button);
    const create = scope.document.createElement;
    scope.document.createElement = tag => {
      const node = create(tag);
      if (tag === 'button') node.appendChild = child => { node.label = child; };
      return node;
    };
  }});
  const labels = () => buttons.map(btn => btn.label.textContent);
  const fields = () => ['Provider', 'BaseUrl', 'Model'].map(name => p.field('llmGateway' + name).value);
  assert.deepEqual(labels(), ['OpenAI (ChatGPT)', 'Google Gemini', 'Custom provider']);
  assert.deepEqual(fields(), ['openai_compatible', 'https://api.openai.com/v1', 'gpt-5.4-mini']);
  p.select('llmGatewayLanguageSelect', 'zh');
  assert.deepEqual(labels(), ['DeepSeek API', 'Kimi API', '用户自定义']);
  assert.equal(fields()[0], 'deepseek');
  p.select('llmGatewayLanguageSelect', 'en');
  p.type('llmGatewayApiKey', p.modelKey);
  buttons[1].dispatchEvent(new Event('click'));
  assert.equal(p.field('llmGatewayApiKey').value, '');
  const gemini = ['gemini', 'https://generativelanguage.googleapis.com/v1beta/openai', 'gemini-3.1-flash-lite'];
  assert.deepEqual(fields(), gemini);
  p.type('llmGatewayApiKey', p.modelKey);
  await p.click('llmGatewayTestBtn');
  p.select('llmGatewayLanguageSelect', 'zh');
  assert.deepEqual(fields(), gemini);
  assert.equal(p.field('llmGatewayApiKey').value, p.modelKey);
  await p.click('llmGatewaySaveBtn');
  assert.equal(JSON.parse(p.local.getItem(cacheKey)).provider, 'gemini');
  assert.deepEqual(p.calls.map(call => call.route), [sessionPath, statusPath, '/llm/test', '/llm/config/save']);
  p.checkStorage();
});

test('workspace setup shortcuts do not switch or relabel an existing provider until saved', async () => {
  const p = await openPage('http://localhost/');
  const before = p.local.getItem(cacheKey);
  for (const provider of ['gemini', 'openai_compatible']) {
    p.select('modelSelect', 'setup:' + provider);
    assert.ok(p.inGateway());
    assert.equal(p.field('llmGatewayProvider').value, provider);
    assert.equal(p.field('llmGatewayApiKey').value, '');
    assert.equal(p.field('modelSelect').value, 'kimi');
    await p.click('llmGatewayCancelBtn');
    assert.ok(!p.inGateway());
    assert.equal(p.field('llmGatewayProvider').value, 'kimi');
    assert.equal(p.local.getItem(cacheKey), before);
  }
  assert.deepEqual(p.calls.map(call => call.route), [sessionPath, statusPath]);
  p.checkStorage();
});

test('model setup only offers to reuse a saved key for the selected service and leaves the field empty', async () => {
  const page = await openPage('http://localhost/');
  await page.click('llmReconfigureBtn');
  const key = page.field('llmGatewayApiKey');
  const url = page.field('llmGatewayBaseUrl').value;
  assert.match(key.placeholder, /Saved key/);
  assert.equal(key.value, '');
  assert.equal(page.field('llmGatewayCloudBtn').getAttribute('aria-pressed'), 'true');
  page.type('llmGatewayBaseUrl', 'https://example.com/v1');
  assert.doesNotMatch(key.placeholder, /Saved key/);
  page.type('llmGatewayBaseUrl', url);
  page.type('llmGatewayProvider', 'other');
  assert.doesNotMatch(key.placeholder, /Saved key/);
  page.type('llmGatewayProvider', 'kimi');
  page.select('llmGatewayLanguageSelect', 'zh');
  assert.match(key.placeholder, /已保存密钥/);
  await page.click('llmGatewayLocalBtn');
  assert.equal(page.field('llmGatewayLocalBtn').getAttribute('aria-pressed'), 'true');
  assert.equal(page.field('llmGatewayCloudBtn').getAttribute('aria-pressed'), 'false');
  assert.match(key.placeholder, /可留空/);
  assert.equal(key.value, '');
  assert.deepEqual(page.calls.map(call => call.route), [sessionPath, statusPath]);
  page.checkStorage();
});

test('local model setup can switch languages after testing without another test or changing credentials', async () => {
  const page = await openPage('http://localhost/', { config: null });
  await page.click('llmGatewayLocalBtn');
  assert.equal(page.field('llmGatewayProviderTitle').textContent, 'Local model services');
  page.type('llmGatewayApiKey', page.modelKey);
  await page.click('llmGatewayTestBtn');
  assert.match(page.field('llmGatewayStatus').textContent, /^Connection successful: Local \/ ollama/);
  page.select('llmGatewayLanguageSelect', 'zh');
  assert.equal(page.field('llmGatewayProviderTitle').textContent, '本地模型服务');
  assert.match(page.field('llmGatewayStatus').textContent, /^真实测试通过：本地 \/ ollama/);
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
    ["attachment; filename*=UTF-8''broken%ZZ", 'Extraction_Results'],
    ["attachment; filename=\"fallback.xlsx\"; filename*=UTF-8''broken%ZZ", 'fallback.xlsx'],
    ["attachment; filename*=UTF-8''" + encodeURIComponent('报表.xlsx'), '报表.xlsx']
  ]) {
    page.evaluate(`apiFetch = async () => ({ ok: true, headers: new Headers({
      'Content-Disposition': ${JSON.stringify(disposition)}
    }), blob: async () => new Blob() })`);
    await page.evaluate('downloadResult("/export/excel")');
    assert.equal(anchor.download, expected);
  }
});

test('downloads release temporary links and URLs after setup failures and defer only successful revocation', async () => {
  const page = await openPage('http://localhost/');
  const win = page.evaluate('window');
  const revoked = [], timers = [], removed = [];
  let phase;
  win.URL = class extends URL {
    static createObjectURL() { return 'blob:' + phase; }
    static revokeObjectURL(url) { revoked.push(url); }
  };
  win.apiFetch = async () => ({ok:true,headers:new Headers(),blob:async()=>new Blob(['test'])});
  win.setTimeout = (callback,delay) => timers.push({callback,delay});
  page.document.createElement = () => ({
    click() { if (phase === 'click') throw new Error('click failed'); },
    remove() { removed.push(phase); this.href = ''; }
  });
  page.document.body.appendChild = () => { if (phase === 'append') throw new Error('append failed'); };
  for (phase of ['append','click']) {
    await assert.rejects(page.evaluate('downloadResult("/export/excel")'),new RegExp(phase + ' failed'));
  }
  assert.deepEqual(revoked,['blob:append','blob:click']);
  assert.equal(timers.length,0);
  phase = 'ok';
  await page.evaluate('downloadResult("/export/excel")');
  assert.deepEqual(removed,['append','click','ok']);
  assert.deepEqual(timers.map(t => t.delay),[60000]);
  assert.deepEqual(revoked,['blob:append','blob:click']);
  timers[0].callback();
  assert.deepEqual(revoked,['blob:append','blob:click','blob:ok']);
});

test('stale downloads cancel unread bodies without replacing the current result or surfacing cancellation failures', async () => {
  const page = await openPage('http://localhost/');
  const win = page.evaluate('window');
  let finish, cancelled = 0;
  win.apiFetch = () => new Promise(resolve => { finish = resolve; });
  for (const fail of [false,true]) {
    win.isCurrent = true;
    const pending = page.evaluate('downloadResult("/export/excel", null, () => isCurrent)');
    win.isCurrent = false;
    finish({body:{async cancel() { cancelled++; if (fail) throw new Error('already closed'); }},
      blob:()=>assert.fail('stale response was read')});
    await pending;
  }
  assert.equal(cancelled,2);
  assert.deepEqual(page.dialogs,[]);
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

test('batch file filters and progress remain independent of retry and export scope', async () => {
  const p = await openPage('http://localhost/');
  p.evaluate(`
    activeRun = { jobs: [
      {task_id: "a", file: {name: "Beijing.xlsx"}, result: {status: "parsed"}},
      {task_id: "b", file: {name: "two.pdf"}, result: {status: "error", details: {error: "Run OCR"}}},
      {task_id: "c", file: {name: "three.txt"}, result: null}
    ] };
    runState = "running";
    refreshBatchFeedback();
  `);
  const list = p.field('batchFailures');
  assert.equal(p.field('batchProgress').value, 2);
  assert.equal(p.field('batchProgress').max, 3);
  assert.match(list.textContent, /Beijing\.xlsx.*Succeeded/);
  p.select('batchStatusFilter', 'failed');
  assert.equal(list.textContent, 'two.pdf — Failed · Run OCR');
  p.type('batchFileSearch', 'ocr');
  assert.match(list.textContent, /two\.pdf/);
  p.select('batchStatusFilter', 'succeeded');
  assert.match(list.textContent, /No files match/);
  p.type('batchFileSearch', 'BEIJING');
  p.select('languageSelect', 'zh');
  assert.equal(list.textContent, 'Beijing.xlsx — 成功');
  assert.match(p.field('batchMatchCount').textContent, /1 \/ 3/);
  p.evaluate('activeRun.jobs[2].result = {status: "completed"}; runState = "error"; refreshBatchFeedback()');
  assert.equal(p.field('batchProgress').value, 3);
  assert.equal(p.field('retryFailedBtn').disabled, false);
  assert.match(p.field('exportSuccessfulBtn').textContent, /成功的 2 个文件/);
  p.evaluate('activeRun.restored = true; activeRun.templateName = "form.xlsx"; refreshBatchFeedback()');
  assert.ok(p.field('retryFailedBtn').disabled && p.field('exportSuccessfulBtn').disabled);
  p.evaluate('activeRun.jobs[1].result.readError = "offline"; activeOutputTemplateFile = {}; refreshBatchFeedback()');
  assert.ok(!p.field('retryFailedBtn').disabled && !p.field('exportSuccessfulBtn').disabled);
});

test('large trace tables page lazily and preserve task-local row identities through edits', async () => {
  const p = await openPage('http://localhost/');
  const table = p.field('traceDataList');
  const editorCalls = [];
  Object.assign(p.evaluate('window'), {
    renderRowsTable(columns, rows) { editorCalls.push([columns.length, rows.length, rows.at(-1).City]); },
    activatePreviewEditTable() {},
  });
  p.evaluate(`
    currentTaskIds = ["first", "second"];
    currentResults = currentTaskIds.map((task_id, batch) => {
      const rows = Array.from({length: 121}, (_, i) => ({City: task_id + i, Value: i || false}));
      const trace_items = rows.flatMap((row, row_index) =>
        Object.entries(row).map(([field, value]) => ({field, value, row_index, id: field + row_index})));
      return {task_id, result: {mode: "rows", rows, trace_items, source_file: batch + "%done.xlsx"}};
    });
    renderResults();
  `);
  assert.deepEqual(editorCalls, []);
  assert.match(table.innerHTML, /Page 1 of 5/);
  assert.match(table.innerHTML, /1–50 \/ 242/);
  assert.equal((table.innerHTML.match(/data-trace-index=/g) || []).length, 100);
  assert.ok(!table.innerHTML.includes('second120'));
  assert.equal(p.evaluate('currentTraceItems.filter(t => t.__trace_confidence_runtime).length'), 100);
  p.evaluate('setTraceDataPage(1)');
  assert.match(table.innerHTML, /51–100 \/ 242/);
  p.type('traceSearchInput', 'second120');
  const matches = p.evaluate('runTraceLocatorSearch({locateFirst: false})');
  assert.equal(matches[0].traceIndex, 482);
  p.evaluate('locateVisibleTraceSearchMatch(0)');
  assert.match(table.innerHTML, /Page 5 of 5/);
  assert.match(table.innerHTML, /second120/);
  assert.match(table.innerHTML, /data-zh="第 5 \/ 5 页/);
  assert.equal(p.evaluate('updateTraceItemValue(482, "changed")'), true);
  assert.equal(p.evaluate('currentResults[0].result.rows[120].City'), 'first120');
  assert.equal(p.evaluate('currentResults[1].result.rows[120].City'), 'changed');
  assert.equal(p.evaluate('currentResults[0].result.trace_items[240].value'), 'first120');
  assert.equal(p.evaluate('currentResults[1].result.trace_items[240].value'), 'changed');
  assert.equal(p.evaluate('currentRowData.length'), 242);
  p.evaluate('showPanel("previewPanel")');
  assert.deepEqual(editorCalls, [[2, 242, "changed"]]);
  assert.match(p.evaluate('buildDirectExportUrl("xlsx")'), /task_ids=first%2Csecond/);
});

test('thousands of legacy rows without trace metadata are searchable and exportable in full', async () => {
  const p = await openPage('http://localhost/');
  p.evaluate(`
    const rows = Array.from({length: 3001}, (_, i) => ({Name: "Name" + i, Value: i}));
    currentResults = [{task_id: "large", result: {mode: "rows", rows}}];
    renderResults();
  `);
  const table = p.field('traceDataList');
  assert.match(table.innerHTML, /Page 1 of 61/);
  assert.equal((table.innerHTML.match(/data-trace-index=/g) || []).length, 100);
  assert.equal(p.evaluate('findTraceSearchMatches("Name3000")[0].traceIndex'), 6000);
  p.evaluate('setTraceDataPage(60)');
  assert.match(table.innerHTML, /Name3000/);
  assert.equal(p.evaluate('currentResults[0].result.rows.length'), 3001);
  assert.equal(p.evaluate('currentResults[0].result.trace_items'), undefined);
  assert.equal(p.evaluate('buildCurrentResultEditorHtml().includes("Name3000")'), true);
});

test('flat trace pages preserve zero and false, reset the page for replacement results', async () => {
  const p = await openPage('http://localhost/');
  const table = p.field('traceDataList');
  p.evaluate(`
    currentTraceItems = Array.from({length: 52}, (_, i) => ({field: "x" + i, value: i === 50 ? 0 : false}));
    setTraceDataPage(999);
  `);
  assert.match(table.innerHTML, /data-trace-index="50"/);
  assert.match(table.innerHTML, /trace-data-value">0</);
  assert.match(table.innerHTML, /trace-data-value">false</);
  p.evaluate('currentTraceItems = [{field:"Replaced", value:"fresh"}]; renderTraceDataTable()');
  assert.match(table.innerHTML, /fresh/);
  assert.equal(p.evaluate('traceDataPageIndex'), 0);
  assert.equal(p.evaluate('getTraceTableView().pageByItem.has(50)'), false);
});

const businessStorage = 'a23.business.rules.v1';
const orderRules = {version:1,name:'Order <A>',rules:[
  {type:'required',column:'Client'},
  {type:'range',column:'Units',min:0,max:10},
  {type:'sum',column:'Paid',parts:['Base','Tax'],tolerance:0.01},
  {type:'date',column:'When',format:'YYYY-MM-DD'},
  {type:'regex',column:'Reference',pattern:'^[A-Z]{2}\\d{4}$'}
]};

test('business rules check exact fields and decimal sums, preserving source values and document boundaries', async () => {
  const p = await openPage('http://localhost/');
  const business = p.evaluate('businessRules');
  const good = {Client:false,Units:0,Base:'¥1,200.10',Tax:0.2,Paid:'1200.30',When:'2024-02-29',Reference:'AB0007'};
  const rows = [
    {taskId:'one',data:good},
    {taskId:'one',data:{...good,Client:' ',Units:11,Paid:'1200.32',When:'2023-02-29',Reference:'AB0007!'}},
    {taskId:'two',data:{Units:10}}, {taskId:'two',data:{Units:'9x'}}
  ];
  const snapshot = structuredClone(rows);
  const index = business.create(rows,orderRules.rules);
  assert.equal(index.issues(0).length,0);
  assert.deepEqual(Array.from(index.issues(1), i => i.column),['Client','Units','Paid','When','Reference']);
  assert.ok(index.issues(1).every(i => i.code === 'business' && i.zh && i.en));
  assert.match(index.issues(2)[0].en,/missing from this document/);
  assert.deepEqual(Array.from(index.issues(3), i => i.column),['Units']);
  assert.deepEqual(rows,snapshot);
  assert.equal(index.update(1,{taskId:'one',data:{...good,Paid:'1200.31'}}).size,1);
  assert.equal(index.issues(1).length,0);
  assert.deepEqual(rows,snapshot);
  const money = business.create([{taskId:'t',data:{x:'9007199254740993.01',y:'0.02',z:'9007199254740993.04'}}],
    [{type:'sum',column:'z',parts:['x','y']}]);
  assert.equal(money.issues(0).length,1);
  for (const [format,value] of [['YYYY/MM/DD','2024/02/29'],['YYYY年MM月DD日','2024年02月29日'],
    ['DD/MM/YYYY','29/02/2024'],['MM/DD/YYYY','02/29/2024'],['YYYYMMDD','20240229'],['YYYY.MM.DD','2024.02.29']]) {
    const check = business.create([{taskId:'x',data:{x:value}},{taskId:'x',data:{x:'2024-02-29'}}],
      [{type:'date',column:'x',format}]);
    assert.equal(check.issues(0).length,0);
    assert.equal(check.issues(1).length,1);
  }
});

test('vertical business sums track dependent cells only and flag missing fields once per document', async () => {
  const p = await openPage('http://localhost/');
  const rows = p.evaluate('resultQuality.records')([
    {task_id:'t',result:{fields:{Client:'Acme',Base:0.1,Tax:0.2,Paid:0.3}}},
    {task_id:'u',result:{fields:{Base:7,Tax:2,Paid:11}}}
  ]);
  const index = p.evaluate('businessRules.create')(rows,orderRules.rules);
  const issues = () => Array.from(rows,(_,i) => index.issues(i).length);
  assert.deepEqual(issues(),[0,0,0,0,1,0,1]);
  const changed = index.update(2,{...rows[2],data:{Tax:0.5}});
  assert.deepEqual(Array.from(changed),[2,3]);
  assert.deepEqual(issues(),[0,0,0,1,1,0,1]);
  index.update(3,{...rows[3],data:{Paid:0.6}});
  assert.deepEqual(issues(),[0,0,0,0,1,0,1]);
});

test('subtotal edits touch only dependent summaries and rebuild boundaries when a marker changes', async () => {
  const p = await openPage('http://localhost/');
  const make = (taskId,Item,Price) => ({taskId,data:{Item,Price}});
  const rows = [make('a','first',0.1), make('a','second',0.2), make('a','Sub',0.3),
    make('a','more',3), make('a','Sub',3), make('a','All',3.3),
    make('b','other',5), make('b','All',6)];
  const rule = {type:'subtotal',column:'Price',label:'Item',subtotal:'Sub',total:'All'};
  const create = p.evaluate('businessRules.create');
  const index = create(rows,[rule]);
  const flags = object => rows.flatMap((_,i) => object.issues(i).length ? [i] : []);
  assert.deepEqual(flags(index),[7]);
  function replace(i,row) {
    const affected = [...index.update(i,row)].sort((a,b) => a-b);
    rows[i] = row;
    assert.deepEqual(flags(index),flags(create(rows,[rule])));
    return affected;
  }
  assert.deepEqual(replace(1,make('a','second',0.4)),[1,2,5]);
  assert.deepEqual(flags(index),[2,5,7]);
  assert.deepEqual(replace(2,make('a','Sub',0.5)),[2]);
  assert.deepEqual(flags(index),[5,7]);
  replace(5,make('a','All',3.5));
  assert.deepEqual(flags(index),[7]);
  replace(3,make('a','more','bad'));
  assert.match(index.issues(4)[0].en,/Cannot verify/);
  assert.match(index.issues(5)[0].zh,/无法核对/);
  assert.deepEqual(replace(2,make('a','detail',0.4)),[2,4,5]);
  replace(3,make('a','more','2.1'));
  assert.deepEqual(flags(index),[5,7]);
  assert.deepEqual(replace(6,make('b','other',6)),[6,7]);
  assert.deepEqual(flags(index),[5]);
});

test('business pattern matcher handles bounded classes and hostile repetition without accepting unsafe syntax', async () => {
  const p = await openPage('http://localhost/');
  const engine = p.evaluate('businessRules');
  const pattern = value => ({type:'regex',column:'Code',pattern:value});
  function matches(regex,code) {
    return !engine.create([{taskId:'t',data:{Code:code}}],[pattern(regex)]).issues(0).length;
  }
  assert.ok(matches('^[A-Z]{1,3}-?\\d+$','ABC-012'));
  assert.ok(matches('^[\\u4e00-\\u9fff]+\\s\\w+$','业务 A_9'));
  assert.ok(matches('a*a?ab','aaab'));
  assert.ok(matches('[^0-9]+\\.txt','a.txt'));
  assert.ok(!matches('[^0-9]+\\.txt','a0.txt'));
  assert.ok(!matches('a+', 'a'.repeat(1025)));
  assert.ok(!matches('a*'.repeat(50) + 'b','a'.repeat(1024)));
  for (const expr of ['(a+)+$', '(?=x)', '(a|aa)+', 'x|y', '\\1', '[z-a]', '[', '\\', 'a{3,2}',
    'a{9999}', 'x++', '^$', '\\p{Any}', 'x'.repeat(129)]) {
    assert.throws(() => engine.validateRule(pattern(expr)),/Unsupported pattern/);
  }
  for (const rule of [{type:'range',column:'x',max:Infinity},{type:'range',column:'x',min:5,max:0},
    {type:'range',column:'x',min:''},{type:'sum',column:'x',parts:['x']},{type:'sum',column:'x',parts:['y'],tolerance:-1},
    {type:'subtotal',column:'x',label:'z',subtotal:'a',total:'a'}, {type:'date',column:'x',format:'YY'},
    {type:'required',column:'__proto__'}, {type:'required',column:'x',code:'alert(1)'}, {type:'constructor',column:'x'}]) {
    assert.throws(() => engine.validateRule(rule));
  }
  assert.throws(() => engine.validate({...orderRules,rules:Array(33).fill(orderRules.rules[0])}),/32/);
  assert.throws(() => engine.validate({...orderRules,rules:Array(2).fill(orderRules.rules[0])}),/duplicate/);
});

async function importBusiness(page, value) {
  const input = page.field('businessImportFile');
  input.files = [new Blob([typeof value === 'string' ? value : JSON.stringify(value)])];
  input.dispatchEvent(new Event('change'));
  await tick();
}
function editBusinessList(page, data) {
  const list = page.field('businessList');
  list.dataset = data;
  list.dispatchEvent(new Event('click'));
}

test('named business rules save independently, activate on demand, persist across reload and disable explicitly', async () => {
  const p = await reviewEditor([{task_id:'t',result:{mode:'rows',rows:[{Client:'',Units:12}]}}]);
  p.type('businessName','Sales <A>');
  p.type('businessColumn','Client');
  await p.click('businessAdd');
  p.select('businessType','range');
  p.type('businessColumn','Units');
  p.type('businessMin','0');
  p.type('businessMax','10');
  await p.click('businessAdd');
  await p.click('businessSave');
  assert.match(p.field('businessSets').innerHTML,/Sales &lt;A&gt;/);
  assert.equal(p.evaluate('activeBusinessRules().length'),0);
  assert.equal(JSON.parse(p.local.getItem(businessStorage)).sets.length,1);
  await p.click('businessApply');
  assert.equal(p.evaluate('activeBusinessRules().length'),2);
  assert.match(p.list(),/Client.*required.*Units.*in range/);
  p.select('languageSelect','zh');
  assert.match(p.list(),/Client.*必填.*Units.*范围/);
  assert.match(p.field('businessActive').textContent,/已启用 Sales <A>/);
  editBusinessList(p,{edit:'1'});
  assert.equal(p.field('businessMax').value,'10');
  p.type('businessMax','15');
  await p.click('businessAdd');
  assert.equal(p.evaluate('activeBusinessRules()[1].max'),10);
  await p.click('businessSave');
  assert.match(p.dialogs.pop(),/覆盖/);
  assert.equal(JSON.parse(p.local.getItem(businessStorage)).sets[0].rules[1].max,10);
  const restored = await openPage('http://localhost/',{savedStorage:p.local});
  assert.equal(restored.evaluate('activeBusinessRules()[1].max'),10);
  await restored.click('businessDisable');
  assert.equal(restored.evaluate('activeBusinessRules().length'),0);
  assert.equal(JSON.parse(p.local.getItem(businessStorage)).active,null);
  restored.evaluate('window').confirm = () => true;
  await restored.click('businessDelete');
  assert.equal(restored.local.getItem(businessStorage),null);
});

test('row and column sums work together and changing the expected amount reopens a confirmed total', async () => {
  const p = await reviewEditor([{task_id:'t',result:{mode:'rows',rows:[
    {Item:'p1',Base:'1.10',Duty:'0.01',Paid:'1.11'},
    {Item:'Sub',Paid:'1.11'}, {Item:'All',Paid:'1.12'}
  ]}}]);
  await importBusiness(p,{name:'Invoice',version:1,rules:[
    {type:'sum',column:'Paid',parts:['Base','Duty']},
    {type:'subtotal',column:'Paid',label:'Item',subtotal:'Sub',total:'All'}
  ]});
  await p.click('businessApply');
  assert.match(p.list(),/All differs from the detail sum of 1\.11/);
  assert.doesNotMatch(p.list(),/component/);
  p.confirmRow(2);
  assert.equal(p.rows[2].cells[3].dataset.qmark,'reviewed');
  p.edit(0,3,'1.15');
  assert.match(p.list(),/Expected Base \+ Duty = 1\.11/);
  assert.match(p.list(),/Sub differs from the detail sum of 1\.15/);
  assert.match(p.list(),/All differs from the detail sum of 1\.15/);
  assert.equal(p.rows[2].cells[3].dataset.qmark,'pending');
  p.edit(1,3,'1.15');
  assert.doesNotMatch(p.list(),/Sub differs|Check the total and each component/);
  assert.doesNotMatch(p.local.getItem(businessStorage),/1\.15|1\.11|p1/);
});

test('business form builds every format and total rule, loads named sets and rejects unsafe local input', async () => {
  const p = await openPage('http://localhost/');
  p.type('businessName','First');
  p.select('businessType','date');
  p.type('businessColumn','Due');
  p.select('businessFormat','YYYY/MM/DD');
  await p.click('businessAdd');
  p.select('businessType','regex');
  p.type('businessColumn','Reference');
  p.type('businessPattern','(a+)+$');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/Unsupported pattern/);
  p.type('businessPattern','^A\\d{3}$');
  await p.click('businessAdd');
  p.select('businessType','sum');
  p.type('businessColumn','Paid');
  p.type('businessParts','Base，Duty');
  p.type('businessTolerance','0.01');
  await p.click('businessAdd');
  p.select('businessType','subtotal');
  p.type('businessColumn','Paid');
  p.type('businessLabel','Item');
  p.type('businessTotal','All');
  p.type('businessSubtotal','Part');
  await p.click('businessAdd');
  await p.click('businessSave');
  const saved = JSON.parse(p.local.getItem(businessStorage)).sets[0];
  assert.deepEqual(saved.rules,[
    {type:'date',column:'Due',format:'YYYY/MM/DD'},
    {type:'regex',column:'Reference',pattern:'^A\\d{3}$'},
    {type:'sum',column:'Paid',parts:['Base','Duty'],tolerance:0.01},
    {type:'subtotal',column:'Paid',label:'Item',subtotal:'Part',total:'All',tolerance:0}
  ]);
  editBusinessList(p,{remove:'2'});
  p.type('businessName','Second');
  await p.click('businessSave');
  p.select('businessSets','0');
  await p.click('businessLoad');
  assert.equal(p.field('businessName').value,'First');
  assert.match(p.field('businessList').innerHTML,/Base \+ Duty/);
  assert.equal(p.evaluate('activeBusinessRules().length'),0);
});

test('business JSON import requires review, rejects malformed files, exports definitions only, handles unavailable storage', async () => {
  const p = await openPage('http://localhost/');
  await importBusiness(p,orderRules);
  assert.equal(p.evaluate('activeBusinessRules().length'),0);
  assert.equal(p.local.getItem(businessStorage),null);
  assert.equal(p.field('businessName').value,orderRules.name);
  const scope = p.evaluate('window');
  let exported;
  scope.URL = class extends URL {
    static createObjectURL(blob) { exported = blob; return 'blob:local'; }
    static revokeObjectURL() {}
  };
  scope.setTimeout = callback => callback();
  p.document.createElement = () => ({click() {},remove() {}});
  await p.click('businessExport');
  assert.deepEqual(JSON.parse(await exported.text()),orderRules);
  await p.click('businessSave');
  const before = p.local.getItem(businessStorage);
  for (const input of ['bad json', ' '.repeat(65537),{...orderRules,version:2},{...orderRules,api_key:p.modelKey},
    {...orderRules,rules:[{type:'regex',pattern:'(a+)+$',column:'Client'}]}]) {
    await importBusiness(p,input);
    assert.ok(p.field('businessStatus').classes.has('failed'));
    assert.equal(p.local.getItem(businessStorage),before);
    assert.equal(p.field('businessName').value,orderRules.name);
  }
  p.select('languageSelect','zh');
  assert.match(p.field('businessStatus').textContent,/正则格式/);
  scope.localStorage = {setItem(){throw new Error('unavailable');}};
  await p.click('businessApply');
  assert.equal(p.evaluate('activeBusinessRules().length'),orderRules.rules.length);
  assert.match(p.field('businessStatus').textContent,/仅本页有效/);
  assert.equal(p.local.getItem(businessStorage),before);
});

test('quality checks explain missing fields, malformed values, empty and repeated records without scoring or rewriting them', async () => {
  const p = await openPage('http://localhost/');
  const good = { 'Name *': 'Alice', '金额（元）': '(￥1,200.10)', 'Invoice_Date': '2024-02-29', 'Qty': 0 };
  const items = [
    { task_id: 'one', result: { mode: 'rows', columns: Object.keys(good), rows: [
      good, {}, { source_file: 'ignored.txt' }, { 'Name *': ' ', '金额（元）': '12,00', Invoice_Date: '1900-02-29', Qty: '9a' },
      { ...good, '金额（元）': 'USD 0.00', Qty: '１，０００', Invoice_Date: '2000年2月29日' }
    ] } },
    { task_id: 'two', result: { mode: 'rows', rows: [{ Qty: '0', Invoice_Date: good.Invoice_Date, '金额（元）': good['金额（元）'], 'Name *': 'Alice ' }] } },
    { task_id: 'three', result: { mode: 'rows', rows: [{ City: 'Nanjing' }] } },
    { task_id: 'bad', result: { status: 'error', mode: 'rows', rows: [{}] } }
  ];
  const before = structuredClone(items);
  p.evaluate('window').samples = items;
  const issues = structuredClone(p.evaluate('resultQuality.check(samples)'));
  assert.deepEqual(issues.map(i => [i.index, i.column, i.code]), [
    [1, '', 'empty'], [2, '', 'empty'], [3, 'Name *', 'missing'], [3, '金额（元）', 'amount'],
    [3, 'Invoice_Date', 'date'], [3, 'Qty', 'number'], [5, '', 'duplicate']
  ]);
  assert.deepEqual(issues.at(-1), {taskId:'two', row:0, index:5, column:'', code:'duplicate', matchTaskId:'one', matchRow:0});
  assert.ok(issues.every(issue => !('confidence' in issue || 'score' in issue)));
  assert.deepEqual(items, before);
  assert.deepEqual(p.calls.map(r => r.route), [sessionPath, statusPath]);
});

const financeCases = require('./finance_cases.json');
const goldenVersion = financeCases.engine_version;

function auditFixture() {
  const data = financeCases.audit;
  return {...data,expected:{...data.expected,source:'current',engine_version:goldenVersion,sha256:'a'.repeat(64)}};
}

test('installment breakdown isolates the selected file, requires consent and explains the golden ledger in both languages', async () => {
  const {columns,rows,rule,expected,allocations}=auditFixture();
  const active={version:1,name:'local only',rules:[{type:'required',column:'ID'},rule]};
  const ledger=rows.map(values=>Object.fromEntries(columns.map((k,i)=>[k,values[i]])));
  const p=await reviewEditor([
    {task_id:'one',result:{mode:'rows',rows:ledger}},
    {task_id:'two',result:{mode:'rows',rows:[{...ledger[0],ID:'private'}]}}
  ],{savedStorage:storage([[businessStorage,JSON.stringify({sets:[active],active})]])});
  const sent=[];
  revisionPage(p, async (url,opts)=>{
    const body=JSON.parse(opts.body);
    sent.push([new URL(url).pathname,body]);
    return {version:0,audit:body.audit.view==='entries' ? expected :
      {...expected,view:'allocations',total:allocations.length,entries:allocations}};
  });
  const panel=p.field('financeAuditPanel'), grid=p.field('financeAuditScroll');
  p.evaluate('window').confirm=()=>false;
  await p.click('qualityAudit');
  assert.notEqual(p.field('qualityAudit').getAttribute('aria-expanded'),'true');
  assert.equal(sent.length,0);
  p.evaluate('window').confirm=()=>true;
  assert.match(p.list(),/data-qaudit="0"/);
  p.field('qualityIssues').dataset={qaudit:'0'};
  await p.click('qualityIssues');
  assert.deepEqual(sent,[['/task/one/result/quality',{version:0,changes:[],rules:[{...rule,tolerance:0}],offset:0,limit:10,
    audit:{row:0,rule:0,view:'entries',source:'current'}}]]);
  assert.match(p.field('financeAuditTotals').innerHTML,/Net paid.*80.*Due to date.*100.*Unpaid after grace.*20/);
  assert.match(p.field('financeAuditBasis').textContent,/latest available receipts.*carry forward.*same-day ties/);
  assert.match(grid.innerHTML,/2026-07-07.*Holidays.*2026-07-06.*Make-up workdays.*2026-07-04.*After review date/);
  p.select('languageSelect','zh');
  assert.match(grid.innerHTML,/宽限截止日.*计日依据.*补班日/);
  assert.match(p.field('financeAuditBasis').textContent,/净已付.*退款.*最近入账.*结转至后续付款.*原行序/);
  assert.match(p.field('financeAuditTotals').innerHTML,/到期应付.*100.*剩余欠付.*20/);
  await p.click('financeAuditAllocations');
  assert.match(grid.innerHTML,/付款行.*计划行.*分摊金额.*>5<.*>2<.*>30<.*>4<.*>1<.*>40</);
  assert.equal(sent.length,2);
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
  p.select('financeAuditFile','1');
  assert.equal(grid.innerHTML,'');
  p.type('financeAuditRow','2');
  await p.click('financeAuditCheck');
  assert.match(p.field('financeAuditStatus').textContent,/有效行号/);
  assert.equal(sent.length,2);
  p.edit(3,2,'66');
  assert.ok(panel.classes.has('hidden'));
  await p.click('qualityAudit');
  assert.deepEqual(sent.at(-1)[1].changes,[{row:3,field:'Paid',value:'66'}]);
  assert.match(p.field('financeAuditSummary').textContent,/含未保存修改/);
  assert.doesNotMatch(JSON.stringify(sent),/private|local only/);
});

test('targeted audit renders escaped payment IDs, translates reference rows and blocks incomplete downloads',async()=>{
  const {rule,columns,rows} = financeCases.targeted;
  const active = {version:1,name:'receipts',rules:[rule]};
  const ledger = rows.map(values => Object.fromEntries(columns.map((key,i) => [key,values[i]])));
  const p = await reviewEditor([{task_id:'one',result:{mode:'rows',rows:ledger}}],
    {savedStorage:storage([[businessStorage,JSON.stringify({sets:[active],active})]])});
  const {expected} = auditFixture();
  const row = expected.entries[0];
  const receipt = '<img src=x>';
  const linked = {...expected,targeted:true,refund_precision:2,reason:null,total:2,entries:[
    {...row,row:2,payment_id:receipt,refund_ref:null,refund_payment_row:null,refund_splits:[]},
    {...row,row:4,payment_id:null,refund_ref:receipt,refund_payment_row:2,refund:'10',
      refund_splits:[{payment_id:receipt,payment_row:2,amount:'10',before:'80',after:'70'}]}
  ]};
  const invalid = structuredClone(linked);
  invalid.entries[1].refund_payment_row = 999;
  const missing = {...linked};
  delete missing.targeted;
  const legacy = {...linked,engine_version:'1.1.0',entries:linked.entries.map(({refund_splits,...entry})=>entry)};
  delete legacy.refund_precision;
  const next = [linked,legacy,{...linked,view:'allocations',total:1,
    entries:[{payment_row:2,plan_row:0,amount:'60',payment_id:receipt}]},invalid,missing];
  revisionPage(p,async(_,opts)=>{
    const body = JSON.parse(opts.body);
    assert.equal(body.rules[0].refund_ref,'Original');
    return {version:0,audit:next.shift()};
  });
  p.evaluate('window').confirm=()=>true;
  await p.click('qualityAudit');
  const grid=p.field('financeAuditScroll');
  assert.match(grid.innerHTML,/Payment ID.*Refund reference.*Original payment row.*&lt;img src=x&gt;.*>3<\/td>/);
  assert.doesNotMatch(grid.innerHTML,/<img/);
  assert.match(p.field('financeAuditBasis').textContent,/Targeted refunds.*private/);
  p.select('languageSelect','zh');
  assert.match(grid.innerHTML,/付款流水号.*退款引用.*原付款行/);
  assert.match(p.field('financeAuditBasis').textContent,/定向退款.*妥善保管/);
  await p.click('financeAuditCheck');
  assert.match(grid.innerHTML,/&lt;img src=x&gt;.*>3<\/td>/);
  assert.doesNotMatch(grid.innerHTML,/refund-parts/);
  await p.click('financeAuditAllocations');
  assert.match(grid.innerHTML,/分摊金额.*付款流水号.*&lt;img src=x&gt;/);
  for (let i=0;i<2;i++) {
    await p.click('financeAuditCheck');
    assert.equal(grid.innerHTML,'');
    assert.match(p.field('financeAuditStatus').textContent,/明细不完整/);
    assert.ok(p.field('financeAuditJson').disabled && p.field('financeAuditCsv').disabled);
  }
  assert.equal(next.length,0);
});

function splitAuditData({columns,rows,splits},exact) {
  const ledger = rows.map(values => Object.fromEntries(columns.map((key,i) => [key,values[i]])));
  const {expected} = auditFixture();
  const entries = [...new Set(splits.map(([row])=>row))].map(row => ({...expected.entries[0],row,payment_id:null,
    refund:String(ledger[row].Refund || -ledger[row].Paid),refund_ref:ledger[row].Original,refund_payment_row:null,
    refund_splits:splits.filter(([r])=>r===row).map(([,payment_row,payment_id,amount,before,after])=>
      ({payment_row,payment_id,amount,before,after,...(exact ? {requested:amount} : {})}))}));
  const good = {...expected,targeted:true,refund_precision:2,reason:null,total:entries.length,entries};
  return {ledger,entries,good};
}

async function splitAuditEditor(data,exact=false) {
  const active = {version:1,name:'split',rules:[data.rule]};
  const {ledger,entries,good} = splitAuditData(data,exact);
  const p = await reviewEditor([{task_id:'one',result:{mode:'rows',rows:ledger}}],
    {savedStorage:storage([[businessStorage,JSON.stringify({sets:[active],active})]])});
  const masked = structuredClone(good);
  for (const item of masked.entries) {
    item.refund_ref='[Redacted]';
    item.refund_splits.forEach(part => {part.payment_id='[Redacted]';});
  }
  const next = [good,masked];
  revisionPage(p,async()=>({version:0,audit:next.shift()}));
  p.evaluate('window').confirm=()=>true;
  return {p,entries,good,next,grid:p.field('financeAuditScroll')};
}

async function rejectRefundDetails(p,grid,next) {
  assert.ok(next.length);
  const attempts = next.length;
  for (let i=0;i<attempts;i++) {
    await p.click('financeAuditCheck');
    assert.equal(grid.innerHTML,'');
    assert.match(p.field('financeAuditStatus').textContent,/明细不完整/);
    assert.ok(p.field('financeAuditJson').disabled && p.field('financeAuditCsv').disabled);
  }
  assert.equal(next.length,0);
}

test('ordered refund details show exact debits in both languages and reject inconsistent server splits',async()=>{
  const {p,entries,good,next,grid} = await splitAuditEditor(financeCases.split);
  const legacy = {...good,engine_version:'1.2.0'};
  delete legacy.refund_precision;
  next.push(legacy);
  for (const patch of [{amount:'60.500000000000001'},{before:'-60.5'},{after:'1'},{payment_row:2},
                       {payment_id:'=A-01'},{payment_id:'<img src=x>'}]) {
    const broken = structuredClone(good);
    Object.assign(broken.entries[0].refund_splits[0],patch);
    next.push(broken);
  }
  for (const refund_splits of [undefined,[],entries[0].refund_splits.slice(0,1)]) {
    next.push({...good,entries:[{...entries[0],refund_splits},entries[1]]});
  }
  await p.click('qualityAudit');
  assert.equal(grid.innerHTML.match(/class="refund-parts"/g)?.length,2);
  assert.match(grid.innerHTML,/Refund breakdown · 2.*B-02.*Before .*60.5.*Applied .*60.5.*After .*0.*=A-01.*80.25.*10.25.*>70</);
  assert.match(grid.innerHTML,/>4, 3<\/td>.*>5, 3<\/td>/);
  p.select('languageSelect','zh');
  assert.match(grid.innerHTML,/退款冲减明细 · 2.*C-03.*原付款行 .*冲减前 .*30.25.*本次冲减 .*30.25.*冲减后 .*0/);
  assert.equal(p.field('financeAuditJson').disabled,false);
  await p.click('financeAuditCheck');
  assert.match(grid.innerHTML,/退款冲减明细 · 2.*\[Redacted\].*30.25/);
  assert.doesNotMatch(grid.innerHTML,/A-01|B-02|C-03/);
  await p.click('financeAuditCheck');
  assert.match(grid.innerHTML,/退款冲减明细 · 2.*B-02/);
  assert.doesNotMatch(grid.innerHTML,/指定金额/);
  await rejectRefundDetails(p,grid,next);
});

test('explicit refund audit checks every requested amount and blocks inconsistent reports including masked entries',async()=>{
  const {p,good,next,grid} = await splitAuditEditor(financeCases.exact,true);
  const single = structuredClone(good);
  const item = single.entries[0];
  const first = item.refund_splits[0];
  Object.assign(item,{refund:first.amount,refund_ref:first.payment_id+'='+first.amount,
    refund_payment_row:first.payment_row,refund_splits:[first]});
  next.push(single);
  const missingSource = structuredClone(single);
  Object.assign(missingSource.entries[0],{refund_ref:'[Redacted]',refund_payment_row:null});
  next.push(missingSource);
  for (const refund_precision of [undefined,1,3,-1,5,'2']) next.push({...good,refund_precision});
  for (const change of [
    x=>{delete x.refund_splits[0].requested;},
    x=>{delete x.refund_splits[1].requested;},
    x=>{x.refund_splits[1].requested='50.250';},
    x=>{x.refund_splits[0].requested='20.51';},
    x=>{x.refund_ref='B-02=20.49, =A-01=50.26';},
    x=>{x.refund_ref='B-02=20.500, =A-01=50.25';},
    x=>{x.refund_ref='B-02:20.50; =A-01';},
    x=>{x.refund_ref='[Redacted]'; x.refund_splits[1].after='0';},
    x=>{x.refund='70.74999999999999999';}
  ]) {
    const broken = structuredClone(good);
    change(broken.entries[0]);
    next.push(broken);
  }
  await p.click('qualityAudit');
  assert.match(grid.innerHTML,/Refund breakdown · 2.*B-02.*Before .*60.5.*Requested .*20.5.*Applied .*20.5.*After .*40/);
  assert.match(p.field('financeAuditSummary').textContent,/Refund decimal places 2/);
  assert.match(p.field('financeAuditBasis').textContent,/Specified amounts/);
  p.select('languageSelect','zh');
  assert.match(grid.innerHTML,/指定金额 .*50.25.*本次冲减 .*50.25.*冲减后 .*30/);
  assert.match(p.field('financeAuditSummary').textContent,/指定金额小数位 2/);
  await p.click('financeAuditCheck');
  assert.match(grid.innerHTML,/\[Redacted\].*指定金额 .*20.5/);
  assert.doesNotMatch(grid.innerHTML,/A-01|B-02|C-03/);
  await p.click('financeAuditCheck');
  assert.match(grid.innerHTML,/退款冲减明细 · 1.*B-02.*指定金额 .*20.5/);
  assert.ok(!p.field('financeAuditJson').disabled && !p.field('financeAuditCsv').disabled);
  await rejectRefundDetails(p,grid,next);
});

// This is the second refund of the shared exact ledger. Undo its own
// deductions when calculating availability, but retain the earlier refund.
function receiptChoices(edited=false) {
  const entries = (edited ? [[2,'=A-01','30','15.25'],[3,'B-02','40','25'],[4,'C-03','30.25',null]] :
    [[4,'C-03','30.25','10.25'],[3,'B-02','40','30'],[2,'=A-01','30',null]])
    .map(([payment_row,payment_id,available,selected])=>({payment_row,payment_id,available,selected}));
  return {view:'refunds',source:'current',sha256:'a'.repeat(64),engine_version:goldenVersion,
    rule:0,row:6,as_of:financeCases.exact.rule.as_of,currency:'CNY',refund_precision:2,
    refund:'40.25',entries,total:entries.length,offset:0,limit:50,reason:null,explicit:true,unchanged:!edited};
}

const refundChange = {row:6,field:'Original',value:'=A-01:15.25, B-02:25'};

// The Node fixture does not parse innerHTML. Give the rendered controls
// focus and input events without replacing the page's validation or handlers.
function refundControls(p) {
  const field = name => p.field('refund'+name);
  const panel = field('Editor'), choices = field('Choices'), audit = p.field('financeAuditScroll');
  const nodes = new Map();
  const focusable = control => Object.assign(control,{tabIndex:0,getClientRects:()=>[{}],
    focus() { p.document.activeElement=this; }});
  const first = focusable(field('Cancel')), last = focusable(field('Apply'));
  const opener = focusable(p.document.createElement('button'));
  opener.dataset.refundEdit = '6';
  panel.showModal = () => { panel.open=true; };
  panel.close = () => { panel.open=false; };
  panel.querySelectorAll = () => [first,...[...nodes.values()].filter(n=>n.tabIndex===0),last];
  let markup = '';
  Object.defineProperty(choices,'innerHTML',{
    get:()=>markup,
    set(value) {
      markup = value;
      nodes.clear();
      for (const [tag,kind,index] of value.matchAll(/<[^>]*data-refund-(check|input|left)="(\d+)"[^>]*>/g)) {
        const control = p.document.createElement(kind==='left' ? 'span' : 'input');
        control.dataset['refund'+kind[0].toUpperCase()+kind.slice(1)] = index;
        if (kind!=='left') {
          focusable(control);
          control.value = tag.match(/\bvalue="([^"]*)"/)?.[1] || '';
          control.disabled = /\sdisabled\b/.test(tag);
          control.checked = /\schecked\b/.test(tag);
        }
        nodes.set(kind+index,control);
      }
    }
  });
  choices.querySelector = selector => {
    const [,kind,index] = selector.match(/\[data-refund-(check|input|left)="(\d+)"\]/) || [];
    return nodes.get(kind+index);
  };
  function amount(index,value) {
    const node = nodes.get('input'+index);
    node.value = value;
    inputEvent(p,node,'input',{},choices);
  }
  function check(index,value) {
    const node = nodes.get('check'+index);
    node.checked = value;
    inputEvent(p,node,'change',{},choices);
  }
  return {panel,opener,first,last,field,amount,check,node:key=>nodes.get(key),
    edit() { check(4,false); amount(3,'25'); amount(2,'15.25'); },
    async open() {
      assert.match(audit.innerHTML,/data-refund-edit="6"/);
      inputEvent(p,opener,'click',{},audit);
      await tick();
    }};
}

async function openReceiptEditor() {
  const {p,good}=await splitAuditEditor(financeCases.exact,true);
  const controls = refundControls(p);
  const checks = [], saves = [], answers = [receiptChoices()];
  revisionPage(p, async(url,opts)=>{
    const body = JSON.parse(opts.body);
    if (new URL(url).pathname==='/results/revisions') {
      saves.push(...body.items);
      return {items:body.items.map(savedRevision)};
    }
    if (body.audit.view==='entries') return {version:0,audit:{...good,as_of:financeCases.exact.rule.as_of}};
    assert.equal(new URL(url).pathname,'/task/one/result/quality');
    checks.push(body);
    const audit = await answers.shift();
    if (audit instanceof Error) throw audit;
    return {version:0,audit};
  });
  await p.click('qualityAudit');
  return {p,checks,saves,answers,...controls};
}

test('refund editor recalculates exact cents and balances before one validated revision change',async()=>{
  const {p,open,panel,field,node,amount,check,checks,saves,answers,last,first} = await openReceiptEditor();
  await open();
  assert.equal(panel.open,true);
  assert.equal(p.document.activeElement,first);
  assert.equal(checks.length,1);
  assert.deepEqual(checks[0],{version:0,changes:[],offset:0,limit:50,rules:[{...financeCases.exact.rule,tolerance:0}],
    audit:{row:6,rule:0,source:'current',view:'refunds'}});
  const delta = () => field('Difference').textContent;
  assert.equal(node('input4').value,'10.25');
  assert.equal(node('input3').value,'30');
  assert.equal(delta(),'0');
  assert.equal(last.disabled,false);
  check(4,false);
  assert.equal(delta(),'10.25');
  assert.equal(last.disabled,true);
  amount(3,'25');
  assert.equal(delta(),'15.25');
  for (const value of ['0','-1','1e1','15.250','30.01','']) {
    amount(2,value);
    assert.equal(last.disabled,true,value);
    assert.equal(node('input2').getAttribute('aria-invalid'),String(!!value),value);
  }
  await p.click('refundApply');
  assert.equal(checks.length,1);
  assert.deepEqual(draftItems(p.local),[]);
  amount(2,'15.26');
  assert.equal(delta(),'-0.01');
  assert.ok(last.disabled);
  amount(2,'15.25');
  assert.equal(node('input2').getAttribute('aria-invalid'),'false');
  assert.ok(node('check2').checked);
  assert.equal(delta(),'0');
  assert.equal(node('left2').textContent,'14.75');
  assert.equal(node('left3').textContent,'15');
  assert.equal(last.disabled,false);
  answers.push(receiptChoices(true));
  await p.click('refundApply');
  assert.deepEqual(checks[1],{...checks[0],changes:[refundChange]});
  assert.equal(panel.open,false);
  assert.ok(p.field('financeAuditPanel').classes.has('hidden'));
  assert.equal(p.rows[6].cells[10].textContent,refundChange.value);
  assert.equal(p.rows[5].cells[10].textContent,financeCases.exact.rows[5][10]);
  assert.equal(saves.length,0);
  assert.deepEqual(draftItems(p.local)[0].changes,[refundChange]);
  await p.click('revisionSave');
  assert.equal(saves.length,1);
  assert.deepEqual(saves[0].changes,[refundChange]);
  assert.equal(saves[0].task_id,'one');
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
});

test('refund editor contains keyboard focus and respects composition, language switches and cancellation',async()=>{
  const {p,panel,open,opener,first,last,node,field,amount,checks} = await openReceiptEditor();
  const key = (target,key,extra={}) => inputEvent(p,target,'keydown',{key,...extra},panel);
  await open();
  assert.match(field('Choices').innerHTML,/Available 30\.25.*Refund amount.*After/);
  assert.ok(key(first,'Tab',{shiftKey:true}));
  assert.equal(p.document.activeElement,last);
  assert.ok(key(last,'Tab'));
  assert.equal(p.document.activeElement,first);
  const text=node('input4');
  text.focus();
  for (const flags of [{isComposing:true},{keyCode:229}]) {
    key(text,'Escape',flags);
    key(text,'Enter',flags);
    assert.ok(key(text,'Tab',flags));
    assert.equal(p.document.activeElement,text);
    assert.equal(panel.open,true);
  }
  inputEvent(p,text,'compositionstart');
  amount(4,'10.255');
  for (const k of ['Tab','Escape','Enter']) assert.ok(key(text,k));
  assert.equal(panel.open,true);
  assert.equal(field('Difference').textContent,'0');
  inputEvent(p,text,'compositionend');
  assert.equal(last.disabled,true);
  assert.match(field('Message').textContent,/decimal|precision/i);
  p.select('languageSelect','zh');
  assert.match(field('Message').textContent,/小数|精度/);
  assert.match(field('Choices').innerHTML,/可退 30\.25.*冲减金额.*冲减后/);
  assert.equal(node('input4').value,'10.255');
  assert.equal(last.disabled,true);
  assert.ok(key(node('input4'),'Escape'));
  assert.equal(panel.open,false);
  assert.equal(p.document.activeElement,opener);
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(checks.length,1);
});

test('refund editor refuses inconsistent candidate identity, scope, precision and available balances',async()=>{
  for (const corrupt of [
    a=>{a.sha256='b'.repeat(64);}, a=>{a.currency='USD';}, a=>{a.refund_precision=3;},
    a=>{a.engine_version='0.0.1';}, a=>{a.as_of='2026-07-09';},
    a=>{a.row=5;}, a=>{a.entries[0].available='10.24';}, a=>{a.entries[0].available='-1';},
    a=>{a.entries[2].payment_row=a.entries[1].payment_row;},
    a=>{a.entries[2].payment_id=a.entries[1].payment_id;},
    a=>{a.entries[2].payment_id='[Redacted]';}, a=>{a.entries[2].payment_id='A;B';}
  ]) {
    const {p,open,last,checks,answers}=await openReceiptEditor();
    corrupt(answers[0]);
    await open();
    assert.ok(last.disabled,String(corrupt));
    assert.match(p.field('refundMessage').textContent,/Payment details changed/);
    await p.click('refundApply');
    assert.equal(checks.length,1);
    assert.deepEqual(draftItems(p.local),[]);
  }
});

test('refund editor rejects altered server allocations, and late responses after cancel',async()=>{
  const {p,open,panel,edit,answers,checks,last} = await openReceiptEditor();
  const current = () => p.rows[6].cells[10].textContent;
  await open();
  edit();
  const wrong = receiptChoices(true);
  wrong.entries[0].selected = '15.26';
  wrong.entries[1].selected = '24.99';
  answers.push(wrong);
  await p.click('refundApply');
  assert.equal(current(),financeCases.exact.rows[6][10]);
  assert.deepEqual(draftItems(p.local),[]);
  assert.ok(panel.open);
  assert.match(p.field('refundMessage').textContent,/conflicts with an existing payment ID/);
  await p.click('refundCancel');
  let resolve;
  answers.push(new Promise(r=>{resolve=r;}));
  await open();
  assert.equal(last.disabled,true);
  await p.click('refundCancel');
  resolve(receiptChoices());
  await tick();
  assert.equal(panel.open,false);
  assert.equal(checks.length,3);
  assert.deepEqual(draftItems(p.local),[]);
});

test('refund editor repairs a missing reference without discarding other unsaved edits',async()=>{
  const {p,good} = await splitAuditEditor(financeCases.exact,true);
  const c=refundControls(p), requests=[];
  const missing = {...good,reason:'refund_ref',paid:null,entries:[],total:0,as_of:financeCases.exact.rule.as_of};
  const eligible = receiptChoices();
  eligible.entries.forEach(entry=>{entry.selected=null;});
  eligible.explicit=false;
  eligible.reason='refund_ref';
  revisionPage(p,async(_,opts)=>{
    const body=JSON.parse(opts.body);
    if (body.audit.view==='entries') return {version:0,audit:{...missing,row:body.audit.row}};
    requests.push(body);
    return {version:0,audit:requests.length===1 ? eligible : receiptChoices(true)};
  });
  p.edit(7,2,'16');
  p.edit(6,10,'');
  await p.click('qualityAudit');
  p.type('financeAuditRow','7');
  await p.click('financeAuditCheck');
  assert.ok(!p.field('financeAuditRepair').classes.has('hidden'));
  await p.click('financeAuditRepair');
  assert.equal(requests[0].audit.row,6);
  assert.equal(c.field('Difference').textContent,'40.25');
  assert.ok(c.last.disabled);
  c.amount(2,'15.25');
  c.amount(3,'25');
  await p.click('refundApply');
  const expected = [{row:7,field:'Paid',value:'16'},refundChange];
  assert.deepEqual(requests[1].changes,expected);
  assert.deepEqual(draftItems(p.local)[0].changes,expected);
  assert.equal(c.panel.open,false);
});

async function pagedRefundEditor() {
  const p=await serverPreview();
  const {ledger,good} = splitAuditData(financeCases.exact,true);
  const {columns,rule} = financeCases.exact;
  await p.reply('/task/one/result',{...pagedRows(),rows:ledger,columns});
  p.evaluate('window').rule=rule;
  p.evaluate('enabledBusinessSet={name:"refunds",rules:[rule]}');
  p.evaluate('window').confirm=()=>true;
  const c=refundControls(p);
  const path='/task/one/result/quality', body=()=>JSON.parse(p.requests[0].body);
  await p.click('resultPageReview');
  await p.reply(path,findings([]));
  await p.click('pageReviewAudit');
  await p.reply(path,{version:2,audit:{...good,as_of:rule.as_of}});
  await p.reply('/task/one/versions',{version:2,versions:[{version:2},{version:0}]});
  await c.open();
  return {p,c,path,body};
}

test('refund search waits for IME, ignores stale matches and preserves hidden edits on insufficient suggestions', async()=>{
  const {p,field,open,answers,checks,amount,node,last}=await openReceiptEditor();
  const search=field('Search'), only=field('Available');
  await open();
  assert.equal(only.checked,true);
  amount(4,'9.25');
  let resolve;
  answers.push(new Promise(r=>{resolve=r;}));
  inputEvent(p,search,'compositionstart');
  search.value='流';
  inputEvent(p,search,'input');
  assert.equal(checks.length,1);
  inputEvent(p,search,'compositionend');
  assert.equal(checks.at(-1).audit.search,'流');
  assert.ok(last.disabled);
  const initial=receiptChoices();
  const matches={...initial,total:1,entries:[initial.entries[1]]};
  answers.push(matches);
  search.value='  b-02 ';
  inputEvent(p,search,'input');
  await tick();
  assert.equal(checks.at(-1).audit.search,'b-02');
  resolve({...initial,total:0,entries:[]});
  await tick();
  assert.match(field('Count').textContent,/Matching payments: 1.*Selected: 2/);
  assert.equal(node('input3').value,'30');
  assert.equal(node('input4'),undefined);
  assert.equal(field('Difference').textContent,'1');
  answers.push({...matches,suggestions:[]});
  await p.click('refundSuggest');
  assert.equal(checks.at(-1).audit.suggest,true);
  assert.match(field('Message').textContent,/Previous amounts kept/);
  const exhausted={payment_id:'No money',payment_row:8,available:'0',selected:null};
  answers.push({...matches,total:2,entries:[...matches.entries,exhausted]});
  only.checked=false;
  inputEvent(p,only,'change');
  await tick();
  assert.equal(checks.at(-1).audit.available_only,false);
  assert.ok(node('check8').disabled && node('input8').disabled);
  answers.push(initial);
  search.value='';
  inputEvent(p,search,'input');
  await tick();
  assert.equal(node('input4').value,'9.25');
  assert.equal(field('Difference').textContent,'1');
  assert.deepEqual(draftItems(p.local),[]);
});

test('refund auto-fill replaces the whole proposal only for balanced, ordered and precise amounts',async()=>{
  const {p,open,answers,checks,node,amount,field,last}=await openReceiptEditor();
  await open();
  const all=receiptChoices();
  const a={...all.entries[2],selected:'30'}, b={...all.entries[1],selected:'10.25'};
  for (const suggestions of [[a,b,a],[b,a],[a,{...b,selected:'10.250'}],[a],[{...a,selected:'30.01'},{...b,selected:'10.24'}]]) {
    answers.push({...all,suggestions});
    await p.click('refundSuggest');
    assert.match(field('Message').textContent,/Payment details changed/);
    assert.equal(node('input4').value,'10.25');
  }
  answers.push({...all,suggestions:[a,b]});
  await p.click('refundSuggest');
  assert.equal(node('input4').value,'');
  assert.equal(node('check4').checked,false);
  assert.equal(node('input2').value,'30');
  assert.equal(node('left2').textContent,'0');
  assert.equal(field('Difference').textContent,'0');
  assert.equal(last.disabled,false);
  amount(2,'15.25');
  amount(3,'25');
  answers.push({...all,total:0,entries:[]});
  field('Search').value='unrelated';
  inputEvent(p,field('Search'),'input');
  await tick();
  assert.match(field('Count').textContent,/No matching payments/);
  assert.equal(last.disabled,false);
  answers.push(receiptChoices(true));
  await p.click('refundApply');
  assert.equal(checks.at(-1).audit.search,undefined);
  assert.equal(checks.at(-1).audit.suggest,undefined);
  assert.deepEqual(draftItems(p.local)[0].changes,[refundChange]);
});

test('paged refund conflict rolls back, keeps resolved draft, and rechecks balances against the new version',async()=>{
  const {p,c,path,body}=await pagedRefundEditor();
  await p.reply(path,{version:2,audit:receiptChoices()});
  c.edit();
  await p.click('refundApply');
  await p.reply(path,{version:2,audit:receiptChoices(true)});
  await p.reply(path,findings([]));
  await p.click('resultPageSave');
  const draft=body().items[0];
  assert.ok(draft.finance_rules[0].refund_ref);
  await p.reply('/results/revisions',Object.assign(new Error('stale'),{status:409}));
  const plan={...conflictPlan(draft,3),changes:draft.changes,rules_key:'remote-key',
    review_delta:{confirmed:[],pending:[6],cleared:[]}};
  await p.reply('/results/revisions/plan',{items:[plan]});
  await p.click('revisionMergeApply');
  const {ledger}=splitAuditData(financeCases.exact,true);
  ledger[2].Paid='50.25';
  ledger[4].Paid='60.25';
  const latest=pagedRows(0,{version:3});
  latest.revision.rules_key=plan.rules_key;
  await p.reply('/task/one/result/page',{...latest,rows:ledger,columns:financeCases.exact.columns});
  const merged=body().items[0];
  assert.equal(merged.version,3);
  assert.deepEqual(merged.finance_rules,draft.finance_rules);
  await p.reply('/results/revisions',Object.assign(new Error(
    'Refund exceeds the available payment balance. Reallocate the refund before saving.'),{status:422}));
  assert.equal(body().version,3);
  assert.deepEqual(body().changes,[refundChange]);
  await p.reply(path,findings([],{version:3,rules_changed:true}));
  assert.match(p.grid(),/50\.25.*=A-01:15\.25, B-02:25/s);
  assert.equal(p.evaluate('revisionMerge.active()'),false);
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  assert.equal(p.requests.length,0);
  assert.deepEqual(draftItems(p.local).map(d=>[d.version,d.changes]),[[3,[refundChange]]]);
  assert.match(p.field('revisionStatus').textContent,/Reallocate the refund/);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionStatus').textContent,/请重新分摊退款/);
  await p.click('resultPageSave');
  assert.equal(body().items[0].version,3);
  assert.deepEqual(body().items[0].finance_rules,draft.finance_rules);
  await p.reply('/results/revisions',Object.assign(new Error(
    'Refund exceeds the available payment balance. Reallocate the refund before saving.'),{status:422}));
  assert.match(p.field('revisionStatus').textContent,/请重新分摊退款/);
  assert.equal(p.requests.length,0);
});

test('refund candidate pages retain unsaved allocations, cap selections and reject changed totals',async()=>{
  const {p,c,path,body}=await pagedRefundEditor();
  const initial = receiptChoices();
  const receipts = Array.from({length:48},(_,i)=>({payment_row:10+i,payment_id:'R'+i,selected:null,available:'20'}));
  const entries = [...initial.entries,...receipts];
  const page = offset => ({version:2,audit:{...initial,offset,total:51,entries:entries.slice(offset,offset+50)}});
  await p.reply(path,page(0));
  c.check(4,false);
  assert.equal(c.field('Difference').textContent,'10.25');
  await p.click('refundNext');
  assert.equal(body().offset,50);
  await p.reply(path,page(50));
  c.amount(57,'10.25');
  assert.equal(c.field('Difference').textContent,'0');
  assert.ok(!c.last.disabled);
  await p.click('refundPrev');
  assert.equal(body().offset,0);
  await p.reply(path,page(0));
  assert.equal(c.node('check4').checked,false);
  assert.equal(c.field('Difference').textContent,'0');
  for (let i=10;i<25;i++) c.amount(i,'1');
  assert.ok(c.last.disabled);
  assert.match(c.field('Message').textContent,/16/);
  assert.equal(c.node('check24').checked,false);
  assert.equal(c.node('input24').value,'');
  assert.equal(c.field('Difference').textContent,'-14');
  await p.click('refundNext');
  await p.reply(path,{version:2,audit:{...page(50).audit,total:52,entries:[entries.at(-1),{...entries.at(-1),payment_row:58,payment_id:'R48'}]}});
  assert.ok(c.last.disabled);
  assert.match(c.field('Message').textContent,/Payments changed/);
  assert.deepEqual(draftItems(p.local),[]);
});

test('paged refund edits use the current revision and save without requesting the full result',async()=>{
  const {p,c,path,body}=await pagedRefundEditor();
  assert.equal(body().version,2);
  await p.reply(path,{version:2,audit:receiptChoices()});
  c.edit();
  await p.click('refundApply');
  assert.deepEqual(body().changes,[refundChange]);
  await p.reply(path,{version:2,audit:receiptChoices(true)});
  assert.deepEqual(body().changes,[refundChange]);
  assert.deepEqual(body().review_delta.pending,[6]);
  await p.reply(path,findings([]));
  assert.match(p.grid(),/=A-01:15.25, B-02:25/);
  await p.click('resultPageSave');
  const [saved] = await acknowledgePages(p);
  assert.deepEqual(saved.changes,[refundChange]);
  assert.equal(saved.version,2);
  await p.reply(path,findings([],{version:3}));
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
  assert.deepEqual(draftItems(p.local),[]);
});

test('paged installment audit fetches bounded details and ignores closed or mismatched responses',async()=>{
  const {rule,expected}=auditFixture();
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows());
  p.evaluate('window').rule=rule;
  p.evaluate('enabledBusinessSet={name:"local",rules:[rule]}');
  p.evaluate('window').confirm=()=>true;
  const path='/task/one/result/quality';
  await p.click('resultPageReview');
  await p.reply(path,findings([{row:0,confirmed:false,issues:[{code:'business',column:'Total',zh:'欠付',en:'Check'}]}]));
  assert.match(p.field('pageReviewRows').innerHTML,/data-action="audit"/);
  await reviewAction(p,0,'audit');
  const body=()=>JSON.parse(p.requests[0].body);
  assert.deepEqual(body(),{version:2,changes:[],rules:[rule],offset:0,limit:10,audit:{row:0,rule:0,view:'entries',source:'current'}});
  const entries=Array.from({length:11},(_,row)=>({...expected.entries[0],row}));
  await p.reply(path,{version:2,audit:{...expected,total:11,entries:entries.slice(0,10)}});
  await p.reply('/task/one/versions',{version:2,versions:[{version:2},{version:0}]});
  assert.doesNotMatch(p.field('financeAuditVersion').innerHTML,/value="1"/);
  await p.click('financeAuditNext');
  assert.equal(body().offset,10);
  await p.reply(path,{version:2,audit:{...expected,total:11,offset:10,entries:entries.slice(10)}});
  assert.equal(p.field('financeAuditRange').textContent,'11–11 / 11');
  assert.equal(p.field('financeAuditNext').disabled,true);
  await p.click('financeAuditPrev');
  assert.equal(body().offset,0);
  await p.click('financeAuditClose');
  await p.reply(path,{version:2,audit:expected});
  assert.ok(p.field('financeAuditPanel').classes.has('hidden'));
  assert.equal(p.field('financeAuditScroll').innerHTML,'');
  await p.click('pageReviewAudit');
  await p.reply(path,{version:3,audit:expected});
  await p.reply('/task/one/versions',{version:2,versions:[{version:2},{version:1},{version:0}]});
  assert.match(p.field('financeAuditStatus').textContent,/Incomplete installment/);
  await p.click('financeAuditCheck');
  const invalid=structuredClone(expected);
  invalid.entries[0].workdays=['<img src=x>'];
  await p.reply(path,{version:2,audit:invalid});
  assert.equal(p.field('financeAuditScroll').innerHTML,'');
  p.select('languageSelect','zh');
  assert.match(p.field('financeAuditStatus').textContent,/明细不完整/);
  p.select('financeAuditVersion','1');
  assert.deepEqual(body().audit,{row:0,rule:0,view:'entries',version:1,source:'current'});
  p.select('financeAuditVersion','0');
  await p.reply(path,{version:1,row_count:8,audit:expected});
  assert.ok(p.field('financeAuditResult').classes.has('hidden'));
  assert.equal(body().audit.version,0);
  await p.reply(path,{version:0,row_count:8,audit:expected});
  assert.match(p.field('financeAuditSummary').textContent,/数据版本 v0/);
  await p.click('financeAuditAllocations');
  assert.equal(body().audit.version,0);
  assert.equal(body().audit.view,'allocations');
  await p.reply(path,{version:0,row_count:8,audit:{...expected,view:'allocations',total:0,entries:[],paid:null,reason:'payment'}});
  assert.equal(p.field('financeAuditCsv').disabled,true);
  assert.equal(p.field('financeAuditJson').disabled,true);
  assert.equal(p.requests.length,0);
});

async function openAuditEditor({inactive=false,mismatch=false,compare,extraRules=[],engine=null}={}) {
  const {columns,rows,rule,expected}=auditFixture();
  const localRule={...rule};
  delete localRule.as_of;
  const active={version:1,name:'private rule set',rules:[localRule,...extraRules]};
  const ledger=rows.map(values=>Object.fromEntries(columns.map((k,i)=>[k,values[i]])));
  const docs=['one','two'].map(task_id=>({task_id,result:{mode:'rows',rows:structuredClone(ledger),
    revision:{version:3,pending:[],confirmed:[]}}}));
  const p=await reviewEditor(docs,{savedStorage:storage([[businessStorage,JSON.stringify({sets:[active],active:inactive?null:active})]])});
  const reads=[],downloads=[],posts=[],wait=[];
  const summary={rule:2,column:'<b>Total</b>',contract:'ID',payment:'Paid',as_of:'2026-07-06',sha256:'b'.repeat(64)};
  revisionPage(p,async (url,opts)=>{
    const path=new URL(url).pathname;
    if (path.endsWith('/versions')) return {version:3,versions:[{version:3,finance:{damaged:true,rules:[]}},
      {version:1,finance:{sha256:'c'.repeat(64),review_date:'2026-07-05',engine_version:engine,rules:[summary]}},{version:0}]};
    const body=JSON.parse(opts.body);
    reads.push({path,body});
    if (body.compare_finance) return compare({version:1,engine_version:expected.engine_version,snapshot_engine_version:engine,
      snapshot_sha256:'c'.repeat(64),snapshot_review_date:'2026-07-05',review_date:'2026-07-07',changes:[]});
    const row=body.audit.row, version=body.audit.version ?? 3;
    const detail=body.audit.view==='allocations'?{view:'allocations',total:0,entries:[]}:{};
    const saved=body.audit.source==='snapshot' ? {source:'snapshot',rule:2,as_of:summary.as_of,snapshot_engine_version:engine,
      sha256:summary.sha256,snapshot_review_date:'2026-07-05',snapshot_sha256:(mismatch?'d':'c').repeat(64)} : {};
    return {version,row_count:version===1?12:8,audit:{...expected,row,...detail,...saved}};
  });
  p.evaluate('window').downloadBlob=(blob,name)=>downloads.push(name);
  p.evaluate('window').fetch=(url,opts)=>new Promise(resolve=>{
    posts.push({url:new URL(url),opts,body:JSON.parse(opts.body)});
    wait.push(async(response={})=>{
      resolve({ok:true,headers:new Headers({'Content-Type':posts.at(-1).body.audit.format==='csv'?'text/csv; charset=utf-8':'application/json',
        'Content-Disposition':'attachment; filename="wrong.exe"'}),blob:async()=>new Blob(['audit']),...response});
      await tick();
    });
  });
  p.edit(3,2,'65');
  await p.click('qualityAudit');
  return {...p,reads,downloads,posts,finish:response=>wait.shift()(response)};
}

test('audit downloads bind the checked date, head and draft while original and retained snapshots omit edits',async()=>{
  const p=await openAuditEditor();
  const versions=p.field('financeAuditVersion');
  assert.match(versions.innerHTML,/With draft based on v3.*Saved v3.*Saved v1.*Original/);
  assert.doesNotMatch(versions.innerHTML,/value="2"/);
  assert.equal(p.reads.at(-1).body.rules[0].as_of,undefined);
  await p.click('financeAuditAllocations');
  assert.equal(p.reads.at(-1).body.rules[0].as_of,'2026-07-07');
  await p.click('financeAuditJson');
  await p.click('financeAuditCsv');
  assert.equal(p.posts.length,1);
  const {body}=p.posts[0];
  assert.deepEqual(body.audit,{row:0,rule:0,format:'json',source:'current'});
  assert.equal(body.version,3);
  assert.equal(body.rules[0].as_of,'2026-07-07');
  assert.deepEqual(body.changes,[{row:3,field:'Paid',value:'65'}]);
  assert.ok(!('limit' in body || 'offset' in body));
  await p.finish();
  assert.match(p.field('financeAuditDownload').textContent,/download started/);
  for(const version of [1,0,3]){
    p.select('financeAuditVersion',String(version));
    await tick();
    assert.equal(p.reads.at(-1).body.audit.version,version);
    assert.deepEqual(p.reads.at(-1).body.changes,[]);
    assert.equal(p.field('financeAuditRow').max,version===1?'12':'8');
    assert.doesNotMatch(p.field('financeAuditSummary').textContent,/unsaved/);
    if(version===1){
      p.type('financeAuditRow','12');
      await p.click('financeAuditCheck');
      assert.equal(p.reads.at(-1).body.audit.row,11);
    }
    await p.click('financeAuditCsv');
    const report=p.posts.at(-1).body;
    assert.equal(report.version,3);
    assert.deepEqual(report.audit,{row:version===1?11:0,rule:0,version,format:'csv',source:'current'});
    assert.deepEqual(report.changes,[]);
    await p.finish();
    p.type('financeAuditRow','1');
  }
  assert.deepEqual(p.downloads,['installment-audit-v3-draft.json','installment-audit-v1.csv',
    'installment-audit-v0.csv','installment-audit-v3.csv']);
  assert.ok(p.posts.every(({url,opts})=>url.pathname==='/task/one/result/quality' && !url.search &&
    opts.credentials==='include' && opts.method==='POST' && opts.redirect==='error' && opts.cache==='no-store' &&
    !/private rule set/.test(opts.body)));
  p.select('languageSelect','zh');
  assert.match(versions.innerHTML,/含草稿.*已保存 v1.*原始结果/);
  assert.equal(versions.value,'3');
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
});

test('snapshot replay excludes the draft, checks the saved index and digest, and never silently switches sources',async()=>{
  const p=await openAuditEditor();
  const pick=async(key,value)=>{p.select('financeAudit'+key,value);await tick();};
  const field=key=>p.field('financeAudit'+key);
  assert.equal(field('Fingerprint').textContent,'a'.repeat(64));
  await pick('Source','snapshot');
  assert.equal(p.reads.length,1);
  assert.ok(field('Check').disabled && field('Csv').disabled);
  assert.equal(field('Fingerprint').textContent,'');
  assert.match(field('SourceNote').textContent,/damaged/);
  await pick('Version','1');
  assert.doesNotMatch(field('Rule').innerHTML,/<b>/);
  assert.match(field('Rule').innerHTML,/&lt;b&gt;Total.*2026-07-06/);
  assert.deepEqual(p.reads.at(-1).body,{version:3,changes:[],rules:[],offset:0,limit:10,
    audit:{rule:2,row:0,version:1,view:'entries',source:'snapshot'}});
  assert.equal(field('Fingerprint').textContent,'b'.repeat(64));
  assert.equal(field('Digest').textContent,'c'.repeat(64));
  assert.equal(field('Date').textContent,'2026-07-05');
  assert.match(field('Engine').textContent,/Snapshot engine Not recorded/);
  assert.ok(field('Engine').textContent.includes('Calculation engine ' + goldenVersion));
  await p.click('financeAuditAllocations');
  p.select('languageSelect','zh');
  assert.match(field('Summary').textContent,/2026-07-06.*v1.*当时规则快照/);
  assert.match(field('Engine').textContent,/快照引擎 未记录/);
  assert.ok(field('Engine').textContent.includes('本次计算引擎 ' + goldenVersion));
  await p.click('financeAuditJson');
  assert.deepEqual(p.posts[0].body,{version:3,changes:[],rules:[],
    audit:{rule:2,row:0,version:1,source:'snapshot',format:'json'}});
  await p.finish();
  await pick('Version','0');
  assert.ok(field('Check').disabled && field('Json').disabled);
  assert.match(field('SourceNote').textContent,/没有财务规则快照/);
  assert.equal(p.reads.length,3);
  await pick('Source','current');
  assert.equal(field('Digest').textContent,'');
  assert.equal(field('Fingerprint').textContent,'a'.repeat(64));
  assert.deepEqual(p.reads.at(-1).body.changes,[]);
  await pick('Version','current');
  assert.equal(p.reads.at(-1).body.changes[0].value,'65');
  assert.match(field('Summary').textContent,/当前规则重算.*含未保存修改/);
});

test('financial comparison sends only active financial definitions, independent of drafts and ledger exports',async()=>{
  const tax={type:'tax',column:'Tax',base:'Base',rate:'Rate',rounding:'HALF_EVEN',precision:{CNY:3}};
  const change=(field,before,after,type='installments',snapshot_rule=2,current_rule=0)=>
    ({field,before,after,type,snapshot_rule,current_rule});
  const changes=[change('engine_version',null,goldenVersion,null,null,null),
    change('review_date','2026-07-05','2026-07-07',null,null,null),
    change('as_of','2026-07-06','2026-07-07'),change('grace_mode','calendar','business'),
    change('grace_days',0,2),change('holidays',[],['2026-07-06']),change('workdays',[],['2026-07-04']),
    change('allocation','direct','fifo'),change('rounding','HALF_UP','HALF_EVEN','tax',0,1),
    change('precision',{},tax.precision,'tax',0,1),change('rule',true,null,'refund',1,null)];
  const p=await openAuditEditor({extraRules:[{type:'required',column:'PrivateColumn'},tax],compare:r=>({...r,changes})});
  const field=key=>p.field('financeAudit'+key);
  assert.ok(field('CompareBox').classes.has('hidden'));
  p.select('financeAuditVersion','1');
  await tick();
  assert.equal(p.reads.length,2);
  assert.ok(!field('CompareBox').classes.has('hidden'));
  const displayed=field('Summary').textContent;
  await p.click('financeAuditCompare');
  const body=p.reads.at(-1).body;
  assert.deepEqual(body,{version:3,compare_finance:{version:1,rules:[p.reads[0].body.rules[0],{...tax,tolerance:0}]}});
  assert.doesNotMatch(JSON.stringify(body),/PrivateColumn|private rule set|changes|review_delta|draft|audit/);
  assert.match(field('DiffStatus').textContent,/Saved v1.*Not recorded.*11 changes/);
  assert.match(field('Differences').innerHTML,/Calculation engine.*Not recorded.*Default review date.*Installment cutoff/);
  assert.ok(field('Differences').innerHTML.includes('>' + goldenVersion + '<'));
  assert.match(field('Differences').innerHTML,/Calendar days.*Business days.*Holidays.*2026-07-06.*Make-up workdays.*2026-07-04/);
  assert.match(field('Differences').innerHTML,/Half up.*Half even.*Default precision.*CNY 3/);
  assert.equal(field('Summary').textContent,displayed);
  p.select('languageSelect','zh');
  assert.match(field('Differences').innerHTML,/计算引擎.*未记录.*核对日.*宽限天数.*节假日.*补班日.*舍入方式.*中点取偶.*币种小数位/);
  assert.match(field('DiffStatus').textContent,/变更 11 项/);
  assert.equal(p.reads.length,3);
  await p.click('financeAuditCsv');
  assert.equal(p.posts[0].body.rules.length,1);
  assert.ok(!('compare_finance' in p.posts[0].body));
  await p.finish();
  await p.click('financeAuditCompare');
  assert.equal(field('Differences').innerHTML,'');
  assert.equal(field('Compare').getAttribute('aria-expanded'),'false');
});

test('comparison rejects stale fingerprints or invalid fields and discards a late reply on version change',async()=>{
  let finish;
  const p=await openAuditEditor({engine:goldenVersion,compare:r=>new Promise(resolve=>{finish=values=>resolve({...r,...values});})});
  const field=key=>p.field('financeAudit'+key);
  p.select('financeAuditVersion','1');
  await tick();
  const button=()=>p.click('financeAuditCompare');
  for(const bad of [{snapshot_sha256:'d'.repeat(64)}, {snapshot_engine_version:'0.1.0'},
    {changes:[{field:'holidays',type:'installments',snapshot_rule:2,current_rule:0,before:[],after:['<img src=x>']}]}]){
    await button();
    finish(bad);
    await tick();
    assert.match(field('DiffStatus').textContent,/Could not verify the snapshot/);
    assert.equal(field('Differences').innerHTML,'');
    await button();
  }
  await button();
  finish({review_date:'2026-07-05'});
  await tick();
  assert.match(field('DiffStatus').textContent,/No differences found/);
  await button();
  await button();
  p.select('financeAuditVersion','0');
  finish({});
  await tick();
  assert.equal(field('DiffStatus').textContent,'');
  assert.ok(field('Comparison').classes.has('hidden') && field('CompareBox').classes.has('hidden'));
});

test('saved installment details work without a local rule and refuse a mismatched replay response',async()=>{
  for(const mismatch of [false,true]){
    const p=await openAuditEditor({inactive:true,mismatch});
    assert.equal(p.field('financeAuditSource').value,'snapshot');
    assert.equal(p.reads.length,0);
    p.select('financeAuditVersion','1');
    await tick();
    assert.equal(p.reads.length,1);
    assert.equal(p.field('financeAuditCsv').disabled,mismatch);
    if(mismatch) assert.match(p.field('financeAuditStatus').textContent,/Incomplete installment/);
    else assert.match(p.field('financeAuditSummary').textContent,/Saved rule snapshot/);
    p.select('financeAuditSource','current');
    assert.ok(p.field('financeAuditCheck').disabled);
    assert.match(p.field('financeAuditSourceNote').textContent,/Apply an installment rule/);
    assert.equal(p.reads.length,1);
  }
});

test('audit download rejects expired versions, invalid attachments and late responses after file switches',async()=>{
  const p=await openAuditEditor();
  const discarded=[];
  const wrong={headers:new Headers({'Content-Type':'text/html'}),body:{cancel(){discarded.push(1);}}};
  await p.click('financeAuditCsv');
  p.select('financeAuditFile','1');
  await p.finish(wrong);
  assert.equal(p.field('financeAuditDownload').textContent,'');
  await p.click('financeAuditCheck');
  await p.click('financeAuditJson');
  assert.equal(p.posts.at(-1).url.pathname,'/task/two/result/quality');
  await p.finish(wrong);
  assert.equal(discarded.length,2);
  assert.match(p.field('financeAuditDownload').textContent,/Invalid audit report/);
  await p.click('financeAuditJson');
  await p.finish({ok:false,status:413,json:async()=>({detail:'The installment report exceeds 64 MiB. Split the ledger and try again.'})});
  p.select('languageSelect','zh');
  assert.match(p.field('financeAuditDownload').textContent,/报告超过 64 MiB/);
  await p.click('financeAuditJson');
  await p.finish({ok:false,status:409,json:async()=>({detail:'Cannot export an incomplete installment breakdown. Check the ledger first.'})});
  assert.match(p.field('financeAuditDownload').textContent,/分期明细不完整/);
  p.select('financeAuditVersion','1');
  await tick();
  await p.click('financeAuditCsv');
  await p.finish({ok:false,status:409,json:async()=>({detail:'private'})});
  assert.match(p.field('financeAuditStatus').textContent,/版本已变更或不可用/);
  assert.equal(p.field('financeAuditCsv').disabled,true);
  assert.ok(p.field('financeAuditResult').classes.has('hidden'));
  assert.deepEqual(p.downloads,[]);
});

function verifyFinanceVectors(rules, vectors) {
  const actual = {engine_version:rules.engineVersion}, expected = {engine_version:goldenVersion};
  const reasons = Object.entries(financeCases.messages);
  function verdict(issues) {
    if (!issues.length) return null;
    const [{zh,en}] = issues;
    if (issues.length === 1) return reasons.find(([, pair]) => pair[0] === zh && pair[1] === en)?.[0] ?? {zh,en};
    return issues;
  }
  for (const [group, amounts] of Object.entries(vectors.expected_amounts)) {
    const entries = vectors[group];
    expected[group] = entries.map((row,i) => [row[6],amounts[i]]);
    actual[group] = entries.map(([type,Currency,Base,Delta,Result,tolerance,,rounding,precision]) => {
      const rule = {type, column:'Result', base:'Base', [type === 'tax' ? 'rate' : type]:'Delta', tolerance};
      if (rounding) rule.rounding = rounding;
      if (precision) rule.precision = precision;
      const engine = rules.create([{taskId:'t',data:{Currency,Base,Delta,Result}}],[rule]);
      const evidence = [];
      return [verdict(engine.issues(0,evidence)),evidence[0] ?? null];
    });
  }
  for (const [group, options] of Object.entries(vectors.schedule_rules)) {
    const rule = {type:'installments',contract:'ID',payment:'Paid',column:'Total',...options};
    const entries = vectors[group], columns = financeCases.audit.columns.slice(0,entries[0].length - 1);
    const rows = entries.map(row => ({taskId:'t',data:Object.fromEntries(columns.map((name,i) => [name,row[i]]))}));
    const engine = rules.create(rows,[rule]);
    expected[group] = entries.map(row => row.at(-1));
    actual[group] = rows.map((_,i) => verdict(engine.issues(i)));
    if (group === 'interleaved') {
      // Python rebuilds from each modified ledger. Exercise both directions
      // through the live editor's incremental index on the same file.
      expected.edits = vectors.edits.map(([, , findings]) => findings);
      actual.edits = vectors.edits.map(([i, edits]) => {
        const affected = new Set(engine.update(i, {...rows[i],data:{...rows[i].data,...edits}}));
        const after = rows.map((_,j) => verdict(engine.issues(j)));
        const restored = new Set(engine.update(i,rows[i]));
        after.forEach((reason,j) => {
          if (reason !== actual[group][j]) {
            assert.ok(affected.has(j) && restored.has(j), 'refresh ledger row ' + j + ' after edit ' + i);
          }
          assert.equal(verdict(engine.issues(j)),actual[group][j], 'restore ledger row ' + j + ' after edit ' + i);
        });
        return after.flatMap((reason,j) => reason ? [[j,reason]] : []);
      });
    }
  }
  // Same sorted UTF-8 payload as test_quality_rules._financial_vectors. Leaf
  // values are canonical decimal strings, reason identifiers or null.
  const canonical = JSON.stringify(Object.fromEntries(Object.keys(actual).sort().map(k => [k,actual[k]])));
  actual.results_sha256 = require('node:crypto').createHash('sha256').update(canonical).digest('hex');
  expected.results_sha256 = vectors.results_sha256;
  assert.deepEqual(actual,expected);
}

test('finance engine reproduces the shared SHA256 for exact line amounts and every ledger verdict', async () => {
  const p = await openPage('http://localhost/');
  verifyFinanceVectors(p.evaluate('businessRules'), financeCases);
});

test('interleaved JPY and KWD contracts preserve the shared hash across partial refunds and credit edits', async () => {
  const p = await openPage('http://localhost/');
  verifyFinanceVectors(p.evaluate('businessRules'), financeCases.mixed);
});

function verifyTargetedRefunds(rules, {columns, rows:source, rule, edits, results_sha256}) {
  const rows = source.map(row => ({taskId:'one',data:Object.fromEntries(columns.map((key,i) => [key,row[i]]))}));
  const engine = rules.create(rows,[rule]);
  const findings = index => rows.flatMap((_,i) => Array.from(index.issues(i), ({zh,en}) => {
    const reason = Object.keys(financeCases.messages).find(key => {
      const messages = financeCases.messages[key];
      return messages[0] === zh && messages[1] === en;
    });
    assert.ok(reason,'unexpected bilingual targeted refund finding');
    return [i,reason];
  }));
  const actual = {engine_version:rules.engineVersion,steps:[findings(engine)]};
  assert.deepEqual(actual.steps[0],[]);
  for (const [i, patch, expected] of edits) {
    const next = {...rows[i],data:{...rows[i].data,...patch}};
    const changed = rows.slice();
    changed[i] = next;
    const touched = engine.update(i,next);
    const found = findings(engine);
    actual.steps.push(found);
    assert.deepEqual(found,expected,JSON.stringify([i,patch]));
    assert.deepEqual(found,findings(rules.create(changed,[rule])));
    const restored = engine.update(i,rows[i]);
    for (const [row] of expected) assert.ok(touched.has(row) && restored.has(row),'refresh linked finding');
    assert.deepEqual(findings(engine),[]);
  }
  assert.equal(require('node:crypto').createHash('sha256').update(JSON.stringify(actual)).digest('hex'),results_sha256);
}

test('targeted refunds share the Python golden fingerprint across independent edits and incremental repair', async () => {
  const p = await openPage('http://localhost/');
  verifyTargetedRefunds(p.evaluate('businessRules'),financeCases.targeted);
});

test('ordered refund splits share the Python golden fingerprint across independent edits and incremental repair', async () => {
  const p = await openPage('http://localhost/');
  verifyTargetedRefunds(p.evaluate('businessRules'),financeCases.split);
});

test('specified refund amounts share the Python golden fingerprint across edits to either of two refunds', async () => {
  const p = await openPage('http://localhost/');
  verifyTargetedRefunds(p.evaluate('businessRules'),financeCases.exact);
});

test('specified refund amounts honor precision and literal IDs and reject a whole debit without rounding or spill',async()=>{
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  function check(Original, reason, {currency='CNY',precision,first='A',amount='10',refund='10',next}={}) {
    const rule = {...financeCases.exact.rule,tolerance:1};
    if (precision) rule.precision = precision;
    const entries = [{Planned:10,Total:10,Due:'2026-07-02'},{Receipt:first,Paid:amount},{Receipt:'B',Paid:10},
      {Original,Refund:refund}];
    if (next) entries.push({Original:next,Refund:10});
    const rows = entries.map(data=>({taskId:'one',data:{ID:'X',CCY:currency,Date:'2026-07-01',...data}}));
    const engine = rules.create(rows,[rule]);
    const findings = rows.flatMap((_,i)=>Array.from(engine.issues(i),x=>[i,x.zh,x.en]));
    assert.deepEqual(findings,reason ? [[3,...financeCases.messages[reason]]] : [],Original);
  }
  check('A:2.100,B=7.90','refund_precision');
  check('A:2.100,B=7.90',null,{currency:'KWD'});
  check('A:2.1000,B=7.90','refund_precision',{currency:'KWD'});
  check('A=10.0','refund_precision',{currency:'JPY'});
  check('A=10',null,{currency:'JPY'});
  check('A:2.0001；B=7.9999',null,{precision:{CNY:4}});
  check('A:10.00','refund_precision',{precision:{CNY:0}});
  check('A=10.00',null);
  check('A:0.10,B=0.20',null,{amount:'0.3',refund:'0.3'});
  check('A:9007199254740993.23',null,{amount:'9007199254740993.23',refund:'9007199254740993.23'});
  check('A:9007199254740993.22','refund_sum',{amount:'9007199254740993.23',refund:'9007199254740993.23'});
  for (const value of ['0','+5','-5','5e0','5.','50%','５','0'.repeat(128)+'5']) {
    check('A:5;B='+value,'refund_amount',{next:'A'});
  }
  check('A:4, B:6.01','refund_sum',{next:'A'});
  check('A:4;B:5.99','refund_sum',{next:'A'});
  check('A=10,B:0.01','refund_sum',{next:'A'});
  check('A=4;B=10.01','refund_excess',{next:'A'});
  check('A:4,A=6','refund_duplicate',{next:'A'});
  check('A:4,B','refund_mixed',{next:'A'});
  check('A:4,Unknown:6','refund_scope',{next:'A'});
  check('A:4,B:6',null,{first:'A:4,B:6'});
  check('A:4,B',null,{first:'A:4'});
  check('A:4,B:6','refund_mixed',{first:'A:4'});
  check('A:4=6,B:4',null,{first:'A:4'});
  check('=A:10',null,{first:'=A'});
  check('001=10',null,{first:'001'});
  check('1=10','refund_scope',{first:'001'});
});

test('ordered refunds preserve literal IDs, validate all targets and never debit a rejected list',async()=>{
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const rule = {...financeCases.split.rule,tolerance:10};
  const receipt = (Receipt,Paid=10) => ({Paid,Receipt});
  const refund = (Original,Refund) => ({Refund,Original});
  function check(entries,expected) {
    const rows = entries.map(data => ({taskId:'x',data:{ID:'A',CCY:'CNY',Date:'2026-07-01',Paid:'',Refund:'',
      Receipt:'',Original:'',...data}}));
    const index = rules.create(rows,[rule]);
    const findings = rows.flatMap((_,i)=>Array.from(index.issues(i),x=>[i,x.en]));
    assert.deepEqual(findings,expected.map(([i,code])=>[i,financeCases.messages[code][1]]));
  }
  const plan = {Planned:10,Total:10,Due:'2026-07-02'};
  const ab = [plan,receipt('A'),receipt('B')];
  for (const [value,reason] of [['A,B,missing','refund_scope'],['A,B;A','refund_duplicate'],
            ['A，；B','refund_list'],['A;'+ 'Z'.repeat(129),'refund_list'],['A,\tB','refund_ref']]) {
    check([...ab,refund(value,10),refund('A',10)],[[3,reason]]);
  }
  check([...ab,refund('A,B',20.01),refund('A',10)],[[3,'refund_total']]);
  check([...ab,refund('A;B',10),refund('B',10)],[]);
  check([...ab,refund('B;A',10),refund('B',10)],[[4,'refund_excess']]);
  check([...ab,receipt('A,B'),refund('A,B',10),refund('A',10)],[]);
  check([...ab,receipt('A,B'),receipt('A,B'),refund('A,B',10)],
    [[3,'duplicate_id'],[4,'duplicate_id'],[5,'refund_scope']]);
  check([...ab,refund('A,B',10),receipt('A,B')],[[3,'refund_scope']]);
  const ids=Array.from({length:16},(_,i)=>'P'+i);
  const receipts=ids.map(id=>receipt(id,1));
  check([plan,...receipts,refund(ids.join('；'),6)],[]);
  check([plan,...receipts,refund([...ids,'P16'].join('；'),6)],[[17,'refund_list']]);
  check([plan,...receipts,refund('P0,'+' '.repeat(2043)+'P1',2)],[]);
  check([plan,...receipts,refund('P0,'+' '.repeat(2044)+'P1',6)],[[17,'refund_ref']]);
});

test('targeted refunds isolate files, respect posting order and never spill beyond the chosen receipt', async () => {
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const rule = {...financeCases.targeted.rule, tolerance:10};
  const findings = (entries, definition=rule) => {
    const index = rules.create(entries.map(({taskId='x',...fields}) =>
      ({taskId,data:{ID:'A',CCY:'CNY',Date:'2026-07-01',Paid:'',Refund:'',Receipt:'',Original:'',...fields}})),[definition]);
    return entries.map((_,i) => Array.from(index.issues(i),issue=>issue.en));
  };
  const msg = reason => financeCases.messages[reason][1];
  const plan = {Planned:50,Total:50,Due:'2026-07-03'};
  const a = {Paid:60,Receipt:'A'}, b = {Paid:30,Receipt:'B'};
  const refund = {Paid:-10,Original:'A'};
  assert.deepEqual(findings([{...plan,...a,Original:'A',Refund:10}]),[[]]);
  assert.deepEqual(findings([plan,a,refund,{taskId:'y',...plan}, {taskId:'y',...a}, {taskId:'y',...refund}]),
    [[],[],[],[],[],[]]);
  assert.deepEqual(findings([plan,a,refund,{taskId:'y',...plan},{taskId:'y',...refund}]),
    [[],[],[],[],[msg('refund_scope')]]);
  assert.deepEqual(findings([plan,refund,a]),[[],[msg('refund_scope')],[]]);
  assert.deepEqual(findings([plan,refund,{...a,Date:'2026-06-30'}]),[[],[],[]]);
  const halfPair = [{taskId:'x',data:{...plan,...a,CCY:'CNY',ID:'A',Refund:10,Date:'2026-07-01'}}];
  const repair = rules.create(halfPair,[rule]);
  assert.equal(repair.issues(0)[0].en,msg('schedule'));
  repair.update(0,{taskId:'x',data:{...halfPair[0].data, Original:'A'}});
  assert.equal(repair.issues(0).length,0);
  const byRow = {...rule};
  delete byRow.payment_date;
  delete byRow.refund;
  assert.deepEqual(findings([plan,a,b,refund,{...refund,Paid:'-50.01'}],byRow),
    [[],[],[],[],[msg('refund_excess')]]);
  for (const id of ['x'.repeat(129),'🧾'.repeat(65),'a\nb','\ud800']) {
    assert.deepEqual(findings([plan,{...a,Receipt:id},{...refund,Original:id}]),[[],[msg('payment_id')],[msg('refund_ref')]]);
  }
});

test('fully reversed receipts, later refunds, repayments and rollback match the cumulative Python ledger', async () => {
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const {columns, rows: source, rule, steps, results_sha256} = financeCases.reversal;
  const rows = source.map(row => ({taskId:'one', data:Object.fromEntries(columns.map((k,i) => [k,row[i]]))}));
  const engine = rules.create(rows,[rule]), versions = [];
  const actual = {engine_version:rules.engineVersion,steps:[]};
  const findings = index => rows.flatMap((_,i) => Array.from(index.issues(i), ({zh,en}) => {
    const key = Object.keys(financeCases.messages).find(k => {
      const pair = financeCases.messages[k];
      return pair[0] === zh && pair[1] === en;
    });
    assert.ok(key, 'unknown bilingual installment finding');
    return [i,key];
  }));
  for (const step of steps) {
    const touched = new Set();
    function edit(i, row) {
      for (const j of engine.update(i, row)) touched.add(j);
      rows[i] = row;
    }
    if (step.change) {
      const [i, key, value] = step.change;
      edit(i, {...rows[i],data:{...rows[i].data,[key]:value}});
    } else if ('rollback' in step) {
      versions[step.rollback].forEach((row,i) => { if (rows[i] !== row) edit(i,row); });
    }
    assert.equal(versions.length,step.version);
    versions.push(rows.slice());
    const current = findings(engine);
    assert.deepEqual(current,step.issues,'saved ledger v' + step.version);
    assert.deepEqual(current,findings(rules.create(rows,[rule])),'fresh ledger v' + step.version);
    if (step.version && step.unpaid !== steps[step.version-1].unpaid) {
      assert.ok(touched.has(1),'refresh the affected installment at v' + step.version);
    }
    actual.steps.push(current);

    // The JS checker exposes findings, while the server supplies the audit.
    // Set both due installments to the expected net at zero tolerance. A
    // one-cent change in either direction must reopen the correct warning.
    const atNet = rows.slice();
    atNet[0] = {...rows[0], data:{...rows[0].data,Total:step.paid}};
    const due = Number(step.paid) - Number(rows[0].data.Planned);
    atNet[1] = {...rows[1], data:{...rows[1].data,Planned:String(due)}};
    const exact = rules.create(atNet,[rule]);
    assert.deepEqual(findings(exact),[]);
    for (const [amount, expected] of [[due+0.01,'overdue'],[due-0.01,'overpaid']]) {
      exact.update(1,{...atNet[1],data:{...atNet[1].data,Planned:amount.toFixed(2)}});
      exact.update(0,{...atNet[0],data:{...atNet[0].data,Total:(Number(rows[0].data.Planned)+amount).toFixed(2)}});
      assert.deepEqual(findings(exact).map(([,key]) => key),[expected]);
    }
  }
  assert.equal(require('node:crypto').createHash('sha256').update(JSON.stringify(actual)).digest('hex'),results_sha256);
});

test('financial golden cases agree across paged and full editors, including half cents and credits', async () => {
  const fixture = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules'), general = p.evaluate('resultQuality');
  const issue = reason => reason ? [fixture.messages[reason]] : [];
  const messages = (engine, i) => Array.from(engine.issues(i), item => [item.zh, item.en]);
  for (const [type, Currency, Base, Delta, Result, tolerance, reason, rounding, precision] of [...fixture.lines, ...fixture.precision]) {
    const rule = {type, column:'Result', base:'Base', [type === 'tax' ? 'rate' : type]:'Delta', tolerance};
    if (rounding) rule.rounding = rounding;
    if (precision) rule.precision = precision;
    const data = {Currency, Base, Delta, Result};
    const check = rules.create([{taskId:'t', data}], [rule]);
    assert.deepEqual(messages(check, 0), issue(reason), JSON.stringify(data));
    const vertical = general.records([{task_id:'t',result:{fields:data}}]);
    assert.deepEqual(messages(rules.create(vertical, [rule]), 3), issue(reason));
  }
  const yen = {type:'tax',base:'Base (¥)',rate:'Rate',column:'Tax (¥)'};
  const row = {taskId:'t', data:{CCY:'JPY','Base (¥)':125,Rate:'10%','Tax (¥)':13}};
  assert.deepEqual(messages(rules.create([row],[yen]),0),[]);
  row.data.CCY = 'KRW';
  assert.deepEqual(messages(rules.create([row],[yen]),0),issue('currency'));
  const discount = {type:'discount', column:'Net', base:'Base', discount:'折扣额'};
  const rows = general.records([{task_id:'t',result:{mode:'rows',rows:[{Base:20,折扣额:'50%',Net:10,CCY:'USD'}]}}]);
  assert.equal(general.create(rows,[discount]).issues(0).length,0);
  const v = general.records([{task_id:'v',result:{fields:{Base:100,Rate:'13%',Tax:13,CCY:'USD'}}}]);
  const tax = rules.create(v,[{type:'tax',base:'Base',rate:'Rate',column:'Tax'}]);
  assert.ok(tax.update(1,{...v[1],data:{Rate:'12%'}}).has(2));
  assert.deepEqual(messages(tax,2),issue('tax'));
  assert.ok(tax.update(3,{...v[3],data:{CCY:''}}).has(2));
  assert.deepEqual(messages(tax,2),issue('currency'));
});

test('schedule checks use the same cutoff, per-currency balances and bilingual messages after edits', async () => {
  const fixture = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules'), general = p.evaluate('resultQuality');
  const rule = {type:'installments',column:'Total',contract:'Contract',payment:'Paid',as_of:'2026-06-30'};
  const data = fixture.schedule.map(([Contract,Currency,Paid,Total,planned,due,status]) =>
    ({Contract,Currency,Paid,Total,'Planned Amount':planned,'Due Date':due,'Payment Status':status}));
  const rows = general.records([{task_id:'a',result:{mode:'rows',rows:data}}]);
  const engine = rules.create(rows,[rule]);
  const issues = (i, source=engine) => Array.from(source.issues(i), x => [x.zh,x.en]);
  fixture.schedule.forEach((row,i) => assert.deepEqual(issues(i),row[7] ? [fixture.messages[row[7]]] : [],String(i)));
  assert.equal(general.create(rows,[rule]).issues(2).length,0);
  for (const [i, changes, reason] of [[2,{'Due Date':'2026-06-30'},'overdue'],
    [2,{Paid:40,'Payment Status':'Paid'},null], [3,{'Due Date':'2026-07-01'},null],
    [3,{'Planned Amount':'0.101'},'coverage'], [3,{'Payment Status':'逾期'},'schedule']]) {
    rows[i] = {...rows[i],data:{...rows[i].data,...changes}};
    engine.update(i,rows[i]);
    assert.deepEqual(issues(i),reason ? [fixture.messages[reason]] : []);
    const rebuilt = rules.create(rows,[rule]);
    rows.forEach((_,j) => assert.deepEqual(issues(j),issues(j,rebuilt),String(j)));
  }
});

test('grace periods use calendar days, preserve the total and recheck edited installments', async () => {
  const fixture = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const rule = {type:'installments',column:'Total',contract:'Contract',payment:'Paid',as_of:'2028-03-01',grace_days:2};
  const rows = fixture.grace_schedule.map(([Contract,Currency,Paid,Total,Planned,Due,Status]) =>
    ({taskId:'f',data:{Contract,Currency,Paid,Total,Planned,Due,Status}}));
  const engine = rules.create(rows,[rule]);
  const check = (i, reason) => assert.deepEqual(Array.from(engine.issues(i), x => [x.zh,x.en]),
    reason ? [fixture.messages[reason]] : [],String(i));
  fixture.grace_schedule.forEach((row,i) => check(i,row[7]));
  function edit(i, updates) {
    rows[i] = {...rows[i],data:{...rows[i].data,...updates}};
    engine.update(i,rows[i]);
  }
  edit(0,{Due:'2028-02-28'});
  check(0,'grace');
  edit(0,{Status:'Paid in full',Paid:100});
  check(0,null);
  edit(2,{Paid:59,Planned:59});
  check(3,'coverage');
  edit(3,{Planned:41});
  check(3,null);
  edit(3,{Due:'2028-02-28'});
  check(3,'grace');
});

test('business-day cutoffs and due-order allocations match the shared bilingual ledger', async () => {
  const fixture = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const base = {type:'installments',column:'Total',contract:'ID',payment:'Paid',as_of:'2026-07-07',
    grace_days:2,grace_mode:'business',holidays:['2026-07-06']};
  for (const fifo of [false,true]) {
    const input = fifo ? fixture.fifo_schedule : fixture.business_schedule;
    const rule = fifo ? {...base,allocation:'fifo',planned:'Planned',due:'Due'} : base;
    const rows = input.map(([ID,CCY,Paid,Total,Planned,Due,Status]) =>
      ({taskId:'ledger',data:{ID,CCY,Paid,Total,Planned,Due,Status}}));
    const engine = rules.create(rows,[rule]);
    const messages = (i, source = engine) => Array.from(source.issues(i), issue => [issue.zh,issue.en]);
    const check = (i,reason) => assert.deepEqual(messages(i),reason ? [fixture.messages[reason]] : [], String(i));
    input.forEach((row,i) => check(i,row[7]));
    if (!fifo) {
      assert.equal(rules.create(rows,[{...rule,holidays:[]}]).issues(0).length,1);
      assert.equal(rules.create(rows,[{...rule,grace_days:0}]).issues(5)[0].en,fixture.messages.overdue[1]);
      continue;
    }
    function edit(i, data) {
      rows[i] = {...rows[i],data:{...rows[i].data,...data}};
      const affected = new Set(engine.update(i, rows[i]));
      const rebuilt = rules.create(rows,[rule]);
      rows.forEach((_,j) => assert.deepEqual(messages(j),messages(j,rebuilt),String(j)));
      return affected;
    }
    const changed = edit(4,{Paid:120});
    assert.ok(changed.has(2) && !changed.has(1));
    check(2,null);
    check(1,'grace');
    edit(4,{CCY:'USD',Paid:100});
    check(3,'schedule');
    check(1,null);
    edit(4,{CCY:'CNY',Paid:-10});
    check(4,'allocation');
    check(2,null);
    edit(4,{Paid:90});
    check(2,'grace');
    edit(2,{Due:'2026-06-29'});
    check(2,null);
    check(3,'schedule');
    const single = [rows[1],{...rows[4],taskId:'other',data:{...rows[4].data,CCY:'USD',Paid:100}}];
    assert.equal(rules.create(single,[rule]).issues(0)[0].en,fixture.messages.grace[1]);
  }
});

test('dated FIFO matches every bilingual ledger case and recalculates affected contracts on cash-flow edits', async () => {
  const {dated_schedule:input,messages} = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const rule = {type:'installments',column:'Total',contract:'ID',payment:'Paid',as_of:'2026-07-07',
    grace_days:2,grace_mode:'business',holidays:['2026-07-06'],workdays:['2026-07-04'],
    allocation:'fifo',planned:'Planned',due:'Due',payment_date:'Date',refund:'Refund'};
  const rows = input.map(([ID,CCY,Paid,Total,Planned,Due,Status,Date,Refund]) =>
    ({taskId:'ledger',data:{ID,CCY,Paid,Total,Planned,Due,Status,Date,Refund}}));
  const engine = rules.create(rows,[rule]);
  const issues = (i,source = engine) => Array.from(source.issues(i), ({zh,en}) => [zh,en]);
  const check = (i,reason) => assert.deepEqual(issues(i),reason ? [messages[reason]] : [],'ledger row '+i);
  input.forEach((row,i) => check(i,row[9]));
  assert.deepEqual(issues(0,rules.create(rows,[{...rule,workdays:[]}])),[]);
  assert.deepEqual(issues(0,rules.create(rows,[{...rule,as_of:'2026-07-06'}])),[]);
  function edit(i,patch) {
    rows[i] = {...rows[i],data:{...rows[i].data,...patch}};
    const affected = new Set(engine.update(i,rows[i]));
    const rebuilt = rules.create(rows,[rule]);
    rows.forEach((_,j) => assert.deepEqual(issues(j),issues(j,rebuilt),'rebuild row '+j));
    return affected;
  }
  const moved = edit(3,{Date:'2026-07-08'});
  assert.ok(moved.has(0) && !moved.has(4));
  check(0,null);
  edit(3,{Date:'2026-07-07',Refund:'-75'});
  check(0,'grace');
  check(1,'grace');
  edit(3,{Refund:125});
  check(0,null);
  check(1,null);
  check(3,'over_refund');
  edit(3,{Refund:5,CCY:'USD'});
  check(3,null);
  check(4,'schedule');
  edit(3,{Paid:-5});
  check(3,'double_refund');
  check(4,null);
  edit(3,{Refund:'',Date:''});
  check(3,'payment_date');
  edit(3,{Date:'2026-07-08'});
  check(3,null);
  check(4,null);
  edit(5,{Date:'2026-07-07'});
  check(4,'schedule');
  edit(5,{Paid:0,Status:''});
  check(5,'allocation');
  check(4,null);
});

test('FIFO only uses explicitly configured payment dates and refunds in existing workbooks', async () => {
  const {messages} = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules');
  const rule = {type:'installments',column:'Total',contract:'ID',payment:'Paid',as_of:'2026-07-07',
    planned:'Planned',due:'Due',allocation:'fifo'};
  const rows = [{taskId:'ledger',data:{ID:'old',CCY:'USD',Paid:100,Total:100,Planned:100,Due:'2026-07-03',
    'Payment Date':'2026-07-08',Refund:'-20'}}];
  const issues = extra => Array.from(rules.create(rows,[{...rule,...extra}]).issues(0), issue => issue.en);
  assert.deepEqual(issues({}),[]);
  assert.deepEqual(issues({payment_date:'Payment Date'}),[messages.overdue[1]]);
  assert.deepEqual(issues({payment_date:'Payment Date',as_of:'2026-07-08'}),[]);
  assert.deepEqual(issues({refund:'Refund'}),[messages.overdue[1]]);
  assert.deepEqual(issues({refund:'Missing'}),[messages.schedule[1]]);
});

test('installments isolate documents and currencies and move terminal warnings on incremental edits', async () => {
  const fixture = require('./finance_cases.json');
  const p = await openPage('http://localhost/');
  const rules = p.evaluate('businessRules'), general = p.evaluate('resultQuality');
  const rule = {type:'installments',column:'Contract Total',contract:'Contract No',payment:'Paid'};
  const rows = general.records([{task_id:'a',result:{mode:'rows',rows:fixture.contracts.map(
    ([id,CCY,Paid,total])=>({'Contract No':id,CCY,Paid,'Contract Total':total}))}},
    {task_id:'b',result:{mode:'rows',rows:[{'Contract No':'A',CCY:'USD',Paid:400,'Contract Total':400}]}}]);
  const engine = rules.create(rows,[rule]);
  const issues = i => Array.from(engine.issues(i), item => [item.zh,item.en]);
  fixture.contracts.forEach((row,i)=>assert.deepEqual(issues(i),row[4] ? [fixture.messages[row[4]]] : [],String(i)));
  assert.deepEqual(issues(rows.length-1),[]);
  assert.equal(general.create(rows,[rule]).issues(3).length,0);
  function edit(i, data) {
    rows[i] = {...rows[i],data:{...rows[i].data,...data}};
    const affected = engine.update(i,rows[i]);
    const rebuilt = rules.create(rows,[rule]);
    for (let j=0;j<rows.length;j++) assert.deepEqual(issues(j),Array.from(rebuilt.issues(j), x=>[x.zh,x.en]),String(j));
    return Array.from(affected).sort((a,b)=>a-b);
  }
  assert.deepEqual(edit(1,{Paid:70}),[1,5]);
  assert.deepEqual(issues(5),[]);
  assert.deepEqual(edit(5,{CCY:'CNY'}),[1,5,6]);
  assert.deepEqual(issues(1),[fixture.messages.installments]);
  assert.deepEqual(issues(6),[fixture.messages.installments]);
  assert.deepEqual(edit(5,{CCY:'USD'}),[1,5,6]);
  assert.deepEqual(edit(7,{'Contract Total':60}),[7]);
  assert.deepEqual(issues(7),[]);
  assert.deepEqual(edit(18,{Paid:40}),[18,19]);
  assert.deepEqual(issues(19),[fixture.messages.installments]);
  edit(18,{Paid:'bad'});
  assert.deepEqual(issues(19),[]);
  const missing = rules.create([{taskId:'missing',data:{'Contract No':'1',Paid:100,CCY:'USD'}}],[rule]);
  assert.equal(missing.issues(0)[0].en, fixture.messages.total[1]);
  edit(3,{'Contract No':'B'});
  edit(3,{Paid:'bad'});
  edit(0,{CCY:'EUR'});
});

test('invoice checks distinguish tax amounts, currency conflicts and installment credits across edits',async()=>{
  const p = await openPage('http://localhost/');
  const business = p.evaluate('businessRules');
  const codes = p.evaluate('fields => resultQuality.check([{task_id:"t",result:{fields}}]).map(x=>x.code).join(",")');
  assert.equal(codes({'未税金额':'(CNY 100.00)','Tax Amount':'USD 13.00','Gross Amount':'113 EUR','退款金额':'(€1.20)'}),'');
  assert.equal(codes({'Net Amount':'CNY 1,00','含税金额':'(12 USD','Tax Rate (%)':'12%0','分期金额':'--5'}),'amount,amount,number,amount');
  const record = (Item,Currency,Amount) => ({taskId:'contract',data:{Item,Currency,Amount}});
  const rows = [record('1','CNY','100.10'),record('2','RMB','(¥20.10)'),record('All','CNY','80')];
  const totals = business.create(rows,[{type:'subtotal', column:'Amount',label:'Item',total:'All'}]);
  assert.equal(totals.issues(2).length,0);
  assert.deepEqual(Array.from(totals.update(0,record('1','EUR','100.10'))),[0,2]);
  assert.match(totals.issues(2)[0].zh,/币种不一致/);
  assert.match(totals.issues(2)[0].en,/Currencies differ/);
  totals.update(0,rows[0]);
  assert.equal(totals.issues(2).length,0);
  const sum = [{type:'sum',column:'Gross Amount',parts:['Net Amount','Tax Amount']}];
  const invoice = (currency, tax) => ({taskId:'t',data:{币种:currency,'Net Amount':'$100','Tax Amount':tax,'Gross Amount':'113'}});
  const check = business.create([invoice('USD','€13'),invoice('EUR','USD 13'),invoice('USD','13')],sum);
  assert.match(check.issues(0)[0].en,/Currencies differ/);
  assert.match(check.issues(1)[0].zh,/币种不一致/);
  assert.equal(check.issues(2).length,0);
  const sparse = invoice('USD','13');
  delete sparse.data.币种;
  const updated = business.create([sparse],sum);
  assert.equal(updated.issues(0).length,0);
  updated.update(0,invoice('EUR','13'));
  assert.match(updated.issues(0)[0].en,/Currencies differ/);
  assert.ok(html.includes('选择金额字段时') && html.includes('detected currency columns must also match'));
});

test('accounting negatives and percentage rates agree between display checks and exact ranges', async () => {
  const p = await openPage('http://localhost/');
  const codes = p.evaluate('fields => resultQuality.check([{task_id:"t", result:{fields}}]).map(x => x.code).join(",")');
  const business = p.evaluate('businessRules');
  const checks = [{type:'range',column:'Amount',min:-1234.5,max:-1234.5},
                  {type:'range',column:'Rate',min:-0.025,max:-0.025}];
  const rows = ['(1,234.50 €)', '($1,234.50)', '￥(1,234.50)', '（人民币1,234.50元）', '−1234.5 USD']
    .map(Amount => ({data:{Amount,Rate:'（2.50％）'}}));
  const invalid = {Amount:'$12€',Rate:'(-2.50%)'};
  const index = business.create([...rows,{data:invalid}],checks);
  rows.forEach(({data},i) => {
    assert.equal(codes(data),'');
    assert.equal(index.issues(i).length,0);
  });
  assert.equal(codes(invalid),'amount,number');
  assert.equal(index.issues(rows.length).length,2);
  assert.equal(codes({'金额 (€)':'1,23.00 €','Amount (EUR)':'(€-2.50)',Rate:'$2%'}),'amount,amount,number');
});

test('single file field checks preserve zero and false, calendar boundaries, valid currencies and optional fields', async () => {
  const p = await openPage('http://localhost/');
  const codes = p.evaluate('fields => resultQuality.check([{task_id:"t", result:{fields}}]).map(x => x.code).join(",")');
  assert.equal(codes({名称: 'A', 金额: {value:0}, 数量: 0, active: false, date: '20251231', note: ''}), '');
  assert.equal(codes({金额: '￥-1,024.60', 交易日期: '2024/2/29 23:59', 税率: '13%', Weight: '1e-4'}), '');
  assert.equal(codes({金额: '1元2', 日期: '2024-04-31', 数量: 'NaN', '项目(必填)': '', ID: {}}), 'amount,date,number,missing,missing');
  assert.equal(codes({Amount:'Infinity', OrderDate:'2023-13-01', Qty: '1e999'}), 'amount,date,number');
  assert.equal(codes({Date: '2023-02-29', 'Invoice no.': '  ', number: '1.2.3', memo: ''}), 'date,missing,number');
  const check = p.evaluate('resultQuality.check');
  const issues = check([
    {task_id:'one', result:{mode:'rows', rows:[{'金额（元）': 5}]}},
    {task_id:'two', result:{mode:'rows', rows:[{'金额（万元）': 5}]}},
    {task_id:'three', result:{mode:'rows', template_headers:['Name', 'Amount'], rows:[{Name:'A'}]}}
  ]);
  assert.deepEqual(Array.from(issues, i => [i.index, i.column, i.code]), [[2, 'Amount', 'missing']]);
});

// Supply table DOM nodes to the shipped preview handlers. Clone serialization includes
// all data attributes so the test catches leaking review marks and hidden rows.
test('review queue locates and confirms corrected rows, reopens on edits and saves a complete unmarked table under filtering', async () => {
  const samples = [{task_id:'a', result:{mode:'rows', source_file:'<source>.xlsx', rows:[
    {Name:'A', Amount:'0'}, {Name:'B', Amount:'bad'}, {Name:'C', Amount:5}
  ]}}];
  const before = structuredClone(samples);
  const p = await reviewEditor(samples);
  assert.match(p.list(), /Check the amount/);
  assert.match(p.list(), /&lt;source&gt;\.xlsx/);
  assert.match(p.field('traceDataList').innerHTML, /trace-quality/);
  p.only(true);
  assert.deepEqual(Array.from(p.rows, row => row.dataset.qhide), ['1', undefined, '1']);
  assert.equal(p.rows[1].cells[1].dataset.qmark, 'pending');
  p.locate(1);
  assert.equal(p.selected[0], p.rows[1].cells[1]);
  p.edit(1, 1, '42.00');
  assert.match(p.list(), /No rule violations after editing/);
  assert.ok(!p.rows[1].dataset.qhide);
  p.confirmRow(1);
  assert.match(p.list(), /No rows need review/);
  assert.equal(p.rows[1].cells[1].dataset.qmark, 'reviewed');
  assert.ok(p.rows.every(row => row.dataset.qhide));
  const submitted = p.evaluate('editorHtmlForSubmission()');
  assert.doesNotMatch(submitted, /qorigin|qmark|qhide/);
  assert.deepEqual(JSON.parse(submitted).map(row => row.cells.map(c => c.value)), [['A','0'],['B','42.00'],['C','5']]);
  assert.deepEqual(samples, before);
  p.evaluate('runTableAction("deleteRow")');
  assert.match(p.field('docEditorStatus').textContent, /Turn off the review filter/);
  p.only(false);
  assert.match(p.list(), /Reopen/);
  p.confirmRow(1);
  assert.match(p.list(), /Needs review/);
  p.confirmRow(1);
  p.edit(1, 1, 'new error');
  assert.match(p.list(), /Check the amount/);
  p.select('languageSelect', 'zh');
  assert.match(p.list(), /金额格式异常/);
  assert.match(p.field('qualitySummary').textContent, /待复核 1 行/);
  p.select('languageSelect', 'en');
  assert.match(p.list(), /Confirm review/);
  p.evaluate('resetDocEditorForNewResult()');
  assert.ok(p.field('qualityNotice').classes.has('hidden'));
  assert.equal(p.list(), '');
  p.checkStorage();
});

test('field review highlights only the extracted value and stops at the template boundary', async () => {
  const p = await reviewEditor([{task_id:'field',result:{ fields:{ Date:{value:'2025/2/29'}, name:'Ann', ID:0 } }}]);
  assert.match(p.list(), /unrecognized date/);
  assert.equal(p.rows[0].cells[1].dataset.qmark, 'pending');
  assert.equal(p.rows[0].cells[0].dataset.qmark, undefined);
  p.edit(0, 1, '2024-02-29');
  p.confirmRow(0);
  await p.click('qualityRecheck');
  assert.match(p.list(), /Confirmed/);
  p.evaluate('qualityReview.begin(true)');
  assert.ok(p.field('qualityPanel').classes.has('hidden'));
  await p.click('qualityOpen');
  assert.match(p.dialogs.pop(), /closes the template preview/);
  assert.ok(p.evaluate('qualityReview.showingTemplate()'));
  let submitted;
  Object.assign(p.evaluate('window'), {
    confirm: () => true,
    apiJson: async (url, options) => { submitted = JSON.parse(options.body); return {}; }
  });
  p.evaluate('currentDownloadUrl = "/download/filled.xlsx"; activeOutputTemplateFile = {name:"input.xlsx"}');
  await p.click('qualityOpen');
  p.evaluate('currentTaskIds = ["field"]; runState = "done"; refreshDocumentEditState()');
  await p.evaluate('saveEditedDocumentToServer()');
  assert.equal(submitted.source_filename, '');
  assert.equal(submitted.template_filename, '');
  assert.equal(submitted.sheet_name, '');
  assert.deepEqual(submitted.task_ids, ['field']);
  assert.doesNotMatch(submitted.html, /qmark|qhide|qorigin/);
});

test('mixed batches use file-specific schemas and preserve the correct trace offset after a field-only document', async () => {
  const p = await reviewEditor([
    {task_id:'fields', result:{fields:{Name:{value:'A'}}}},
    {task_id:'first', result:{mode:'rows',rows:[{Amount:0}]}},
    {task_id:'last', result:{mode:'rows',rows:[{Amount:0}]}}
  ]);
  await p.click('qualityRecheck');
  assert.equal(p.rows.length, 3);
  assert.match(p.list(), /Identical to first · Row 1/);
  assert.doesNotMatch(p.list(), /blank/);
  assert.equal(p.evaluate('currentTraceItems.map(item => item.row_index).join()'), '0,1,2');
  p.confirmRow(2);
  p.edit(1, 1, '42');
  assert.match(p.list(), /No rule violations after editing/);
  assert.equal(p.rows[2].cells[0].dataset.qmark, 'pending');
  p.edit(0, 1, 'xyz');
  assert.match(p.list(), /Check the amount/);
});

test('large result review defers the editor, pages issues and confines confirmations to the present result', async () => {
  const p = await reviewEditor([{task_id:'many',result:{mode:'rows',
    rows:Array.from({length: 220}, (_, i) => ({Name:'row' + i, Amount:'x'}))}}]);
  assert.match(p.field('qualitySummary').textContent, /220 rows to review/);
  assert.equal(p.rows.length, 0);
  assert.equal(p.evaluate('updateTraceItemValue(currentTraceItems.findIndex(item => item.field === "Amount"), "5.00")'), true);
  assert.equal(p.rows.length, 0);
  await p.click('qualityOpen');
  assert.equal(p.rows.length, 220);
  assert.match(p.list(), /No rule violations after editing/);
  assert.equal((p.list().match(/data-qconfirm/g) || []).length, 5);
  await p.click('qualityNext');
  assert.match(p.list(), /data-qconfirm="5"/);
  p.confirmRow(5);
  assert.match(p.field('qualitySummary').textContent, /219 rows to review/);
  p.evaluate('renderResults()');
  assert.match(p.field('qualitySummary').textContent, /219 rows to review · 0 confirmed/);
});

function savedRevision(item) {
  const {task_id, version, confirmed = [], pending = [], rules_key = '', changes = []} = item;
  return {task_id, revision:{version:version + 1, confirmed, pending, rules_key, has_original:true,
    history:[{at:'2026-01-02T10:30:00Z',action:'save',changed:changes.length,confirmed:confirmed.length,
      samples:changes.map(({row,field})=>({row,field}))}]}};
}

test('a completed single file restores saved revisions after refresh using only session metadata', async () => {
  const p = await extractionPage();
  await p.start('single');
  p.poll();
  const result = {status:'completed',mode:'rows',rows:[{Name:'private name',Amount:'8'}],
    revision:{version:3,confirmed:[0],pending:[],has_original:true}};
  await p.reply('/task/single/result',result);
  const record = JSON.parse(p.session.getItem(resumeKey));
  assert.equal(record.single,true);
  assert.doesNotMatch(JSON.stringify(record), /private name|Amount|revision|confirmed|rows|prompt/);
  const restored = await reloadBatch(p.session, () => result);
  assert.deepEqual(restored.rendered,['single']);
  assert.equal(restored.evaluate('currentResults[0].result.revision.version'),3);
  assert.equal(restored.evaluate('currentResults[0].result.rows[0].Amount'),'8');
  assert.deepEqual(restored.downloads,[]);
  assert.ok(restored.calls.every(call => call.method === 'GET'));
});

test('saved cross-file corrections use task-local coordinates and reappear with review state on reload', async () => {
  const docs = [
    {task_id:'first',result:{mode:'rows',rows:[{Name:'A',Amount:0},{Name:'B',Amount:1}]}},
    {task_id:'second',result:{mode:'rows',rows:[{Name:'C',Amount:'error'}]}}
  ];
  const p = await reviewEditor(docs);
  const calls = [], downloads = [];
  revisionPage(p, async (url, options) => {
    const {items} = JSON.parse(options.body);
    calls.push({path:new URL(url).pathname, items});
    return {items:items.map(savedRevision)};
  });
  p.evaluate('window').downloadResult = url => downloads.push(new URL(url));
  p.only(true);
  p.edit(2,1,'8.50');
  p.confirmRow(2);
  await p.click('revisionSave');
  assert.equal(calls[0].path,'/results/revisions');
  assert.deepEqual(calls[0].items.map(item=>item.task_id),['second']);
  assert.deepEqual(calls[0].items[0].changes,[{row:0,field:'Amount',value:'8.50'}]);
  assert.deepEqual(calls[0].items[0].confirmed,[0]);
  assert.deepEqual(calls[0].items[0].pending,[]);
  assert.equal(docs[1].result.rows[0].Amount,'8.50');
  assert.equal(docs[0].result.rows[0].Amount,0);
  assert.match(p.field('revisionStatus').textContent,/saved/);
  p.select('revisionFile','1');
  assert.match(p.field('revisionHistory').textContent,/Version 1.*\n.*#1 Amount/);
  for (const suffix of ['Excel','Csv','Json']) await p.click('revision' + suffix);
  assert.deepEqual(downloads.map(url=>url.pathname),['/export/excel/batch','/export/csv','/export/json']);
  assert.ok(downloads.every(url=>url.searchParams.get('task_ids') === 'first,second'));
  const again = await reviewEditor(structuredClone(docs));
  assert.match(again.list(),/Confirmed/);
  again.only(true);
  assert.ok(again.rows.every(row=>row.dataset.qhide));
  again.only(false);
  again.edit(2,1,'11');
  assert.match(again.list(),/Needs review/);
  assert.ok(!again.field('revisionHint').classes.has('hidden'));
  p.checkStorage();
});

test('field revisions preserve evidence, original viewer escapes values and restore clears confirmations', async () => {
  const docs = [{task_id:'one',result:{fields:{Name:'A',Amount:{value:'x',quote:'original quote'}}}}];
  const p = await reviewEditor(docs);
  const original = structuredClone(docs[0].result);
  original.fields.Name = '<b>alert</b>';
  const calls = [];
  revisionPage(p, async (url, options) => {
    calls.push(new URL(url).pathname+new URL(url).search);
    if (url.endsWith('/result?original=true')) {
      assert.equal(options.headers['X-A23-Preview'],'full');
      return original;
    }
    const item = JSON.parse(options.body).items[0];
    if (url.endsWith('/restore')) assert.deepEqual(item,{task_id:'one',version:1});
    else {
      assert.deepEqual(item.changes,[{row:1,field:'Amount',value:'0'}]);
      assert.deepEqual(item.confirmed,[1]);
    }
    return {items:[savedRevision(item)]};
  });
  p.edit(1,1,'0');
  p.confirmRow(1);
  await p.click('revisionSave');
  assert.deepEqual(docs[0].result.fields.Amount, {value:'0',quote:'original quote'});
  await p.click('revisionView');
  assert.match(p.field('revisionOriginalTable').innerHTML,/&lt;b&gt;alert/);
  assert.equal(p.rows[1].cells[1].textContent,'0');
  p.select('languageSelect','zh');
  assert.match(p.field('revisionPage').textContent,/只读原始结果/);
  await p.click('revisionRestore');
  assert.deepEqual(calls,['/results/revisions','/task/one/result?original=true','/task/one/result?original=true','/results/restore']);
  assert.equal(p.rows[1].cells[1].textContent,'x');
  assert.match(p.list(),/待复核/);
  assert.equal(docs[0].result.revision.version,2);
  assert.match(p.field('revisionStatus').textContent,/已还原/);
});

test('a stale revision blocks export and keeps drafts, edits made while saving remain dirty', async () => {
  const p = await reviewEditor([{task_id:'single',result:{mode:'rows',rows:[{Name:'N',Amount:4}]}}]);
  let complete;
  const calls = [], downloads = [];
  revisionPage(p, (url, options) => {
    const item = JSON.parse(options.body).items[0];
    calls.push(item);
    return new Promise(resolve=>{ complete = () => resolve({items:[savedRevision(item)]}); });
  });
  p.edit(0,1,'5');
  await p.click('revisionSave');
  await p.click('revisionSave');
  assert.equal(calls.length,1);
  p.edit(0,1,'6');
  complete();
  await tick();
  assert.match(p.field('revisionStatus').textContent,/Save again/);
  Object.assign(p.evaluate('window'), {downloadResult:url=>downloads.push(url), apiJson: async (url, options)=>{
    calls.push(JSON.parse(options.body).items[0]);
    throw Object.assign(new Error('This result has changed. Reload it before saving.'),{status:409});
  }});
  await p.click('revisionCsv');
  assert.equal(calls[1].version,1);
  assert.deepEqual(calls[1].changes,[{row:0,field:'Amount',value:'6'}]);
  assert.deepEqual(downloads,[]);
  assert.match(p.field('revisionStatus').textContent,/Reload/);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionStatus').textContent,/新版本/);
  assert.equal(p.rows[0].cells[1].textContent,'6');
});

test('large-table cell input and confirmation avoid other DOM rows and update dependent duplicates', async () => {
  const rows = Array.from({length:1000}, (_, i) => ({Name:'N'+i,Amount:i}));
  rows[999] = {...rows[0]};
  const p = await reviewEditor([{task_id:'big',result:{mode:'rows',rows}}]);
  await p.click('qualityOpen');
  assert.equal(p.rows.length,150);
  const distant = p.rows[90], cells = distant.cells;
  let reads = 0;
  Object.defineProperty(distant,'cells',{get(){ reads++; return cells; }});
  const editor = p.field('docEditor');
  const query = editor.querySelector.bind(editor);
  let tableReads = 0;
  editor.querySelector = selector => { if (selector === 'table') tableReads++; return query(selector); };
  assert.match(p.list(),/Identical/);
  p.edit(0,1,'44');
  assert.doesNotMatch(p.list(),/Identical/);
  assert.match(p.evaluate('qualityReview.badge(999)'),/Review/);
  p.confirmRow(999);
  assert.equal(p.evaluate('qualityReview.badge(999)'),'');
  p.edit(0,1,'0');
  assert.match(p.list(),/Identical/);
  assert.match(p.evaluate('qualityReview.badge(999)'),/Review/);
  assert.equal(reads,0);
  assert.equal(tableReads,0);
  p.locate(999);
  assert.equal(p.rows.at(-1).dataset.qorigin,'999');
  assert.equal(p.rows.at(-1).cells[1].dataset.qmark,'pending');
  assert.ok(p.rows.at(-1).cells.includes(p.selected[0]));
});

test('review decisions reopen under a different business rule set and structural changes cannot overwrite a task', async () => {
  const p = await reviewEditor([{task_id:'task',result:{mode:'rows',rows:[{Name:'A',Amount:12}],
    revision:{version:2,confirmed:[0],pending:[],rules_key:'other_rules'}}}]);
  assert.match(p.list(), /Needs review/);
  let submitted = false;
  revisionPage(p, async () => {submitted=true;});
  p.headers[0].textContent = 'renamed';
  await p.click('qualityRecheck');
  await p.click('revisionSave');
  assert.equal(submitted,false);
  assert.match(p.field('revisionStatus').textContent,/Only original value cells/);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionStatus').textContent,/仅可回写/);
});

test('legacy approvals survive recheck across leap day and reload of a rolling installment rule', async () => {
  const {set,rules_key,rows} = require('./finance_cases.json').legacy_review;
  const local = storage([[businessStorage,JSON.stringify({sets:[set],active:set})]]);
  const revision = {version:2,confirmed:[0,3],pending:[1],rules_key,history:[]};
  const docs = [{task_id:'ledger',result:{mode:'rows',rows,revision}}];
  let date = [2028,1,29];
  const beforeGateway = win => {
    win.Date = class extends Date {
      constructor(...args) { super(...(args.length ? args : date)); }
    };
  };
  const open = () => reviewEditor(structuredClone(docs),{savedStorage:local,beforeGateway});
  const p = await open();
  assert.equal(p.evaluate('businessRules.key(activeBusinessRules())'),rules_key);
  assert.match(p.field('qualitySummary').textContent,/1 row to review · 2 confirmed/);
  assert.equal((p.list().match(/has an unpaid balance/g)||[]).length,1);
  date = [2028,2,1];
  await p.click('qualityRecheck');
  for (const page of [p,await open()]) {
    assert.match(page.field('qualitySummary').textContent,/2 rows to review · 2 confirmed/);
    assert.equal((page.list().match(/has an unpaid balance/g)||[]).length,3);
    assert.equal(page.evaluate('qualityReview.badge(0)'),'');
    assert.match(page.list(), /Confirmed · ledger · Row 1/);
    assert.match(page.evaluate('qualityReview.badge(2)'),/Review/);
    page.select('languageSelect','zh');
    assert.match(page.list(),/仍有欠付金额/);
  }
  p.edit(0,2,'50');
  assert.match(p.evaluate('qualityReview.badge(0)'),/Review/);
});

test('review-only saves bind the effective financial subset without the local set or unrelated rules',async()=>{
  const {rule,columns,rows}=auditFixture();
  const implicit={...rule};
  delete implicit.as_of;
  const active={version:1,name:'Private',rules:[{type:'required',column:'Absent'},implicit]};
  const docs=[{task_id:'one',result:{mode:'rows',rows:rows.map(row=>Object.fromEntries(columns.map((k,i)=>[k,row[i]])))}}];
  const p=await reviewEditor(docs,{savedStorage:storage([[businessStorage,JSON.stringify({sets:[active],active})]])});
  const requests=[];
  revisionPage(p,async(url,opts)=>{
    const [item]=JSON.parse(opts.body).items;
    requests.push(item);
    return {items:[savedRevision(item)]};
  });
  p.confirmRow(0);
  await p.click('revisionSave');
  assert.deepEqual(requests[0].changes,[]);
  assert.deepEqual(requests[0].confirmed,[0]);
  assert.deepEqual(requests[0].finance_rules,[{...implicit,tolerance:0}]);
  assert.match(requests[0].finance_review_date,/^\d{4}-\d\d-\d\d$/);
  assert.doesNotMatch(JSON.stringify(requests),/Private|Absent|required/);
});

test('configured day-first dates override the year-first check, with rules bound to the saved decision', async () => {
  const set = {version:1,name:'Dates',rules:[{type:'date',column:'Date',format:'DD/MM/YYYY'}]};
  const local = storage([[businessStorage, JSON.stringify({sets:[set],active:set})]]);
  const docs = [{task_id:'day',result:{mode:'rows',rows:[{Name:'One', Date:'29/02/2024'},{Name:'Two', Date:'29/02/2025'}]}}];
  const p = await reviewEditor(docs, {savedStorage:local});
  assert.match(p.field('qualitySummary').textContent,/1 row to review/);
  assert.match(p.list(),/valid date in DD\/MM\/YYYY/);
  assert.doesNotMatch(p.list(),/unrecognized date/);
  const requests = [];
  revisionPage(p, async (url, options) => {
    const item = JSON.parse(options.body).items[0];
    requests.push(item);
    return {items:[savedRevision(item)]};
  });
  p.confirmRow(1);
  await p.click('revisionSave');
  assert.deepEqual(requests[0].confirmed,[1]);
  assert.deepEqual(requests[0].changes,[]);
  assert.equal(requests[0].rules_key,p.evaluate('businessRules.key(activeBusinessRules())'));
  assert.doesNotMatch(JSON.stringify(requests),/DD\/MM|Dates|One|Two/);
  const restored = await reviewEditor(structuredClone(docs),{savedStorage:local});
  assert.match(restored.list(),/Confirmed/);
  await restored.click('businessDisable');
  assert.match(restored.field('qualitySummary').textContent,/2 rows to review/);
});

test('Save and download persists value edits first and leaves toolbar formatting in a separate document', async () => {
  const p = await reviewEditor([{task_id:'r',result:{mode:'rows',rows:[{Name:'A',Amount:'1'}]}}]);
  const calls = [];
  revisionPage(p,async (url,options)=>{
    const body = JSON.parse(options.body);
    calls.push({path:new URL(url).pathname,body});
    return body.items ? {items:body.items.map(savedRevision)} : {filename:'saved.xlsx'};
  });
  p.edit(0,1,'2.00');
  await p.click('docSaveServerBtn');
  assert.deepEqual(calls.map(item=>item.path),['/results/revisions','/table/edit/save']);
  assert.deepEqual(calls[0].body.items[0].changes,[{row:0,field:'Amount',value:'2.00'}]);
  assert.doesNotMatch(calls[1].body.html,/qorigin|qmark|qhide/);
  assert.match(calls[1].body.html,/2\.00/);
  assert.ok(p.field('revisionHint').classes.has('hidden'));
});

test('paged review keeps global coordinates while filtering, navigating and undoing across pages', async () => {
  const rows = Array.from({length:451}, (_, i) => ({Name:'N'+i,Amount:i}));
  rows[382].Amount = 'bad';
  const p = await reviewEditor([{task_id:'a',result:{mode:'rows',rows}}]);
  await p.click('qualityOpen');
  assert.match(p.field('qualityTableRange').textContent,/1–150 \/ 451.*4 pages/);
  p.select('languageSelect','zh');
  assert.match(p.field('qualityTableRange').textContent,/共 4 页/);
  p.select('languageSelect','en');
  p.field('qualityTablePage').value = '3';
  await p.click('qualityTableGo');
  assert.equal(p.rows[82].dataset.qorigin,'382');
  p.confirmRow(382);
  p.evaluate('window').targetCell = p.rows[82].cells[1];
  assert.equal(p.evaluate('pushDocUndoState("test", targetCell)'),true);
  p.edit(82,1,'45.00');
  assert.match(p.list(),/Needs review/);
  await p.click('qualityTableNext');
  assert.equal(p.rows.length,1);
  p.edit(0,1,'999');
  p.only(true);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['382','450']);
  p.confirmRow(382);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['450']);
  p.evaluate('restoreDocUndoState()');
  assert.equal(p.field('qualityOnly').checked,false);
  assert.equal(p.field('qualityTablePage').value,'3');
  assert.equal(p.rows[82].cells[1].textContent,'bad');
  assert.equal(p.rows[82].cells[1].dataset.qmark,'reviewed');
  p.only(true);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['450']);
  assert.equal(p.rows[0].cells[1].textContent,'999');
  assert.equal(p.evaluate('qualityReview.allowBulkEdit()'),false);
  await p.click('qualityRecheck');
  p.only(false);
  await p.click('qualityTableExpand');
  assert.equal(p.evaluate('qualityReview.allowBulkEdit()'),true);
  assert.equal(p.rows.length,451);
  assert.equal(p.rows[450].cells[1].textContent,'999');
  assert.deepEqual(JSON.parse(p.evaluate('JSON.stringify(qualityReview.payload()[0].changes)')),
    [{row:450,field:'Amount',value:'999'}]);
});

test('a one-cell save with hundreds of prior confirmations sends only changes since the last save', async () => {
  const rows = Array.from({length:650}, (_, i) => ({Name:'N'+i,Amount:i}));
  const confirmed = rows.map((_,i)=>i);
  const docs = [{task_id:'reviewed',result:{mode:'rows',rows,revision:{version:7,confirmed,pending:[],rules_key:''}}}];
  const p = await reviewEditor(docs);
  const calls = [], downloads = [];
  revisionPage(p,async (url,options)=>{
    const [item] = JSON.parse(options.body).items;
    calls.push(item);
    const pending = item.review_delta.pending;
    return {items:[savedRevision({...item,confirmed:confirmed.filter(i=>!pending.includes(i)),pending})]};
  });
  p.evaluate('window').downloadResult = url => downloads.push(new URL(url));
  await p.click('qualityOpen');
  p.edit(0,1,'1.00');
  p.edit(0,1,'2.34');
  await p.click('qualityTableNext');
  p.edit(8,1,'60');
  p.confirmRow(158);
  await p.click('revisionSave');
  assert.deepEqual(calls[0].changes,[{row:0,field:'Amount',value:'2.34'},{row:158,field:'Amount',value:'60'}]);
  assert.deepEqual(calls[0].review_delta,{confirmed:[158],pending:[0],cleared:[]});
  assert.equal(calls[0].confirmed,undefined);
  assert.ok(JSON.stringify(calls[0]).length < 300);
  assert.equal(rows[0].Amount,'2.34');
  assert.equal(rows[158].Amount,'60');
  assert.equal(p.evaluate('traceNeedsRefresh'),true);
  p.evaluate('showPanel("tracePanel")');
  assert.equal(p.evaluate('traceNeedsRefresh'),false);
  assert.equal(p.evaluate('currentTraceItems.find(t=>t.row_index===158 && t.field==="Amount").value'),'60');
  p.evaluate('showPanel("previewPanel")');
  p.confirmRow(0);
  await p.click('revisionSave');
  assert.equal(calls[1].version,8);
  assert.deepEqual(calls[1].changes,[]);
  assert.deepEqual(calls[1].review_delta,{confirmed:[0],pending:[],cleared:[]});
  p.confirmRow(0);
  p.confirmRow(0);
  await p.click('revisionSave');
  assert.equal(calls.length,2);
  assert.match(p.field('revisionStatus').textContent,/No changes/);
  await p.click('qualityTableNext');
  p.edit(3,1,'new');
  await p.click('docSaveServerBtn');
  assert.equal(calls.length,3);
  assert.equal(calls[2].version,9);
  assert.deepEqual(calls[2].changes,[{row:303,field:'Amount',value:'new'}]);
  assert.equal(downloads[0].pathname,'/export/excel');
  assert.equal(downloads[0].searchParams.get('task_id'),'reviewed');
});

test('review filtering can find reopened offscreen duplicates and paged mixed schemas protect unrelated columns', async () => {
  const rows = Array.from({length:415},(_,i)=>({Name:'N'+i,Amount:i}));
  rows[0].Amount = 'bad';
  rows[413] = {...rows[0]};
  const p = await reviewEditor([{task_id:'first',result:{mode:'rows',rows}},
    {task_id:'other',result:{mode:'fields',fields:{Total:'55.00'}}}]);
  await p.click('qualityOpen');
  assert.equal(p.evaluate('docEditor.querySelector("table").contentEditable'),'false');
  p.evaluate('window').firstCells = p.rows[0].cells;
  assert.deepEqual(Array.from(p.evaluate('firstCells.map(qualityReview.lockedCell)')),[false,false,true]);
  p.confirmRow(413);
  p.only(true);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['0']);
  p.edit(0,1,'7');
  assert.match(p.list(),/data-qfocus="413"/);
  p.locate(413);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['0','413']);
  assert.equal(p.selected[0],p.rows[1].cells[1]);
  p.confirmRow(413);
  p.confirmRow(0);
  assert.equal(p.rows.length,0);
  p.only(false);
  p.field('qualityTablePage').value = '999';
  await p.click('qualityTableGo');
  p.evaluate('window').lastCells = p.rows.at(-1).cells;
  assert.deepEqual(Array.from(p.evaluate('lastCells.map(qualityReview.lockedCell)')),[true,true,false]);
  assert.equal(p.rows.at(-1).dataset.qorigin,'415');
  p.edit(p.rows.length-1,2,'60');
  const drafts = JSON.parse(p.evaluate('JSON.stringify(qualityReview.payload())'));
  assert.deepEqual(drafts.map(d=>[d.task_id,d.changes]),[
    ['first',[{row:0,field:'Amount',value:'7'}]],['other',[{row:0,field:'Total',value:'60'}]]]);
});

test('paged vertical fields preserve evidence, offscreen trace edits and unfiltered output', async () => {
  const fields = Object.fromEntries(Array.from({length:321}, (_,i)=>['F'+i,{value:i,quote:'excerpt '+i}]));
  const p = await reviewEditor([{task_id:'task',result:{mode:'fields',fields}}]);
  await p.click('qualityOpen');
  p.evaluate('window').cells = p.rows[0].cells;
  assert.deepEqual(Array.from(p.evaluate('cells.map(qualityReview.lockedCell)')),[true,false,true,true]);
  p.edit(10,1,'first');
  p.evaluate('qualityReview.traceChanged({task_id:"task",field:"F320"},"<last>")');
  p.only(true);
  assert.deepEqual(p.rows.map(row=>row.dataset.qorigin),['10','320']);
  assert.equal(p.rows[1].cells[1].textContent,'<last>');
  assert.equal(p.rows[1].cells[3].textContent,'excerpt 320');
  const html = p.evaluate('editorHtmlForSubmission()');
  assert.match(html,/first.*excerpt 250.*&lt;last&gt;/);
  assert.doesNotMatch(html,/qorigin|qmark|qhide/);
  const draft = JSON.parse(p.evaluate('JSON.stringify(qualityReview.payload()[0])'));
  assert.deepEqual(draft.changes,[{row:10,field:'F10',value:'first'},{row:320,field:'F320',value:'<last>'}]);
  assert.doesNotMatch(JSON.stringify(draft),/excerpt/);
});

// Delegate to the actual document editor listeners. Native focus movement and
// selection ranges are exercised separately by the headless browser.
function fullKeyboard(p) {
  const editor = p.field('docEditor'), win = p.evaluate('window');
  const table = editor.querySelector('table');
  const header = {cells:p.headers, dataset:{}, rowIndex:0};
  p.headers.forEach((cell,i) => {
    cell.parentElement = header;
    cell.cellIndex = i;
    Object.defineProperty(cell, 'innerHTML', {
      get() { return this.textContent; }, set(value) { this.textContent = value; }
    });
  });
  table.rows = [header, ...p.rows];
  editor.contains = cell => table.rows.some(row => row.cells.includes(cell));
  let active;
  win.getSelection = () => ({anchorNode:active});
  for (const row of table.rows) for (const cell of row.cells) {
    cell.isContentEditable = true;
    cell.closest = selector => ({'td,th':cell, tr:row, table, thead:row === header ? header : null})[selector];
    cell.scrollIntoView = () => {};
    cell.getClientRects = () => row.dataset.qhide ? [] : [{}];
  }
  function send(type, props = {}) {
    const event = Object.assign(new Event(type, {cancelable:true}), props);
    Object.defineProperty(event, 'target', {value:active});
    return editor.dispatchEvent(event);
  }
  return {
    focus(row, col) {
      if (active) send('focusout');
      active = table.rows[row+1].cells[col];
      send('focusin');
      return active;
    },
    key(key, modifiers) { return send('keydown', {key, ...modifiers}); },
    type(value, before = true) {
      if (before) assert.ok(send('beforeinput'));
      active.textContent = value;
      send('input');
    }
  };
}

test('full table uses native Tab, skips hidden rows on Enter and leaves composition and shortcuts alone', async () => {
  const doc = draftDocument();
  doc.result.rows.push({Name:'C', Amount:'bad'});
  doc.result.rows[0].Amount = 'bad';
  const p = await reviewEditor([doc]);
  p.only(true);
  const {focus,key} = fullKeyboard(p);
  assert.equal(p.field('docEditor').querySelector('table').contentEditable, 'false');
  focus(0,1);
  assert.match(p.field('docEditorStatus').textContent, /Shift\+Enter inserts/);
  for (const shiftKey of [false,true]) assert.ok(key('Tab',{shiftKey}));
  for (const modifier of [{isComposing:true},{keyCode:229},{ctrlKey:true},{altKey:true},{metaKey:true}]) {
    assert.ok(key('Enter',modifier));
  }
  assert.equal(p.selected.length,0);
  assert.equal(key('Enter'),false);
  assert.equal(p.selected[0],p.rows[2].cells[1]);
  focus(2,1);
  assert.equal(key('Enter'),false);
  assert.equal(p.selected.length,1);
  p.select('languageSelect','zh');
  focus(0,1);
  assert.match(p.field('docEditorStatus').textContent, /Shift\+Enter 换行/);
});

test('full editor Shift+Enter replaces a selection with a literal revision newline in one undo step', async () => {
  const local = storage([]);
  const p = await reviewEditor([draftDocument()], {savedStorage:local});
  const {focus,key} = fullKeyboard(p);
  const cell = focus(0,0), win = p.evaluate('window');
  const selection = {anchorNode:cell, focusNode:cell, rangeCount:1,
    getRangeAt:() => ({
      deleteContents() { cell.textContent = 'Ace'; },
      insertNode(n) { cell.textContent = 'A' + n.textContent + 'ce'; }
    }),
    collapse(n,offset) { this.after = [n.textContent, offset]; }
  };
  cell.contains = target => target === cell;
  win.getSelection = () => selection;
  win.Node = {TEXT_NODE:3};
  win.document.createTextNode = textContent => ({textContent, nextSibling:{nodeType:3, length:2}});
  assert.equal(key('Enter',{shiftKey:true}),false);
  assert.deepEqual(selection.after,['\n',1]);
  assert.deepEqual(draftItems(local)[0].changes,[{row:0,field:'Name',value:'A\nce'}]);
  assert.equal(p.evaluate('docUndoStack.length'),1);
  assert.equal(key('Escape'),false);
  assert.equal(cell.textContent,'Alice');
  assert.deepEqual(draftItems(local),[]);
});

test('Escape on a full table header restores the schema and earlier review decisions', async () => {
  const local = storage([]), doc = draftDocument();
  doc.result.rows[0].Amount = 'bad';
  const p = await reviewEditor([doc], {savedStorage:local});
  const {focus,type,key} = fullKeyboard(p);
  p.confirmRow(0);
  const cell = focus(-1,1);
  type('Notes');
  assert.equal(key('Escape'),false);
  assert.equal(cell.textContent,'Amount');
  assert.equal(p.evaluate('qualityReview.badge(0)'),'');
  assert.deepEqual(draftItems(local)[0].confirmed,[0]);
});

test('full editor cancels only this focus session, preserving earlier revisions, confirmations and undo', async () => {
  const local = storage([]);
  const p = await reviewEditor([draftDocument()], {savedStorage:local});
  const {focus,type,key} = fullKeyboard(p);
  const cell = focus(0,1);
  type('42');
  p.confirmRow(0);
  focus(1,1);
  assert.equal(key('Escape'),false);
  assert.equal(cell.textContent,'42');
  focus(0,1);
  type('56',false);
  type('567');
  assert.ok(key('Escape',{isComposing:true}));
  assert.equal(cell.textContent,'567');
  assert.equal(key('Escape'),false);
  assert.equal(cell.textContent,'42');
  assert.equal(p.evaluate('docUndoStack.length'),1);
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  const [item] = draftItems(local);
  assert.deepEqual(item.changes,[{row:0,field:'Amount',value:'42'}]);
  assert.deepEqual(item.confirmed,[0]);
  assert.equal(key('z',{ctrlKey:true}),false);
  assert.equal(cell.textContent,'7');
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
  assert.deepEqual(draftItems(local),[]);
});

test('Escape restores dependent duplicate decisions even after intermediate checks or delayed input', async () => {
  const local = storage([]), doc = draftDocument();
  doc.result.rows[1] = {...doc.result.rows[0]};
  const p = await reviewEditor([doc], {savedStorage:local});
  const {focus,type,key} = fullKeyboard(p);
  p.confirmRow(1);
  focus(0,0);
  type('Other');
  assert.match(p.evaluate('qualityReview.badge(1)'), /Review/);
  type('third');
  assert.equal(key('Escape'),false);
  assert.equal(p.evaluate('qualityReview.badge(1)'),'');
  assert.deepEqual(draftItems(local)[0].confirmed,[1]);
  assert.deepEqual(draftItems(local)[0].changes,[]);
  p.evaluate('window').setTimeout = () => 42;
  type('t');
  assert.equal(key('Escape'),false);
  assert.equal(p.rows[0].cells[0].textContent,'Alice');
  assert.equal(p.evaluate('qualityReview.badge(1)'),'');
  assert.equal(p.evaluate('docUndoStack.length'),0);
});

function draftDocument(id='draft', version=0) {
  return {task_id:id, result:{status:'completed',mode:'rows',source_file:id+'.txt',
    rows:[{Name:'Alice',Amount:'7'},{Name:'Bob',Amount:'9'}],
    source_document:{html:'do not store this evidence'},
    ...(version ? {revision:{version,confirmed:[],pending:[],rules_key:'',history:[]}} : {})}};
}

test('local drafts flush the last keystroke on page exit, recover values and decisions across batch order and clear on save',async()=>{
  const local = storage([]);
  const first = await reviewEditor([draftDocument('a'),draftDocument('b',4)],{savedStorage:local});
  first.edit(2,1,'80');
  first.confirmRow(2);
  const callbacks=[];
  first.evaluate('window').setTimeout = fn => callbacks.push(fn);
  first.edit(3,0,'<last>');
  first.evaluate('window').dispatchEvent(new Event('pagehide'));
  const [item]=draftItems(local);
  assert.equal(item.task_id,'b');
  assert.equal(item.version,4);
  assert.deepEqual(item.changes,[{row:0,field:'Amount',value:'80'},{row:1,field:'Name',value:'<last>'}]);
  assert.deepEqual(item.review_delta,{confirmed:[0],pending:[1],cleared:[]});
  assert.doesNotMatch(JSON.stringify(item),/do not store|Alice|Bob|\.txt/);
  assert.equal((await reviewEditor([draftDocument('z')],{savedStorage:local})).evaluate('revisionDrafts.pending()'),false);
  const p = await reviewEditor([draftDocument('b',4),draftDocument('a')],{savedStorage:local});
  assert.equal(p.rows[0].cells[1].textContent,'7');
  assert.equal(p.evaluate('revisionDrafts.pending()'),true);
  assert.match(p.field('revisionDraftPick').innerHTML,/b\.txt.*v4/);
  const saves=[];
  revisionPage(p,async (url,options)=>{
    const [draft]=JSON.parse(options.body).items;
    saves.push(draft);
    return {items:[savedRevision({...draft, ...draft.review_delta})]};
  });
  await p.click('revisionDraftRestore');
  assert.equal(saves.length,0);
  assert.equal(p.rows[0].cells[1].textContent,'80');
  assert.equal(p.rows[1].cells[0].textContent,'<last>');
  assert.equal(p.rows[2].cells[1].textContent,'7');
  assert.match(p.list(),/Confirmed/);
  assert.equal(draftItems(local).length,1);
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  await p.click('revisionSave');
  assert.deepEqual(saves,[item]);
  assert.deepEqual(draftItems(local),[]);
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
  p.checkStorage();
});

test('draft discard is explicit and isolated by writer, version and task, and storage failure does not block saving', async()=>{
  const local = storage([]);
  const open = () => reviewEditor([draftDocument()],{savedStorage:local});
  const [p,q] = await Promise.all([open(),open()]);
  p.edit(1,0,'Tab A');
  q.edit(1,0,'Tab B');
  assert.equal(draftItems(local).length,2);
  revisionPage(p,async (_,o)=>({items:JSON.parse(o.body).items.map(savedRevision)}));
  await p.click('revisionSave');
  assert.equal(draftItems(local).length,1);
  assert.equal(draftItems(local)[0].changes[0].value,'Tab B');
  const r = await open();
  await r.click('revisionDraftDiscard');
  assert.equal(draftItems(local).length,1);
  r.evaluate('window').confirm = () => true;
  await r.click('revisionDraftDiscard');
  assert.deepEqual(draftItems(local),[]);
  assert.equal(r.evaluate('revisionDrafts.pending()'),false);
  const s = await open();
  local.setItem = () => {throw Error('storage full');};
  s.edit(0,1,'999');
  assert.match(s.field('revisionDraftStatus').textContent,/unavailable or full/);
  revisionPage(s,async (_,o)=>({items:JSON.parse(o.body).items.map(savedRevision)}));
  await s.click('revisionSave');
  assert.equal(s.evaluate('currentResults[0].result.rows[0].Amount'),'999');
  assert.equal(s.evaluate('resultRevisions.dirty()'),false);
});

test('a successful save rotates a draft containing only edits made while the request was in flight',async()=>{
  const local = storage([]);
  const p = await reviewEditor([draftDocument()],{savedStorage:local});
  let finish;
  revisionPage(p,(_,opts)=>new Promise(resolve=>{
    finish=()=>resolve({items:JSON.parse(opts.body).items.map(savedRevision)});
  }));
  p.edit(0,1,'10');
  await p.click('revisionSave');
  p.edit(1,1,'11');
  finish();
  await tick();
  const drafts=draftItems(local);
  assert.equal(drafts.length,1);
  assert.equal(drafts[0].version,1);
  assert.deepEqual(drafts[0].changes,[{row:1,field:'Amount',value:'11'}]);
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
});

function conflictPlan(draft, version=2) {
  return {task_id:draft.task_id,version,rules_key:'',skipped_reviews:1,
    changes:draft.changes.filter(c=>c.row===1),
    conflicts:draft.changes.filter(c=>c.row===0).map(c=>({row:0,field:c.field,local:c.value,
      server:c.field==='Name'?'<server>':'15'})),
    review_delta:{confirmed:[],pending:[],cleared:[]}};
}

test('a 409 opens per-cell conflict choices, keeps non-conflicting edits and merges only selected values at the new version',async()=>{
  const docs = [draftDocument('a',1),draftDocument('b')];
  const p=await reviewEditor(docs);
  const calls=[];
  const latest=draftDocument('a',2).result;
  latest.rows=[{Name:'<server>',Amount:'15'},{Name:'Other edit',Amount:'9'}];
  revisionPage(p,async (url,o)=>{
    const path=new URL(url).pathname;
    const item=o.body && JSON.parse(o.body).items[0];
    calls.push({path,item});
    if (path==='/results/revisions/plan') return {items:[conflictPlan(item)]};
    if (path==='/task/a/result') return latest;
    if (item.version===1) throw Object.assign(new Error('This result has changed. Reload it before saving.'),{status:409});
    return {items:[savedRevision({...item,pending:[0,1]})]};
  });
  p.edit(0,0,'<local>');
  p.edit(0,1,'61');
  p.edit(1,1,'62');
  await p.click('revisionSave');
  assert.deepEqual(calls.map(c=>c.path),['/results/revisions','/results/revisions/plan']);
  assert.match(p.field('revisionMergeCells').innerHTML,/&lt;local&gt;.*&lt;server&gt;/s);
  assert.doesNotMatch(p.field('revisionMergeCells').innerHTML,/<local>|<server>/);
  assert.match(p.field('revisionMergeSummary').textContent,/2 conflicts.*1 other edit/);
  assert.ok(p.field('revisionMergeApply').disabled);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionMergeCells').innerHTML,/保留本地.*采用服务端/s);
  await p.click('revisionMergeLocal');
  p.field('revisionMergeCells').dataset={choice:'server',cellIndex:'0'};
  await p.click('revisionMergeCells');
  assert.equal(p.field('revisionMergeApply').disabled,false);
  await p.click('revisionMergeApply');
  assert.equal(calls.length,4);
  assert.equal(calls[3].item.version,2);
  assert.deepEqual(calls[3].item.changes,[{row:1,field:'Amount',value:'62'},{row:0,field:'Amount',value:'61'}]);
  assert.deepEqual(docs[0].result.rows,[{Name:'<server>',Amount:'61'},{Name:'Other edit',Amount:'62'}]);
  assert.equal(docs[0].result.revision.version,3);
  assert.equal(docs[1].result.rows[0].Amount,'7');
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.evaluate('revisionMerge.active()'),false);
});

test('stale drafts are never silently applied, a second version race reopens choices, all-server creates no revision',async()=>{
  const local=storage([]);
  const old=await reviewEditor([draftDocument('a')],{savedStorage:local});
  old.edit(0,1,'old draft');
  const doc=draftDocument('a',2);
  const p=await reviewEditor([doc],{savedStorage:local});
  const calls=[];
  let version=2;
  revisionPage(p,async(url,options)=>{
    const path=new URL(url).pathname;
    calls.push(path);
    if (path==='/results/revisions/plan') return {items:[conflictPlan(JSON.parse(options.body).items[0],version)]};
    assert.equal(path,'/task/a/result');
    version=3;
    const result=draftDocument('a',3).result;
    result.rows[0].Amount='15';
    return result;
  });
  await p.click('revisionDraftRestore');
  assert.equal(p.rows[0].cells[1].textContent,'7');
  assert.equal(p.evaluate('revisionMerge.active()'),true);
  await p.click('revisionMergeLocal');
  await p.click('revisionMergeApply');
  assert.equal(calls.filter(path=>path.endsWith('/plan')).length,2);
  assert.equal(p.field('revisionMergeApply').disabled,true);
  assert.equal(draftItems(local).length,1);
  await p.click('revisionMergeServer');
  await p.click('revisionMergeApply');
  assert.equal(doc.result.revision.version,3);
  assert.equal(doc.result.rows[0].Amount,'15');
  assert.equal(calls.includes('/results/revisions'),false);
  assert.equal(draftItems(local).length,0);
});

test('windowed change pages accept unknown totals and do not disable downloads or skip the last page', async()=>{
  const p=await reviewEditor([comparisonDocument('one')]);
  revisionPage(p,async url=>{
    const req=new URL(url);
    if (req.pathname.endsWith('/versions')) return availableVersions(3,2,1,0);
    assert.equal(req.searchParams.get('window'),'true');
    const all=req.searchParams.get('changed_only')==='false';
    const more=req.searchParams.get('offset')==='0';
    return {from_version:0,to_version:3, changed:all||more?null:51,total:all?200:more?null:51,has_more:more,
      cells:Array.from({length:more?50:1},(_,row)=>({row,field:'A',before:1,after:2,changed:true}))};
  });
  await p.click('revisionDiffToggle');
  assert.match(p.field('revisionDiffSummary').textContent,/1–50.*more available/);
  assert.equal(p.field('revisionDiffSingleCsv').disabled,false);
  await p.click('revisionDiffNext');
  assert.equal(p.field('revisionDiffNext').disabled,true);
  assert.match(p.field('revisionDiffSummary').textContent,/51 cells changed/);
  p.field('revisionDiffOnly').checked=false;
  p.select('revisionDiffOnly','');
  await tick();
  assert.match(p.field('revisionDiffSummary').textContent,/50 changed on this page.*200 cells total/);
});

test('the read-only large result view compares saved versions without requesting the full result',async()=>{
  const p=await serverPreview(['one','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows());
  p.select('resultPageFile','1');
  await p.click('resultPageCompare');
  await p.reply('/task/two/versions',availableVersions(2,1,0));
  assert.equal(p.requests[0].searchParams.get('window'),'true');
  await p.reply('/task/two/diff',{from_version:0,to_version:2,total:1,changed:1,has_more:false,
    cells:[{row:199,field:'Amount',before:3,after:4,changed:true}]});
  assert.match(p.field('revisionDiffGrid').innerHTML,/#200 · Amount/);
  assert.equal(p.field('revisionPanel').classes.has('hidden'),false);
  await p.click('revisionDiffRollback');
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
  p.select('resultPageFile','0');
  assert.equal(p.field('revisionPanel').classes.has('hidden'),true);
  assert.equal(p.field('revisionDiffGrid').innerHTML,'');
  assert.equal(p.evaluate('resultPager.active()'),true);
});

test('vertical drafts address the original field position and never copy evidence or trust damaged coordinates',async()=>{
  const local=storage([]);
  const sample=()=>[{task_id:'fields',result:{mode:'fields',status:'completed',fields:{
    Name:'Customer',Amount:{value:'bad',quote:'local private quote',source_file:'private.docx'}}}}];
  const p=await reviewEditor(sample(),{savedStorage:local});
  p.edit(1,1,'9.00');
  p.confirmRow(1);
  const [draft]=draftItems(local);
  assert.deepEqual(draft.changes,[{row:1,field:'Amount',value:'9.00'}]);
  assert.doesNotMatch(JSON.stringify(draft),/private|Customer|quote/);
  const key=local.writes.find(([k])=>k.startsWith('a23.revision.draft.v1:'))[0];
  const valid=local.getItem(key);
  local.setItem(key,'{');
  const damaged=await reviewEditor(sample(),{savedStorage:local});
  assert.equal(damaged.field('revisionDraftRestore').disabled,true);
  local.setItem(key,JSON.stringify({at:Date.now(),item:{...draft,
    changes:[...draft.changes,{row:9,field:'Missing',value:'x'}]}}));
  const invalid=await reviewEditor(sample(),{savedStorage:local});
  await invalid.click('revisionDraftRestore');
  assert.equal(invalid.rows[1].cells[1].textContent,'bad');
  assert.equal(invalid.evaluate('resultRevisions.dirty()'),false);
  assert.match(invalid.field('revisionStatus').textContent,/incompatible/i);
  local.setItem(key,valid);
  const recovered=await reviewEditor(sample(),{savedStorage:local});
  await recovered.click('revisionDraftRestore');
  assert.equal(recovered.rows[1].cells[1].textContent,'9.00');
  assert.equal(recovered.rows[1].cells[3].textContent,'local private quote');
  assert.match(recovered.list(),/Confirmed/);
  assert.deepEqual(draftItems(local),[draft]);
});

test('a delayed merge plan cannot overwrite fresh input and unconfirmed choices cannot be saved',async()=>{
  const p=await reviewEditor([draftDocument('a',1)]);
  let reply;
  const calls=[];
  revisionPage(p,async(url,o)=>{
    const [item]=JSON.parse(o.body).items;
    calls.push(item);
    if (url.endsWith('/plan')) return new Promise(resolve=>{reply=()=>resolve({items:[conflictPlan(item)]});});
    throw Object.assign(new Error('This result has changed. Reload it before saving.'),{status:409});
  });
  p.edit(0,1,'8');
  await p.click('revisionSave');
  p.edit(0,1,'9');
  reply();
  await tick();
  assert.equal(p.evaluate('revisionMerge.active()'),false);
  assert.equal(draftItems(p.local)[0].changes[0].value,'9');
  assert.match(p.field('revisionStatus').textContent,/changed during comparison/);
  await p.click('revisionSave');
  reply();
  await tick();
  assert.equal(p.evaluate('revisionMerge.active()'),true);
  await p.click('revisionMergeApply');
  await p.click('revisionSave');
  assert.equal(calls.length,4);
  assert.equal(p.evaluate('revisionMerge.active()'),true);
  await p.click('revisionMergeCancel');
  assert.equal(p.evaluate('revisionMerge.active()'),false);
  assert.equal(p.rows[0].cells[1].textContent,'9');
  assert.equal(draftItems(p.local).length,1);
});

function typePageValue(p, row, field, text) {
  const grid = p.field('resultPageGrid');
  grid.dataset.pageCell = row+':'+field;
  grid.textContent = text;
  grid.dispatchEvent(new Event('input'));
}

async function acknowledgePages(p) {
  const {options,body} = p.requests[0];
  assert.equal(options.headers['X-A23-Preview'],'1');
  const {items} = JSON.parse(body);
  await p.reply('/results/revisions',{items:items.map(({task_id,version,rules_key}) =>
    ({task_id,revision:{version:version+1,rules_key,has_original:true}}))});
  return items;
}

test('page editor overlays only changed cells, aggregates absolute offsets, saves and exports without loading the full table',async()=>{
  const p = await serverPreview();
  const first = pagedRows();
  first.revision.rules_key='orders';
  await p.reply('/task/one/result',first);
  await p.click('resultPageEdit');
  assert.match(p.grid(),/contenteditable="plaintext-only".*data-page-cell="1:Name"/);
  assert.equal(p.evaluate('resultPager.edit(304,"Name","offscreen")'),false);
  assert.equal(p.evaluate('resultPager.edit(0,"missing","unknown")'),false);
  typePageValue(p,1,'Name','<local>');
  typePageValue(p,1,'Amount','102');
  typePageValue(p,1,'Amount','1');
  assert.equal(p.field('resultPageGrid').dataset.edited,undefined);
  await p.click('resultPageNext');
  assert.ok(p.field('resultPageSave').disabled);
  assert.equal(p.evaluate('resultPager.edit(1,"Name","too late")'),false);
  await p.reply('/task/one/result/page',pagedRows(10));
  typePageValue(p,15,'Amount','1015');
  typePageValue(p,15,'result_page','');
  await p.click('resultPagePrev');
  assert.match(p.grid(),/data-edited="1">&lt;local&gt;/);
  p.select('languageSelect','zh');
  assert.match(p.field('resultPageChanges').textContent,/1 个文件共 3 格未保存/);
  p.evaluate('revisionDrafts.flush()');
  const [draft]=draftItems(p.local);
  assert.deepEqual(draft,{task_id:'one',version:2,rules_key:'orders',changes:[
    {row:1,field:'Name',value:'<local>'},{row:15,field:'Amount',value:'1015'},
    {row:15,field:'result_page',value:''}],review_delta:{confirmed:[],pending:[1,15],cleared:[]}});
  await p.click('resultPageSave');
  assert.equal(p.evaluate('resultPager.edit(1,"Name","during save")'),false);
  assert.ok(p.field('resultPageGrid').inert);
  assert.deepEqual(await acknowledgePages(p),[draft]);
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
  assert.equal(p.evaluate('currentResults[0].result.rows.length'),10);
  assert.equal(p.evaluate('activeRun.jobs[0].result.usage.total_tokens'),26);
  assert.equal(p.evaluate('resultPager.version()'),3);
  assert.match(p.grid(),/&lt;local&gt;/);
  assert.doesNotMatch(p.grid(),/data-edited/);
  await p.click('resultPageNext');
  assert.equal(p.requests[0].searchParams.get('version'),'3');
  await p.reply('/task/one/result/page',pagedRows(10,{version:3}));
  await p.click('resultPageExport');
  assert.equal(p.downloads[0].searchParams.get('task_id'),'one');
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
});

test('page editor restores a last-page draft on demand, clears a reverted value and keeps edits on save failure',async()=>{
  const p=await serverPreview(['one'],{draft:true});
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageEdit');
  assert.equal(p.evaluate('revisionDrafts.pending()'),true);
  await p.click('revisionDraftRestore');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'300',limit:'10',version:'2'});
  await p.reply('/task/one/result/page',pagedRows(300));
  assert.match(p.grid(),/draft text/);
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  assert.equal(draftItems(p.local).length,1);
  typePageValue(p,304,'Name','<City 304>');
  p.evaluate('revisionDrafts.flush()');
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.evaluate('resultRevisions.dirty()'),false);
  typePageValue(p,304,'Name','Keep this');
  await p.click('resultPageSave');
  await p.reply('/results/revisions',new Error('Offline'));
  assert.match(p.field('revisionStatus').textContent,/Could not save/);
  assert.equal(draftItems(p.local)[0].changes[0].value,'Keep this');
  assert.ok(p.evaluate('resultRevisions.dirty()'));
  assert.equal(p.field('resultPageGrid').inert,false);
  await p.click('resultPageSave');
  await acknowledgePages(p);
  assert.match(p.grid(),/Keep this/);
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.requests.length,0);
});

test('page editor saves mixed batch coordinates including integer-like vertical fields and small local files',async()=>{
  const p=await serverPreview(['one','vertical','small']);
  await p.reply('/task/one/result',pagedRows());
  const vertical={mode:'fields',status:'completed',fields:{'10':{value:'ten'},'2':false},
    columns:['10','2'],result_page:{offset:0,limit:2,total:4,version:0}};
  await p.reply('/task/vertical/result',vertical);
  await p.reply('/task/small/result',{mode:'rows',status:'parsed',rows:[{Part:'abc'}]});
  await p.click('resultPageEdit');
  typePageValue(p,3,'Amount','103');
  p.select('resultPageFile','1');
  assert.match(p.grid(),/data-page-cell="0:10">ten.*data-page-cell="1:2">false/);
  typePageValue(p,0,'10','TEN');
  await p.click('resultPageNext');
  await p.reply('/task/vertical/result/page',{...vertical,fields:{X:'x',Y:null},columns:['X','Y'],
    result_page:{...vertical.result_page,offset:2}});
  typePageValue(p,3,'Y','why');
  p.select('resultPageFile','2');
  typePageValue(p,0,'Part','ABC');
  p.select('resultPageFile','1');
  assert.match(p.grid(),/TEN/);
  await p.click('resultPageSave');
  const items=await acknowledgePages(p);
  assert.deepEqual(items.map(({task_id,version,changes})=>[task_id,version,changes]),[
    ['one',2,[{row:3,field:'Amount',value:'103'}]],
    ['vertical',0,[{row:0,field:'10',value:'TEN'},{row:3,field:'Y',value:'why'}]],
    ['small',0,[{row:0,field:'Part',value:'ABC'}]]
  ]);
  assert.match(p.grid(),/TEN/);
  assert.equal(p.evaluate('currentResults[1].result.fields["10"].value'),'TEN');
  assert.equal(p.evaluate('Object.keys(currentResults[1].result.fields).length'),2);
  p.select('resultPageFile','2');
  assert.match(p.grid(),/ABC/);
  assert.equal(p.requests.length,0);
});

test('page editor retains edits on a stale page and rebases only first and visible windows with per-cell choices',async()=>{
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageEdit');
  typePageValue(p,0,'Name','mine');
  typePageValue(p,0,'Amount','44');
  await p.click('resultPageNext');
  await p.reply('/task/one/result/page',pagedRows(10));
  typePageValue(p,12,'Amount','99');
  await p.click('resultPageNext');
  const stale=()=>Object.assign(new Error('version changed'),{status:409});
  await p.reply('/task/one/result/page',stale());
  assert.match(p.field('resultPageStatus').textContent,/Save to compare/);
  assert.equal(p.field('resultPageSave').disabled,false);
  await p.click('resultPageSave');
  const draft=JSON.parse(p.requests[0].body).items[0];
  await p.reply('/results/revisions',stale());
  const plan=conflictPlan(draft,3);
  plan.changes=[draft.changes[2]];
  await p.reply('/results/revisions/plan',{items:[plan]});
  await p.click('revisionMergeServer');
  p.field('revisionMergeCells').dataset={choice:'local',cellIndex:'1'};
  await p.click('revisionMergeCells');
  await p.click('revisionMergeApply');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'0',limit:'10',version:'3'});
  const latest=pagedRows(0,{version:3});
  latest.rows[0]={Name:'<server>',Amount:'15'};
  await p.reply('/task/one/result/page',latest);
  assert.equal(p.requests[0].searchParams.get('offset'),'10');
  const second=pagedRows(10,{version:3});
  second.rows[2].Name='remote only';
  await p.reply('/task/one/result/page',second);
  const [merged]=await acknowledgePages(p);
  assert.equal(merged.version,3);
  assert.deepEqual(merged.changes,[{row:12,field:'Amount',value:'99'},{row:0,field:'Amount',value:'44'}]);
  assert.match(p.grid(),/remote only.*>99</);
  assert.equal(p.evaluate('resultPager.version()'),4);
  assert.equal(p.evaluate('revisionMerge.active() || resultRevisions.dirty()'),false);
  await p.click('resultPagePrev');
  assert.match(p.grid(),/&lt;server&gt;.*>44</);
  assert.equal(p.requests.length,0);
  assert.deepEqual(draftItems(p.local),[]);
});

test('page editor requires a successful save before explicitly switching to global review',async()=>{
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageEdit');
  typePageValue(p,2,'Name','updated');
  p.evaluate('window').confirm=()=>false;
  await p.click('resultPageFull');
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  p.evaluate('window').confirm=()=>true;
  await p.click('resultPageFull');
  await acknowledgePages(p);
  const full=pagedRows(0,{version:3,full:true});
  full.rows[2].Name='updated';
  await p.reply('/task/one/result',full);
  assert.ok(p.evaluate('qualityReview.paged()'));
  assert.equal(p.evaluate('currentRowData.length'),305);
  assert.equal(p.evaluate('resultPager.active()'),false);
  assert.ok(!p.field('previewPanel').classes.has('page-editing'));
  assert.deepEqual(draftItems(p.local),[]);
});

test('old full-review decisions cannot be silently submitted by the page editor, even when the base is stale',async()=>{
  for (const version of [2,3]) {
    const p=await serverPreview(['one'],{draft:true});
    const key=draftPrefix+'one:2:writer';
    const draft=JSON.parse(p.local.getItem(key));
    draft.item.confirmed=[0];
    p.local.setItem(key,JSON.stringify(draft));
    await p.reply('/task/one/result',pagedRows(0,{version}));
    await p.click('resultPageEdit');
    await p.click('revisionDraftRestore');
    assert.match(p.field('revisionStatus').textContent,/Load full results/);
    p.select('languageSelect','zh');
    assert.match(p.field('revisionStatus').textContent,/加载完整结果/);
    assert.deepEqual(draftItems(p.local),[draft.item]);
    assert.equal(p.evaluate('resultRevisions.dirty()'),false);
    assert.equal(p.requests.length,0);
  }
});

test('page editor rechecks a stale draft after another race, then can accept all server values without any write',async()=>{
  const p=await serverPreview(['one'],{draft:true});
  const key=draftPrefix+'one:2:writer';
  const draft=JSON.parse(p.local.getItem(key));
  draft.item.changes[0].row=0;
  draft.item.pending=[0];
  p.local.setItem(key,JSON.stringify(draft));
  await p.reply('/task/one/result',pagedRows(0,{version:3}));
  await p.click('resultPageEdit');
  await p.click('revisionDraftRestore');
  for (const version of [3,4]) {
    const item=JSON.parse(p.requests[0].body).items[0];
    assert.equal(item.confirmed,undefined);
    assert.deepEqual(item.review_delta.pending,[0]);
    await p.reply('/results/revisions/plan',{items:[conflictPlan(item,version)]});
    assert.equal(p.field('revisionMergeApply').disabled,true);
    await p.click('revisionMergeServer');
    await p.click('revisionMergeApply');
    assert.equal(p.requests[0].searchParams.get('version'),String(version));
    if (version===3) {
      await p.reply('/task/one/result/page',Object.assign(new Error('changed again'),{status:409}));
      assert.equal(draftItems(p.local).length,1);
    } else {
      const latest=pagedRows(0,{version});
      latest.rows[0].Name='<server>';
      await p.reply('/task/one/result/page',latest);
    }
  }
  assert.match(p.grid(),/&lt;server&gt;/);
  assert.equal(p.evaluate('resultPager.version()'),4);
  assert.equal(p.requests.length,0);
  assert.deepEqual(draftItems(p.local),[]);
  assert.match(p.field('revisionStatus').textContent,/No extra revision/);
});

test('numeric field order and review coordinates survive switching from server pages to the full editor',async()=>{
  const p=await serverPreview();
  const first={mode:'fields',status:'completed',columns:['Name','10'],fields:{Name:'first','10':'second'},
    result_page:{offset:0,limit:2,total:3,version:0}};
  await p.reply('/task/one/result',first);
  await p.click('resultPageEdit');
  typePageValue(p,1,'10','changed');
  await p.click('resultPageSave');
  const [saved]=await acknowledgePages(p);
  assert.deepEqual(saved.changes,[{row:1,field:'10',value:'changed'}]);
  await p.click('resultPageFull');
  assert.equal(p.requests[0].options.headers['X-A23-Preview'],'full');
  await p.reply('/task/one/result',{mode:'fields',status:'completed',fields:{Name:'first','2':'third','10':'changed'},
    columns:['Name','10','2'],revision:{version:1,confirmed:[2],pending:[1]}});
  assert.equal(p.evaluate('resultQuality.records(currentResults).map(r=>r.schema[0].name).join(",")'),'Name,10,2');
  assert.equal(p.evaluate('normalizeTaskResult("one",currentResults[0].result).map(c=>c.field).join(",")'),'Name,10,2');
});

test('extra columns remain marked and a page edit is committed before template download, without a full read',async()=>{
  const p=await serverPreview(['one'],{template:true});
  await p.reply('/task/one/result',{...pagedRows(),declared_column_count:2});
  assert.match(p.grid(),/result_page \*/);
  assert.ok(!p.field('resultPageExtra').classes.has('hidden'));
  await p.click('resultPageEdit');
  typePageValue(p,2,'Name','edit before fill');
  p.evaluate('window').confirm=()=>true;
  await confirmTemplate(p);
  const [item]=await acknowledgePages(p);
  assert.deepEqual(item.changes,[{row:2,field:'Name',value:'edit before fill'}]);
  assert.equal(p.requests[0].body.get('task_id'),'one');
  await p.reply('/autofill',{download_url:'/download/new.xlsx'});
  assert.equal(p.downloads[0].pathname,'/download/new.xlsx');
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
});

test('field draft recovery validates each touched window once and retains its original copy on a read error',async()=>{
  const p=await serverPreview(['one'],{draft:true});
  const key=draftPrefix+'one:2:writer';
  const draft=JSON.parse(p.local.getItem(key));
  draft.item.changes=[{row:3,field:'10',value:'ten'},{row:4,field:'2',value:'two'}];
  draft.item.pending=[3,4];
  p.local.setItem(key,JSON.stringify(draft));
  const fieldsPage=(offset, columns)=>({mode:'fields',status:'completed',columns,
    fields:Object.fromEntries(columns.map(c=>[c,null])),revision:{version:2},
    result_page:{offset,limit:2,total:5,version:2}});
  await p.reply('/task/one/result',fieldsPage(0,['A','B']));
  await p.click('resultPageEdit');
  await p.click('revisionDraftRestore');
  await p.reply('/task/one/result/page',new Error('offline'));
  assert.equal(p.local.getItem(key),JSON.stringify(draft));
  assert.ok(!p.evaluate('resultRevisions.dirty()'));
  assert.match(p.grid(),/0:A/);
  await p.click('revisionDraftRestore');
  assert.equal(p.requests[0].searchParams.get('offset'),'2');
  await p.reply('/task/one/result/page',fieldsPage(2,['C','10']));
  assert.equal(p.requests[0].searchParams.get('offset'),'4');
  await p.reply('/task/one/result/page',fieldsPage(4,['2']));
  assert.equal(p.requests.length,0);
  assert.match(p.grid(),/3:10" data-edited="1">ten/);
  await p.click('resultPageSave');
  assert.deepEqual((await acknowledgePages(p))[0].changes,draft.item.changes);
  assert.equal(p.local.getItem(key),null);
});

function finding(row,code='amount',column='Amount',confirmed=false) {
  return {row,confirmed,issues:[{code,column}]};
}

function findings(rows,opts={}) {
  const confirmed=rows.filter(r=>r.confirmed).length;
  return {version:2,offset:0,limit:10,total:rows.length,pending:rows.length-confirmed,confirmed,rows,...opts};
}

async function reviewAction(p,index,action) {
  p.field('pageReviewRows').dataset={finding:String(index),action};
  await p.click('pageReviewRows');
}

test('server checks page pending issues independently, switch languages and locate a duplicate across wide value pages',async()=>{
  const p=await serverPreview();
  const wide=offset=>{
    const r=pagedRows(offset);
    r.columns.push(...Array.from({length:22},(_,i)=>'column '+i));
    return r;
  };
  await p.reply('/task/one/result',wide(0));
  await p.click('resultPageReview');
  const getBody=()=>JSON.parse(p.requests[0].body);
  assert.deepEqual(getBody(),{version:2,offset:0,code:'',pending_only:true,changes:[],
    review_delta:{confirmed:[],pending:[],cleared:[]},rules_key:'',rules:[]});
  const path='/task/one/result/quality';
  await p.reply(path,findings([finding(1)],{total:2,pending:2,limit:1}));
  assert.match(p.field('pageReviewCounts').textContent,/2 pending/);
  assert.match(p.field('pageReviewRows').innerHTML,/Row 2.*Check the amount/);
  await p.click('pageReviewNext');
  assert.equal(getBody().offset,1);
  const entry=finding(304,'missing','column 21');
  entry.issues.push({code:'duplicate',column:'',matchRow:2});
  await p.reply(path,findings([entry],{total:2,pending:2,limit:1,offset:1}));
  assert.equal(p.field('pageReviewNext').disabled,true);
  assert.match(p.field('pageReviewRows').innerHTML,/Identical to Row 3/);
  p.select('languageSelect','zh');
  assert.match(p.field('pageReviewRows').innerHTML,/第 305 行.*第 3 行.*重复.*定位首行/);
  assert.equal(p.requests.length,0);
  await reviewAction(p,0,'locate');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'300',limit:'10',version:'2'});
  await p.reply('/task/one/result/page',wide(300));
  assert.match(p.grid(),/data-located="1".*304:column 21/s);
  await reviewAction(p,0,'original');
  assert.match(p.grid(),/data-located="1".*2:Name/s);
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
  p.select('pageReviewCode','duplicate');
  assert.equal(getBody().code,'duplicate');
  assert.equal(getBody().offset,0);
  await p.reply(path,findings([]));
  assert.match(p.field('pageReviewStatus').textContent,/没有符合/);
  assert.ok(p.field('pageReviewNext').disabled);
});

test('page and full editors keep temporary composition out of drafts and only commit the selected text', async () => {
  for (const paged of [true,false]) {
    const p = paged ? await serverPreview() : await reviewEditor([draftDocument()]);
    if (paged) {
      await p.reply('/task/one/result',pagedRows());
      await p.click('resultPageEdit');
    }
    const host = p.field(paged ? 'resultPageGrid' : 'docEditor');
    const cell = paged ? host : fullKeyboard(p).focus(0,0);
    if (paged) {
      cell.isContentEditable = true;
      cell.dataset.pageCell = '0:Name';
      cell.textContent = '<City 0>';
      inputEvent(p,cell,'focusin');
    }
    const original = cell.textContent;
    const send = (type,props) => inputEvent(p,cell,type,props,host);
    function type(text) {
      send('beforeinput',{isComposing:true});
      cell.textContent = text;
      send('input',{isComposing:true});
    }
    for (const final of [original,'中文']) {
      send('compositionstart');
      type('zhong');
      for (const key of ['Enter','Escape','Tab']) assert.ok(send('keydown',{key}));
      assert.equal(cell.textContent,'zhong');
      assert.equal(p.selected.length,0);
      assert.equal(p.evaluate('resultRevisions.dirty()'),false);
      assert.deepEqual(draftItems(p.local),[]);
      type(final);
      send('compositionend');
      if (final === original) {
        assert.equal(p.evaluate('docUndoStack.length'),0);
        assert.equal(p.evaluate('resultRevisions.dirty()'),false);
      }
    }
    assert.deepEqual(draftItems(p.local)[0].changes,[{row:0,field:'Name',value:'中文'}]);
    assert.ok(send('keydown',{key:'Escape'}));
    assert.equal(cell.textContent,original);
    assert.equal(p.evaluate('resultRevisions.dirty()'),false);
    assert.deepEqual(draftItems(p.local),[]);
  }
});

test('Escape restores an earlier unsaved amount and its review decision without interrupting IME or Shift+Enter', async () => {
  const p = await serverPreview();
  await p.reply('/task/one/result', pagedRows());
  await p.click('resultPageEdit');
  const grid = p.field('resultPageGrid');
  assert.match(p.field('resultPageChanges').textContent, /Shift\+Enter.*Esc/);
  p.select('languageSelect', 'zh');
  assert.match(p.field('resultPageChanges').textContent, /Tab 切换单元格.*Esc 取消/);
  typePageValue(p, 1, 'Amount', '123');
  await p.click('resultPageReview');
  const path = '/task/one/result/quality';
  await p.reply(path, findings([finding(1)]));
  await reviewAction(p, 0, 'toggle');
  await p.reply(path, findings([], {confirmed:1}));
  const payload = () => JSON.parse(p.evaluate('JSON.stringify(resultPager.payload()[0])'));
  const before = payload();
  assert.deepEqual(before.review_delta.confirmed, [1]);
  grid.dispatchEvent(new Event('focusin'));
  typePageValue(p, 1, 'Amount', '456');
  const key = (key, extra = {}) => grid.dispatchEvent(Object.assign(new Event('keydown', {cancelable:true}), {key}, extra));
  assert.equal(key('Escape', {isComposing:true}), true);
  assert.equal(key('Enter', {keyCode:229}), true);
  assert.equal(key('Enter', {shiftKey:true}), true);
  assert.equal(key('Tab'), true);
  assert.deepEqual(payload().review_delta.pending, [1]);
  assert.equal(grid.textContent, '456');
  assert.equal(key('Escape'), false);
  assert.equal(grid.textContent, '123');
  assert.equal(grid.dataset.edited, '1');
  assert.deepEqual(payload(), before);
});

test('page decisions for two files save only absolute review deltas and editing a confirmed row reopens it',async()=>{
  const p=await serverPreview(['a','b']);
  await p.reply('/task/a/result',pagedRows());
  await p.reply('/task/b/result',pagedRows());
  await p.click('resultPageReview');
  const path='/task/a/result/quality', second='/task/b/result/quality';
  const body=()=>JSON.parse(p.requests[0].body);
  await p.reply(path,findings([finding(1),finding(215)]));
  await reviewAction(p,1,'toggle');
  assert.deepEqual(body().review_delta.confirmed,[215]);
  await p.reply(path,findings([finding(1)],{confirmed:1}));
  await reviewAction(p,0,'toggle');
  await p.reply(path,findings([],{confirmed:2}));
  typePageValue(p,1,'Amount','99');
  assert.match(p.field('pageReviewStatus').textContent,/Recheck/);
  assert.equal(p.field('pageReviewRows').innerHTML,'');
  await p.click('pageReviewRefresh');
  assert.deepEqual(body().changes,[{row:1,field:'Amount',value:'99'}]);
  assert.deepEqual(body().review_delta,{pending:[1],confirmed:[215],cleared:[]});
  await p.reply(path,findings([finding(1,'manual','')],{confirmed:1}));
  assert.match(p.field('pageReviewRows').innerHTML,/No rule violations/);
  p.select('resultPageFile','1');
  assert.ok(p.field('pageReviewPanel').classes.has('hidden'));
  await p.click('resultPageReview');
  assert.deepEqual(body().review_delta.confirmed,[]);
  await p.reply(second,findings([],{confirmed:1}));
  p.field('pageReviewOnly').checked=false;
  p.select('pageReviewOnly','');
  assert.equal(body().pending_only,false);
  await p.reply(second,findings([finding(44,'date','Date',true)]));
  assert.match(p.field('pageReviewRows').innerHTML,/Confirmed.*Reopen/);
  await reviewAction(p,0,'toggle');
  await p.reply(second,findings([finding(44,'date','Date')]));
  p.evaluate('revisionDrafts.flush()');
  assert.equal(draftItems(p.local).length,2);
  await p.click('resultPageSave');
  const [a,b]=await acknowledgePages(p);
  assert.deepEqual(a.review_delta,{pending:[1],confirmed:[215],cleared:[]});
  assert.deepEqual(b,{task_id:'b',changes:[],version:2,rules_key:'',
    review_delta:{confirmed:[],pending:[44],cleared:[]}});
  assert.equal(body().version,3);
  assert.deepEqual(body().review_delta.pending,[]);
  await p.reply(second,findings([finding(44,'date','Date')],{version:3}));
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.evaluate('currentRowData.length'),0);
});

test('page review restores a review-only draft and keeps its decisions after a failed save',async()=>{
  const p=await serverPreview();
  const item={task_id:'one',version:2,rules_key:'',changes:[],review_delta:{confirmed:[304],pending:[9],cleared:[]}};
  const key=draftPrefix+'one:2:earlier';
  p.local.setItem(key,JSON.stringify({at:Date.now(),item}));
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageEdit');
  await p.click('revisionDraftRestore');
  await p.reply('/task/one/result/page',pagedRows(300));
  assert.ok(p.evaluate('resultRevisions.dirty()'));
  assert.match(p.field('resultPageChanges').textContent,/2 review decisions/);
  await p.click('resultPageSave');
  assert.deepEqual(JSON.parse(p.requests[0].body).items,[item]);
  await p.reply('/results/revisions',new Error('offline'));
  assert.deepEqual(draftItems(p.local),[item]);
  await p.click('resultPageSave');
  await acknowledgePages(p);
  assert.deepEqual(draftItems(p.local),[]);
  assert.equal(p.requests.length,0);
});

test('page checks reject stale responses after typing, switching files and server version changes',async()=>{
  const p=await serverPreview(['a','b']);
  await p.reply('/task/a/result',pagedRows());
  await p.reply('/task/b/result',pagedRows());
  await p.click('resultPageReview');
  typePageValue(p,0,'Name','retain me');
  await p.reply('/task/a/result/quality',findings([finding(0)]));
  assert.equal(p.field('pageReviewRows').innerHTML,'');
  await p.click('pageReviewRefresh');
  p.select('resultPageFile','1');
  await p.reply('/task/a/result/quality',findings([finding(1)]));
  assert.equal(p.field('pageReviewRows').innerHTML,'');
  await p.click('resultPageReview');
  await p.reply('/task/b/result/quality',findings([finding(500)]));
  assert.match(p.field('pageReviewStatus').textContent,/Incomplete result page/);
  assert.equal(p.field('pageReviewRows').innerHTML,'');
  p.select('resultPageFile','0');
  await p.click('resultPageReview');
  await p.reply('/task/a/result/quality',Object.assign(new Error('changed'),{status:409}));
  assert.match(p.field('resultPageStatus').textContent,/Save to compare/);
  assert.match(p.grid(),/retain me/);
  assert.equal(p.field('resultPageSave').disabled,false);
});

test('active business rules require consent for page checks and a rule change prevents unsafe approvals',async()=>{
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows());
  p.evaluate('enabledBusinessSet={name:"local set",rules:[{type:"required",column:"Name"}]}');
  p.evaluate('window').confirm=()=>false;
  await p.click('resultPageReview');
  assert.equal(p.requests.length,0);
  p.evaluate('window').confirm=()=>true;
  await p.click('resultPageReview');
  const payload=JSON.parse(p.requests[0].body);
  assert.deepEqual(payload.rules,[{type:'required',column:'Name'}]);
  assert.equal(payload.rules_key,p.evaluate('businessRules.key(activeBusinessRules())'));
  assert.doesNotMatch(p.requests[0].body,/local set|City 1/);
  const entry={row:2,confirmed:false,issues:[{code:'business',column:'<Name>',zh:'请核对必填项',en:'Check required field'}]};
  await p.reply('/task/one/result/quality',findings([entry],{rules_changed:true}));
  assert.match(p.field('pageReviewRows').innerHTML,/&lt;Name&gt;.*Check required field/);
  await reviewAction(p,0,'toggle');
  assert.equal(p.requests.length,0);
  assert.ok(!p.evaluate('resultRevisions.dirty()'));
  p.select('languageSelect','zh');
  assert.match(p.field('pageReviewRows').innerHTML,/请核对必填项/);
  assert.match(p.field('pageReviewStatus').textContent,/规则.*加载完整结果/);
});

test('first paged check binds a nonfinancial rule by identifier on an edit-only save',async()=>{
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows(0,{version:0}));
  p.evaluate('enabledBusinessSet={name:"orders",rules:[{type:"range",column:"Amount",min:25}]}');
  p.evaluate('window').confirm=()=>true;
  await p.click('resultPageReview');
  const key=JSON.parse(p.requests[0].body).rules_key;
  assert.ok(key);
  await p.reply('/task/one/result/quality',findings([finding(0)],{version:0,rules_changed:false}));
  typePageValue(p,0,'Amount','42');
  await p.click('resultPageSave');
  assert.doesNotMatch(p.requests[0].body,/"rules"|orders|"min"/);
  const [item]=await acknowledgePages(p);
  assert.equal(item.rules_key,key);
  assert.deepEqual(item.review_delta,{pending:[0],confirmed:[],cleared:[]});
  await p.reply('/task/one/result/quality',findings([finding(0,'manual','')],{version:1}));
  assert.equal(p.evaluate('currentResults[0].result.revision.rules_key'),key);
});

test('paged revisions freeze the actual service review date only after an approved check',async()=>{
  const p=await serverPreview();
  await p.reply('/task/one/result',pagedRows(0,{version:0}));
  const rule={type:'installments',column:'Amount',contract:'ID',payment:'Paid'};
  p.evaluate('window').rule=rule;
  p.evaluate('enabledBusinessSet={name:"orders",rules:[rule,{type:"range",column:"Amount",min:25}]}');
  p.evaluate('window').confirm=()=>true;
  await p.click('resultPageReview');
  await p.reply('/task/one/result/quality',findings([finding(0)],{version:0,rules_changed:false,review_date:'2026-07-01'}));
  typePageValue(p,0,'Amount','42');
  await p.reply('/task/one/result/quality',findings([finding(0)],{version:0,rules_changed:false,review_date:'2026-07-02'}));
  await p.click('resultPageSave');
  assert.doesNotMatch(p.requests[0].body,/"rules"|orders|"min"/);
  const [item]=await acknowledgePages(p);
  assert.deepEqual(item.finance_rules,[rule]);
  assert.equal(item.finance_review_date,'2026-07-02');
  await p.reply('/task/one/result/quality',findings([finding(0,'manual','')],{version:1,review_date:'2026-07-03'}));
});

test('cross-file summary posts only saved versions, pages matches and locates both rows without losing drafts', async () => {
  const p = await serverPreview(['one','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows(0,{version:3}));
  assert.equal(p.requests.length,0);
  await p.click('resultPageEdit');
  typePageValue(p,1,'Name','local only');
  await p.click('resultPageDuplicates');
  assert.deepEqual(JSON.parse(p.requests[0].body),{items:[{task_id:'one',version:2},{task_id:'two',version:3}],offset:0,limit:10});
  const match = {task_id:'two',row:304,match_task_id:'one',match_row:1};
  const page = {offset:0,limit:10,files:2,skipped:0,total:11,rows:Array(10).fill(match)};
  await p.reply('/results/duplicates',page);
  assert.match(p.field('duplicateCounts').textContent,/11 duplicate rows/);
  await p.click('duplicateNext');
  assert.equal(JSON.parse(p.requests[0].body).offset,10);
  await p.reply('/results/duplicates',{...page,offset:10,rows:[match]});
  assert.equal(p.field('duplicateRange').textContent,'11–11 / 11');
  await p.select('languageSelect','zh');
  assert.match(p.field('duplicateRows').innerHTML,/第 305 行.*首次出现于.*第 2 行/);
  p.field('duplicateRows').dataset={side:'copy',pair:'0'};
  await p.click('duplicateRows');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'300',limit:'10',version:'3'});
  await p.reply('/task/two/result/page',pagedRows(300,{version:3}));
  assert.match(p.grid(),/data-located="1".*City 304/);
  p.field('duplicateRows').dataset={side:'first',pair:'0'};
  await p.click('duplicateRows');
  await tick();
  assert.match(p.grid(),/data-located="1".*local only/);
  assert.equal(p.requests.length,0);
  await p.click('resultPageSave');
  assert.equal(JSON.parse(p.requests[0].body).items[0].changes[0].value,'local only');
  await p.reply('/results/revisions',{items:[{task_id:'one',revision:{version:3,rules_key:'',confirmed:[],pending:[1]}}]});
  assert.ok(p.field('duplicatePanel').classes.has('hidden'));
});

test('duplicate lookup rejects invalid coordinates, ignores obsolete responses and points to the changed file', async () => {
  const p = await serverPreview(['one','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows());
  await p.click('resultPageDuplicates');
  await p.click('resultPageDuplicates');
  const page = {offset:0,limit:10,files:2,skipped:0,total:1,rows:[{task_id:'two',row:305,match_task_id:'one',match_row:0}]};
  await p.reply('/results/duplicates',page);
  assert.ok(p.field('duplicatePanel').classes.has('hidden'));
  await p.click('resultPageDuplicates');
  await p.reply('/results/duplicates',page);
  assert.match(p.field('duplicateStatus').textContent,/Incomplete result page/);
  assert.equal(p.field('duplicateRows').innerHTML,'');
  await p.click('duplicateRefresh');
  await p.reply('/results/duplicates',Object.assign(new Error('changed'),{status:409,staleIndex:1}));
  assert.equal(p.field('resultPageFile').value,'1');
  assert.match(p.field('resultPageStatus').textContent,/changed on the server/);
  assert.ok(p.field('duplicatePanel').classes.has('hidden'));
  assert.equal(p.requests.length,0);
});

test('API failure notices suppress raw server pages, paths and credentials in both languages', async () => {
  const p = await openPage('http://localhost/');
  const win = p.evaluate('window');
  for (const text of ['Traceback (most recent call last) ...', JSON.stringify({detail:'Failed on C:\\private\\x.txt'}),
    JSON.stringify({detail:{message:'Bearer secret'}}), JSON.stringify({detail:'Failure in /home/private/test'})]) {
    win.apiFetch = async () => ({ok:false,status:500,text:async()=>text});
    const e = await p.evaluate('apiJson("/storage/cleanup").catch(error => error)');
    win.cause = e;
    assert.doesNotMatch(e.message,/Traceback|private|secret/);
    for (const language of ['en','zh']) {
      await p.select('languageSelect',language);
      assert.match(p.evaluate('ui.text(ui.reason(cause))'),language === 'zh' ? /请求失败/ : /Request failed/);
    }
  }
  assert.equal(p.evaluate('downloadUrlLooksLikeKind("/download/file%23%25.xlsx","xlsx")'),true);
  assert.equal(p.evaluate('downloadUrlLooksLikeKind("/download/broken%.xlsx","xlsx")'),false);
  assert.equal(p.evaluate('downloadUrlLooksLikeKind("https://other.invalid/file.xlsx","xlsx")'),false);
});

test('server messages and location labels switch between English and Chinese', async () => {
  const page = await openPage('http://localhost/');
  const message = 'ui.text("Task not found.")';
  assert.equal(page.evaluate(message), 'Task not found.');
  page.select('languageSelect', 'zh');
  assert.equal(page.evaluate(message), '任务不存在或已丢失');
  assert.match(page.evaluate('ui.text("This Word template has multiple sections. Use a single-section template and try again.")'), /单节模板/);
  assert.match(page.evaluate('ui.text("The Word header or footer contains dynamic content. Move record fields into the body or use a static header and footer.")'), /动态内容/);
  assert.match(page.evaluate('ui.text("The selected worksheet was not found in the Excel template. Select a worksheet and try again.")'), /重新选择/);
  assert.match(page.evaluate('ui.text("A named range in the Excel template cannot be adjusted safely. Use a fixed cell range or add blank data rows before the totals.")'), /命名区域/);
  assert.match(page.evaluate('ui.text("The amount currency conflicts with the Excel template. Use a matching currency or a plain number format.")'), /币种.*普通数字格式/);
  assert.match(page.evaluate('ui.text("Not enough disk space. Free some space and try again.")'), /磁盘空间不足/);
  assert.match(page.evaluate('ui.text("The file or database is read-only or access was denied. Check write permissions and try again.")'), /只读.*写入权限/);
  assert.match(page.evaluate('ui.text("The file or database is in use. Close other applications using it and try again.")'), /占用/);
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

test('live API errors switch languages in both directions without replacing model names', async () => {
  const config = model();
  config.model = config.provider_configs.kimi.model = 'File not found.';
  const page = await openPage('http://localhost/', { config });
  const status = page.field('llmGatewayStatus');
  const modelSelector = page.field('modelSelect');
  const cases = [
    ['Choose a 7-day or 30-day usage report.', /7 天或 30 天/],
    ['Choose CSV or JSON for the usage export.', /CSV 或 JSON/],
    ['Search text must be at most 128 characters.', /128 个字符/],
    ['AI request failed (HTTP 403).', /AI 请求失败（HTTP 403）/],
    ['Model request timed out for chunk 8.', /第 8 个文档分块/],
    ['Unsupported reference document format: .rtf', /标准原文格式：\.rtf/],
    ['The editor submitted 12 of 80 columns. Saving a partial preview is blocked. Download the full results or set EXCEL_SOURCE_PREVIEW_COLS=0 and reload the full table before saving.',
     /12\/80 列.*EXCEL_SOURCE_PREVIEW_COLS=0/],
  ];
  for (const [message, expected] of cases) {
    page.evaluate(`ui.set(document.getElementById('llmGatewayStatus'), ${JSON.stringify(message)})`);
    assert.equal(status.textContent, message);
    page.select('languageSelect', 'zh');
    assert.match(status.textContent, expected);
    assert.equal(page.field('llmGatewayTypeBadge').textContent, '云端');
    assert.equal(modelSelector.title, '云端 / kimi / File not found.');
    page.select('llmGatewayLanguageSelect', 'en');
    assert.equal(status.textContent, message);
    assert.equal(modelSelector.title, 'Cloud / kimi / File not found.');
  }
  for (const lang of ['zh', 'en']) {
    page.select('languageSelect', lang);
    const archived = page.evaluate('documentErrorText("Primary parser failed: private diagnostics")');
    assert.equal(archived, lang === 'zh' ? '解析失败，请检查文档和模型设置。' : 'Parsing failed. Check the document and model settings.');
    const edit = page.evaluate('documentErrorText("AI table edit failed: AI request failed (HTTP 429).")');
    assert.equal(edit, lang === 'zh' ? 'AI 请求失败（HTTP 429）' : 'AI request failed (HTTP 429).');
  }
});

test('upload rollback and validation notices retain both languages and never echo rejected inputs', async () => {
  const page = await openPage('http://localhost/');
  const notice = page.field('exportNotice');
  async function reject(detail) {
    page.evaluate('window').apiFetch = async () => ({ok: false, status: 422, text: async () => JSON.stringify({detail})});
    await page.evaluate(`apiJson('/llm/parse/batch', {
      body: {getAll: () => [{name: '保存 File not found.pdf'}]}
    }).catch(error => showExportNotice(ui.failure('上传失败', 'Upload failed', error)))`);
  }
  page.select('languageSelect', 'zh');
  await reject({message: 'The file contents do not match the PDF format.', file_index: 1, submitted: 0});
  assert.match(notice.textContent, /保存 File not found\.pdf.*文件内容与 PDF.*未提交任何文件/);
  const zh = notice.textContent;
  page.select('languageSelect', 'en');
  assert.match(notice.textContent, /保存 File not found\.pdf.*do not match.*No files were submitted/);
  page.select('languageSelect', 'zh');
  assert.equal(notice.textContent, zh);
  await reject([{type: 'string_too_long', input: 'private prompt'}]);
  assert.match(notice.textContent, /请求参数无效/);
  assert.doesNotMatch(notice.textContent, /private prompt/);
  page.select('languageSelect', 'en');
  assert.match(notice.textContent, /Invalid request/);
  assert.doesNotMatch(notice.textContent, /private prompt/);
});

test('only generated workbook notices translate, leaving document and cell contents unchanged', async () => {
  const page = await openPage('http://localhost/');
  const note = page.field('docEditor');
  const original = 'This preview only shows the first 2 rows and 4 columns. It cannot be saved as a complete file.';
  note.textContent = original;
  page.evaluate(`
    const editorFixture = {
      querySelector(selector) { return selector === ':scope > h1:first-child + p' ? document.getElementById('docEditor') : null; }
    };
    const dimensions = {previewLimited:true, previewRows:2, previewCols:4};
    bindWorkbookNotice(editorFixture, 'user.html', dimensions);
    currentResultMode = 'rows';
    currentRowColumns = ['File not found.'];
    currentRowData = [{'File not found.': 'The table is empty.'}];
  `);
  const contents = page.evaluate('buildCurrentResultEditorHtml()');
  page.select('languageSelect', 'zh');
  assert.equal(note.textContent, original);
  page.evaluate("bindWorkbookNotice(editorFixture, 'workbook.xlsx', dimensions)");
  assert.match(note.textContent, /前 2 行、4 列.*完整文件/);
  assert.equal(page.evaluate('buildCurrentResultEditorHtml()'), contents);
  page.select('languageSelect', 'en');
  assert.equal(note.textContent, original);
  assert.equal(page.evaluate('buildCurrentResultEditorHtml()'), contents);
});

function comparisonDocument(task_id, version = 3) {
  const result = {mode:'rows', status:'completed', source_file:task_id+'.xlsx', rows:[{Name:task_id, Amount:String(version)}]};
  if (version) result.revision = {version, confirmed:[], pending:[], has_original:true};
  return {task_id, result};
}

function availableVersions(...numbers) {
  return {version:numbers[0], limit:10, versions:numbers.map(version => ({
    version, at:'2026-01-02T10:30:00Z', changed:version ? 1 : 0, confirmed:0,
    action:version ? 'save' : 'original'
  }))};
}

function comparisonPage(url, value = 'new') {
  const {from_version, to_version, offset, changed_only} = Object.fromEntries(url.searchParams);
  const total = changed_only === 'true' ? 1 : 51;
  const cells = Array.from({length:Math.min(total - Number(offset),50)}, (_, i) => {
    const row = Number(offset) + i;
    return row === 0 ? {row, field:'<Amount>', before:'<script>x</script>', after:value, changed:true} :
      {row, field:'Amount', before:row === 1 ? '[Redacted]' : null, after:row === 1 ? '[Redacted]' : null, changed:false};
  });
  return {from_version:Number(from_version), to_version:Number(to_version), changed:1, total, cells};
}

test('version comparison loads on demand, escapes cells, pages all values and exports the selected pair or all files', async () => {
  const p = await reviewEditor([comparisonDocument('one'),comparisonDocument('two')]);
  const requests = [], downloads = [];
  revisionPage(p, async url => {
    const request = new URL(url);
    requests.push(request);
    if (request.pathname.endsWith('/versions')) return availableVersions(3,2,1,0);
    return comparisonPage(request,0);
  });
  p.evaluate('window').downloadResult = url => downloads.push(new URL(url));
  p.select('revisionFile','1');
  assert.equal(requests.length,0);
  await p.click('revisionDiffToggle');
  assert.deepEqual(requests.map(r=>r.pathname),['/task/two/versions','/task/two/diff']);
  assert.deepEqual(Object.fromEntries(requests[1].searchParams),{
    from_version:'0', to_version:'3', changed_only:'true', offset:'0', limit:'50', window:'true'
  });
  const grid = p.field('revisionDiffGrid');
  assert.match(grid.innerHTML,/&lt;Amount&gt;.*\n.*&lt;script&gt;x&lt;\/script&gt;.*>0</);
  assert.doesNotMatch(grid.innerHTML,/<script>/);
  p.select('revisionDiffPair','1:2');
  await tick();
  assert.match(grid.innerHTML,/Before · v1.*After · v2/);
  p.field('revisionDiffOnly').checked = false;
  p.select('revisionDiffOnly','');
  await tick();
  assert.equal(requests.at(-1).searchParams.get('changed_only'),'false');
  assert.match(p.field('revisionDiffSummary').textContent,/1 cell changed.*51 cells.*1 \/ 2/);
  assert.equal(p.field('revisionDiffNext').disabled,false);
  assert.match(grid.innerHTML,/\[Redacted\]/);
  await p.click('revisionDiffNext');
  assert.equal(requests.at(-1).searchParams.get('offset'),'50');
  assert.equal(p.field('revisionDiffNext').disabled,true);
  assert.match(grid.innerHTML,/#51 · Amount.*No value/);
  p.select('revisionDiffTarget','1');
  p.select('languageSelect','zh');
  assert.equal(requests.length,5);
  assert.equal(p.field('revisionDiffTarget').value,'1');
  assert.equal(p.field('revisionDiffPair').value,'1:2');
  assert.match(grid.innerHTML,/之前.*之后.*#51.*无值/);
  assert.match(p.field('revisionDiffScope').textContent,/全部 2 个文件.*原始.*最新/);
  await p.click('revisionDiffPrev');
  assert.match(grid.innerHTML,/\[已脱敏\]/);
  assert.equal(requests.at(-1).searchParams.get('offset'),'0');
  for (const kind of ['SingleCsv','SingleJson','BatchCsv','BatchJson']) await p.click('revisionDiff' + kind);
  assert.ok(downloads.every(r => r.pathname === '/results/diff/export'));
  assert.deepEqual(downloads.map(r => Object.fromEntries(r.searchParams)),[
    {task_ids:'two',format:'csv',from_version:'1',to_version:'2'},
    {task_ids:'two',format:'json',from_version:'1',to_version:'2'},
    {task_ids:'one,two',format:'csv'},
    {task_ids:'one,two',format:'json'}
  ]);
  p.checkStorage();
});

test('switching files, changing version pair, saving, and closing discard delayed comparison responses', async () => {
  const p = await reviewEditor([comparisonDocument('one'),comparisonDocument('two')]);
  const focus = focusTracker(p,'revisionDiffClose','revisionDiffToggle');
  const delayed = [];
  revisionPage(p, (url, options) => {
    if (url.endsWith('/results/revisions')) return {items:JSON.parse(options.body).items.map(savedRevision)};
    return new Promise(resolve => delayed.push({url:new URL(url),resolve}));
  });
  const grid = p.field('revisionDiffGrid');
  await p.click('revisionDiffToggle');
  p.select('revisionFile','1');
  assert.ok(p.field('revisionDiffPanel').classes.has('hidden'));
  await p.click('revisionDiffToggle');
  delayed[1].resolve(availableVersions(3,2,0));
  delayed[0].resolve(availableVersions(9,8,0));
  await tick();
  assert.equal(delayed.length,3);
  assert.equal(delayed[2].url.pathname,'/task/two/diff');
  assert.doesNotMatch(p.field('revisionDiffPair').innerHTML,/0:2|1:2|8:9/);
  p.select('revisionDiffPair','2:3');
  delayed[3].resolve(comparisonPage(delayed[3].url,'chosen value'));
  delayed[2].resolve(comparisonPage(delayed[2].url,'stale value'));
  await tick();
  assert.match(grid.innerHTML,/chosen value/);
  assert.doesNotMatch(grid.innerHTML,/stale value/);
  p.select('revisionDiffPair','0:3');
  p.edit(1,1,'6');
  await p.click('revisionSave');
  assert.match(p.field('revisionStatus').textContent,/saved/);
  delayed[4].resolve(comparisonPage(delayed[4].url,'obsolete'));
  await tick();
  assert.ok(p.field('revisionDiffPanel').classes.has('hidden'));
  assert.equal(grid.innerHTML,'');
  await p.click('revisionDiffToggle');
  assert.equal(focus(),'revisionDiffClose');
  await p.click('revisionDiffClose');
  assert.equal(focus(),'revisionDiffToggle');
  delayed[5].resolve(availableVersions(4,3,2,0));
  await tick();
  assert.equal(delayed.length,6);
  assert.equal(grid.innerHTML,'');
});

test('comparison handles original-only results, stale versions, empty changes, and retryable read failures', async () => {
  const p = await reviewEditor([comparisonDocument('sample',0)]);
  let versions = availableVersions(0), fail = false;
  const requests = [];
  revisionPage(p, async url => {
    requests.push(new URL(url).pathname);
    if (fail) throw new Error('This result version is unavailable. Refresh the version list.');
    if (url.endsWith('/versions')) return versions;
    return {from_version:0,to_version:2,changed:0,total:0,cells:[]};
  });
  await p.click('revisionDiffToggle');
  assert.deepEqual(requests,['/task/sample/versions']);
  assert.match(p.field('revisionDiffStatus').textContent,/only the original/);
  assert.ok(p.field('revisionDiffBatch').classes.has('hidden'));
  fail = true;
  await p.click('revisionDiffRefresh');
  assert.match(p.field('revisionDiffStatus').textContent,/Could not load versions/);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionDiffStatus').textContent,/版本已不可用/);
  fail = false;
  versions = availableVersions(2,0);
  await p.click('revisionDiffRefresh');
  assert.match(p.field('revisionDiffWarning').textContent,/服务端版本不同/);
  assert.match(p.field('revisionDiffSummary').textContent,/变更 0 格/);
  assert.ok(p.field('revisionDiffRollback').disabled);
  assert.ok(p.field('revisionDiffSingleCsv').disabled);
  await p.click('revisionDiffRollback');
  assert.equal(requests.length,4);
});

test('rolling back a selected retained version requires confirmation and reloads only the affected file', async () => {
  const docs = [comparisonDocument('first'),comparisonDocument('second')];
  const first = structuredClone(docs[0]);
  const p = await reviewEditor(docs);
  const requests = [], prompts = [];
  let commit;
  const restored = comparisonDocument('second',4).result;
  restored.rows[0].Amount = 'server value';
  restored.revision.history = [{at:'2026-01-02T10:30:00Z',action:'rollback',target_version:1}];
  revisionPage(p, async (url, options) => {
    const request = new URL(url);
    if (url.endsWith('/versions')) return availableVersions(3,2,1,0);
    if (request.pathname.endsWith('/diff')) return comparisonPage(request);
    requests.push({path:request.pathname,body:options?.body && JSON.parse(options.body)});
    if (url.endsWith('/rollback')) return new Promise(resolve => {
      commit = () => resolve({items:[{task_id:'second',revision:restored.revision}]});
    });
    return restored;
  });
  p.evaluate('window').confirm = text => { prompts.push(text); return prompts.length > 1; };
  p.select('revisionFile','1');
  await p.click('revisionDiffToggle');
  p.select('revisionDiffTarget','1');
  await p.click('revisionDiffRollback');
  assert.match(prompts[0],/second.xlsx.*version 3.*version 1/);
  assert.deepEqual(requests,[]);
  await p.click('revisionDiffRollback');
  await p.click('revisionDiffRollback');
  assert.equal(prompts.length,2);
  assert.equal(p.field('revisionDiffRollback').disabled,true);
  assert.deepEqual(requests,[{path:'/results/rollback',body:{items:[{task_id:'second',version:3,target_version:1}]}}]);
  commit();
  await tick();
  assert.equal(requests[1].path,'/task/second/result');
  assert.deepEqual(docs[0],first);
  assert.equal(p.rows[1].cells[1].textContent,'server value');
  assert.equal(p.field('revisionFile').value,'1');
  assert.equal(p.evaluate('activeRun.jobs[1].result.revision.version'),4);
  assert.match(p.field('revisionHistory').textContent,/Version 4\n.*Rolled back to version 1/);
  assert.ok(p.field('revisionDiffPanel').classes.has('hidden'));
  p.select('languageSelect','zh');
  assert.match(p.field('revisionHistory').textContent,/版本 4\n.*回滚到版本 1/);
});

test('rollback to the original protects unsaved edits and distinguishes conflicts from a committed rollback with failed reload', async () => {
  for (const mode of ['dirty','conflict','reload']) {
    const p = await reviewEditor([comparisonDocument('one')]);
    const requests = [];
    revisionPage(p, async (url,options) => {
      if (url.endsWith('/versions')) return availableVersions(3,2,0);
      if (new URL(url).pathname.endsWith('/diff')) return comparisonPage(new URL(url));
      requests.push(new URL(url).pathname);
      if (url.endsWith('/rollback')) {
        assert.equal(JSON.parse(options.body).items[0].target_version,0);
        if (mode === 'conflict') throw Object.assign(new Error('This result has changed. Reload it before saving.'),{status:409});
        return {items:[{task_id:'one',revision:{version:4}}]};
      }
      throw new Error('Failed to fetch');
    });
    await p.click('revisionDiffToggle');
    p.select('revisionDiffTarget','0');
    if (mode === 'dirty') p.edit(0,1,'unsaved');
    await p.click('revisionDiffRollback');
    const status = p.field('revisionStatus').textContent;
    if (mode === 'dirty') {
      assert.deepEqual(requests,[]);
      assert.match(status,/Save your revisions first/);
      assert.equal(p.rows[0].cells[1].textContent,'unsaved');
    } else if (mode === 'conflict') {
      assert.deepEqual(requests,['/results/rollback']);
      assert.match(status,/Rollback failed.*changed/);
    } else {
      assert.deepEqual(requests,['/results/rollback','/task/one/result']);
      assert.match(status,/Roll back completed.*Refresh/);
    }
    assert.equal(p.evaluate('resultRevisions.busy()'),false);
    assert.equal(p.evaluate('currentResults[0].result.revision.version'),3);
  }
});

test('comparison uses authenticated requests and switching files discards a late download body', async () => {
  const p = await reviewEditor([comparisonDocument('one'),comparisonDocument('two')]);
  const win = p.evaluate('window');
  revisionPage(p,win.apiJson);
  const calls = [], downloads = [];
  let finish, unauthorized = false;
  p.document.createElement = () => ({click() { downloads.push(this.download); }, remove() {}});
  win.fetch = async (url,options) => {
    const request = new URL(url);
    calls.push({request,options});
    if (unauthorized) return {status:401,ok:false};
    if (request.pathname === '/results/diff/export') {
      return {status:200,ok:true,headers:new Headers({'Content-Disposition':'attachment; filename="Result_Changes.csv"'}),
        blob:() => new Promise(resolve => { finish = () => resolve(new Blob(['file'])); })};
    }
    const data = request.pathname.endsWith('/versions') ? availableVersions(3,2,0) : comparisonPage(request);
    return {status:200,ok:true,json:async()=>data};
  };
  await p.click('revisionDiffToggle');
  await p.click('revisionDiffSingleCsv');
  await p.click('revisionDiffSingleCsv');
  assert.deepEqual(calls.map(c=>c.request.pathname),['/task/one/versions','/task/one/diff','/results/diff/export']);
  assert.ok(calls.every(({request,options}) => request.origin === 'http://localhost' &&
    options.credentials === 'include' && options.redirect === 'error' && !request.href.includes(p.manualToken)));
  p.select('revisionFile','1');
  finish();
  await tick();
  assert.deepEqual(downloads,[]);
  assert.equal(p.evaluate('activeRun.exporting'),false);
  await p.click('revisionDiffToggle');
  await p.click('revisionDiffSingleCsv');
  finish();
  await tick();
  assert.deepEqual(downloads,['Result_Changes.csv']);
  unauthorized = true;
  await p.click('revisionDiffBatchCsv');
  assert.match(p.field('revisionDiffStatus').textContent,/Could not download changes/);
  assert.ok(p.inGateway());
  assert.equal(p.evaluate('activeRun.exporting'),false);
  p.checkStorage();
});

test('oversized batch comparison keeps individual downloads available without silently truncating the batch', async () => {
  const p = await reviewEditor(Array.from({length:101},(_,i)=>comparisonDocument('task'+i)));
  const downloads = [];
  revisionPage(p, async url => url.endsWith('/versions') ? availableVersions(3,2,0) : comparisonPage(new URL(url)));
  p.evaluate('window').downloadResult = url => downloads.push(new URL(url));
  await p.click('revisionDiffToggle');
  assert.match(p.field('revisionDiffScope').textContent,/up to 100 files/);
  assert.ok(p.field('revisionDiffBatchJson').disabled);
  await p.click('revisionDiffBatchJson');
  await p.click('revisionDiffSingleJson');
  assert.equal(downloads.length,1);
  assert.equal(downloads[0].searchParams.get('task_ids'),'task0');
});

function pagedRows(offset = 0, {version = 2, total = 305, limit = 10, full = false} = {}) {
  const result = {mode:'rows', status:'completed', columns:['Name','Amount','result_page'],
    rows:Array.from({length:full ? total : Math.min(limit,total-offset)},(_,i) =>
      ({Name:'<City '+(i+offset)+'>', Amount:i+offset, result_page:'cell value'})),
    usage:{requests:1,total_tokens:26}, revision:{version,confirmed:[],pending:[]}};
  if (!full) result.result_page = {offset,limit,total,version};
  return result;
}

async function serverPreview(ids = ['one'], {simple = false, template = false, draft = false} = {}) {
  const p = await reviewEditor([]);
  const requests = [], downloads = [];
  Object.assign(p.evaluate('window'), {
    sampleIds:ids, FormData, setInterval(callback) { return callback; }, clearInterval() {},
    apiJson(url,options = {}) {
      const {pathname,searchParams} = new URL(url);
      return new Promise((resolve,reject) => requests.push({path:pathname,searchParams,options,body:options.body,resolve,reject}));
    },
    downloadResult(url) { downloads.push(new URL(url)); }
  });
  if (simple) await p.click('simpleModeBtn');
  if (draft) {
    const key = 'a23.revision.draft.v1:'+encodeURIComponent(p.evaluate('API_BASE'))+':one:2:writer';
    const item = {task_id:'one',version:2,rules_key:'',changes:[{row:304,field:'Name',value:'draft text'}],confirmed:[],pending:[304]};
    p.local.setItem(key,JSON.stringify({at:Date.now(),item}));
  }
  p.evaluate('activeRun = {mode:currentMode(),pauseVersion:0,jobs:sampleIds.map(task_id=>({task_id,name:task_id+".pdf"}))}; resetRunResults(currentMode())');
  if (template) p.evaluate('const style = new FormData(); style.append("file",new Blob(["empty"]),"report.xlsx"); activeOutputTemplateFile = style.get("file")');
  p.evaluate('runState = "running"; pollTasks(currentMode(),activeRun,true)');
  async function reply(path, result) {
    const request = requests.shift();
    assert.equal(request?.path,path);
    if (result instanceof Error) request.reject(result);
    else request.resolve(result);
    await tick();
  }
  return {...p,requests,downloads,reply,grid:()=>p.field('resultPageGrid').innerHTML};
}

test('server preview keeps the first page read-only, loads only requested ranges and exports the full task', async () => {
  const p = await serverPreview();
  assert.equal(p.requests[0].options.headers['X-A23-Preview'],'1');
  await p.reply('/task/one/result',pagedRows());
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('runState'),'done');
  assert.ok(p.field('previewPanel').classes.has('show'));
  assert.ok(!p.field('tracePanel').classes.has('show'));
  assert.ok(p.field('previewPanel').classes.has('result-readonly'));
  assert.ok(p.field('revisionPanel').classes.has('hidden'));
  assert.ok(p.field('resultPageDraft').classes.has('hidden'));
  assert.equal(p.evaluate('currentDocumentEdit.loaded || currentRowData.length'),0);
  assert.match(p.grid(),/&lt;City 0&gt;.*>0<.*cell value/);
  assert.doesNotMatch(p.grid(),/<City|City 10/);
  assert.match(p.field('resultPageRange').textContent,/Rows 1–10 \/ 305.*31 pages/);
  p.field('resultPageJump').value = '32';
  await p.click('resultPageGo');
  assert.match(p.field('resultPageStatus').textContent,/between 1 and 31/);
  p.field('resultPageJump').value = '31';
  await p.click('resultPageGo');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'300',limit:'10',version:'2'});
  await p.click('resultPageNext');
  assert.equal(p.requests.length,1);
  await p.reply('/task/one/result/page',pagedRows(300));
  assert.match(p.grid(),/City 304/);
  assert.match(p.field('resultPageRange').textContent,/Rows 301–305 \/ 305/);
  assert.ok(p.field('resultPageNext').disabled);
  assert.equal(p.evaluate('activeRun.jobs[0].result.result_page.offset'),0);
  assert.equal(p.evaluate('activeRun.jobs[0].result.usage.total_tokens'),26);
  assert.equal(p.evaluate('currentResults[0].result.usage'),undefined);
  assert.equal(p.evaluate('currentResults[0].result.rows[0].Name'),'<City 0>');
  p.select('languageSelect','zh');
  assert.match(p.field('resultPageRange').textContent,/行 301–305.*31 页/);
  assert.match(p.grid(),/City 304/);
  await p.click('resultPageExport');
  assert.equal(p.downloads[0].pathname,'/export/excel');
  assert.equal(p.downloads[0].searchParams.get('task_id'),'one');
  p.field('resultPageJump').value = '1';
  await p.click('resultPageGo');
  assert.match(p.grid(),/City 0/);
  assert.equal(p.requests.length,0);
  assert.equal(p.evaluate('currentRowData.length'),0);
  assert.doesNotMatch(JSON.stringify([...p.local.writes,...p.session.writes]),/City 0|cell value/);
});

test('server preview supports wide and mixed files, including small local results, and rejects stale page replies', async () => {
  const p = await serverPreview(['wide','small','fields'],{simple:true});
  const wide = pagedRows();
  wide.columns = [...wide.columns,...Array.from({length:40},(_,i)=>'column '+i)];
  wide.rows[0]['column 39'] = false;
  await p.reply('/task/wide/result',wide);
  await p.reply('/task/small/result',{mode:'rows',status:'parsed',rows:Array.from({length:52},(_,i)=>({Part:'item'+i}))});
  const fields = {mode:'fields',status:'parsed',fields:{'<name>':{value:'Alice'},Count:0},result_page:{offset:0,limit:2,total:3,version:0}};
  await p.reply('/task/fields/result',fields);
  assert.equal(p.requests.length,0);
  assert.ok(!p.field('resultPageSimple').classes.has('hidden'));
  await p.click('resultPageSimple');
  assert.equal(p.evaluate('currentMode()'),'pro');
  assert.equal((p.grid().match(/role="columnheader"/g)||[]).length,21);
  await p.click('resultPageRight');
  await p.click('resultPageRight');
  assert.match(p.grid(),/column 39.*>false</);
  await p.click('resultPageNext');
  const late = p.requests.shift();
  p.select('resultPageFile','1');
  assert.match(p.grid(),/item49/);
  await p.click('resultPageNext');
  assert.match(p.grid(),/item51/);
  assert.equal(p.requests.length,0);
  p.select('resultPageFile','2');
  late.resolve(pagedRows(10));
  await tick();
  assert.match(p.grid(),/&lt;name&gt;.*Alice.*Count.*>0</);
  assert.doesNotMatch(p.grid(),/City 10|<name>/);
  await p.click('resultPageNext');
  assert.deepEqual(Object.fromEntries(p.requests[0].searchParams),{offset:'2',limit:'2',version:'0'});
  await p.reply('/task/fields/result/page',{...fields,fields:{Done:{value:false}},result_page:{...fields.result_page,offset:2}});
  assert.match(p.grid(),/Done.*>false</);
  await p.click('resultPageExport');
  assert.equal(p.downloads[0].searchParams.get('task_ids'),'wide,small,fields');
  assert.equal(p.evaluate('currentRowData.length'),0);
});

test('server preview retries read failures, rejects conflicting pages and refreshes before entering full review', async () => {
  const p = await serverPreview();
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageNext');
  await p.reply('/task/one/result/page',new Error('offline'));
  assert.match(p.field('resultPageStatus').textContent,/Could not load preview.*offline/);
  await p.click('resultPageRetry');
  await p.reply('/task/one/result/page',Object.assign(new Error('changed'),{status:409}));
  assert.match(p.field('resultPageStatus').textContent,/changed on the server/);
  assert.ok(p.field('resultPageFull').disabled);
  p.select('languageSelect','zh');
  assert.match(p.field('resultPageRetry').textContent,/读取最新版本/);
  await p.click('resultPageRetry');
  assert.equal(p.requests[0].options.headers['X-A23-Preview'],'1');
  await p.reply('/task/one/result',pagedRows(0,{version:3}));
  assert.match(p.field('resultPageVersion').textContent,/版本 3/);
  await p.click('resultPageFull');
  await p.click('resultPageFull');
  assert.equal(p.requests.length,1);
  assert.equal(p.requests[0].options.headers,undefined);
  await p.reply('/task/one/result',pagedRows(0,{version:4,full:true}));
  assert.ok(p.evaluate('resultPager.active()'));
  assert.equal(p.evaluate('currentRowData.length'),0);
  await p.click('resultPageRetry');
  await p.reply('/task/one/result',pagedRows(0,{version:4}));
  await p.click('resultPageFull');
  await p.reply('/task/one/result',pagedRows(0,{version:4,full:true}));
  assert.equal(p.evaluate('resultPager.active()'),false);
  assert.equal(p.evaluate('currentResults[0].result.revision.version'),4);
  assert.equal(p.evaluate('currentRowData.length'),305);
  assert.equal(p.evaluate('qualityReview.paged()'),true);
  assert.ok(!p.field('previewPanel').classes.has('result-readonly'));
  assert.ok(!p.field('revisionPanel').classes.has('hidden'));
  assert.equal(p.requests.length,0);
});

test('server preview source lookup commits the batch atomically, retains small files and ignores a replaced run', async () => {
  const p = await serverPreview(['one','small','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/small/result',{mode:'rows',status:'parsed',rows:[{Name:'small file'}]});
  await p.reply('/task/two/result',pagedRows());
  p.evaluate('showPanel("tracePanel")');
  assert.equal(p.requests.length,1);
  await p.reply('/task/one/result',pagedRows(0,{full:true}));
  await p.reply('/task/two/result',new Error('not available'));
  assert.match(p.field('resultPageStatus').textContent,/Could not load full results/);
  assert.equal(p.evaluate('currentResults[0].result.rows.length'),10);
  assert.equal(p.evaluate('currentRowData.length'),0);
  await p.click('resultPageRetry');
  await p.reply('/task/one/result',pagedRows(0,{full:true}));
  await p.reply('/task/two/result',pagedRows(0,{full:true}));
  assert.ok(p.field('tracePanel').classes.has('show'));
  assert.equal(p.evaluate('currentRowData.length'),611);
  assert.equal(p.evaluate('currentResults[1].result.rows[0].Name'),'small file');
  assert.equal(p.evaluate('currentResults[0].result.usage'),undefined);
  const newer = await serverPreview();
  await newer.reply('/task/one/result',pagedRows());
  await newer.click('resultPageFull');
  newer.evaluate('activeRun = null; resetRunResults("pro")');
  await newer.reply('/task/one/result',pagedRows(0,{full:true}));
  assert.equal(newer.evaluate('currentResults.length'),0);
  assert.equal(newer.evaluate('currentRowData.length'),0);
  assert.equal(newer.grid(),'');
  assert.ok(newer.field('resultPageSimple').classes.has('hidden'));
});

test('server preview submits only task IDs for template mapping and download without hydrating the editor', async () => {
  const p = await serverPreview(['one'],{template:true});
  await p.reply('/task/one/result',pagedRows());
  assert.equal(p.requests.length,1);
  assert.equal(p.requests[0].path,'/autofill/preview');
  assert.equal(p.requests[0].body.get('task_ids'),'one');
  assert.ok(!Array.from(p.requests[0].body.values()).some(value => String(value).includes('City')));
  await confirmTemplate(p);
  assert.equal(p.requests[0].path,'/autofill');
  assert.equal(p.requests[0].body.get('task_id'),'one');
  await p.reply('/autofill',{download_url:'/download/filled.xlsx'});
  assert.equal(p.requests.length,0);
  assert.ok(p.evaluate('resultPager.active()'));
  assert.equal(p.evaluate('currentRowData.length'),0);
  assert.equal(p.downloads[0].pathname,'/download/filled.xlsx');
});

test('server preview advertises local drafts and can defer restoration until global review', async () => {
  const p = await serverPreview(['one'],{draft:true});
  await p.reply('/task/one/result',pagedRows());
  assert.ok(!p.field('resultPageDraft').classes.has('hidden'));
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  assert.doesNotMatch(p.grid(),/draft text/);
  p.evaluate('showPanel("tracePanel")');
  await p.reply('/task/one/result',pagedRows(0,{full:true}));
  assert.equal(p.evaluate('revisionDrafts.pending()'),true);
  assert.ok(p.field('previewPanel').classes.has('show'));
  assert.equal(p.evaluate('currentResults[0].result.rows[304].Name'),'<City 304>');
  assert.equal(p.evaluate('currentRowData.length'),305);
});

test('server preview loads editable template data only on request and pauses for unresolved drafts', async () => {
  for (const draft of [false,true]) {
    const p = await serverPreview(['one'],{template:true,draft});
    await p.reply('/task/one/result',pagedRows());
    await confirmTemplate(p,true);
    assert.equal(p.requests.length,1);
    assert.equal(p.requests[0].options.headers,undefined);
    await p.reply('/task/one/result',pagedRows(0,{full:true}));
    assert.equal(p.evaluate('currentRowData.length'),305);
    if (draft) {
      await p.click('mappingPreviewFilled');
      assert.equal(p.evaluate('revisionDrafts.pending()'),true);
      assert.ok(!p.field('revisionDraftBox').classes.has('hidden'));
    } else {
      await p.reply('/autofill',{download_url:'/download/filled.xlsx'});
      await p.reply('/table/edit/source',{html:'<table><tr><td>filled result</td></tr></table>'});
      assert.equal(p.evaluate('qualityReview.showingTemplate()'),true);
      assert.equal(p.evaluate('currentDocumentEdit.sourceFilename'),'filled.xlsx');
    }
    assert.equal(p.requests.length,0);
  }
});

test('server preview preserves a valid page on incomplete responses and remembers version conflicts per file', async () => {
  const p = await serverPreview(['one','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows());
  await p.click('resultPageNext');
  await p.reply('/task/one/result/page',pagedRows(10));
  await p.click('resultPageNext');
  const short = pagedRows(20);
  short.rows.pop();
  await p.reply('/task/one/result/page',short);
  assert.match(p.field('resultPageStatus').textContent,/Incomplete result page/);
  assert.match(p.grid(),/City 10/);
  await p.click('resultPageRetry');
  await p.reply('/task/one/result/page',pagedRows(20,{version:3}));
  assert.match(p.grid(),/City 10/);
  p.select('resultPageFile','1');
  await p.click('resultPageFull');
  assert.equal(p.field('resultPageFile').value,'0');
  assert.match(p.field('resultPageStatus').textContent,/changed on the server/);
  assert.equal(p.requests.length,0);
  await p.click('resultPageRetry');
  await p.reply('/task/one/result',pagedRows(0,{version:3}));
  await p.click('resultPageFull');
  await p.reply('/task/one/result',pagedRows(0,{version:3}));
  assert.match(p.field('resultPageStatus').textContent,/Could not load full results/);
  assert.equal(p.evaluate('currentRowData.length'),0);
});

const draftPrefix = 'a23.revision.draft.v1:' + encodeURIComponent('http://localhost') + ':';
const draftDay = 86400000;
function managedDraft(id, {age = 0, version = 1, writer = 'other-tab', text = 'sensitive edit 📝'} = {}) {
  const key = draftPrefix + id + ':' + version + ':' + writer;
  const item = {task_id:id, version, rules_key:'', changes:[{row:0,field:'PrivateField',value:text}], confirmed:[],pending:[0]};
  return [key,JSON.stringify({at:Date.now()-age*draftDay,item})];
}
function draftPolicy(p, days, kib) {
  const fallback = p.document.querySelector;
  p.document.querySelector = selector => selector === 'meta[name="a23-draft-policy"]' ?
    {dataset:{days:String(days),kib:String(kib)}} : fallback(selector);
}
function draftStorageSize([key,value]) {
  return 2*(key.length+value.length);
}
function draftFiller(bytes) {
  const empty = managedDraft('reserve',{text:''});
  return managedDraft('reserve',{text:'x'.repeat((bytes-draftStorageSize(empty))/2)});
}

test('draft manager scopes the list to this service, keeps contents private and confirms all three cleanup actions', async()=>{
  assert.match(html, /id="revisionDraftPrivacy" data-zh="[^"]*明文[^"]*敏感[^"]*">[^<]*plain text[^<]*sharing this browser profile/);
  assert.match(html, /data-zh="本机草稿未加密[^"]*">Local drafts are unencrypted/);
  const recent = managedDraft('recent',{version:6,writer:'writer-not-for-display',text:'<img src=x> secret value'});
  const old = managedDraft('older',{age:31});
  const damaged = [draftPrefix+'damaged:0:other','{<private broken JSON>'];
  const mismatch = [draftPrefix+'wrong:0:other',old[1]];
  const unrelated = [
    [draftPrefix+'recent:6:other:extra',recent[1]],
    [draftPrefix+'<svg>:6:other',recent[1]],
    [draftPrefix+'recent:6:<img>',recent[1]],
    [draftPrefix+'recent:06:other',recent[1]],
    [draftPrefix+'recent:9999999999999999:other',recent[1]],
    ['a23.revision.draft.v1:'+encodeURIComponent('http://localhost:1234')+':recent:6:other',recent[1]],
    ['a23.mapping.rules.v1','mapping settings']
  ];
  const entries = [recent,old,damaged,mismatch];
  const local = storage([...entries,...unrelated]);
  const p = await openPage('http://localhost/',{savedStorage:local});
  const f = key => p.field('revisionDraftManager'+key);
  const calls = p.calls.length;
  await p.click('simpleModeBtn');
  await p.click('revisionDraftManagerToggle');
  assert.equal(f('Toggle').getAttribute('aria-expanded'),'true');
  assert.match(f('Summary').textContent,/4 drafts.*1 expired.*2 damaged/);
  assert.ok(f('Summary').textContent.includes(entries.map(draftStorageSize).reduce((a,b)=>a+b)+' bytes'));
  assert.equal(f('Usage').max,4*1024*1024);
  assert.match(f('Pick').innerHTML,/recent · v6.*older · v1.*Expired.*Damaged/);
  assert.match(f('Info').textContent,/Task recent.*Base version 6/);
  assert.doesNotMatch(['Pick','Summary','Info','Quota','Status'].map(id=>f(id).textContent+f(id).innerHTML).join(' '),
    /secret value|private broken|PrivateField|sensitive edit|writer-not-for-display|<img|<svg/);
  await p.click('revisionDraftManagerDelete');
  assert.match(p.dialogs.at(-1),/recent.*v6.*cannot be undone/i);
  assert.doesNotMatch(p.dialogs.at(-1),/secret value|PrivateField|writer-not-for-display/);
  assert.equal(local.getItem(recent[0]),recent[1]);
  p.select('revisionDraftManagerPick','2');
  p.select('languageSelect','zh');
  assert.equal(f('Pick').value,'2');
  assert.match(f('Info').textContent,/损坏|格式异常/);
  assert.match(f('Summary').textContent,/1 份过期.*2 份损坏/);
  const prompts = [];
  p.evaluate('window').confirm = text => {prompts.push(text); return true;};
  await p.click('revisionDraftManagerExpired');
  assert.match(prompts[0],/过期/);
  assert.equal(local.getItem(old[0]),null);
  assert.equal(local.getItem(damaged[0]),damaged[1]);
  assert.ok(f('Expired').disabled);
  await p.click('proModeBtn');
  p.select('revisionDraftManagerPick','0');
  await p.click('revisionDraftManagerDelete');
  assert.equal(local.getItem(recent[0]),null);
  assert.equal(local.getItem(mismatch[0]),mismatch[1]);
  await p.click('revisionDraftManagerAll');
  assert.match(prompts[2],/当前服务的全部/);
  assert.ok(f('Delete').disabled && f('All').disabled);
  assert.match(f('Summary').textContent,/0 份草稿/);
  for (const [key,value] of unrelated) assert.equal(local.getItem(key),value);
  assert.equal(p.calls.length,calls);
  await p.click('revisionDraftManagerClose');
  assert.ok(f('Panel').classes.has('hidden'));
  assert.equal(f('Pick').innerHTML,'');
});

test('draft manager checks snapshots after confirmation and never removes newer or newly added drafts',async()=>{
  const old = managedDraft('one',{age:32}), replacement = managedDraft('one',{text:'newer'});
  const second = managedDraft('two',{age:31}), justAdded = managedDraft('three');
  const local = storage([old,second]);
  const p = await reviewEditor([draftDocument('one',1)],{savedStorage:local});
  await p.click('revisionDraftManagerToggle');
  const win = p.evaluate('window');
  win.confirm = () => {
    local.setItem(...replacement);
    local.setItem(...justAdded);
    return true;
  };
  await p.click('revisionDraftManagerAll');
  assert.equal(local.getItem(second[0]),null);
  assert.equal(local.getItem(old[0]),replacement[1]);
  assert.equal(local.getItem(justAdded[0]),justAdded[1]);
  assert.match(p.field('revisionDraftManagerStatus').textContent,/Deleted 1 draft.*Skipped 1 changed draft/);
  assert.ok(p.evaluate('revisionDrafts.pending()'));
  p.select('revisionDraftManagerPick','0');
  const refreshed = managedDraft('three',{text:'newer again'});
  local.setItem(...refreshed);
  win.dispatchEvent(Object.assign(new Event('storage'),{key:refreshed[0]}));
  assert.match(p.field('revisionDraftManagerStatus').textContent,/Another tab/);
  win.confirm = () => true;
  await p.click('revisionDraftManagerAll');
  assert.equal(local.getItem(refreshed[0]),refreshed[1]);
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  assert.ok(p.field('revisionDraftBox').classes.has('hidden'));
});

test('draft manager uses strict policy bounds and marks expired drafts without silently deleting them',async()=>{
  const aged = managedDraft('doc',{age:3});
  const local = storage([aged]);
  const p = await openPage('http://localhost/',{savedStorage:local});
  draftPolicy(p,1,256);
  await p.click('revisionDraftManagerToggle');
  assert.equal(p.field('revisionDraftManagerUsage').max,256*1024);
  assert.match(p.field('revisionDraftManagerPolicy').textContent,/after 1 day /);
  assert.equal(p.field('revisionDraftManagerExpired').disabled,false);
  draftPolicy(p,365,4096);
  await p.click('revisionDraftManagerRefresh');
  assert.match(p.field('revisionDraftManagerPolicy').textContent,/365 days/);
  assert.ok(p.field('revisionDraftManagerExpired').disabled);
  for (const [days,kib] of [[366,4097],[0,255],['1.1','1e3'],['bad','']]) {
    draftPolicy(p,days,kib);
    await p.click('revisionDraftManagerRefresh');
    assert.match(p.field('revisionDraftManagerPolicy').textContent,/30 days/);
    assert.equal(p.field('revisionDraftManagerUsage').max,4*1024*1024);
  }
  assert.equal(local.getItem(aged[0]),aged[1]);
});

test('draft manager accounts UTF-16 key and value sizes, allows replacement at capacity and blocks larger writes without eviction',async()=>{
  const local = storage([]);
  const p = await reviewEditor([draftDocument()],{savedStorage:local});
  draftPolicy(p,30,256);
  const capacity = 256*1024;
  p.edit(0,1,'one📝');
  const key = local.writes.find(([k])=>k.startsWith(draftPrefix))[0];
  const size = draftStorageSize([key,local.getItem(key)]);
  local.setItem(...draftFiller(Math.floor(capacity*0.8/2)*2-size));
  p.edit(0,1,'two📝');
  assert.ok(p.field('revisionDraftManage').classes.has('hidden'));
  p.edit(0,1,'two!📝');
  assert.match(p.field('revisionDraftStatus').textContent,/80%/);
  assert.ok(!p.field('revisionDraftManage').classes.has('hidden'));
  const fill = draftFiller(capacity-size);
  local.setItem(...fill);
  p.edit(0,1,'new📝');
  const previous = local.getItem(key);
  assert.equal(JSON.parse(previous).item.changes[0].value,'new📝');
  await p.click('revisionDraftManage');
  assert.equal(p.field('revisionDraftManagerUsage').value,capacity);
  assert.match(p.field('revisionDraftManagerQuota').textContent,/At capacity/);
  p.edit(0,1,'newer📝');
  assert.equal(local.getItem(key),previous);
  assert.equal(local.getItem(fill[0]),fill[1]);
  assert.equal(p.rows[0].cells[1].textContent,'newer📝');
  assert.match(p.field('revisionDraftStatus').textContent,/exceed.*256 KiB.*Manage drafts/);
  p.select('languageSelect','zh');
  assert.match(p.field('revisionDraftStatus').textContent,/超过.*上限/);
  revisionPage(p,async(_,opts)=>({items:JSON.parse(opts.body).items.map(savedRevision)}));
  await p.click('revisionSave');
  assert.equal(p.evaluate('currentResults[0].result.rows[0].Amount'),'newer📝');
  assert.equal(local.getItem(key),null);
  assert.equal(local.getItem(fill[0]),fill[1]);
});

test('draft manager deleting the current local copy leaves in-memory edits and pending requests intact',async()=>{
  const local = storage([]);
  const p = await reviewEditor([draftDocument()],{savedStorage:local});
  p.edit(0,1,'unsaved edit');
  await p.click('revisionDraftManagerToggle');
  p.evaluate('window').confirm = () => true;
  await p.click('revisionDraftManagerDelete');
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  assert.equal(p.rows[0].cells[1].textContent,'unsaved edit');
  assert.equal(p.evaluate('resultRevisions.payload()[0].changes[0].value'),'unsaved edit');
  p.evaluate('window').dispatchEvent(new Event('pagehide'));
  assert.deepEqual(draftItems(local),[]);
  assert.match(p.field('revisionDraftStatus').textContent,/edits remain/);
  p.edit(0,1,'changed again');
  assert.equal(draftItems(local)[0].changes[0].value,'changed again');
  const callbacks = [];
  p.evaluate('window').setTimeout = fn => callbacks.push(fn);
  p.edit(1,1,'pending');
  await p.click('revisionDraftManagerAll');
  assert.match(p.field('revisionDraftManagerStatus').textContent,/Skipped/);
  p.evaluate('window').dispatchEvent(new Event('pagehide'));
  assert.equal(draftItems(local)[0].changes[1].value,'pending');
});

test('draft manager handles read and deletion failures without exposing errors or losing edits',async()=>{
  const entry=managedDraft('other');
  const local=storage([entry]);
  const p=await reviewEditor([draftDocument()],{savedStorage:local});
  p.edit(0,1,'preserve');
  const read=local.getItem;
  local.getItem=()=>{throw Error('sensitive lookup details');};
  await p.click('revisionDraftManagerToggle');
  assert.ok(p.field('revisionDraftManagerAll').disabled);
  assert.match(p.field('revisionDraftManagerStatus').textContent,/Cannot access local drafts/);
  assert.doesNotMatch(p.field('revisionDraftManagerStatus').textContent,/sensitive/);
  local.getItem=read;
  await p.click('revisionDraftManagerRefresh');
  local.removeItem=()=>{throw Error('unsafe details');};
  p.evaluate('window').confirm=()=>true;
  await p.click('revisionDraftManagerAll');
  assert.match(p.field('revisionDraftManagerStatus').textContent,/Failed to delete 2/);
  assert.doesNotMatch(p.field('revisionDraftManagerStatus').textContent,/unsafe/);
  assert.equal(local.getItem(entry[0]),entry[1]);
  assert.equal(p.rows[0].cells[1].textContent,'preserve');
});

test('draft manager preflights the entire batch and isolates a writer whose saved key was replaced in another tab',async()=>{
  const local = storage([]);
  const p = await reviewEditor([draftDocument('a'),draftDocument('b')],{savedStorage:local});
  draftPolicy(p,30,256);
  p.edit(0,1,'first');
  const original = local.writes.find(([key])=>key.startsWith(draftPrefix));
  const filler = draftFiller(256*1024-draftStorageSize(original));
  local.setItem(...filler);
  const before = local.writes.length;
  p.edit(2,1,'second');
  assert.equal(local.writes.length,before);
  assert.equal(local.getItem(original[0]),original[1]);
  assert.match(p.field('revisionDraftStatus').textContent,/exceed/);
  local.removeItem(filler[0]);
  const foreign = JSON.parse(original[1]);
  foreign.item.changes[0].value = 'another tab';
  local.setItem(original[0],JSON.stringify(foreign));
  p.edit(0,1,'new first');
  assert.deepEqual(draftItems(local).map(item=>item.changes[0].value).sort(),['another tab','new first','second']);
  revisionPage(p,async(_,opts)=>({items:JSON.parse(opts.body).items.map(savedRevision)}));
  await p.click('revisionSave');
  assert.deepEqual(draftItems(local),[foreign.item]);
  assert.equal(p.evaluate('revisionDrafts.pending()'),true);
});

function recoverableDraft(task_id, writer, characters) {
  const changes = Array.from({length:4},(_,row)=>({row,field:'Name',value:task_id+row+'x'.repeat(characters)}));
  const item = {task_id,version:2,changes,rules_key:'',review_delta:{confirmed:[],pending:[0,1,2,3],cleared:[]}};
  return [draftPrefix+task_id+':2:'+writer,JSON.stringify({at:Date.now()-draftDay,item})];
}

test('restoring a draft larger than half the quota updates it in place and a successful save clears it',async()=>{
  const entry = recoverableDraft('a','older-writer',19000);
  assert.ok(draftStorageSize(entry) > 128*1024 && draftStorageSize(entry) < 256*1024);
  const local = storage([entry]), doc = draftDocument('a',2);
  doc.result.rows.push({Name:'C',Amount:'3'},{Name:'D',Amount:'4'});
  const p = await reviewEditor([doc],{savedStorage:local});
  draftPolicy(p,30,256);
  await p.click('revisionDraftRestore');
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  assert.equal(p.rows[3].cells[0].textContent.length,19002);
  p.edit(0,1,'32');
  assert.doesNotMatch(p.field('revisionDraftStatus').textContent,/exceed/);
  assert.equal(draftItems(local).length,1);
  assert.ok(local.writes.filter(([key])=>key.startsWith(draftPrefix)).every(([key])=>key===entry[0]));
  const current = JSON.parse(local.getItem(entry[0])).item;
  assert.equal(current.changes.length,5);
  assert.equal(current.changes.find(c=>c.field==='Amount').value,'32');
  revisionPage(p,async(_,opts)=>({items:JSON.parse(opts.body).items.map(savedRevision)}));
  await p.click('revisionSave');
  assert.equal(doc.result.rows[0].Amount,'32');
  assert.equal(doc.result.rows[3].Name.length,19002);
  assert.deepEqual(draftItems(local),[]);
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
});

test('restoring several paged drafts keeps separate writer keys and never doubles either storage charge',async()=>{
  const p = await serverPreview(['one','two']);
  const first = recoverableDraft('one','old-writer-A',19000), second = recoverableDraft('two','old-writer-B',8000);
  draftPolicy(p,30,256);
  p.local.setItem(...first);
  p.local.setItem(...second);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows());
  await p.click('resultPageEdit');
  await p.click('revisionDraftRestore');
  assert.equal(p.evaluate('revisionDrafts.pending()'),true);
  await p.click('revisionDraftRestore');
  assert.equal(p.evaluate('revisionDrafts.pending()'),false);
  assert.equal(p.evaluate('resultRevisions.payload().length'),2);
  for (const [index,entry] of [first,second].entries()) {
    p.select('resultPageFile',String(index));
    typePageValue(p,1,'Amount','edit '+index);
    p.evaluate('revisionDrafts.flush()');
    const changes = JSON.parse(p.local.getItem(entry[0])).item.changes;
    assert.equal(changes.find(c=>c.field==='Amount').value,'edit '+index);
    assert.equal(changes.length,5);
  }
  assert.equal(draftItems(p.local).length,2);
  await p.click('resultPageSave');
  assert.equal((await acknowledgePages(p)).length,2);
  assert.deepEqual(draftItems(p.local),[]);
});

test('a draft replaced while recovery awaits a page survives later edits and server save',async()=>{
  const p = await serverPreview(['one'],{draft:true});
  await p.reply('/task/one/result',pagedRows());
  await p.click('resultPageEdit');
  await p.click('revisionDraftRestore');
  const [key,raw] = p.local.writes.find(([key])=>key.startsWith(draftPrefix));
  const newer = JSON.parse(raw);
  newer.item.changes[0].value = 'other tab kept editing';
  p.local.setItem(key,JSON.stringify(newer));
  await p.reply('/task/one/result/page',pagedRows(300));
  assert.match(p.grid(),/draft text/);
  typePageValue(p,304,'Name','this tab edited');
  p.evaluate('revisionDrafts.flush()');
  assert.deepEqual(draftItems(p.local).map(item=>item.changes[0].value).sort(),['other tab kept editing','this tab edited']);
  assert.equal(p.local.getItem(key),JSON.stringify(newer));
  await p.click('resultPageSave');
  const [sent] = await acknowledgePages(p);
  assert.equal(sent.changes[0].value,'this tab edited');
  assert.deepEqual(draftItems(p.local),[newer.item]);
});

const duplicateSnapshot = 'd'.repeat(64);
function duplicateSummary({offset=0,revision=0,kept=0,ignored=0,total=1,size=2,skipped=0}={}) {
  const groups = Array.from({length:Math.min(10,total-offset)},(_,i) => ({
    group:offset+i,size:offset+i ? 2 : size,task_id:'one',row:(offset+i)*2,
    kept:offset+i ? 0 : kept, ignored:offset+i ? 0 : ignored
  }));
  return {snapshot:duplicateSnapshot,revision,files:2,skipped,total,rows:size+(total-1)*2,
    kept,ignored,offset,limit:10,groups};
}

function duplicateDetail({revision=0,offset=0,total=2,firstStatus='pending',lastStatus='pending'}={}) {
  const member = index => ({index,task_id:index ? 'two' : 'one',row:index ? index-1 : 0,
    status:index===0 ? firstStatus : index===total-1 ? lastStatus : 'pending',
    values:['A',index ? '<img src=x onerror=attack()>' : 'original', '[Redacted]']});
  return {snapshot:duplicateSnapshot,revision,group:0,total,offset,limit:10,columns:['ID','<header>','Masked'],
    truncated:true,first:member(0),rows:Array.from({length:Math.min(10,total-offset)},(_,i)=>member(i+offset))};
}

async function duplicateClick(p,control,dataset) {
  p.field('duplicateGroup'+control).dataset = dataset;
  await p.click('duplicateGroup'+control);
}

function duplicateDocuments() {
  const fields = Array.from({length:8},(_,i)=>'Extra'+i);
  const excluded = ['API Key','source_file','password','__A23_LLM_CONFIG__:secret','文件路径','task_id','sk-123456789'];
  return ['one','two'].map((task_id,i)=>({task_id,result:{
    mode:'rows',source_file:i ? 'second.xlsx' : '<doc>.xlsx',revision:{version:i+1},
    columns:[i ? 'ＩＤ' : ' ID ','Name','NAME',...fields,...excluded],
    rows:[{Name:'private row',Sparse:'local value'}]
  }}));
}

test('duplicate groups support normalized, unique shared fields in full preview and persist only column positions',async()=>{
  async function open(savedStorage) {
    const p = await reviewEditor(duplicateDocuments(),{savedStorage});
    const calls = [];
    revisionPage(p,async(url,options)=>{
      const call = {path:new URL(url).pathname,body:JSON.parse(options.body),options};
      calls.push(call);
      if (call.path.endsWith('/detail')) return duplicateDetail({revision:2,lastStatus:'ignore'});
      return duplicateSummary({revision:2,ignored:1});
    });
    assert.ok(!p.field('duplicateGroupPanel').classes.has('hidden'));
    assert.equal(calls.length,0);
    await p.click('duplicateGroupToggle');
    return {...p,calls};
  }
  const p = await open();
  assert.deepEqual(p.calls[0].body,{items:[{task_id:'one',version:1},{task_id:'two',version:2}],fields:[],offset:0,limit:10});
  assert.equal(p.calls[0].path,'/results/duplicates/groups');
  assert.match(p.field('duplicateGroupList').innerHTML,/&lt;doc&gt;\.xlsx/);
  assert.doesNotMatch(p.field('duplicateGroupList').innerHTML,/<doc>/);
  p.select('duplicateGroupMode','fields');
  const choices = p.field('duplicateGroupChoice').innerHTML;
  assert.match(choices,/ ID .*Sparse/);
  assert.doesNotMatch(choices,/Name|NAME|API Key|source_file|password|secret|文件路径|task_id|sk-/);
  assert.equal(p.field('duplicateGroupApply').disabled,true);
  assert.equal(p.field('duplicateGroupCsv').disabled,true);
  for (let i=0;i<9;i++) await p.click('duplicateGroupAdd');
  assert.equal(p.field('duplicateGroupAdd').disabled,true);
  assert.equal((p.field('duplicateGroupTags').innerHTML.match(/data-remove/g)||[]).length,8);
  assert.equal(p.calls.length,1);
  await duplicateClick(p,'Tags',{remove:'1'});
  assert.equal(p.field('duplicateGroupAdd').disabled,false);
  await p.click('duplicateGroupApply');
  const expected = [' ID ','Extra1','Extra2','Extra3','Extra4','Extra5','Extra6'];
  assert.deepEqual(p.calls[1].body.fields,expected);
  assert.ok(p.calls.every(c=>c.options.method==='POST' && c.options.cache==='no-store'));
  const saved = p.local.getItem('a23.duplicate-fields.v1');
  assert.doesNotMatch(saved,/private|Sparse|Extra|one|two|value|ID|xlsx|secret/);
  assert.deepEqual(JSON.parse(saved)[0][1],[0,2,3,4,5,6,7]);
  const again = await open(p.local);
  assert.equal(again.field('duplicateGroupMode').value,'fields');
  assert.deepEqual(again.calls[0].body.fields,expected);
  await duplicateClick(again,'List',{group:'0'});
  assert.match(again.field('duplicateGroupGrid').innerHTML,/Ignore/);
  assert.match(again.field('duplicateGroupSummary').textContent,/1 ignored/);
  again.select('duplicateGroupMode','row');
  await again.click('duplicateGroupApply');
  assert.deepEqual(again.calls.at(-1).body.fields,[]);
  assert.deepEqual(JSON.parse(again.local.getItem('a23.duplicate-fields.v1')),[]);
});

test('duplicate groups paginate members and groups, mark rows once, retain draft edits and reset on revision save',async()=>{
  const p = await serverPreview(['one','notes','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/notes/result',{mode:'fields',status:'completed',fields:{Other:'private'}});
  await p.reply('/task/two/result',pagedRows(0,{version:3}));
  await p.click('resultPageEdit');
  typePageValue(p,1,'Name','draft never posted');
  const summary = opts => duplicateSummary({size:11,total:11,skipped:1,...opts});
  const request = () => JSON.parse(p.requests[0].body);
  const grid = () => p.field('duplicateGroupGrid').innerHTML;
  await p.click('duplicateGroupToggle');
  const items = [{task_id:'one',version:2},{task_id:'notes',version:0},{task_id:'two',version:3}];
  assert.deepEqual(request(),{items,fields:[],offset:0,limit:10});
  await p.reply('/results/duplicates/groups',summary());
  assert.match(p.field('duplicateGroupSummary').textContent,/2 files checked.*1 skipped.*11 groups.*31 rows/);
  await p.click('duplicateGroupNext');
  assert.equal(request().offset,10);
  await p.reply('/results/duplicates/groups',summary({offset:10}));
  assert.equal(p.field('duplicateGroupRange').textContent,'11–11 / 11');
  await p.click('duplicateGroupPrev');
  await p.reply('/results/duplicates/groups',summary());
  await duplicateClick(p,'List',{group:'0'});
  assert.deepEqual(request(),{items,fields:[],snapshot:duplicateSnapshot,group:0,offset:0,limit:10});
  await p.reply('/results/duplicates/detail',duplicateDetail({total:11}));
  assert.match(grid(),/&lt;header&gt;.*Reference.*one\.pdf · Row 1.*data-different.*Different.*&lt;img/);
  assert.doesNotMatch(grid(),/<img|<header>/);
  assert.ok(!p.field('duplicateGroupLimit').classes.has('hidden'));
  await p.click('duplicateGroupMemberNext');
  assert.equal(request().offset,10);
  await p.reply('/results/duplicates/detail',duplicateDetail({total:11,offset:10}));
  assert.equal(p.field('duplicateGroupMemberRange').textContent,'11–11 / 11');
  assert.match(grid(),/Reference.*File 1 · one\.pdf · Row 1.*File 3 · two\.pdf · Row 10/);
  assert.match(p.field('duplicateGroupReportInfo').textContent,/No original cell values.*start at 1.*including skipped files/);
  p.select('languageSelect','zh');
  assert.match(grid(),/对照行.*文件 1.*第 1 行.*文件 3.*第 10 行.*不同.*已遮蔽/);
  assert.match(p.field('duplicateGroupReportInfo').textContent,/不含原始单元格值.*从 1 开始.*跳过的文件也占序号/);
  assert.match(p.field('duplicateGroupTitle').textContent,/第 1 组.*待复核 11/);
  const action = (index,status) => duplicateClick(p,'Grid',{member:String(index),decision:status});
  for (const [revision,index,status,kept,ignored] of [[0,0,'keep',1,0],[1,10,'ignore',1,1],[2,10,'pending',1,0]]) {
    await action(index,status);
    await action(index,status);
    assert.equal(p.requests.length,1);
    assert.deepEqual(request(),{items,fields:[],snapshot:duplicateSnapshot,revision,group:0,changes:[{index,status}]});
    assert.equal(p.field('duplicateGroupJson').disabled,true);
    await p.reply('/results/duplicates/decide',{snapshot:duplicateSnapshot,group:0,revision:revision+1,kept,ignored});
    assert.match(p.field('duplicateGroupSummary').textContent,new RegExp('保留 '+kept+' · 忽略 '+ignored));
    assert.match(p.field('duplicateGroupStatus').textContent,/已保存/);
  }
  assert.match(grid(),/data-member="0" data-decision="keep" aria-pressed="true"/);
  await p.click('duplicateGroupMemberPrev');
  await p.reply('/results/duplicates/detail',duplicateDetail({total:11,firstStatus:'keep',revision:3}));
  assert.match(p.grid(),/draft never posted/);
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  await p.click('resultPageSave');
  await acknowledgePages(p);
  assert.ok(p.field('duplicateGroupBody').classes.has('hidden'));
  assert.equal(grid(),'');
  await p.click('duplicateGroupToggle');
  assert.equal(request().items[0].version,3);
  await p.reply('/results/duplicates/groups',summary());
  assert.equal(p.requests.length,0);
});

test('duplicate review drops obsolete replies, suppresses invalid rows and recovers after decision conflicts',async()=>{
  const p = await serverPreview(['one','two']);
  await p.reply('/task/one/result',pagedRows());
  await p.reply('/task/two/result',pagedRows());
  await p.click('duplicateGroupToggle');
  await p.click('duplicateGroupToggle');
  await p.reply('/results/duplicates/groups',duplicateSummary());
  assert.equal(p.field('duplicateGroupList').innerHTML,'');
  await p.click('duplicateGroupToggle');
  const invalid = duplicateSummary();
  invalid.groups[0].task_id='other';
  await p.reply('/results/duplicates/groups',invalid);
  assert.match(p.field('duplicateGroupStatus').textContent,/Incomplete group data/);
  await p.click('duplicateGroupApply');
  await p.reply('/results/duplicates/groups',duplicateSummary());
  await duplicateClick(p,'List',{group:'0'});
  const wrong = duplicateDetail();
  wrong.rows[1].row = 305;
  await p.reply('/results/duplicates/detail',wrong);
  assert.equal(p.field('duplicateGroupGrid').innerHTML,'');
  await duplicateClick(p,'List',{group:'0'});
  await p.reply('/results/duplicates/detail',duplicateDetail());
  await duplicateClick(p,'Grid',{member:'1',decision:'ignore'});
  await p.reply('/results/duplicates/decide',Object.assign(new Error('private C:\\private\\keys'),{status:409}));
  assert.match(p.field('duplicateGroupStatus').textContent,/Recheck the groups/);
  assert.equal(p.field('duplicateGroupGrid').innerHTML,'');
  await p.click('duplicateGroupCsv');
  assert.equal(p.requests.length,0);
  await p.click('duplicateGroupApply');
  await p.reply('/results/duplicates/groups',duplicateSummary({revision:1,kept:1}));
  await duplicateClick(p,'List',{group:'0'});
  await p.reply('/results/duplicates/detail',duplicateDetail({revision:2}));
  assert.match(p.field('duplicateGroupStatus').textContent,/Recheck the groups/);
  await p.click('duplicateGroupApply');
  await p.reply('/results/duplicates/groups',new Error('Unsupported reference results format: private_name'));
  assert.doesNotMatch(p.field('duplicateGroupStatus').textContent,/private/);
  await p.click('duplicateGroupApply');
  p.evaluate('resetRunResults(currentMode())');
  await p.reply('/results/duplicates/groups',duplicateSummary());
  assert.ok(p.field('duplicateGroupPanel').classes.has('hidden'));
  assert.equal(p.field('duplicateGroupList').innerHTML,'');
});

test('duplicate reports use authenticated POST and safe filenames, rejecting stale, non-attachment and failed bodies',async()=>{
  const p = await reviewEditor(duplicateDocuments());
  const win = p.evaluate('window');
  revisionPage(p,async()=>duplicateSummary({revision:7}));
  const reports = [], calls = [], discarded = [];
  let finish, mode='ok';
  p.document.createElement=()=>({click(){ reports.push(this.download); },remove(){}});
  win.fetch=async(url,options)=>{
    calls.push({url:new URL(url),options,body:JSON.parse(options.body)});
    if (mode==='over') return {ok:false,status:413,json:async()=>({detail:'The duplicate report exceeds the export limit. Select fewer files.'})};
    if (mode==='changed') return {ok:false,status:409,json:async()=>({detail:'private error'})};
    return {ok:true,status:200,headers:new Headers({'Content-Type':mode==='html'?'text/html':
      calls.at(-1).body.format==='csv'?'text/csv; charset=utf-8':'application/json',
      'Content-Disposition':mode==='inline'?'inline':'attachment; filename="bad.exe"'}),
      body:{async cancel(){ discarded.push(mode); }},
      blob:()=>new Promise(resolve=>{finish=()=>resolve(new Blob(['report']));})};
  };
  await p.click('duplicateGroupToggle');
  await p.click('duplicateGroupCsv');
  await p.click('duplicateGroupJson');
  assert.equal(calls.length,1);
  assert.deepEqual(calls[0].body,{items:[{task_id:'one',version:1},{task_id:'two',version:2}],
    fields:[],snapshot:duplicateSnapshot,revision:7,format:'csv'});
  await p.click('duplicateGroupToggle');
  finish();
  await tick();
  assert.deepEqual(reports,[]);
  await p.click('duplicateGroupToggle');
  for (const format of ['Json','Csv']) {
    await p.click('duplicateGroup'+format);
    finish();
    await tick();
  }
  assert.deepEqual(reports,['duplicate-review.json','duplicate-review.csv']);
  for (mode of ['html','inline','over']) await p.click('duplicateGroupCsv');
  assert.deepEqual(discarded,['html','inline']);
  p.select('languageSelect','zh');
  assert.match(p.field('duplicateGroupStatus').textContent,/报告超过导出上限/);
  mode='changed';
  await p.click('duplicateGroupJson');
  assert.match(p.field('duplicateGroupStatus').textContent,/重新查重/);
  assert.equal(p.field('duplicateGroupCsv').disabled,true);
  assert.equal(reports.length,2);
  assert.ok(calls.every(({url,options})=>url.pathname==='/results/duplicates/export' && !url.search &&
    options.method==='POST' && options.credentials==='include' && options.redirect==='error' && options.cache==='no-store'));
});

test('duplicate review always uses saved columns and row numbers even after local structural edits', async()=>{
  const p = await reviewEditor(duplicateDocuments());
  const calls = [];
  revisionPage(p,async(url,options)=>{
    calls.push(JSON.parse(options.body));
    return url.endsWith('/detail') ? duplicateDetail() : duplicateSummary();
  });
  p.headers[0].textContent = 'local renamed header';
  p.rows.pop();
  p.evaluate('qualityReview.recheck(); resultRevisions.changed()');
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
  await p.click('duplicateGroupToggle');
  p.select('duplicateGroupMode','fields');
  assert.match(p.field('duplicateGroupChoice').innerHTML,/ ID /);
  assert.doesNotMatch(p.field('duplicateGroupChoice').innerHTML,/local renamed/);
  await p.click('duplicateGroupAdd');
  await p.click('duplicateGroupApply');
  assert.deepEqual(calls[1].fields,[' ID ']);
  await duplicateClick(p,'List',{group:'0'});
  assert.match(p.field('duplicateGroupGrid').innerHTML,/File 2 · second.xlsx · Row 1/);
  assert.equal(p.rows.length,1);
  assert.equal(p.headers[0].textContent,'local renamed header');
  assert.equal(p.evaluate('resultRevisions.dirty()'),true);
});

test('financial rule form saves all four checks, reloads exact columns and keeps edits separate from active rules', async () => {
  const p = await openPage('http://localhost/');
  const rules = [
    {type:'tax',column:'Tax',base:'Base <A>',rate:'VAT',tolerance:0},
    {type:'discount',column:'Price',base:'List',discount:'Rebate',tolerance:0.02},
    {type:'refund',column:'Net',base:'Original',refund:'Reversal',tolerance:0},
    {type:'installments',column:'Total',contract:'合同 ID',payment:'Paid',tolerance:0.01},
  ];
  p.type('businessName','Invoice checks');
  for (const rule of rules) {
    p.select('businessType',rule.type);
    for (const id of ['businessOperandFields','businessToleranceFields','businessCurrencyHint']) {
      assert.equal(p.field(id).classes.has('hidden'),false);
    }
    p.type('businessColumn',rule.column);
    p.type('businessOperand1',rule.base ?? rule.contract);
    p.type('businessOperand2',rule.rate ?? rule.discount ?? rule.refund ?? rule.payment);
    if (rule.tolerance) p.type('businessTolerance',String(rule.tolerance));
    await p.click('businessAdd');
    assert.equal(p.field('businessStatus').classes.has('failed'),false);
    assert.ok(p.field('businessOperandFields').classes.has('hidden'));
    assert.equal(p.field('businessOperand2').value,'');
  }
  await p.click('businessSave');
  assert.deepEqual(JSON.parse(p.local.getItem(businessStorage)),{sets:[{version:1,name:'Invoice checks',rules}],active:null});
  assert.match(p.field('businessList').innerHTML,/Base &lt;A&gt;.*VAT.*Rebate.*Reversal.*合同 ID.*Paid/);
  await p.click('businessNew');
  await p.click('businessLoad');
  await p.click('businessApply');
  const restored = await openPage('http://localhost/',{savedStorage:p.local});
  assert.equal(restored.evaluate('activeBusinessRules().length'),4);
  editBusinessList(restored,{edit:'3'});
  assert.equal(restored.field('businessColumn').value,'Total');
  assert.equal(restored.field('businessOperand1').value,'合同 ID');
  assert.equal(restored.field('businessOperand2').value,'Paid');
  assert.equal(restored.field('businessTolerance').value,'0.01');
  restored.type('businessOperand2','Revised');
  await restored.click('businessAdd');
  assert.match(restored.field('businessList').innerHTML,/Revised/);
  assert.equal(restored.evaluate('activeBusinessRules()[3].payment'),'Paid');
});

test('financial rule form translates field roles, calculation hints and validation without discarding input', async () => {
  const p = await openPage('http://localhost/');
  for (const [type,target,first,second,en,zh] of [
    ['tax','税额列','未税金额列','税率列',/13% or 0\.13.*one minor currency unit/,/13% 或 0\.13.*最小货币单位.*舍入尾差/],
    ['discount','折后净额列','折前金额列','折扣额或折扣百分比列',/nonnegative.*only for percentage discounts/,/非负.*仅在按百分比计算时.*舍入/],
    ['refund','退款后净额列','原额列','退款金额列',/absolute refund amount/,/绝对值.*负数红冲/],
    ['installments','合同总额列','合同编号列','当期付款额列',/contract ID and currency.*last row/,/合同编号和币种.*末行/],
  ]) {
    p.select('businessType',type);
    assert.equal(p.field('businessOperand1').value,'');
    p.type('businessOperand1','Reference');
    assert.match(p.field('businessHint').textContent,en);
    assert.match(p.field('businessCurrencyHint').textContent,/currency column/);
    p.select('languageSelect','zh');
    assert.deepEqual(['Target','Operand1Label','Operand2Label'].map(id=>p.field('business'+id).textContent),
      [target,first,second]);
    assert.match(p.field('businessHint').textContent,zh);
    assert.match(p.field('businessCurrencyHint').textContent,/币种缺失或冲突/);
    assert.equal(p.field('businessOperand1').value,'Reference');
    p.select('languageSelect','en');
  }
  await p.click('businessSave');
  assert.match(p.field('businessStatus').textContent,/current rule/);
  p.type('businessColumn','Total');
  p.type('businessOperand2','Reference');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/distinct fields/);
  p.select('languageSelect','zh');
  assert.match(p.field('businessStatus').textContent,/互不相同/);
  p.type('businessOperand2','Paid');
  p.type('businessTolerance','-1');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/非负/);
  p.select('languageSelect','en');
  assert.match(p.field('businessStatus').textContent,/nonnegative/);
  assert.equal(p.local.getItem(businessStorage),null);
});

test('financial rule form preserves a chosen rounding method and omits the default from saved rules', async () => {
  const p = await openPage('http://localhost/');
  p.type('businessName','Rounding');
  const checks = [
    {type:'tax',column:'Tax',base:'Price',rate:'Rate',tolerance:0},
    {type:'discount',column:'After',base:'Price',discount:'Discount',tolerance:0},
  ];
  for (const rule of checks) {
    p.select('businessType',rule.type);
    assert.equal(p.field('businessRoundingFields').classes.has('hidden'),false);
    assert.ok(p.field('businessInstallmentFields').classes.has('hidden'));
    assert.equal(p.field('businessRounding').value,'HALF_UP');
    assert.match(p.field('businessRoundingHint').textContent,/JPY and KRW use 0.*KWD and BHD use 3.*default to 2/);
    p.select('businessRounding','HALF_EVEN');
    await p.click('businessSave');
    assert.match(p.field('businessStatus').textContent,/current rule/);
    p.type('businessColumn',rule.column);
    p.type('businessOperand1',rule.base);
    p.type('businessOperand2',rule.rate ?? rule.discount);
    p.select('languageSelect','zh');
    assert.equal(p.field('businessRounding').value,'HALF_EVEN');
    assert.equal(p.field('businessRoundingLabel').textContent,'舍入方式');
    assert.match(p.field('businessRoundingHint').textContent,/JPY 和 KRW 为 0 位.*KWD 和 BHD 为 3 位.*默认.*2 位/);
    await p.click('businessAdd');
    assert.match(p.field('businessList').innerHTML,/中点取偶/);
    p.select('languageSelect','en');
  }
  await p.click('businessSave');
  const saved = JSON.parse(p.local.getItem(businessStorage)).sets[0];
  assert.deepEqual(saved.rules,checks.map(rule=>({...rule,rounding:'HALF_EVEN'})));
  const restored = await openPage('http://localhost/',{savedStorage:p.local});
  for (const i of [0,1]) {
    editBusinessList(restored,{edit:String(i)});
    assert.equal(restored.field('businessRounding').value,'HALF_EVEN');
    restored.select('businessRounding','HALF_UP');
    await restored.click('businessAdd');
  }
  await restored.click('businessApply');
  assert.deepEqual(JSON.parse(restored.local.getItem(businessStorage)).active.rules,checks);
  assert.match(restored.field('businessList').innerHTML,/Half up/);
});

test('financial rule form round-trips payment schedule fields and lets users return to automatic detection', async () => {
  const p = await openPage('http://localhost/');
  const basic = {type:'installments',column:'Total',contract:'Ref',payment:'Paid',tolerance:0};
  const extras = {due:'Date <due>',status:'State',planned:'Planned',as_of:'2024-02-29'};
  const ids = {due:'businessDue',status:'businessPaymentStatus',planned:'businessPlanned',as_of:'businessAsOf'};
  p.type('businessName','Schedule');
  p.select('businessType','installments');
  assert.ok(p.field('businessRoundingFields').classes.has('hidden'));
  assert.equal(p.field('businessInstallmentFields').classes.has('hidden'),false);
  assert.match(p.field('businessInstallmentHint').textContent,/actual payments.*not overdue.*unless marked paid/);
  assert.equal(p.field('businessDue').getAttribute('placeholder'),'Auto-detect');
  for (const [key,id] of Object.entries(ids)) p.type(id,extras[key]);
  await p.click('businessSave');
  assert.match(p.field('businessStatus').textContent,/current rule/);
  p.type('businessColumn',basic.column);
  p.type('businessOperand1',basic.contract);
  p.type('businessOperand2',basic.payment);
  p.select('languageSelect','zh');
  assert.match(p.field('businessInstallmentHint').textContent,/自动识别.*实付金额.*未到期差额不计欠付.*已付状态优先/);
  assert.equal(p.field('businessPaymentStatus').getAttribute('placeholder'),'自动识别');
  assert.match(p.field('businessAsOfLabel').textContent,/默认为今天/);
  p.type('businessAsOf','2025-02-29');
  await p.click('businessAdd');
  assert.ok(p.field('businessStatus').classes.has('failed'));
  p.type('businessAsOf',extras.as_of);
  await p.click('businessAdd');
  await p.click('businessSave');
  assert.match(p.field('businessList').innerHTML,/Date &lt;due&gt;.*付款状态列.*State.*本期计划额列.*Planned.*核对日.*2024-02-29/);
  assert.deepEqual(JSON.parse(p.local.getItem(businessStorage)).sets[0].rules,[{...basic,...extras}]);
  const restored = await openPage('http://localhost/',{savedStorage:p.local});
  editBusinessList(restored,{edit:'0'});
  for (const [key,id] of Object.entries(ids)) {
    assert.equal(restored.field(id).value,extras[key]);
    restored.type(id,'');
  }
  await restored.click('businessAdd');
  await restored.click('businessApply');
  assert.deepEqual(JSON.parse(restored.local.getItem(businessStorage)).active.rules,[basic]);
  assert.match(restored.field('businessList').innerHTML,/核对日 “今天”/);
  restored.select('languageSelect','en');
  assert.match(restored.field('businessList').innerHTML,/As of “today”/);
});

const legacyFinancialSet = {
  version:1, name:'Legacy v1', rules:[
    {type:'required',column:'ID'},
    {type:'tax',column:'Tax',base:'Price',rate:'Rate',rounding:'HALF_EVEN',tolerance:0},
    {type:'discount',column:'Net',base:'Price',discount:'Percent',tolerance:0.01},
    {type:'installments',column:'Total',contract:'ID',payment:'Paid',due:'Deadline',status:'State',
      planned:'Planned',as_of:'2026-06-30',tolerance:0}
  ]
};

async function exportFinancialSet(p) {
  let output;
  p.evaluate('window').downloadBlob = blob => { output = blob; };
  await p.click('businessExport');
  assert.equal(output?.type,'application/json');
  return output.text();
}

test('legacy v1 financial JSON and browser storage preserve the exact review key and export order', async () => {
  // Export and review key from the pre-upgrade editor at 3a7b4c6.
  const raw = JSON.stringify(legacyFinancialSet);
  const previous = JSON.stringify({sets:[legacyFinancialSet],active:legacyFinancialSet});
  for (const source of ['stored','import']) {
    const local = storage(source === 'stored' ? [[businessStorage,previous]] : []);
    const p = await openPage('http://localhost/',{savedStorage:local});
    if (source === 'import') {
      await importBusiness(p,raw);
      assert.equal(p.evaluate('activeBusinessRules().length'),0);
      await p.click('businessSave');
      await p.click('businessApply');
    }
    assert.equal(p.evaluate('businessRules.key(activeBusinessRules())'),'v1_14kwdi6_kwjx7i');
    assert.equal(await exportFinancialSet(p),raw);
    assert.equal(local.getItem(businessStorage),previous);
    const explicitDefaults = structuredClone(legacyFinancialSet);
    explicitDefaults.rules[1].precision = {};
    explicitDefaults.rules[3].grace_days = 0;
    Object.assign(explicitDefaults.rules[3],{allocation:'direct',grace_mode:'calendar',holidays:[]});
    await importBusiness(p,explicitDefaults);
    assert.equal(await exportFinancialSet(p),raw);
  }
});

test('financial precision and payment grace survive form edits, language changes, reload and JSON transfer', async () => {
  const p = await openPage('http://localhost/');
  await importBusiness(p,legacyFinancialSet);
  const custom = structuredClone(legacyFinancialSet);
  for (const i of [1,2]) {
    editBusinessList(p,{edit:String(i)});
    assert.equal(p.field('businessPrecision').value,'');
    assert.match(p.field('businessPrecisionHint').textContent,/32 unique.*0–4/);
    p.type('businessPrecision','usd = 4，jpy=1, RMB=0');
    p.select('languageSelect','zh');
    assert.match(p.field('businessPrecisionLabel').textContent,/自定义币种小数位/);
    assert.match(p.field('businessPrecisionHint').textContent,/32.*0–4/);
    assert.equal(p.field('businessPrecision').value,'usd = 4，jpy=1, RMB=0');
    await p.click('businessAdd');
    assert.match(p.field('businessList').innerHTML,/自定义小数位 CNY=0, JPY=1, USD=4/);
    p.select('languageSelect','en');
    custom.rules[i].precision = {CNY:0, JPY:1, USD:4};
  }
  editBusinessList(p,{edit:'3'});
  assert.equal(p.field('businessPrecision').value,'');
  assert.match(p.field('businessGraceDaysHint').textContent,/0–365.*due date/);
  p.type('businessGraceDays','365');
  p.select('languageSelect','zh');
  assert.match(p.field('businessGraceDaysLabel').textContent,/宽限天数/);
  assert.match(p.field('businessGraceDaysHint').textContent,/到期日.*宽限天数.*欠付/);
  await p.click('businessAdd');
  assert.match(p.field('businessList').innerHTML,/宽限天数 365/);
  p.select('languageSelect','en');
  assert.match(p.field('businessList').innerHTML,/Decimal places CNY=0.*Grace period \(days\) 365/);
  custom.rules[3].grace_days = 365;
  await p.click('businessSave');
  await p.click('businessApply');
  const fresh = await openPage('http://localhost/',{savedStorage:p.local});
  const raw = await exportFinancialSet(fresh);
  assert.deepEqual(JSON.parse(raw),custom);
  const other = await openPage('http://localhost/');
  await importBusiness(other,raw);
  await other.click('businessApply');
  assert.deepEqual(JSON.parse(other.local.getItem(businessStorage)).active,custom);
  assert.equal(other.evaluate('businessRules.key(activeBusinessRules())'),fresh.evaluate('businessRules.key(activeBusinessRules())'));
  assert.notEqual(other.evaluate('businessRules.key(activeBusinessRules())'),'v1_14kwdi6_kwjx7i');
  for (const i of [1,2,3]) {
    editBusinessList(other,{edit:String(i)});
    const id = i === 3 ? 'businessGraceDays' : 'businessPrecision';
    assert.equal(other.field(id).value, i === 3 ? '365' : 'CNY=0, JPY=1, USD=4');
    other.type(id,i === 3 ? '0' : '');
    await other.click('businessAdd');
  }
  assert.equal(await exportFinancialSet(other),JSON.stringify(legacyFinancialSet));
});

test('financial forms reject invalid digits, repeated codes and non-integer days without losing drafts', async () => {
  const p = await openPage('http://localhost/');
  for (const [type,id,values] of [
    ['tax','businessPrecision',['US=0','USD=1,','JPY=-1','USD=5','JPY=1.0','JPY=1, jpy=0','CNY=2, rmb=1']],
    ['installments','businessGraceDays',['-1','366','1e1','2.0','NaN']]
  ]) {
    p.select('businessType',type);
    p.type(id,values[0]);
    await p.click('businessSave');
    assert.match(p.field('businessStatus').textContent,/current rule/);
    p.type('businessColumn','Total');
    p.type('businessOperand1','Base');
    p.type('businessOperand2','Payment');
    for (const bad of values) {
      p.type(id,bad);
      await p.click('businessAdd');
      const status = p.field('businessStatus');
      assert.ok(status.classes.has('failed'),bad);
      assert.equal(p.field(id).value,bad);
      assert.match(status.textContent,/[A-Za-z]/);
      p.select('languageSelect','zh');
      assert.match(status.textContent,/[一-鿿]/);
      p.select('languageSelect','en');
    }
    await p.click('businessCancel');
  }
  assert.equal(p.local.getItem(businessStorage),null);
});

test('the schedule editor validates dates, stores ordered holidays and preserves allocation on import', async () => {
  const p = await openPage('http://localhost/');
  await importBusiness(p,legacyFinancialSet);
  editBusinessList(p,{edit:'3'});
  assert.ok(p.field('businessHolidayFields').classes.has('hidden'));
  p.select('businessGraceMode','business');
  p.select('businessAllocation','fifo');
  assert.ok(!p.field('businessHolidayFields').classes.has('hidden'));
  assert.ok(!p.field('businessAllocationHint').classes.has('hidden'));
  assert.match(p.field('businessAllocationHint').textContent,/earliest due/);
  p.type('businessHolidays','2026-02-29');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/unique valid/);
  p.select('languageSelect','zh');
  assert.match(p.field('businessAllocationHint').textContent,/按原行序/);
  assert.match(p.field('businessGraceDaysHint').textContent,/周末/);
  p.type('businessHolidays','2026-10-01，2026-01-01\n2026-07-06');
  p.type('businessGraceDays','2');
  p.type('businessDue','');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/计划额列和到期日列/);
  p.type('businessDue','Deadline');
  await p.click('businessAdd');
  assert.match(p.field('businessList').innerHTML,/工作日.*节假日 3.*按到期日从早到晚分摊/);
  await p.click('businessSave');
  await p.click('businessApply');
  const expected = structuredClone(legacyFinancialSet);
  Object.assign(expected.rules[3],{grace_days:2,grace_mode:'business',allocation:'fifo',
    holidays:['2026-01-01','2026-07-06','2026-10-01']});
  const fresh = await openPage('http://localhost/',{savedStorage:p.local});
  const raw = await exportFinancialSet(fresh);
  assert.deepEqual(JSON.parse(raw),expected);
  const other = await openPage('http://localhost/');
  await importBusiness(other,raw);
  assert.match(other.field('businessList').innerHTML,/Business days.*Holidays 3.*Earliest due first/);
  editBusinessList(other,{edit:'3'});
  assert.equal(other.field('businessHolidays').value,expected.rules[3].holidays.join(', '));
  assert.equal(other.field('businessAllocation').value,'fifo');
  other.select('businessGraceMode','calendar');
  other.select('businessAllocation','direct');
  other.type('businessGraceDays','0');
  await other.click('businessAdd');
  assert.deepEqual(JSON.parse(await exportFinancialSet(other)),legacyFinancialSet);
});

test('the installment form preserves make-up workdays and dated credits through local save and JSON transfer', async () => {
  const p = await openPage('http://localhost/');
  await importBusiness(p,legacyFinancialSet);
  editBusinessList(p,{edit:'3'});
  assert.ok(p.field('businessWorkdayFields').classes.has('hidden'));
  assert.ok(p.field('businessLedgerFields').classes.has('hidden'));
  p.select('businessGraceMode','business');
  p.select('businessAllocation','fifo');
  assert.ok(!p.field('businessWorkdayFields').classes.has('hidden'));
  assert.ok(!p.field('businessLedgerFields').classes.has('hidden'));
  assert.match(p.field('businessLedgerHint').textContent,/payments and refunds through the review date.*absolute value/);
  p.type('businessPaymentDate',' Date <posted> ');
  p.type('businessRefund','Credit');
  assert.match(p.field('businessReferenceHint').textContent,/targeted refunds.*contract and currency/);
  assert.match(p.field('businessExactHint').textContent,/A01:100, B02:50.*A01=100; B02=50.*add up exactly/);
  p.type('businessPaymentId',' Ref <ID> ');
  assert.ok(p.field('businessPrecisionFields').classes.has('hidden'));
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/both the payment ID and refund reference/);
  p.select('languageSelect','zh');
  assert.match(p.field('businessStatus').textContent,/同时指定付款流水号列和退款引用列/);
  assert.match(p.field('businessReferenceHint').textContent,/定向退款.*区分大小写/);
  assert.match(p.field('businessExactHint').textContent,/指定金额.*币种精度.*完全相等/);
  p.select('languageSelect','en');
  p.type('businessRefundRef',' Original ');
  assert.ok(!p.field('businessPrecisionFields').classes.has('hidden'));
  assert.ok(p.field('businessRoundingFields').classes.has('hidden'));
  p.type('businessPrecision','CNY=5');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/0–4 decimal places/);
  p.type('businessPrecision','jpy=2, EUR=4');
  p.type('businessHolidays','2026-07-06');
  p.type('businessWorkdays','2026-07-06');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/cannot overlap holidays/);
  p.select('languageSelect','zh');
  assert.match(p.field('businessStatus').textContent,/不能与节假日重叠/);
  assert.match(p.field('businessLedgerHint').textContent,/核对日及之前.*负数付款.*绝对值/);
  assert.match(p.field('businessWorkdaysLabel').textContent,/调休补班/);
  p.type('businessWorkdays','2026-07-04，2026-07-04');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/366.*不重复/);
  p.type('businessWorkdays','2026-09-27，2026-07-04\n2026-02-14');
  p.type('businessRefund','Paid');
  await p.click('businessAdd');
  assert.match(p.field('businessStatus').textContent,/互不相同/);
  p.type('businessRefund','Credit');
  await p.click('businessAdd');
  assert.match(p.field('businessList').innerHTML,/Date &lt;posted&gt;.*退款金额列.*Credit.*补班日 3/);
  assert.match(p.field('businessList').innerHTML,/自定义小数位 EUR=4, JPY=2/);
  await p.click('businessSave');
  await p.click('businessApply');
  const expected = structuredClone(legacyFinancialSet);
  Object.assign(expected.rules[3],{grace_mode:'business',allocation:'fifo',payment_date:'Date <posted>',refund:'Credit',
    payment_id:'Ref <ID>',refund_ref:'Original',precision:{EUR:4,JPY:2},
    holidays:['2026-07-06'],workdays:['2026-02-14','2026-07-04','2026-09-27']});
  assert.deepEqual(JSON.parse(p.local.getItem(businessStorage)).active,expected);
  const restored = await openPage('http://localhost/',{savedStorage:p.local});
  const exported = await exportFinancialSet(restored);
  assert.deepEqual(JSON.parse(exported),expected);
  const other = await openPage('http://localhost/');
  await importBusiness(other,exported);
  assert.match(other.field('businessList').innerHTML,/Payment or refund date.*Refund amount column.*Make-up workdays 3/);
  editBusinessList(other,{edit:'3'});
  assert.match(other.field('businessList').innerHTML,/Payment ID column.*Ref &lt;ID&gt;.*Refund reference column.*Original/);
  assert.equal(other.field('businessPaymentId').value,'Ref <ID>');
  assert.equal(other.field('businessRefundRef').value,'Original');
  assert.equal(other.field('businessPrecision').value,'EUR=4, JPY=2');
  assert.ok(!other.field('businessPrecisionFields').classes.has('hidden'));
  assert.equal(other.field('businessPaymentDate').value,'Date <posted>');
  assert.equal(other.field('businessRefund').value,'Credit');
  assert.equal(other.field('businessWorkdays').value,expected.rules[3].workdays.join(', '));
  other.select('businessGraceMode','calendar');
  other.select('businessAllocation','direct');
  assert.ok(other.field('businessPrecisionFields').classes.has('hidden'));
  await other.click('businessAdd');
  assert.deepEqual(JSON.parse(await exportFinancialSet(other)),legacyFinancialSet);
});

test('financial imports enforce precision and grace bounds and do not overwrite active v1 rules', async () => {
  const p = await openPage('http://localhost/');
  await importBusiness(p,legacyFinancialSet);
  await p.click('businessSave');
  await p.click('businessApply');
  const before = p.local.getItem(businessStorage);
  const codes = Object.fromEntries(Array.from({length:32},(_,i)=>['A'+(i<26?'A':'B')+String.fromCharCode(65+i%26),i%5]));
  const [,tax,,schedule] = legacyFinancialSet.rules;
  const business = {...schedule,grace_mode:'business'};
  const fifo = {...schedule,allocation:'fifo'};
  const invalid = [
    ...[null,[],false,2,{USD:false},{JPY:'3'},{UsD:3,USD:4},{RMB:2,cny:3},{ABC:1.5},{CNY:-1},{JPY:5},
      {A1B:1},{...codes,ZZZ:2}].map(precision=>({...tax,precision})),
    ...[null,true,'0',-1,366,1.5].map(grace_days=>({...schedule,grace_days})),
    ...[null,'2026-01-01',[1],['2026-1-1'],['2026-01-01','2026-01-01'],['2026-02-29'],
      Array.from({length:367},(_,i)=>(2000+i)+'-01-01')].map(holidays=>({...schedule,grace_mode:'business',holidays})),
    {...schedule,grace_mode:'work'},{...schedule,holidays:['2026-01-01']},{...schedule,allocation:'daily'},
    {...schedule,allocation:'fifo',planned:undefined},{...schedule,allocation:'fifo',due:undefined},
    {...schedule,payment_date:'Posted'},{...schedule,refund:'Credit'},
    {...fifo,payment_date:'Due',refund:' Due '},{...fifo,refund:'Planned'},
    {...fifo,payment_date:null},{...fifo,refund:''},{...fifo,refund:12},
    {...fifo,payment_id:'Receipt'},{...fifo,refund_ref:'Original'},
    {...schedule,payment_id:'Receipt',refund_ref:'Original'},{...fifo,payment_id:'Paid',refund_ref:'Original'},
    {...fifo,payment_id:'Receipt',refund_ref:' Receipt '},{...tax,refund_ref:'Reference'},
    {...fifo,precision:{}},{...fifo,precision:{CNY:2}},
    {...fifo,payment_id:'Receipt',refund_ref:'Original',precision:{CNY:5}},
    {...fifo,payment_id:'Receipt',refund_ref:'Original',rounding:'HALF_EVEN'},
    {...schedule,workdays:['2026-07-04']},{...business,holidays:['2026-07-04'],workdays:['2026-07-04']},
    ...[null,'2026-07-04',[false],['2026-07-04','2026-07-04'],['2026-02-29'],['2026/07/04'],
      Array.from({length:367},(_,i)=>(2000+i)+'-01-01')].map(workdays=>({...business,workdays})),
    {...tax,workdays:[]},{...tax,payment_date:'Date'},{...tax,refund:'Credit'},
    {...tax,grace_mode:'business'},{...tax,allocation:'fifo'},
    {...tax,grace_days:3},{...schedule,precision:{USD:2}}
  ];
  for (const rule of invalid) {
    await importBusiness(p,{name:'Invalid',version:1,rules:[rule]});
    assert.ok(p.field('businessStatus').classes.has('failed'),JSON.stringify(rule));
    assert.equal(p.local.getItem(businessStorage),before);
    assert.equal(p.field('businessName').value,legacyFinancialSet.name);
  }
  await importBusiness(p,{name:'Precision',version:1,rules:[{...tax,precision:codes}]});
  assert.deepEqual(JSON.parse(await exportFinancialSet(p)).rules[0].precision,codes);
  assert.equal(p.local.getItem(businessStorage),before);
});

function sourceSegment(offset, next_offset, sheet = 0, truncated = false) {
  return {html:'<table><tr><td>'+sheet+'!A'+(offset+1)+'</td></tr></table>', sheets:['<All>', '明细 & 总计'],
    sheet, offset, limit:200, next_offset, truncated};
}

test('Excel source segments use physical cursors independently of extracted pages and edits', async () => {
  const p = await serverPreview();
  const path = '/task/one/source/segment';
  const field = key => p.field('traceSegment'+key);
  const query = () => Object.fromEntries(p.requests[0].searchParams);
  await p.reply('/task/one/result',{...pagedRows(),source_segmented:true});
  assert.ok(!field('Panel').classes.has('hidden'));
  assert.equal(p.requests.length,0);
  const grid = p.grid();
  await p.click('traceSegmentToggle');
  assert.deepEqual(query(),{sheet:'0',offset:'0',limit:'200'});
  assert.equal(field('Toggle').getAttribute('aria-expanded'),'true');
  await p.reply(path,sourceSegment(0,73,0,true));
  assert.match(field('Sheet').innerHTML,/&lt;All&gt;.*明细 &amp; 总计/);
  assert.match(field('Status').textContent,/exceed preview limits/);
  assert.equal(field('Prev').disabled,true);
  p.select('languageSelect','zh');
  assert.match(field('Status').textContent,/超出预览限制/);
  assert.match(field('Toggle').textContent,/Excel 原文/);
  await p.click('traceSegmentNext');
  assert.equal(query().offset,'73');
  await p.reply(path,sourceSegment(73,241));
  await p.click('traceSegmentNext');
  assert.equal(query().offset,'241');
  await p.reply(path,sourceSegment(241,null));
  assert.equal(field('Next').disabled,true);
  assert.match(field('Status').textContent,/已到末段/);
  await p.click('traceSegmentPrev');
  assert.equal(query().offset,'73');
  await p.reply(path,sourceSegment(73,241));
  p.select('traceSegmentSheet','1');
  assert.deepEqual(query(),{sheet:'1',offset:'0',limit:'200'});
  await p.reply(path,sourceSegment(0,200,1));
  for (const value of ['0','1048577','2.5','']) {
    p.type('traceSegmentRow',value);
    await p.click('traceSegmentGo');
    assert.equal(p.requests.length,0);
    assert.match(field('Status').textContent,/整数行号/);
  }
  p.type('traceSegmentRow','50000');
  inputEvent(p,field('Row'),'keydown',{key:'Enter',isComposing:true});
  assert.equal(p.requests.length,0);
  inputEvent(p,field('Row'),'keydown',{key:'Enter'});
  assert.equal(query().offset,'49999');
  await p.reply(path,sourceSegment(49999,null,1));
  assert.match(field('View').innerHTML,/1!A50000/);
  assert.equal(p.grid(),grid);
  assert.equal(p.evaluate('resultPager.active()'),true);
  await p.click('traceSegmentClose');
  assert.equal(field('View').innerHTML,'');
  assert.equal(field('Toggle').getAttribute('aria-expanded'),'false');
});

test('Excel source segments isolate full results, file switches, failed cursors, closed previews and new runs', async () => {
  const p = await serverPreview(['one','skip','two'],{simple:true});
  p.evaluate('window').AbortController = AbortController;
  const sample = {...pagedRows(0,{full:true,total:1}),source_document:{segmented:true}};
  const field = key => p.field('traceSegment'+key);
  await p.reply('/task/one/result',sample);
  await p.reply('/task/skip/result',pagedRows(0,{full:true,total:1}));
  await p.reply('/task/two/result',sample);
  assert.match(field('File').innerHTML,/one.*two/);
  assert.doesNotMatch(field('File').innerHTML,/skip/);
  await p.click('traceSegmentToggle');
  const first = p.requests.shift();
  assert.equal(first.path,'/task/one/source/segment');
  p.select('traceSegmentFile','1');
  assert.ok(first.options.signal.aborted);
  const path = '/task/two/source/segment';
  await p.reply(path,sourceSegment(0,100));
  first.resolve({...sourceSegment(0,null),html:'stale'});
  await tick();
  assert.match(field('View').innerHTML,/0!A1/);
  await p.click('traceSegmentNext');
  await p.reply(path,sourceSegment(100,100));
  assert.match(field('Status').textContent,/Incomplete source segment/);
  assert.match(field('View').innerHTML,/0!A1/);
  await p.click('traceSegmentNext');
  await p.click('traceSegmentClose');
  await p.reply(path,sourceSegment(100,null));
  assert.equal(field('View').innerHTML,'');
  await p.click('traceSegmentToggle');
  await p.reply(path,new Error('bad input'));
  assert.match(field('Status').textContent,/Could not load source segment/);
  await p.click('traceSegmentGo');
  p.evaluate('resetRunResults(currentMode())');
  await p.reply(path,sourceSegment(0,100));
  assert.equal(field('View').innerHTML,'');
  assert.ok(field('Panel').classes.has('hidden'));
});
