// CDP changes viewport and DPR, with real wheel and keyboard events.
async function dpiFlow() {
  const gateway = $("#llmGatewayPage"), opener = $("#llmReconfigureBtn");
  const first = $("#llmGatewayLanguageSelect"), last = $("#llmGatewayCancelBtn");
  const cloud = $("#llmGatewayCloudBtn"), reset = $("#llmGatewayResetBtn");
  const contrast = matchMedia("(forced-colors: active)");
  function framed(node, width = 1) {
    const css = getComputedStyle(node);
    check(visible(node) && css.forcedColorAdjust === "auto" &&
      css.borderTopStyle === "solid" && parseFloat(css.borderTopWidth) >= width &&
      css.color !== css.backgroundColor && css.borderTopColor !== css.backgroundColor,
      "contrast-" + (node.id || node.className));
  }
  function control(node) {
    // No scrollIntoView here. Both the label and hit area must be in view.
    const rect = node.getBoundingClientRect();
    accessible(node, node.id || node.tagName, false);
    if (contrast.matches && node.tagName === "BUTTON") framed(node);
    check((node.tagName !== "BUTTON" || (node.scrollWidth <= node.clientWidth + 1 && node.scrollHeight <= node.clientHeight + 1)) &&
      [0.25, 0.75].every(y => [0.25, 0.75].every(x =>
        node.contains(document.elementFromPoint(rect.left + rect.width * x, rect.top + rect.height * y)))),
      "clipped-" + node.id);
  }
  function focused(node) {
    check(document.activeElement === node, "focus-" + node.id);
    control(node);
    if (contrast.matches && node.matches(":focus-visible")) {
      const css = getComputedStyle(node), box = node.getBoundingClientRect();
      const edge = parseFloat(css.outlineWidth) + parseFloat(css.outlineOffset);
      check(css.outlineStyle === "solid" && parseFloat(css.outlineWidth) >= 3 &&
        css.outlineColor !== css.backgroundColor && box.left >= edge && box.top >= edge &&
        box.right + edge <= innerWidth && box.bottom + edge <= innerHeight, "outline-" + node.id);
    }
  }
  async function wrap(start, end, label) {
    focused(start);
    await press("Shift+Tab", label + "-back");
    focused(end);
    await press("Tab", label + "-forward");
    focused(start);
  }
  await document.fonts.ready;
  for (const [percent, forced, language] of [
    [125, false, "en"], [150, false, "zh"], [175, false, "en"], [200, false, "zh"],
    [175, true, "zh"], [200, true, "en"]
  ]) {
    const label = (forced ? "forced" : "dpi") + percent, scale = percent / 100;
    root.dataset.viewport = label;
    await until(label, () => devicePixelRatio === scale && innerWidth === Math.round(1366 / scale) &&
      innerHeight === Math.round(768 / scale) && contrast.matches === forced);
    await new Promise(resolve => requestAnimationFrame(resolve));
    select("#languageSelect", language);
    if (percent >= 175) {
      const picker = $("#modelSelect"), option = picker.selectedOptions[0], original = option.text;
      try {
        option.text = "本地推理服务-" + "LongProviderName-".repeat(7);
        accessible(picker, label + "-provider");
        check(root.scrollWidth <= root.clientWidth + 1 && $(".topbar").scrollWidth <= $(".topbar").clientWidth + 1,
          label + "-long-provider");
      } finally {
        option.text = original;
      }
    }
    for (const node of [root, $(".topbar"), $("#startActionRow")]) {
      check(node.scrollWidth <= node.clientWidth + 1, label + "-workspace-overflow");
    }
    for (const id of ["proModeBtn", "simpleModeBtn", "llmReconfigureBtn", "startBtn"]) {
      const button = $("#" + id);
      button.scrollIntoView({block:"center", behavior:"instant"});
      control(button);
    }
    click("#llmReconfigureBtn");
    check(visible(gateway) && gateway.getAttribute("aria-modal") === "true", label + "-dialog");
    if (forced) {
      framed($(".llm-simple-card"), 2);
      framed($("#llmGatewayTypeBadge"));
      framed($("#llmGatewayStatus"));
      const modes = [...gateway.querySelectorAll(".llm-gateway-mode-btn")];
      check(modes.filter(node => node.classList.contains("active")).length === 1 &&
        modes.every(node => (getComputedStyle(node).textDecorationLine === "underline") ===
          node.classList.contains("active")), label + "-selected-mode");
    }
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
      if (forced) check(getComputedStyle(last).borderTopStyle === "dashed", label + "-disabled-style");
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
    if (forced) {
      await press("Tab", label + "-mode");
      focused($("#proModeBtn"));
      await press("Shift+Tab", label + "-opener");
      focused(opener);
    }

    // The inline draft manager must still allow keyboard users to leave.
    const toggle = $("#revisionDraftManagerToggle");
    click("#revisionDraftManagerToggle");
    if (forced) framed($("#revisionDraftManagerPanel"), 2);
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
