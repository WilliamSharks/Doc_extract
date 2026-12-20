// CDP changes viewport and DPR, with real wheel and keyboard events.
async function dpiFlow() {
  const gateway = $("#llmGatewayPage"), opener = $("#llmReconfigureBtn");
  const first = $("#llmGatewayLanguageSelect"), last = $("#llmGatewayCancelBtn");
  const cloud = $("#llmGatewayCloudBtn"), reset = $("#llmGatewayResetBtn");
  function control(node) {
    // No scrollIntoView here. Both the label and hit area must be in view.
    const rect = node.getBoundingClientRect();
    accessible(node, node.id || node.tagName, false);
    check((node.tagName !== "BUTTON" || (node.scrollWidth <= node.clientWidth + 1 && node.scrollHeight <= node.clientHeight + 1)) &&
      [0.25, 0.75].every(y => [0.25, 0.75].every(x =>
        node.contains(document.elementFromPoint(rect.left + rect.width * x, rect.top + rect.height * y)))),
      "clipped-" + node.id);
  }
  function focused(node) {
    check(document.activeElement === node, "focus-" + node.id);
    control(node);
  }
  async function wrap(start, end, label) {
    focused(start);
    await press("Shift+Tab", label + "-back");
    focused(end);
    await press("Tab", label + "-forward");
    focused(start);
  }
  await document.fonts.ready;
  for (const percent of [125, 150]) {
    const label = "dpi" + percent, scale = percent / 100;
    root.dataset.viewport = label;
    await until(label, () => devicePixelRatio === scale && innerWidth === Math.round(1366 / scale) &&
      innerHeight === Math.round(768 / scale));
    await new Promise(resolve => requestAnimationFrame(resolve));
    select("#languageSelect", percent === 125 ? "en" : "zh");
    click("#llmReconfigureBtn");
    check(visible(gateway) && gateway.getAttribute("aria-modal") === "true", label + "-dialog");
    for (const node of [root, gateway, $(".llm-simple-card"), $(".llm-simple-actions")]) {
      check(node.scrollWidth <= node.clientWidth + 1, label + "-overflow-" + (node.id || node.tagName));
    }
    focused(first);
    check(gateway.scrollHeight > gateway.clientHeight + 1 && ["scroll", "auto"].includes(getComputedStyle(gateway).overflowY),
      label + "-scrollable");
    root.dataset.wheel = "down";
    await until(label + "-bottom", () => gateway.scrollTop + gateway.clientHeight >= gateway.scrollHeight - 1);
    for (const id of ["Test", "Save", "Enter", "Reset", "Cancel"]) control($("#llmGateway" + id + "Btn"));
    root.dataset.wheel = "up";
    await until(label + "-top", () => gateway.scrollTop <= 1);
    await wrap(first, last, label);
    const enabled = [...gateway.querySelectorAll("button:enabled, input:enabled, select:enabled")];
    const stops = enabled.filter(node => visible(node) && node.tabIndex >= 0);
    check(stops[0] === first && stops.at(-1) === last, label + "-order");
    for (let index = 1; index <= stops.length; index++) {
      const target = stops[index % stops.length];
      await press("Tab", label + "-stop-" + index);
      focused(target);
      check(target.matches(":focus-visible") && parseFloat(getComputedStyle(target).outlineWidth) > 0,
        label + "-outline-" + index);
    }

    // A late script could add a focusable sibling outside the hidden workspace.
    const outside = document.createElement("button");
    outside.type = "button";
    document.body.appendChild(outside);
    try {
      outside.focus({preventScroll:true});
      await new Promise(resolve => requestAnimationFrame(resolve));
      focused(first);
      // Drop every keyboard stop, including the currently focused control.
      for (const control of enabled) control.disabled = true;
      outside.focus({preventScroll:true});
      check(document.activeElement === gateway, label + "-focus-fallback");
      await press("Tab", label + "-no-controls");
      check(document.activeElement === gateway, label + "-trapped");
    } finally {
      for (const control of enabled) control.disabled = false;
      outside.remove();
    }
    // The trap must follow the currently available controls, not a cached list.
    first.disabled = last.disabled = true;
    try {
      cloud.focus();
      await wrap(cloud, reset, label + "-disabled");
    } finally {
      first.disabled = last.disabled = false;
    }
    if (percent === 125) await press("Escape", label + "-dismiss");
    else {
      last.focus();
      focused(last);
      await press("Enter", label + "-close");
    }
    check(!visible(gateway) && opener.getAttribute("aria-expanded") === "false", label + "-closed");
    focused(opener);

    // The inline draft manager must still allow keyboard users to leave.
    const toggle = $("#revisionDraftManagerToggle");
    click("#revisionDraftManagerToggle");
    focused($("#revisionDraftManagerRefresh"));
    await press("Shift+Tab", label + "-leave-manager");
    focused(toggle);
    await press("Tab", label + "-return-manager");
    focused($("#revisionDraftManagerRefresh"));
    await press("Escape", label + "-dismiss-manager");
    check(!visible($("#revisionDraftManagerPanel")), label + "-manager-closed");
    focused(toggle);
  }
  check(!root.dataset.failure, "dpi");
  root.dataset.smoke = "ready";
}
