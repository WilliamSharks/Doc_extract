// Run the same real key sequence before and after expanding the local table.
async function keyboardFlow() {
  const row = index => $('#docEditor tbody tr[data-qorigin="' + index + '"]');
  const count = () => document.querySelectorAll("#docEditor tbody tr").length;
  function insert(cell, text, replace = true) {
    if (replace) getSelection().selectAllChildren(cell);
    check(document.execCommand("insertText", false, text) && document.activeElement === cell, "type-in-cell");
  }
  async function exercise(label, index, next, version) {
    const [id, amount] = row(index).cells;
    function focused(cell, step) {
      const name = label + "-" + step;
      check(cell === document.activeElement && cell.isContentEditable &&
        parseFloat(getComputedStyle(cell).outlineWidth) > 0, "focus-" + name);
      accessible(cell, name, false);
    }
    accessible(id, label);
    id.focus();
    focused(id, "initial");
    await press("Tab", label + "-tab");
    focused(amount, "tab");
    check(amount.textContent === "invalid", label + "-source");
    insert(amount, "777");
    check(amount.textContent === "777", label + "-amount-edit");
    const issue = () => $('#qualityIssues [data-qfocus="' + index + '"]')?.parentElement.textContent;
    await until(label + "-checked", () => issue()?.includes("No rule violations after editing"));
    await press("Escape", label + "-cancel");
    focused(amount, "cancel");
    check(amount.textContent === "invalid" && issue()?.includes("Check the amount") &&
      !$("#revisionStatus").classList.contains("dirty"), label + "-amount-restored");
    await press("Shift+Tab", label + "-reverse");
    focused(id, "reverse");

    insert(id, label);
    await press("Shift+Enter", label + "-newline");
    focused(id, "newline");
    check(id.textContent === label + "\n", label + "-line-break");
    insert(id, "entry", false);
    const expected = label + "\nentry";
    check(id.textContent === expected, label + "-multiline");
    await press("Tab", label + "-leave");
    focused(amount, "leave");
    await press("Shift+Tab", label + "-return");
    focused(id, "return");
    insert(id, "discard");
    check(id.textContent === "discard", label + "-overwrite");
    await press("Escape", label + "-restore");
    focused(id, "restore");
    check(id.textContent === expected, label + "-previous-edit");
    await press("Enter", label + "-next");
    focused(row(next).cells[0], "next");
    check(id.textContent === expected, label + "-enter-no-newline");
    click("#revisionSave");
    await until(label + "-saved", () => $("#revisionStatus").textContent === "Revisions and reviews saved." &&
      $("#revisionHistory").textContent.startsWith("Version " + version + "\n"));
  }

  await upload();
  click("#resultPageFull");
  await until("local-segments", () => visible($("#qualityTablePager")) && count() === 150);
  check($("#qualityTableRange").textContent === "Rows 1–150 / 305 · 3 pages", "segment-count");
  await exercise("segment", 9, 10, 1);
  click("#qualityTableNext");
  check(!row(9) && visible(row(150)), "segment-next");
  click("#qualityTablePrev");
  check(row(9).cells[0].textContent === "segment\nentry", "segment-redraw");

  click("#qualityTableExpand");
  check(!visible($("#qualityTablePager")) && count() === 305 && visible(row(304)), "full-table");
  click("#qualityOnly");
  check(visible(row(239)) && !visible(row(240)) && visible(row(304)), "review-filter");
  await exercise("expanded", 239, 304, 2);
  click("#qualityOnly");
  check(visible(row(240)) && row(9).cells[0].textContent === "segment\nentry" &&
    row(239).cells[0].textContent === "expanded\nentry", "edits-preserved");
  root.dataset.smoke = "ready";
}
