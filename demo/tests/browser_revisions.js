// Inserted inside browser_flow.js in the temporary page only.
function revisionTaskId() {
  const record = JSON.parse(sessionStorage.getItem("a23.batch.resume.v1"));
  check(record?.single && record.jobs.length === 1 && record.jobs[0].task_id, "single-task");
  return record.jobs[0].task_id;
}

function localDrafts() {
  return Object.keys(localStorage).filter(k => k.startsWith("a23.revision.draft.v1:"))
    .map(k => JSON.parse(localStorage.getItem(k)).item);
}

async function draftFlow() {
  const stage = "smoke.draft.stage";
  const action = sessionStorage.getItem(stage);
  function draftIntact() {
    const drafts = localDrafts();
    if (drafts.length !== 1) return false;
    const item = drafts[0];
    return item.task_id === revisionTaskId() && item.version === 0 && item.changes.length === 2 &&
      [0, 10].every(row => item.changes.some(c =>
        c.row === row && c.field === "Amount" && c.value === "draft-" + row));
  }
  if (!action) {
    await upload();
    check(localDrafts().length === 0 && !visible($("#resultPageDraft")), "initial-drafts");
    click("#resultPageEdit");
    editCell("0:Amount", "draft-0");
    await secondPage("10");
    editCell("10:Amount", "draft-10");
    await until("draft-written", draftIntact);
    sessionStorage.setItem(stage, "restore");
    location.reload();
    return;
  }

  check(performance.getEntriesByType("navigation")[0]?.type === "reload", "draft-reload");
  await firstPage(0);
  check(firstRow()[1] === "0" && draftIntact() && visible($("#resultPageDraft")), "draft-offered");
  click("#resultPageEdit");
  check(visible($("#revisionDraftBox")) && $("#revisionDraftPick").options.length === 1 &&
    $("#revisionDraftPick").selectedOptions[0].text.includes(" · v0") &&
    $("#resultPageSave").disabled, "draft-selection");
  if (action === "restore") {
    click("#revisionDraftRestore");
    await until("draft-restored", () => !visible($("#revisionDraftBox")) &&
      !$("#resultPageSave").disabled && firstRow()[1] === "draft-0");
    await secondPage("draft-10");
    check(draftIntact() && $("#resultPageVersion").textContent === "Saved version 0", "draft-unsaved");
    sessionStorage.setItem(stage, "discard");
    location.reload();
    return;
  }

  check(action === "discard", "draft-stage");
  // Only accept the expected destructive action and only on the second try.
  const original = window.confirm;
  let prompts = 0;
  try {
    window.confirm = message => {
      check(message === "Discard the selected local draft? This cannot be undone.", "draft-confirm");
      return ++prompts === 2;
    };
    click("#revisionDraftDiscard");
    check(prompts === 1 && visible($("#revisionDraftBox")) && draftIntact(), "cancel-discard");
    click("#revisionDraftDiscard");
  } finally {
    window.confirm = original;
  }
  check(prompts === 2 && !visible($("#revisionDraftBox")) && localDrafts().length === 0 &&
    firstRow()[1] === "0" && $("#resultPageSave").disabled, "discarded");
  await secondPage("10");
  check(!root.dataset.failure && $("#resultPageVersion").textContent === "Saved version 0", "draft-original");
  root.dataset.smoke = "ready";
}

async function conflictFlow() {
  await upload();
  await secondPage("10");
  click("#resultPageEdit");
  for (const row of [10, 11, 13]) editCell(row + ":Amount", "local-" + row);

  // Use the ordinary authenticated route as a second writer. The UI keeps v0.
  const task_id = revisionTaskId();
  const changes = [10, 11, 12].map(row => ({row, field:"Amount", value:"server-" + row}));
  const response = await window.fetch("/results/revisions", {
    method:"POST", headers:{"Content-Type":"application/json", "X-A23-Preview":"1"},
    body:JSON.stringify({items:[{task_id, version:0, changes}]})
  });
  check(response.status === 200, "other-writer");
  const {items} = await response.json();
  check(items.length === 1 && items[0].task_id === task_id && items[0].revision.version === 1 &&
    $("#resultPageVersion").textContent === "Saved version 0", "other-version");
  click("#resultPageSave");
  await until("merge-open", () => visible($("#revisionMergePanel")));
  const selector = (index, side) =>
    '#revisionMergeCells [data-cell-index="' + index + '"][data-choice="' + side + '"]';
  const pairs = document.querySelectorAll("#revisionMergeCells .merge-cell");
  check(pairs.length === 2 && $("#revisionMergeApply").disabled &&
    localDrafts()[0]?.changes.length === 3, "conflict-count");
  for (const [i, row] of [10, 11].entries()) {
    check(pairs[i].querySelector("strong").textContent.endsWith("v1 · #" + (row + 1) + " · Amount") &&
      $(selector(i, "local")).textContent.endsWith('"local-' + row + '"') &&
      $(selector(i, "server")).textContent.endsWith('"server-' + row + '"'), "conflict-pair-" + i);
  }
  click(selector(0, "local"));
  check($("#revisionMergeApply").disabled, "undecided-conflict");
  click(selector(1, "server"));
  check($(selector(0, "local")).getAttribute("aria-pressed") === "true" &&
    $(selector(1, "server")).getAttribute("aria-pressed") === "true", "choices");
  click("#revisionMergeApply");
  await until("merge-complete", () => !visible($("#revisionMergePanel")) &&
    $("#resultPageVersion").textContent === "Saved version 2" && $("#resultPageSave").disabled);
  const merged = () => ["local-10", "server-11", "server-12", "local-13"].every((value, i) =>
    $('[data-page-cell="' + (10 + i) + ':Amount"]')?.textContent === value);
  check(merged() && localDrafts().length === 0 && !$("#resultPageGrid [data-edited]"), "merged-values");
  // Leave and fetch the window again so in-memory edits alone cannot pass.
  click("#resultPagePrev");
  await firstPage(2);
  await secondPage("local-10");
  check(merged() && !root.dataset.failure, "persisted-merge");
  root.dataset.smoke = "ready";
}
