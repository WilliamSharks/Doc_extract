// Exercise the actual page request code without opening a network connection.
const assert = require("node:assert/strict");
const {webcrypto} = require("node:crypto");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const html = readFileSync(path.join(__dirname, "..", "demo.html"), "utf8");
const script = Array.from(html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi), m => m[1])
  .find(code => code.includes("function apiFetch("));

function makePage(url = "https://example.test/") {
  const field = Object.assign(new EventTarget(), {value: "test"});
  let enabled = false;
  const page = {location: new URL(url), URL, Headers, document: {getElementById: () => field},
    ui: {text: text => text}, window: {crypto: webcrypto, async fetch(endpoint, options) {
      assert.equal(options.redirect, "error");
      const headers = new Headers();
      if (enabled) headers.set("X-A23-Extraction-Cache", "1");
      return {ok: true, headers, scope: options.headers.get("X-A23-Cache-Scope")};
    }}};
  vm.runInNewContext(script, page);
  return {field, enable: value => { enabled = value; },
    send: async (route, method = "POST") => (await page.apiFetch(route, {method})).scope};
}

test("opt-in is per page, limited to same-origin extraction POSTs and reset on token changes", async () => {
  const page = makePage();
  const parse = "/llm/parse";
  assert.equal(await page.send(parse), null);
  assert.equal(await page.send(parse), null);
  page.enable(true);
  assert.equal(await page.send("/llm/config/status", "GET"), null);
  const scope = await page.send(parse);
  assert.match(scope, /^[a-f0-9]{32}$/);
  assert.equal(await page.send("/llm/parse/batch"), scope);
  assert.equal(await page.send("/batches/123/retry"), scope);
  assert.equal(await page.send(parse, "GET"), null);
  assert.equal(await page.send("/llm/test"), null);
  assert.equal(await page.send("/upload"), null);
  await assert.rejects(page.send("https://external.test/llm/parse"));
  page.field.dispatchEvent(new Event("input"));
  assert.equal(await page.send(parse), null);
  assert.notEqual(await page.send(parse), scope);
  page.enable(false);
  await page.send("/llm/config/status", "GET");
  assert.equal(await page.send(parse), null);

  const another = makePage();
  another.enable(true);
  await another.send("/llm/config/status", "GET");
  assert.notEqual(await another.send(parse), scope);
});

test("a local file page never sends a scope to its loopback API", async () => {
  const page = makePage("file:///demo.html");
  page.enable(true);
  await page.send("/llm/config/status", "GET");
  assert.equal(await page.send("/llm/parse"), null);
});

test("offline PDF responses do not clear or receive the existing extraction scope", async () => {
  const page = makePage("http://127.0.0.1:8000/workspace");
  page.enable(true);
  await page.send("/llm/config/status", "GET");
  const scope = await page.send("/llm/parse");
  assert.ok(scope);
  page.enable(false);
  assert.equal(await page.send("/pdf-tools", "GET"), null);
  assert.equal(await page.send("/pdf-tools/rotate"), null);
  page.enable(true);
  assert.equal(await page.send("/llm/parse"), scope);
});
