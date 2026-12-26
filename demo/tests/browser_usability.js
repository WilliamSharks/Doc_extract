// Real keys arrive over the disposable browser's private debugging pipe.
async function usabilityFlow(bytes) {
  const cell = coord => $('[data-page-cell="' + coord + '"]');
  async function resize(name) {
    root.dataset.viewport = name;
    const [width, height, ratio] = {narrow:[390,844,1], desktop:[1024,768,1], forced200:[683,384,2]}[name];
    await until("resize-" + name, () => innerWidth === width && innerHeight === height &&
      devicePixelRatio === ratio && (name !== "forced200" || matchMedia("(forced-colors: active)").matches));
    await new Promise(resolve => requestAnimationFrame(resolve));
  }
  function bounds(label, ...nodes) {
    for (const node of [root, ...nodes]) {
      const box = node.getBoundingClientRect();
      check(visible(node) && box.left >= -1 && box.right <= innerWidth + 1 &&
        node.scrollWidth <= node.clientWidth + 1, "overflow-" + label + "-" + (node.id || node.tagName));
    }
  }
  function focused(coord) {
    const node = cell(coord);
    check(node?.isContentEditable && node === document.activeElement, "focus-" + coord.replace(":", "-"));
    accessible(node, "active-cell", false);
  }

  await document.fonts.ready;
  check(innerWidth === 1024 && innerHeight === 768, "viewport");
  const names = ["季度采购对账清单".repeat(4) + "ConsolidatedLedger".repeat(5) + ".xlsx",
    "DepartmentReconciliation".repeat(7) + "年度明细.xlsx"];
  const files = new DataTransfer();
  for (const name of names) files.items.add(new File([bytes], name, {
    type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
  const input = $("#sourceInputPro");
  input.files = files.files;
  input.dispatchEvent(new Event("change", {bubbles:true}));
  const list = $("#sourceFileListPro");
  const chips = [...list.querySelectorAll(".file-chip")];
  check(chips.length === 2, "long-files");
  bounds("upload", list, $("#sourceDropZonePro"), $("#startActionRow"), ...chips);
  await resize("narrow");
  const nav = $("#workspaceNav"), toggle = $("#navToggle");
  check(!visible(nav) && visible(toggle), "compact-navigation");
  click("#navToggle");
  bounds("menu", nav, ...nav.querySelectorAll("button"));
  await press("Tab", "menu-first");
  await press("Escape", "menu-dismiss");
  check(!visible(nav) && document.activeElement === toggle, "menu-focus");
  click("#navToggle");
  click('[data-panel="learningPanel"]');
  check(!visible(nav) && visible($("#learningPanel")) && !visible($("#startActionRow")), "open-learning");
  click("#simpleModeBtn");
  check(!visible($("#learningPanel")) && visible($("#simpleHome")), "simple-workspace");
  click("#proModeBtn");
  click("#navToggle");
  check(nav.querySelectorAll(".active").length === 1 &&
    nav.querySelector(".active").dataset.panel === "inputPanel", "unique-active-panel");
  click('[data-panel="inputPanel"]');
  check(input.files.length === 2 && !visible(nav), "preserve-selected-files");
  bounds("files", list, $("#sourceDropZonePro"), $("#startActionRow"), ...chips);
  for (const [i, chip] of chips.entries()) {
    const name = chip.querySelector(".file-chip-name");
    check(name.title === names[i] && name.textContent === names[i] && name.scrollWidth <= name.clientWidth + 1 &&
      name.scrollHeight <= name.clientHeight + 1, "filename");
  }
  const remove = chips[1].querySelector(".file-chip-remove");
  accessible(remove, "remove");
  remove.focus();
  await until("remove-focus", () => document.activeElement === remove && getComputedStyle(remove).opacity === "1");
  await press("Enter", "remove");
  check(input.files.length === 1 && input.files[0].name === names[0], "remove-only-second");
  click("#sourceFileListPro [data-load-sheets]");
  const source = "#sourceFileListPro [data-source-sheet]";
  await until("sheets", () => visible($(source)));
  select(source, "0");
  accessible($("#startBtn"), "start");
  await resize("desktop");
  click("#startBtn");
  await waitForParse("usability-parse");
  await firstPage(0);
  const file = $("#resultPageFile");
  check(file.selectedOptions[0]?.text === names[0], "result-filename");
  bounds("result", $("#previewPanel"), $("#resultPagePanel"), file.parentElement, $("#resultPageScroll"));
  await resize("narrow");
  bounds("mobile", $("#previewPanel"), $("#resultPagePanel"), file.parentElement);
  // Horizontal scrolling belongs to the grid, never the card or document.
  const scroll = $("#resultPageScroll");
  check(scroll.scrollWidth > scroll.clientWidth && getComputedStyle(scroll).overflowX === "auto", "table-scroll");
  scroll.scrollLeft = scroll.scrollWidth;
  const row = $("#resultPageGrid [role=row]:nth-child(2)");
  accessible(row.lastElementChild, "last-column");
  accessible(row.firstElementChild, "row-number", false);
  check(scroll.scrollLeft > 0 && row.firstElementChild.textContent === "1" && !root.scrollLeft, "grid-scroll");
  scroll.scrollLeft = 0;
  for (const id of ["Next", "Review", "Export", "Edit"]) accessible($("#resultPage" + id), id);
  await resize("desktop");
  for (const id of ["Next", "Review", "Export", "Edit"]) accessible($("#resultPage" + id), id);

  $("#resultPageEdit").focus();
  await press("Enter", "begin");
  focused("0:ID");
  await press("Tab", "amount");
  focused("0:Amount");
  editCell("0:Amount", "128.75");
  await resize("forced200");
  bounds("high-contrast", $("#previewPanel"), $("#resultPagePanel"), $("#resultPageScroll"));
  for (const id of ["Next", "Review", "Export", "Save"]) accessible($("#resultPage" + id), id);
  const edited = cell("0:Amount");
  accessible(edited, "edited-amount");
  check(getComputedStyle(edited).borderInlineStartStyle === "dashed", "high-contrast-edit");
  await press("Shift+Tab", "high-contrast-id");
  focused("0:ID");
  await press("Tab", "high-contrast-amount");
  focused("0:Amount");
  const ring = getComputedStyle(edited);
  check(edited.matches(":focus-visible") && ring.outlineStyle === "solid" &&
    parseFloat(ring.outlineWidth) >= 3 && parseFloat(ring.outlineOffset) <= -3 &&
    ring.outlineColor !== ring.backgroundColor, "high-contrast-cell-outline");
  await resize("desktop");
  await press("Enter", "next-row");
  focused("1:Amount");
  check(cell("0:Amount").textContent === "128.75", "no-newline");
  editCell("1:Amount", "999.99");
  await press("Escape", "discard");
  focused("1:Amount");
  check(cell("1:Amount").textContent === "1" && !cell("1:Amount").dataset.edited &&
    cell("0:Amount").dataset.edited === "1" && $("#resultPageChanges").textContent.startsWith("1 unsaved"),
    "discard-one-cell");
  editCell("0:Amount", "555");
  await press("Escape", "previous-edit");
  check(cell("0:Amount").textContent === "128.75" && cell("0:Amount").dataset.edited === "1", "restore-edit");
  await secondPage("10");
  click("#resultPagePrev");
  await firstPage(0);
  check(firstRow()[1] === "128.75", "edit-across-pages");
  accessible($("#resultPageSave"), "save");
  click("#resultPageSave");
  await until("usability-save", () => $("#resultPageVersion").textContent === "Saved version 1" &&
    $("#resultPageSave").disabled);
  bounds("saved", $("#previewPanel"), $("#resultPagePanel"));
  check(!root.dataset.failure, "usability");
  root.dataset.smoke = "ready";
}
