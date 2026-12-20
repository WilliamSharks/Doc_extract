// Real-clock Edge scenario using two tiny ledgers and the on-screen rule editor.
async function financeFlow(bytes) {
  const second = Uint8Array.from(atob("__SECOND__"), ch => ch.charCodeAt(0));
  const files = new DataTransfer();
  for (const [data, name] of [[bytes, "plan.xlsx"], [second, "paid.xlsx"]]) {
    files.items.add(new File([data], name, {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
  }
  const input = $("#sourceInputPro");
  input.files = files.files;
  input.dispatchEvent(new Event("change", {bubbles:true}));
  click("#startBtn");
  await waitForParse("finance-parse");
  await until("finance-preview", () => visible($("#qualityOpen")));
  click("#qualityOpen");
  await until("finance-ledgers", () => visible($("#qualityPanel")) && visible($("#duplicateGroupToggle")) &&
    document.querySelectorAll("#docEditor tbody tr").length === 10);

  const row = index => $('#docEditor [data-qorigin="' + index + '"]');
  const issue = index => $('#qualityIssues [data-qfocus="' + index + '"]')?.parentElement.textContent || "";
  function enter(field, value) {
    const selector = "#business" + field;
    click(selector);
    check(document.execCommand("insertText", false, value) && $(selector).value === value, "field-" + field);
  }
  function apply(type, column, first, second) {
    root.dataset.step = "finance-" + type;
    select("#businessType", type);
    if (type === "installments") {
      check($("#businessHint").textContent.includes("Negative payments reduce the sum."), "finance-credit-en");
      language("zh", "文档智能提取", "开始提取");
      check($("#businessTarget").textContent === "合同总额列" && $("#businessHint").textContent.includes("负数冲销"),
        "finance-credit-zh");
      language("en", "Smart Document Extraction", "Start extraction");
      check($("#businessTarget").textContent === "Contract total column", "finance-total-column");
    }
    enter("Column", column);
    if (type === "sum") enter("Parts", first);
    else {
      enter("Operand1", first);
      enter("Operand2", second);
    }
    click("#businessAdd");
    click("#businessApply");
    check($("#businessStatus").textContent === "Rule set applied.", "apply-" + type);
  }
  click("#businessPanel summary");
  enter("Name", "Settlement");
  apply("sum", "Gross Amount", "Net Amount, Tax Amount");
  check($("#qualityCounts").textContent === "1 row to review · 0 confirmed" &&
    issue(4).includes("Currencies differ."), "finance-unit");
  apply("installments", "Contract Total", "Contract No", "Gross Amount");
  // Both CNY ledgers net to 113 after the credit. Only paid.xlsx expects 226.
  check($("#qualityCounts").textContent === "2 rows to review · 0 confirmed" &&
    issue(9).includes("Installment payments do not match the contract total") &&
    !issue(2) && [2,8].every(i => row(i).textContent.includes("(113)")), "finance-schedule");
  apply("tax", "Tax Amount", "Net Amount", "Tax Rate");
  check($("#qualityCounts").textContent === "3 rows to review · 0 confirmed" &&
    issue(5).includes("Tax differs by up to one cent after rounding."), "finance-tax");
  apply("refund", "After Refund", "Original", "Refund");
  check($("#qualityCounts").textContent === "4 rows to review · 0 confirmed" &&
    issue(2).includes("The net amount differs from the original less the absolute refund."), "finance-refund");
  click("#qualityOnly");
  check([...document.querySelectorAll("#docEditor [data-qorigin]")].filter(visible)
    .map(tr => tr.dataset.qorigin).join(",") === "2,4,5,9" &&
    [2,4,5,9].every(i => row(i).querySelector('[data-qmark="pending"]')), "finance-filter");
  click("#qualityOnly");

  click("#duplicateGroupToggle");
  await until("finance-whole", () => visible($("#duplicateGroupSummary")) && !$("#duplicateGroupMode").disabled);
  check($("#duplicateGroupSummary").textContent.includes("0 groups · 0 rows"), "finance-whole-rows");
  select("#duplicateGroupMode", "fields");
  const guidance = () => $("#duplicateGroupFields").textContent;
  check(guidance().includes("currency columns must also match") &&
    guidance().includes("Include the installment number"), "finance-hint-en");
  for (const name of ["Contract No", "Installment", "Gross Amount"]) {
    const option = [...$("#duplicateGroupChoice").options].find(item => item.text === name);
    check(option, "finance-key");
    select("#duplicateGroupChoice", option.value);
    click("#duplicateGroupAdd");
  }
  language("zh", "文档智能提取", "开始提取");
  check($("#qualityCounts").textContent === "待复核 4 行，已确认 0 行" && issue(4).includes("币种不一致") &&
    issue(2).includes("退款后净额与原额减去退款绝对值后的金额不符") &&
    issue(5).includes("税额存在一分钱以内的舍入尾差") && issue(9).includes("分期累计付款与合同总额不符"),
    "finance-results-zh");
  check(guidance().includes("核对识别到的币种列") &&
    guidance().includes("分期付款请同时选择期次"), "finance-hint-zh");
  click("#duplicateGroupApply");
  const group = '#duplicateGroupList [data-group="0"]';
  await until("finance-group", () => visible($(group)) && !$("#duplicateGroupList").inert);
  check($("#duplicateGroupSummary").textContent === "已查 2 个文件，跳过 0 个。共 1 组 2 行 · 待复核 2 · 保留 0 · 忽略 0",
    "finance-groups-zh");
  click(group);
  await until("finance-members", () => visible($("#duplicateGroupDetail")) && !$("#duplicateGroupGrid").inert);
  const members = () => [...document.querySelectorAll("#duplicateGroupGrid [role=row]")].slice(1);
  // Same contract, amount and installment in USD/EUR, a different installment
  // in CNY, and a credit of the same magnitude must never join this pair.
  check(members().length === 2 && members().every((member, i) => {
    const values = [...member.querySelectorAll("[role=cell]")].map(cell => cell.lastChild.textContent);
    return member.querySelector("[role=rowheader]").textContent.includes(i ? "paid.xlsx · 第 2 行" : "plan.xlsx · 第 1 行")
      && ["C-7", "01", "113", i ? "RMB" : "CNY"].every(value => values.includes(value));
  }), "finance-pair");
  language("en", "Smart Document Extraction", "Start extraction");
  check($("#duplicateGroupSummary").textContent === "2 files checked · 0 skipped · 1 group · 2 rows · 2 pending · 0 kept · 0 ignored" &&
    members()[1]?.textContent.includes("paid.xlsx · Row 2") && issue(4).includes("Currencies differ."), "finance-summary-en");
  root.dataset.smoke = "ready";
}
