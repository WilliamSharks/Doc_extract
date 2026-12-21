// Exercise single, ordered and explicit-amount references over real HTTP.
const targeted = JSON.parse(atob("__TARGETED__"));
const targetedSet = {version:1, name:"Payment references", rules:[targeted.rule]};
localStorage.setItem("a23.business.rules.v1", JSON.stringify({sets:[targetedSet], active:targetedSet}));

async function financeTargetedFlow() {
  check(businessRules.engineVersion === targeted.engine, "targeted-engine");
  await openAuditEditor();
  openAudit();
  const grid = $("#financeAuditScroll"), basis = $("#financeAuditBasis");
  const rows = () => Array.from(grid.querySelectorAll("tbody tr"), tr =>
    Array.from(tr.cells, cell => cell.textContent));
  await until("targeted-receipts", () => visible($("#financeAuditResult")) && !$("#financeAuditJson").disabled);
  for (const key of ["gross","refund","paid"]) {
    check($('#financeAuditTotals [data-amount="' + key + '"] dd')?.textContent === targeted[key], "targeted-" + key);
  }
  const ledger = new Map(rows().map(row => [Number(row[0])-1,row]));
  const end = targeted.rows.length-1, referenceColumn = targeted.columns.indexOf(targeted.rule.refund_ref);
  check(ledger.size === targeted.rows.length-2 && !ledger.has(end-2) && !ledger.has(end-1) &&
    ledger.get(end).includes("—") && !grid.textContent.includes("FUTURE"), "targeted-isolation");
  async function breakdown(zh) {
    check($("#financeAuditEngine").textContent ===
      (zh ? "本次计算引擎 " : "Calculation engine ") + targeted.engine, "targeted-version");
    check($("#financeAuditSummary").textContent.includes(zh ? "指定金额小数位 2" : "Refund decimal places 2"),
      "targeted-precision");
    const labels = zh ? ["退款冲减明细","原付款行","冲减前","本次冲减","冲减后"] :
      ["Refund breakdown","Original payment row","Before","Applied","After"];
    const actual = [];
    for (const entry of grid.querySelectorAll("tbody tr")) {
      const details = entry.querySelector(".refund-parts");
      if (!details) continue;
      const refund = Number(entry.cells[0].textContent)-1;
      const summary = details.querySelector("summary");
      if (!details.open) {
        accessible(summary,"refund-summary-" + refund);
        summary.focus();
        await press("Enter","refund-details-" + refund);
      }
      check(details.open && labels.every(label => details.textContent.includes(label)), "refund-labels-" + refund);
      const sources = [];
      for (const item of details.querySelectorAll("li")) {
        const read = key => item.querySelector('[data-field="' + key + '"]').textContent;
        const receipt = Number(read("payment_row"))-1, id = item.querySelector("bdi").textContent;
        check(visible(item) && ledger.get(receipt)?.at(-3) === id, "refund-receipt-" + refund);
        const requested = item.querySelector('[data-field="requested"]');
        check(targeted.explicit ? visible(requested) && requested.textContent === read("amount") &&
          requested.parentElement.textContent.includes(zh ? "指定金额" : "Requested") : !requested,
          "refund-requested-" + refund);
        sources.push(receipt+1);
        actual.push([refund,receipt,id,read("amount"),read("before"),read("after")]);
      }
      check(ledger.get(refund).at(-2) === targeted.rows[refund][referenceColumn] &&
        ledger.get(refund).at(-1) === sources.join(", "), "targeted-ref-" + refund);
    }
    check(JSON.stringify(actual) === JSON.stringify(targeted.splits), "targeted-amounts");
  }
  check(basis.textContent.includes("Targeted refunds") && grid.textContent.includes("Original payment row"), "targeted-en");
  await breakdown(false);
  language("zh", "文档智能提取", "开始提取");
  check(basis.textContent.includes("定向退款") && grid.textContent.includes("原付款行"), "targeted-zh");
  await breakdown(true);
  click("#financeAuditAllocations");
  await until("targeted-links", () => grid.textContent.includes("分摊金额") && !$("#financeAuditJson").disabled);
  const links = targeted.links.map(([payment,plan,amount,id]) => [String(payment+1),String(plan+1),amount,id]);
  check(JSON.stringify(rows()) === JSON.stringify(links), "targeted-link-values");
  for (const ext of ["Json","Csv"]) {
    click("#financeAudit" + ext);
    await waitDownload(ext.toLowerCase());
  }
  for (const [attempt,[index,reference,zh,en]] of targeted.invalid.entries()) {
    language("en", "Smart Document Extraction", "Start extraction");
    click("#financeAuditClose");
    const cell = $('#docEditor tbody tr[data-qorigin="' + index + '"]').cells[referenceColumn];
    cell.focus();
    getSelection().selectAllChildren(cell);
    check(document.execCommand("insertText", false, reference) && cell.textContent === reference, "targeted-edit");
    await until("targeted-finding-" + attempt, () => $("#qualityIssues").textContent.includes(en));
    openAudit();
    await until("targeted-invalid-ref-" + attempt, () => visible($("#financeAuditResult")) &&
      $("#financeAuditStatus").textContent === en && !$("#financeAuditCheck").disabled);
    check($("#financeAuditCsv").disabled && $("#financeAuditJson").disabled &&
      !rows().length && $("#financeAuditSummary").textContent.includes("Includes unsaved edits"), "targeted-no-export");
    language("zh", "文档智能提取", "开始提取");
    check($("#financeAuditStatus").textContent === zh, "targeted-finding-zh");
  }
  root.dataset.smoke = "ready";
}
