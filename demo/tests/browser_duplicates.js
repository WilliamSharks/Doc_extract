// Installed inside browser_flow.js for the two-file duplicate review scenario.
async function duplicatesFlow(bytes) {
  const stage = "smoke.duplicates.batch";
  const restored = sessionStorage.getItem(stage);
  const summary = () => $("#duplicateGroupSummary").textContent;
  const status = () => $("#duplicateGroupStatus").textContent;
  const decision = (member, value) =>
    '#duplicateGroupGrid [data-member="' + member + '"][data-decision="' + value + '"]';
  const marked = (member, value) =>
    $(decision(member, value))?.getAttribute("aria-pressed") === "true" && $(decision(member, value)).disabled;
  const completed = "0 pending · 1 kept · 1 ignored";

  if (!restored) {
    const second = Uint8Array.from(atob("__SECOND__"), ch => ch.charCodeAt(0));
    const files = new DataTransfer();
    for (const [data, name] of [[bytes, "first.xlsx"], [second, "second.xlsx"]]) {
      files.items.add(new File([data], name, {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
    }
    const input = $("#sourceInputPro");
    input.files = files.files;
    input.dispatchEvent(new Event("change", {bubbles:true}));
    click("#startBtn");
    await waitForParse("duplicates-parse");
  } else {
    check(performance.getEntriesByType("navigation")[0]?.type === "reload", "duplicates-reload");
  }

  await until("duplicates-batch", () => visible($("#duplicateGroupToggle")) &&
    visible($("#resultPageGrid")) && $("#resultPageRange").textContent === "Rows 1–10 / 305 · 31 pages");
  const batch = JSON.parse(sessionStorage.getItem("a23.batch.resume.v1"));
  check(batch?.serverBatchId && batch.jobs.length === 2 &&
    (!restored || restored === batch.serverBatchId), "duplicates-batch-id");
  click("#duplicateGroupToggle");
  if (!restored) {
    await until("duplicates-full-row", () => visible($("#duplicateGroupSummary")) && !$("#duplicateGroupMode").disabled);
    check($("#duplicateGroupMode").value === "row" && summary().includes("0 groups · 0 rows") &&
      $("#duplicateGroupCsv").disabled && $("#duplicateGroupJson").disabled, "duplicates-no-full-match");
    select("#duplicateGroupMode", "fields");
    check($("#duplicateGroupApply").disabled, "duplicates-empty-fields");
    for (const name of ["ID", "@Amount"]) {
      const option = [...$("#duplicateGroupChoice").options].find(item => item.text === name);
      check(option, "duplicates-shared-field");
      select("#duplicateGroupChoice", option.value);
      click("#duplicateGroupAdd");
    }
    click("#duplicateGroupApply");
  }

  // The matching row is outside the first preview page. Neither ID nor amount alone is unique.
  const group = '#duplicateGroupList [data-group="0"]';
  await until("duplicates-group", () => visible($(group)) && !$("#duplicateGroupCsv").disabled);
  const tags = [...document.querySelectorAll("#duplicateGroupTags button")].map(button => button.textContent);
  check($("#duplicateGroupMode").value === "fields" && tags.join("|") === "Remove ID ×|Remove @Amount ×",
    "duplicates-field-selection");
  check(summary() === "2 files checked · 0 skipped · 1 group · 2 rows · " +
    (restored ? completed : "2 pending · 0 kept · 0 ignored"), "duplicates-summary");
  click(group);
  await until("duplicates-members", () => visible($(decision(1, "ignore"))) && !$("#duplicateGroupGrid").inert);
  const rows = [...document.querySelectorAll("#duplicateGroupGrid [role=row]")].slice(1);
  check(rows.length === 2 && rows.every((row, i) => {
    const cells = [...row.querySelectorAll("[role=cell]")].map(cell => cell.textContent);
    const compared = i ? row.querySelector("[data-different]")?.lastChild?.textContent === "right-note" :
      cells.includes("left-note");
    return row.querySelector("[role=rowheader]").textContent.includes(
      i ? "File 2 · second.xlsx · Row 61" : "File 1 · first.xlsx · Row 61") &&
      cells.includes("=1+2") && cells.includes("60") && compared;
  }) && rows[1].querySelectorAll("[data-different]").length === 1, "duplicates-comparison");

  if (!restored) {
    check(marked(0, "pending") && marked(1, "pending"), "duplicates-pending");
    for (const [member, value] of [[0, "keep"], [1, "ignore"]]) {
      click(decision(member, value));
      await until("duplicates-" + value, () => marked(member, value) && status() === "Review marker saved.");
    }
    check(summary().endsWith(completed) && !root.dataset.failure, "duplicates-saved");
    sessionStorage.setItem(stage, batch.serverBatchId);
    location.reload();
    return;
  }

  check(marked(0, "keep") && marked(1, "ignore"), "duplicates-restored");
  for (const [selector, format] of [["#duplicateGroupCsv", "csv"], ["#duplicateGroupJson", "json"]]) {
    click(selector);
    await until("duplicates-report-" + format, () =>
      !$(selector).disabled && status() === "Download started for all duplicate groups.");
    await waitDownload(format);
  }
  check(!root.dataset.failure, "duplicates-reports");
  root.dataset.smoke = "ready";
}
