// CDP drives Chromium's composition engine and real keys without a system IME.
async function imeFlow() {
  const focused = node => visible(node) && node === document.activeElement;
  const value = node => node.isContentEditable ? node.textContent : node.value;
  async function compose(node, label) {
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
        check(focused(node) && value(node) === "zhong" && !committed && ended === null, label + "-held-" + key);
        check(dirty() === wasDirty && !node.hasAttribute("data-edited"), label + "-no-preedit-save");
      }
      root.dataset.ime = "commit";
      await until(label + "-commit", () => committed && ended === "中文");
      check(focused(node) && value(node) === "中文", label + "-value");
    } finally {
      for (const type of events) node.removeEventListener(type, observe);
    }
  }
  function panel(node, role, opener, modal = false) {
    const title = document.getElementById(node.getAttribute("aria-labelledby"));
    check(visible(node) && node.getAttribute("role") === role &&
      (node.getAttribute("aria-modal") === "true") === modal &&
      (title?.textContent.trim() || node.getAttribute("aria-label")?.trim()), "aria-" + node.id);
    if (opener) check(opener.getAttribute("aria-controls") === node.id &&
      opener.getAttribute("aria-expanded") === "true" &&
      (role !== "dialog" || opener.getAttribute("aria-haspopup") === "dialog"), "opener-" + opener.id);
  }
  function closed(dialog, opener) {
    check(!visible(dialog) && focused(opener) && opener.getAttribute("aria-expanded") === "false",
      "return-" + opener.id);
  }
  for (const id of ["llmGatewayStatus", "docEditorStatus", "resultPageStatus"]) {
    const status = document.getElementById(id);
    check(status.getAttribute("role") === "status" && status.getAttribute("aria-live") === "polite", "live-" + id);
  }
  await upload();
  check($("#resultPageGrid").getAttribute("aria-describedby") === "resultPageChanges" &&
    $("#docEditor").getAttribute("aria-describedby") === "docEditorStatus", "editor-descriptions");
  async function edit(id, next, amount, label, initial) {
    await compose(id, label);
    await press("Enter", label + "-down");
    check(focused(next) && id.textContent === "中文", label + "-moved");
    await press("Tab", label + "-tab");
    check(focused(amount) && amount.textContent === initial, label + "-amount");
    getSelection().selectAllChildren(amount);
    check(document.execCommand("insertText", false, "777") && amount.textContent === "777", label + "-edit");
    await press("Escape", label + "-reset");
    check(focused(amount) && amount.textContent === initial && id.textContent === "中文", label + "-restore");
  }
  panel($("#resultPageGrid"), "table");
  click("#resultPageEdit");
  const cell = key => $('[data-page-cell="' + key + '"]');
  await edit(cell("0:ID"), cell("1:ID"), cell("1:Amount"), "paged", "1");
  click("#resultPageSave");
  await until("ime-page-save", () => $("#resultPageVersion").textContent === "Saved version 1");
  click("#resultPageFull");
  const row = index => $('#docEditor tbody tr[data-qorigin="' + index + '"]');
  await until("ime-segments", () => visible($("#qualityTablePager")) && visible(row(2)));
  await edit(row(2).cells[0], row(3).cells[0], row(3).cells[1], "segment", "3");
  click("#qualityTableExpand");
  check(visible(row(304)), "ime-full");
  await edit(row(4).cells[0], row(5).cells[0], row(5).cells[1], "expanded", "5");
  click("#revisionSave");
  await until("ime-save", () => $("#revisionStatus").textContent === "Revisions and reviews saved." &&
    $("#revisionHistory").textContent.startsWith("Version 2\n"));

  const center = $("#taskCenterPanel"), tasks = $("#taskCenterToggle");
  click("#taskCenterToggle");
  panel(center, "region", tasks);
  await until("tasks-ready", () => !$("#taskCenterFind").disabled && $("#taskCenterList").childElementCount);
  await compose($("#taskCenterSearch"), "search");
  check($("#taskCenterList").childElementCount, "search-no-submit");
  await press("Enter", "search-submit");
  await until("search-applied", () => $("#taskCenterStatus").textContent.includes("No matching tasks."));
  await press("Escape", "search-dismiss");
  closed(center, tasks);

  const gateway = $("#llmGatewayPage"), opener = $("#llmReconfigureBtn");
  const first = $("#llmGatewayLanguageSelect"), last = $("#llmGatewayCancelBtn");
  click("#llmReconfigureBtn");
  panel(gateway, "dialog", opener, true);
  check(focused(first) && gateway.getAttribute("aria-labelledby") === "llmGatewayTitle", "gateway-focus");
  await press("Shift+Tab", "gateway-end");
  check(focused(last), "gateway-wrap-last");
  await press("Tab", "gateway-start");
  check(focused(first), "gateway-wrap-first");
  const model = $("#llmGatewayModel"), original = model.value;
  await compose(model, "model");
  await press("Escape", "gateway-dismiss");
  closed(gateway, opener);
  await press("Enter", "gateway-reopen");
  check(focused(first) && model.value === original, "gateway-no-save");
  click("#llmGatewayCancelBtn");
  closed(gateway, opener);

  const drafts = $("#revisionDraftManagerPanel"), toggle = $("#revisionDraftManagerToggle");
  click("#revisionDraftManagerToggle");
  panel(drafts, "dialog", toggle);
  check(focused($("#revisionDraftManagerRefresh")), "draft-focus");
  await press("Shift+Tab", "draft-leave");
  check(focused(toggle), "nonmodal-exit");
  await press("Tab", "draft-return");
  await press("Escape", "draft-dismiss");
  closed(drafts, toggle);
  await press("Enter", "draft-reopen");
  click("#revisionDraftManagerClose");
  closed(drafts, toggle);

  check(!root.dataset.failure, "ime");
  root.dataset.smoke = "ready";
}
