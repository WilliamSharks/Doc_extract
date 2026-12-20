// Use the built-in amount rule. The fixture has invalid amounts on rows 10, 240 and 305.
async function qualityFlow() {
  const stage = "smoke.quality.saved";
  const saved = sessionStorage.getItem(stage);
  const cell = '[data-page-cell="239:Amount"]';
  const counts = $("#pageReviewCounts");
  const findings = $("#pageReviewRows");
  const code = "#pageReviewCode";
  async function results(matching, pending, confirmed) {
    await until("quality-" + matching, () => !$(code).disabled &&
      counts.textContent === `File totals · ${pending} pending · ${confirmed} confirmed · ${matching} matching`);
    check(findings.children.length === matching, "quality-size");
  }
  async function locate(index, value) {
    click(`#pageReviewRows [data-finding="${index}"][data-action="locate"]`);
    // A manual confirmation addresses the entire row. An amount issue targets its own column.
    const target = saved ? '[data-page-cell="239:ID"]' : cell;
    await until(saved ? "quality-relocate" : "quality-locate", () => $(target) && document.activeElement === $(target));
    check($("#resultPageJump").value === "24" && $(cell).textContent === value &&
      $(cell).closest('[data-located="1"]'), "quality-value");
  }

  if (saved) {
    check(performance.getEntriesByType("navigation")[0].type === "reload", "quality-reload");
    await firstPage(1);
  } else {
    await upload();
  }
  // The physical worksheet has two header rows. The original cell must survive
  // the edited result and reload, without moving the extraction's page cursor.
  click("#traceSegmentToggle");
  const source = $("#traceSegmentView");
  await until("source-first", () => visible(source) && !$("#traceSegmentNext").disabled &&
    source.querySelector('[data-source-cell="Ledger!A3"]')?.textContent === "R000");
  check($("#traceSegmentSheet").options.length === 1 && !source.textContent.includes("PrivateRow"), "source-scope");
  click("#traceSegmentNext");
  await until("source-tail", () => !$("#traceSegmentPrev").disabled &&
    source.querySelector('[data-source-cell="Ledger!A307"]')?.textContent === "R304");
  check($("#traceSegmentNext").disabled && $("#traceSegmentRow").value === "201" &&
    source.querySelector('[data-source-cell="Ledger!B242"]')?.textContent === "invalid", "source-original");
  click("#traceSegmentClose");
  check(!visible(source) && document.activeElement === $("#traceSegmentToggle") &&
    $("#resultPageJump").value === "1", "source-close");
  click("#resultPageReview");
  const pending = saved ? 2 : 3, confirmed = saved ? 1 : 0;
  await results(pending, pending, confirmed);
  check($("#pageReviewOnly").checked, "quality-pending");
  select(code, "date");
  await results(0, pending, confirmed);
  select(code, "amount");
  await results(pending, pending, confirmed);
  check(findings.textContent.includes("Row 305") && findings.textContent.includes("Check the amount") &&
    findings.textContent.includes("Row 240") === !saved, "amount-filter");

  if (saved) {
    click("#pageReviewOnly");
    await results(2, 2, 1);
    select(code, "manual");
    await results(1, 2, 1);
    check(findings.querySelector('[data-reviewed="1"] strong')?.textContent === "Row 240 · Confirmed" &&
      findings.textContent.includes("Reopen"), "quality-confirmed");
    await locate(0, "240.75");
    check($("#resultPageSave").disabled && !$(cell).dataset.edited, "quality-persisted");
    root.dataset.smoke = "ready";
    return;
  }
  await locate(1, "invalid");
  editCell("239:Amount", "240.75");
  check(!findings.children.length && $("#pageReviewStatus").textContent.includes("Recheck"), "quality-invalidated");
  click("#pageReviewRefresh");
  await results(2, 3, 0);
  check(!findings.textContent.includes("Row 240"), "quality-corrected");
  select(code, "manual");
  await results(1, 3, 0);
  check(findings.textContent.includes("Row 240") && findings.textContent.includes("No rule violations"), "quality-manual");
  click('#pageReviewRows [data-action="toggle"]');
  await results(0, 2, 1);
  click("#resultPageSave");
  await until("quality-save", () => $("#resultPageVersion").textContent === "Saved version 1" &&
    $("#resultPageSave").disabled && !$(code).disabled);
  sessionStorage.setItem(stage, "1");
  location.reload();
}
