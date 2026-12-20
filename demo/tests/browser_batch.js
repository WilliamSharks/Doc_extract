// Injected into browser_flow.js only for the isolated two-file scenario.
async function batchFlow(bytes) {
  const files = new DataTransfer();
  for (const name of ["first.xlsx", "second.xlsx"]) {
    files.items.add(new File([bytes], name, {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
  }
  const input = $("#sourceInputPro");
  input.files = files.files;
  input.dispatchEvent(new Event("change", {bubbles:true}));
  check(document.querySelectorAll("#sourceFileListPro [data-load-sheets]").length === 2, "batch-files");

  const summary = () => $("#batchSummary").textContent;
  const lines = () => $("#batchFailures").textContent;
  const record = () => JSON.parse(sessionStorage.getItem("a23.batch.resume.v1"));
  function secondOnly(status, text) {
    select("#batchStatusFilter", status);
    check($("#batchMatchCount").textContent === "Showing 1 of 2 files" &&
      lines().startsWith("second.xlsx — " + text) && !lines().includes("first.xlsx"), "filter-" + status);
  }

  // Accept only the prompt produced synchronously by this particular click.
  function approve(selector, expected) {
    const previous = window.confirm;
    let prompts = 0;
    try {
      window.confirm = message => {
        check(++prompts === 1 && message === expected, "batch-confirm-scope");
        return true;
      };
      click(selector);
      check(prompts === 1, "batch-confirm");
    } finally {
      window.confirm = previous;
    }
  }

  click("#startBtn");
  await until("batch-queue", () => visible($("#cancelQueuedBtn")) && !$("#cancelQueuedBtn").disabled &&
    summary().includes("1 queued, 1 processing") && lines().includes("first.xlsx — Processing"));
  const start = record();
  check(start?.serverBatchId && start.jobs.length === 2 && start.jobs[0].name === "first.xlsx" &&
    start.jobs[1].name === "second.xlsx" && $("#batchProgress").value === 0, "batch-start");
  secondOnly("queued", "Queued");
  approve("#cancelQueuedBtn", "Cancel only the 1 queued task? Tasks that have started will continue.");
  // The first reader is deliberately held until the queued file is cancelled.
  await waitForParse("batch-parse");

  await until("batch-cancelled", () => summary().includes("1 succeeded · 0 failed · 1 cancelled · 0 pending") &&
    visible($("#retryFailedBtn")) && !$("#retryFailedBtn").disabled);
  secondOnly("cancelled", "Cancelled");
  check(!visible($("#cancelQueuedBtn")) && $("#retryFailedBtn").textContent === "Retry all available (1)" &&
    visible($("#exportSuccessfulBtn")) && !$("#exportSuccessfulBtn").disabled, "batch-cancel-actions");
  click("#retryFailedBtn");
  await waitForParse("batch-first-retry-parse");

  await until("batch-partial", () => summary().includes("1 succeeded · 1 failed · 0 pending") &&
    visible($("#retryFailedBtn")) && !$("#retryFailedBtn").disabled);
  secondOnly("error", "Failed");
  check(lines().includes("File format") && $("#retryFilteredBtn").textContent === "Retry matches only (1)" &&
    $("#exportSuccessfulBtn").textContent === "Export only 1 successful file", "batch-failure-actions");
  const partial = record();
  const batch = start.serverBatchId;
  const unchanged = current => current.serverBatchId === batch && current.jobs.length === 2 &&
    current.jobs[0].task_id === start.jobs[0].task_id;
  check(unchanged(partial) && partial.jobs[1].task_id !== start.jobs[1].task_id, "batch-first-retry");
  approve("#retryFilteredBtn", ["Retry matches only (1)", batch, "second.xlsx (" + partial.jobs[1].task_id + ")",
    "Other files will stay unchanged. Continue?"].join("\n"));
  await waitForParse("batch-filtered-retry-parse");

  await until("batch-done", () => summary().includes("2 succeeded · 0 failed · 0 pending") && !$("#startBtn").disabled);
  const done = record();
  check(unchanged(done) && new Set([start, partial, done].map(r => r.jobs[1].task_id)).size === 3 &&
    $("#batchProgress").value === 2 && !visible($("#batchActions")) &&
    /^first\.xlsx — Succeeded[^\n]*\nsecond\.xlsx — Succeeded/.test(lines()), "batch-final-order");
}
