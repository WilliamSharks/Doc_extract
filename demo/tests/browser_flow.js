// Installed in the isolated copy before the application registers any listeners.
(() => {
  const root = document.documentElement;
  const key = "smoke.reload";
  const $ = selector => document.querySelector(selector);
  const visible = node => node && node.getClientRects().length && getComputedStyle(node).visibility === "visible";
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  function fail(reason) {
    if (!root.dataset.failure) root.dataset.failure = reason;
    root.dataset.smoke = "failed";
    sessionStorage.setItem(key, "failed");
  }
  addEventListener("error", () => fail("pageerror"), true);
  addEventListener("unhandledrejection", () => fail("rejection"));
  addEventListener("securitypolicyviolation", () => fail("policy"));
  for (const method of ["error", "warn", "log", "info", "debug"]) {
    const original = console[method];
    console[method] = (...args) => { fail(method); original.apply(console, args); };
  }
  window.alert = () => fail("alert");
  window.confirm = () => { fail("confirm"); return false; };

  function check(ok, reason) {
    if (!ok || root.dataset.failure) throw new Error(reason);
  }
  async function until(label, predicate) {
    root.dataset.step = label;
    const start = performance.now();
    while (!predicate()) {
      check(performance.now() - start < 9000, label);
      await sleep(50);
    }
  }
  function accessible(node, label, scroll = true) {
    if (scroll) node.scrollIntoView({block:"center", inline:"nearest", behavior:"instant"});
    const rect = node.getBoundingClientRect();
    check(visible(node) && !node.disabled && rect.left >= 0 && rect.right <= innerWidth &&
      rect.top >= 0 && rect.bottom <= innerHeight && [0.2, 0.5, 0.8].every(fraction =>
        node.contains(document.elementFromPoint(rect.left + rect.width * fraction, rect.top + rect.height / 2))),
      "obscured-" + label);
  }
  async function press(chord, label, composing = false) {
    const shifted = chord.startsWith("Shift+"), key = shifted ? chord.slice(6) : chord;
    let down = false, up = false, released = !shifted;
    const observe = event => {
      if (!event.isTrusted) return;
      if (event.key === key && event.shiftKey === shifted && event.isComposing === composing) {
        if (event.type === "keydown") down = true;
        if (event.type === "keyup" && down) up = true;
      }
      if (event.key === "Shift" && event.type === "keyup" && !event.shiftKey && up) released = true;
    };
    addEventListener("keydown", observe, true);
    addEventListener("keyup", observe, true);
    try {
      root.dataset.press = chord;
      await until("key-" + label, () => up && released);
    } finally {
      removeEventListener("keydown", observe, true);
      removeEventListener("keyup", observe, true);
    }
  }
  const focused = node => visible(node) && node === document.activeElement;
  async function compose(node, label) {
    const value = () => node.isContentEditable ? node.textContent : node.value;
    accessible(node, label);
    node.focus();
    if (node.isContentEditable) getSelection().selectAllChildren(node);
    else node.select();
    check(focused(node), label + "-focus");
    const dirty = () => $("#revisionStatus").classList.contains("dirty");
    const wasDirty = dirty();
    let started = false, preedit = false, committed = false, ended = null;
    const observe = event => {
      // Edge can mark compositionend untrusted after Input.insertText. Require
      // trusted start, preedit and commit input events, plus the final value.
      if (event.type === "compositionend") ended = event.data;
      if (!event.isTrusted) return;
      if (event.type === "compositionstart") started = true;
      if (event.type === "input" && event.isComposing && event.data === "zhong") preedit = true;
      if (event.type === "input" && event.data === "中文") committed = true;
    };
    const events = ["compositionstart", "input", "compositionend"];
    for (const type of events) node.addEventListener(type, observe);
    try {
      root.dataset.ime = "begin";
      await until(label + "-composition", () => started && preedit);
      for (const key of ["Enter", "Tab", "Escape"]) {
        await press(key, label + "-composing-" + key, true);
        check(focused(node) && value() === "zhong" && !committed && ended === null, label + "-held-" + key);
        check(dirty() === wasDirty && !node.hasAttribute("data-edited"), label + "-no-preedit-save");
      }
      root.dataset.ime = "commit";
      await until(label + "-commit", () => committed && ended === "中文");
      check(focused(node) && value() === "中文", label + "-value");
    } finally {
      for (const type of events) node.removeEventListener(type, observe);
    }
  }
  async function waitForParse(label) {
    // Hold virtual time while the real worker runs. The application still
    // submits and polls the task itself, and must render the expected result.
    root.dataset.step = label;
    check((await fetch("/_smoke/parsed", {cache:"no-store"})).ok, label);
  }
  function click(selector) {
    const node = $(selector);
    check(visible(node) && !node.disabled, "click-" + node?.id);
    node.scrollIntoView({block:"center", behavior:"instant"});
    const rect = node.getBoundingClientRect();
    check(node.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2)), "covered-" + node.id);
    node.focus();
    node.click();
  }
  function select(selector, value) {
    const node = $(selector);
    check(visible(node) && !node.disabled, "select");
    node.focus();
    node.value = value;
    check(node.value === value, "option");
    node.dispatchEvent(new Event("input", {bubbles:true}));
    node.dispatchEvent(new Event("change", {bubbles:true}));
  }
  function language(value, title, start) {
    select("#languageSelect", value);
    check(root.lang === (value === "zh" ? "zh-CN" : "en") && document.title === title &&
      $("#startBtn").textContent.trim() === start && $("#llmGatewayLanguageSelect").value === value, "language");
  }
  function firstRow() {
    return [...document.querySelectorAll("#resultPageGrid [role=row]:nth-child(2) [role=cell]")].map(e => e.textContent);
  }
  async function firstPage(version) {
    await until("preview-" + version, () => visible($("#resultPageGrid")) && firstRow()[0] === "R000");
    check($("#resultPageVersion").textContent === "Saved version " + version &&
      $("#resultPageRange").textContent === "Rows 1–10 / 305 · 31 pages" &&
      $("#resultPageGrid").querySelectorAll("[role=row]").length === 11, "page-info");
  }
  async function secondPage(value) {
    click("#resultPageNext");
    await until("page-two", () => firstRow()[0] === "R010" && !$("#resultPagePrev").disabled);
    check(firstRow()[1] === value && $("#resultPageJump").value === "2", "second-row");
  }
  const bytes = Uint8Array.from(atob("__FIXTURE__"), ch => ch.charCodeAt(0));
  async function upload() {
    language("zh", "文档智能提取", "开始提取");
    const files = new DataTransfer();
    files.items.add(new File([bytes], "核对表 #1.xlsx", {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
    const input = $("#sourceInputPro");
    input.files = files.files;
    input.dispatchEvent(new Event("change", {bubbles:true}));
    click("#sourceFileListPro [data-load-sheets]");
    const selector = "#sourceFileListPro [data-source-sheet]";
    await until("sheets", () => visible($(selector)));
    check($(selector).value === "" && $(selector).options[1].text === "Ledger (极隐藏)", "hidden-zh");
    select(selector, "0");
    language("en", "Smart Document Extraction", "Start extraction");
    check($(selector).value === "0" && $(selector).selectedOptions[0].text === "Ledger (very hidden)", "hidden-en");
    click("#startBtn");
    await waitForParse("upload-parse");
    await firstPage(0);
  }
  function editCell(coord, value) {
    const cell = document.querySelector('[data-page-cell="' + coord + '"]');
    check(visible(cell) && cell.isContentEditable, "editable");
    cell.focus();
    getSelection().selectAllChildren(cell);
    check(document.execCommand("insertText", false, value) && document.activeElement === cell &&
      cell.textContent === value && cell.dataset.edited === "1", "input-focus");
  }

  const downloads = new Set();
  document.addEventListener("click", event => {
    const link = event.target.closest?.("a[download]");
    if (link?.href.startsWith("blob:" + location.origin + "/")) {
      downloads.add(link.download.split(".").pop().toLowerCase());
    }
  }, true);
  async function waitDownload(extension) {
    await until("download-" + extension, () => downloads.has(extension));
    // Hold virtual time until Chromium has committed the file on disk.
    check((await fetch("/_smoke/download/" + extension, {cache:"no-store"})).ok, "download-" + extension);
    await sleep(100);
    check(!root.dataset.failure, "download");
  }

  function revisionTaskId() {
    const record = JSON.parse(sessionStorage.getItem("a23.batch.resume.v1"));
    check(record?.single && record.jobs.length === 1 && record.jobs[0].task_id, "single-task");
    return record.jobs[0].task_id;
  }
  function localDrafts() {
    return Object.keys(localStorage).filter(k => k.startsWith("a23.revision.draft.v1:"))
      .map(k => JSON.parse(localStorage.getItem(k)).item);
  }

  async function openAuditEditor() {
    const files = new DataTransfer();
    files.items.add(new File([bytes], "receipts.xlsx",
      {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
    const input = $("#sourceInputPro");
    input.files = files.files;
    input.dispatchEvent(new Event("change", {bubbles:true}));
    click("#sourceFileListPro [data-load-sheets]");
    const sheet = "#sourceFileListPro [data-source-sheet]";
    await until("audit-sheet", () => visible($(sheet)));
    select(sheet, "0");
    click("#startBtn");
    await waitForParse("audit-parse");
    await until("audit-preview", () => visible($("#qualityOpen")));
    click("#qualityOpen");
    await until("audit-rules", () => visible($("#qualityAudit")));
  }
  function clickConfirmed(selector, expected) {
    const original = window.confirm;
    const prompts = [];
    try {
      window.confirm = message => {
        prompts.push(message);
        return message.includes(expected);
      };
      click(selector);
    } finally {
      window.confirm = original;
    }
    check(prompts.length === 1 && prompts[0].includes(expected), "consent-" + $(selector).id);
  }
  function openAudit() {
    clickConfirmed("#qualityAudit", "Nothing is saved");
  }

  /*__SCENARIO__*/
  async function run() {
    if ("__CASE__".startsWith("pdf-layout-")) return pdfLayoutFlow(bytes);
    if ("__CASE__" === "pdf-offline") return pdfToolsFlow(bytes, true);
    if ("__CASE__" === "pdf-setup") return pdfToolsFlow(bytes, false, true);
    await until("session", () => $("#a23AccessToken:disabled") && $("#llmGatewayStatus.ok") &&
      visible($("#languageSelect")) && !document.body.classList.contains("llm-gateway-active"));
    check(sessionStorage.getItem(key) !== "failed", "previous-page");
    switch ("__CASE__") {
      case "pdf-tools": return pdfToolsFlow(bytes);
      case "dpi": return dpiFlow();
      case "ime": return imeFlow();
      case "keyboard": return keyboardFlow();
      case "usability": return usabilityFlow(bytes);
      case "quality": return qualityFlow();
      case "duplicates": return duplicatesFlow(bytes);
      case "finance": return financeFlow(bytes);
      case "finance-pages": return financePagesFlow(bytes);
      case "finance-audit": return financeAuditFlow();
      case "finance-reversal": return financeReversalFlow();
      case "finance-editor": return financeEditorFlow();
      case "finance-conflict": return financeEditorFlow(true);
      case "finance-targeted":
      case "finance-exact":
      case "finance-split": return financeTargetedFlow();
      case "template": return templateFlow(bytes);
      case "draft": return draftFlow();
      case "conflict": return conflictFlow();
      case "batch":
        await batchFlow(bytes);
        check(!root.dataset.failure, "batch");
        root.dataset.smoke = "ready";
        return;
    }
    if (sessionStorage.getItem(key)) {
      check(sessionStorage.getItem(key) === "1" && performance.getEntriesByType("navigation")[0].type === "reload", "reload");
      await firstPage(1);
      await secondPage("=1+2");
      click("#resultPageExport");
      await waitDownload("xlsx");
      root.dataset.smoke = "ready";
      return;
    }
    await upload();
    await secondPage("10");
    click("#resultPageEdit");
    editCell("10:Amount", "=1+2");
    click("#resultPagePrev");
    await firstPage(0);
    await secondPage("=1+2");
    click("#resultPageSave");
    await until("save", () => $("#resultPageVersion").textContent === "Saved version 1" && $("#resultPageSave").disabled);
    check(sessionStorage.getItem("a23.batch.resume.v1") && !root.dataset.failure, "resume-record");
    sessionStorage.setItem(key, "1");
    location.reload();
  }
  addEventListener("load", () => run().catch(error => fail(error.message)));
})();
