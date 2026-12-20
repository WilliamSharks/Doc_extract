// Real keys arrive over the disposable browser's private debugging pipe.
async function usabilityFlow(bytes) {
  const cell = coord => $('[data-page-cell="' + coord + '"]');
  async function resize(name) {
    root.dataset.viewport = name;
    await until("resize-" + name, () => name === "narrow" ?
      innerWidth === 390 && innerHeight === 844 : innerWidth === 1024 && innerHeight === 768);
    await new Promise(resolve => requestAnimationFrame(resolve));
  }
  function bounds(label, ...nodes) {
    for (const node of [root, ...nodes]) {
      const box = node.getBoundingClientRect();
      check(visible(node) && box.left >= -1 && box.right <= innerWidth + 1 &&
        node.scrollWidth <= node.clientWidth + 1, "overflow-" + label + "-" + (node.id || node.tagName));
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
  async function press(key, label) {
    let down = false, up = false;
    const observe = event => {
      if (event.isTrusted && event.key === key) {
        if (event.type === "keydown") down = true;
        if (event.type === "keyup" && down) up = true;
      }
    };
    addEventListener("keydown", observe, true);
    addEventListener("keyup", observe, true);
    root.dataset.press = key;
    await until("key-" + label, () => up);
    removeEventListener("keydown", observe, true);
    removeEventListener("keyup", observe, true);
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
