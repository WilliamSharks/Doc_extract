// Run from the standalone toolbox home using the browser_flow.js harness.
async function pdfImageLayout() {
  $("#tool-image-pdf").click();
  const upload = new DataTransfer();
  for (const [w, h, name] of [[160, 80, "wide.png"], [80, 160, "tall.png"]]) {
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "red";
    ctx.fillRect(0, 0, w / 2, h);
    ctx.fillStyle = "blue";
    ctx.fillRect(w / 2, 0, w / 2, h);
    const raw = atob(canvas.toDataURL("image/png").split(",")[1]);
    upload.items.add(new File([Uint8Array.from(raw, c => c.charCodeAt(0))], name, {type:"image/png"}));
  }
  const cards = () => [...document.querySelectorAll("#imageBook .tile")];
  const page = i => cards()[i].querySelector(".pageFrame>div").getBoundingClientRect();
  const picture = i => cards()[i].querySelector("img");
  const option = (name, value) => {
    const field = $("#option-" + name);
    field.value = value;
    field.dispatchEvent(new Event("input", {bubbles:true}));
  };
  $("#picker").files = upload.files;
  $("#picker").dispatchEvent(new Event("change"));
  await until("image-previews", () => cards().length === 2 && cards().every((_, i) => picture(i)?.naturalWidth));
  check(page(0).width > page(0).height && page(1).width < page(1).height, "image-auto-paper");
  $("#bookTurn-0").click();
  check(page(0).width < page(0).height && picture(0).style.transform.includes("90deg"), "image-turned");
  $("#reverseFiles").click();
  check(picture(1).alt === "wide.png" && picture(1).style.transform.includes("90deg"), "image-order");
  $("#bookZoom-1").click();
  check(page(1).height > 160, "image-preview-zoom");
  option("paper", "a5");
  option("orientation", "landscape");
  option("margin", "75");
  check($("#run").disabled && $("#imageBook .alert"), "image-margin-rejected");
  option("margin", "12.7");
  check(!$("#run").disabled && cards().every((_, i) => page(i).width > page(i).height), "image-uniform-paper");
  $("#run").click();
  await until("image-pdf-ready", () => !$("#result").hidden && $("#download").download.endsWith(".pdf"));
  check($("#download").href.startsWith("blob:"), "image-local-link");
  const original = window.confirm;
  try {
    window.confirm = () => true;
    $("#tasks").click();
    $("#clearTasks").click();
    $("#dismiss").click();
    $("#back").click();
  } finally {
    window.confirm = original;
  }
  check($("#imageLayout").hidden && !$("#catalog").hidden, "image-layout-cleared");
}
