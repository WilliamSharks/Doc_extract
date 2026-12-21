// Reuse the exact rule and workbook rows from the backend and Node golden tests.
const auditRule = JSON.parse(atob("__AUDIT_RULE__"));
const {engine:auditEngine, expected:goldenAudit, allocations:goldenAllocations, message:auditMessage}
  = JSON.parse(atob("__AUDIT_GOLDEN__"));
const taxRule = {type:"tax",column:"Tax",base:"Base",rate:"Rate"};
const auditSet = {version:1, name:"Receipts", rules:[auditRule, taxRule]};
const laterSet = {version:1, name:"Next day", rules:[
  {...auditRule, as_of:"2026-07-08", grace_days:3, holidays:["2026-07-01"], workdays:["2026-07-05"]},
  {...taxRule, rounding:"HALF_EVEN", precision:{CNY:3}}
]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[auditSet,laterSet], active:auditSet}));

async function financeAuditFlow(bytes) {
  check(businessRules.engineVersion === auditEngine, "audit-client-version");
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
  function openAudit() {
    const confirm = window.confirm;
    let prompts = 0;
    try {
      window.confirm = message => {
        prompts++;
        return message.includes("Nothing is saved");
      };
      click("#qualityAudit");
    } finally {
      window.confirm = confirm;
    }
    check(prompts === 1, "audit-consent");
  }
  openAudit();
  const grid = $("#financeAuditScroll");
  const amounts = () => Array.from($("#financeAuditTotals").querySelectorAll("dd"), n => n.textContent).join("/");
  await until("audit-receipts", () => visible($("#financeAuditResult")));
  const fingerprint = () => $("#financeAuditFingerprint").textContent;
  const savedDigest = fingerprint();
  check(/^[a-f0-9]{64}$/.test(savedDigest), "audit-fingerprint");
  check($("#financeAuditEngine").textContent.includes(auditEngine) && !visible($("#financeAuditCompare")), "audit-engine");
  for (const key of ["gross","refund","paid","due","unpaid","overdue"]) {
    check($('#financeAuditTotals [data-amount="' + key + '"] dd')?.textContent === goldenAudit[key], "audit-" + key);
  }
  check($("#financeAuditStatus").textContent === auditMessage[1] &&
    grid.querySelectorAll("tbody tr").length === goldenAudit.entries.length &&
    grid.textContent.includes("After review date") && $("#financeAuditSummary").textContent.includes(goldenAudit.currency),
    "audit-summary");
  click("#financeAuditScroll details summary");
  check(grid.innerText.includes("2026-07-06") && grid.innerText.includes("2026-07-04"), "audit-calendar");
  language("zh", "文档智能提取", "开始提取");
  check($("#financeAuditStatus").textContent === auditMessage[0] && $("#financeAuditTotals").textContent.includes("剩余欠付") &&
    grid.textContent.includes("宽限截止日") && grid.textContent.includes("补班日"), "audit-zh");
  click("#financeAuditAllocations");
  await until("audit-allocations", () => grid.textContent.includes("分摊金额"));
  const values = Array.from(grid.querySelectorAll("tbody tr"), tr =>
    Array.from(tr.cells, cell => cell.textContent).join("/"));
  const expected = goldenAllocations.map(a => [a.payment_row+1, a.plan_row+1, a.amount].join("/"));
  check(values.join(",") === expected.join(","), "audit-payments");
  language("en", "Smart Document Extraction", "Start extraction");
  check(grid.textContent.includes("Allocated amount"), "audit-en");
  const row = $("#financeAuditRow");
  row.value = "8";
  row.dispatchEvent(new Event("input", {bubbles:true}));
  check(!visible($("#financeAuditResult")), "audit-cleared");
  click("#financeAuditCheck");
  await until("audit-usd", () => visible($("#financeAuditResult")));
  check($("#financeAuditSummary").textContent.includes("USD") && amounts() === "100/0/100/100/0/0" &&
    grid.querySelectorAll("tbody tr").length === 1, "audit-isolation");
  click("#financeAuditClose");
  check(!visible($("#financeAuditPanel")) && document.activeElement === $("#qualityAudit") &&
    !localDrafts().length, "audit-close");

  // Two real saves leave v1 between the original (v0) and the current ledger (v2).
  const payment = () => $('#docEditor tbody tr[data-qorigin="3"]').cells[2];
  for (const [value, version] of [["80", 1], ["90", 2]]) {
    if (version === 2) {
      click("#businessPanel > summary");
      select("#businessSets", "1");
      click("#businessLoad");
      click("#businessApply");
      check($("#businessActive").textContent.includes("Next day"), "audit-next-day");
      click("#businessPanel > summary");
    }
    const cell = payment();
    cell.focus();
    getSelection().selectAllChildren(cell);
    check(document.execCommand("insertText", false, value) && cell.textContent === value, "audit-edit");
    await until("audit-changed-" + version, () => !$("#revisionSave").disabled);
    click("#revisionSave");
    await until("audit-save-" + version, () => $("#revisionStatus").textContent === "Revisions and reviews saved." &&
      $("#revisionHistory").textContent.startsWith("Version " + version + "\n"));
  }
  openAudit();
  const versions = "#financeAuditVersion";
  await until("audit-v2", () => visible($("#financeAuditResult")) && $(versions).querySelector('option[value="1"]'));
  const source = "#financeAuditSource", currentDigest = fingerprint();
  check(amounts() === "180/20/160/100/0/0" && currentDigest !== savedDigest &&
    $("#financeAuditSummary").textContent.includes("2026-07-08"), "audit-latest");
  select(versions, "1");
  await until("audit-v1-current", () => visible($("#financeAuditResult")) && amounts() === "170/20/150/100/0/0");
  check(fingerprint() === currentDigest && $(source).value === "current", "audit-recalculated");
  select(source, "snapshot");
  await until("audit-v1-replay", () => visible($("#financeAuditResult")) && amounts() === "110/20/90/100/10/10");
  check(fingerprint() === savedDigest && $("#financeAuditSummary").textContent.includes("2026-07-07"), "audit-replayed");
  check($("#financeAuditEngine").textContent.includes("Snapshot engine 0.9.0") &&
    $("#financeAuditEngine").textContent.includes("Calculation engine " + auditEngine), "audit-engine-history");
  accessible($("#financeAuditCompare"), "compare-rules");
  click("#financeAuditCompare");
  const differences = $("#financeAuditDifferences");
  await until("audit-differences", () => visible(differences) && differences.querySelector("[data-change=precision]"));
  for (const [key, before, after] of [
    ["engine_version", "0.9.0", auditEngine], ["as_of", "2026-07-07", "2026-07-08"],
    ["grace_days", "2", "3"], ["holidays", "2026-07-06", "2026-07-01"],
    ["workdays", "2026-07-04", "2026-07-05"], ["rounding", "Half up", "Half even"],
    ["precision", "Default precision", "CNY 3"]
  ]) {
    const tr = differences.querySelector('[data-change="' + key + '"]');
    check(tr && tr.cells[1].textContent.endsWith(before) && tr.cells[2].textContent.endsWith(after), "audit-diff-" + key);
  }
  click("#financeAuditSnapshot summary");
  check(visible($("#financeAuditDigest")) && /^[a-f0-9]{64}$/.test($("#financeAuditDigest").textContent) &&
    $("#financeAuditDigest").textContent !== savedDigest, "audit-full-fingerprint");
  language("zh", "文档智能提取", "开始提取");
  check($("#financeAuditEngine").textContent.includes("快照引擎 0.9.0") &&
    ["计算引擎","宽限天数","节假日","补班日","中点取偶","币种小数位","分期核对日"].every(t =>
      differences.textContent.includes(t)), "audit-differences-zh");
  check($(versions).value === "1" && $("#financeAuditSummary").textContent.includes("数据版本 v1") &&
    $(source).value === "snapshot" && $("#financeAuditSummary").textContent.includes("当时规则快照") &&
    $("#financeAuditJson").textContent.includes("导出审计"), "audit-historical-language");
  click("#financeAuditJson");
  await waitDownload("json");
  select(versions, "0");
  check(!visible(differences) && !differences.textContent && !visible($("#financeAuditCompare")), "audit-no-stale-diff");
  check($("#financeAuditCheck").disabled && $("#financeAuditSourceNote").textContent.includes("没有财务规则快照") &&
    !visible($("#financeAuditResult")) && !fingerprint(), "audit-no-fallback");
  language("en", "Smart Document Extraction", "Start extraction");
  check($("#financeAuditSourceNote").textContent.includes("no financial rule snapshot"), "audit-no-snapshot-en");
  select(source, "current");
  await until("audit-original", () => visible($("#financeAuditResult")) && amounts() === "160/20/140/100/0/0");
  check(fingerprint() === currentDigest, "audit-current-again");
  check($(versions).value === "0" && $("#financeAuditCsv").textContent === "Export audit CSV", "audit-original-en");
  click("#financeAuditCsv");
  await waitDownload("csv");
  click("#financeAuditClose");
  check(payment().textContent === "90" && !localDrafts().length &&
    $("#revisionHistory").textContent.startsWith("Version 2\n"), "audit-no-rollback");
  root.dataset.smoke = "ready";
}
