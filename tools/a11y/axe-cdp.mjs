// Drive a Chromium (Edge/Chrome) over the DevTools protocol using Node's built-in WebSocket,
// inject axe-core and run it on one URL at desktop and phone width, light and dark.
//
//   node tools/a11y/axe-cdp.mjs <path-to>/axe.min.js <url> <debug-port>
//
// Needs Node 22+ (global WebSocket and fetch). Exits 1 if any combination has an axe violation,
// including the AAA enhanced-contrast rule (7:1), so a CI step fails on a regression.
// "incomplete" results (axe could not decide) are printed but do not fail the run.
import { readFileSync } from "node:fs";

const [axePath, url, port] = process.argv.slice(2);
if (!axePath || !url || !port) {
  console.error("usage: node axe-cdp.mjs <axe.min.js> <url> <debug-port>");
  process.exit(2);
}
const axeSource = readFileSync(axePath, "utf8");

// The browser may still be starting; wait for its debugging port.
async function openTarget() {
  for (let attempt = 0; attempt < 40; attempt++) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" });
      if (res.ok) return await res.json();
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 500));
  }
  throw new Error(`no browser answering on debugging port ${port}`);
}

const target = await openTarget();
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  ws.onopen = resolve;
  ws.onerror = reject;
});
let id = 0;
const pending = new Map();
ws.onmessage = (m) => {
  const d = JSON.parse(m.data);
  if (d.id && pending.has(d.id)) pending.get(d.id)(d);
};
const send = (method, params = {}) =>
  new Promise((resolve) => {
    const i = ++id;
    pending.set(i, resolve);
    ws.send(JSON.stringify({ id: i, method, params }));
  });
const evaluate = async (expression) => {
  const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails));
  return r.result.result.value;
};

const summarise = (list) =>
  list.map((v) => ({
    id: v.id,
    impact: v.impact,
    help: v.help,
    nodes: v.nodes.slice(0, 3).map((n) => `${n.html.slice(0, 120)} :: ${n.any[0]?.message || n.all[0]?.message || ""}`),
  }));
const RUN = `axe.run(document, OPTIONS).then(r => JSON.stringify({
  violations: r.violations.map(v => ({id: v.id, impact: v.impact, help: v.help,
    nodes: v.nodes.slice(0, 3).map(n => ({html: n.html, any: n.any, all: n.all}))})),
  passes: r.passes.length, incomplete: r.incomplete.map(v => v.id) }))`;

let failures = 0;
await send("Page.enable");
for (const [label, width, dark] of [
  ["desktop-light", 1280, false],
  ["desktop-dark", 1280, true],
  ["phone-light", 390, false],
  ["phone-dark", 390, true],
]) {
  await send("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: width < 600 });
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: dark ? "dark" : "light" }] });
  await send("Page.navigate", { url });
  for (let i = 0; i < 40 && (await evaluate("document.readyState")) !== "complete"; i++) {
    await new Promise((r) => setTimeout(r, 250));
  }
  await new Promise((r) => setTimeout(r, 300)); // let styles settle
  await evaluate(axeSource);
  const tags = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"];
  const main = JSON.parse(await evaluate(RUN.replace("OPTIONS", JSON.stringify({ runOnly: { type: "tag", values: tags } }))));
  // AAA: 7:1 text contrast. Not part of the tags above, so ask for it by rule id.
  const aaa = JSON.parse(await evaluate(RUN.replace("OPTIONS", JSON.stringify({ runOnly: { type: "rule", values: ["color-contrast-enhanced"] } }))));
  const overflowX = await evaluate("document.documentElement.scrollWidth > window.innerWidth");
  const violations = [...main.violations, ...aaa.violations];
  failures += violations.length + (overflowX ? 1 : 0);
  console.log(
    `== ${label}: ${violations.length} violations, ${main.passes} rules passed, ` +
      `incomplete=[${main.incomplete}], page overflowX=${overflowX}`,
  );
  for (const v of summarise(violations)) {
    console.log(`  - ${v.id} (${v.impact}): ${v.help}`);
    for (const n of v.nodes) console.log(`      ${n}`);
  }
  if (overflowX) console.log("  - page scrolls horizontally (WCAG 1.4.10 Reflow)");
}
await fetch(`http://127.0.0.1:${port}/json/close/${target.id}`);
ws.close();
// Set the code instead of calling process.exit(): exiting with the socket still closing trips a
// libuv assertion on Windows.
process.exitCode = failures ? 1 : 0;
