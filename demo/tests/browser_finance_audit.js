// Reuse the exact rule and workbook rows from the backend and Node golden tests.
const auditSet = {version:1, name:"Receipts", rules:[JSON.parse(atob("__AUDIT_RULE__"))]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[auditSet], active:auditSet}));

async function financeAuditFlow(bytes) {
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
  const grid = $("#financeAuditScroll");
  const amounts = () => Array.from($("#financeAuditTotals").querySelectorAll("dd"), n => n.textContent).join("/");
  await until("audit-receipts", () => visible($("#financeAuditResult")));
  check(amounts() === "100/20/80/100/20/20" && grid.querySelectorAll("tbody tr").length === 7 &&
    grid.textContent.includes("After review date") && $("#financeAuditSummary").textContent.includes("CNY"),
    "audit-summary");
  click("#financeAuditScroll details summary");
  check(grid.innerText.includes("2026-07-06") && grid.innerText.includes("2026-07-04"), "audit-calendar");
  language("zh", "文档智能提取", "开始提取");
  check($("#financeAuditTotals").textContent.includes("剩余欠付") &&
    grid.textContent.includes("宽限截止日") && grid.textContent.includes("补班日"), "audit-zh");
  click("#financeAuditAllocations");
  await until("audit-allocations", () => grid.textContent.includes("分摊金额"));
  const values = Array.from(grid.querySelectorAll("tbody tr"), tr =>
    Array.from(tr.cells, cell => cell.textContent).join("/"));
  check(values.join(",") === "5/2/30,4/2/10,4/1/40", "audit-payments");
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
  root.dataset.smoke = "ready";
}
