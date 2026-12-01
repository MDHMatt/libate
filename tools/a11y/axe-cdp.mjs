// Drive Edge over CDP (Node built-in WebSocket), inject lighthouse's bundled axe-core, run it.
import { readFileSync } from "node:fs";

const [axePath, url, port] = process.argv.slice(2);
const axeSource = readFileSync(axePath, "utf8");
const targets = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
const ws = new WebSocket(targets.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let id = 0;
const pending = new Map();
ws.onmessage = (m) => {
  const d = JSON.parse(m.data);
  if (d.id && pending.has(d.id)) pending.get(d.id)(d);
};
const send = (method, params = {}) =>
  new Promise((res) => {
    const i = ++id;
    pending.set(i, res);
    ws.send(JSON.stringify({ id: i, method, params }));
  });
const evaluate = async (expression) => {
  const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails));
  return r.result.result.value;
};

await send("Page.enable");
for (const [label, width, dark] of [
  ["desktop-light", 1280, false], ["desktop-dark", 1280, true],
  ["phone-light", 390, false], ["phone-dark", 390, true],
]) {
  await send("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: width < 600 });
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: dark ? "dark" : "light" }] });
  await send("Page.navigate", { url });
  await new Promise((r) => setTimeout(r, 1500));
  await evaluate(axeSource);
  const out = await evaluate(`axe.run(document, {runOnly:{type:"tag",values:["wcag2a","wcag2aa","wcag21a","wcag21aa","wcag22aa","best-practice"]}}).then(r=>JSON.stringify({
    violations:r.violations.map(v=>({id:v.id,impact:v.impact,help:v.help,nodes:v.nodes.slice(0,3).map(n=>n.html.slice(0,120)+" :: "+(n.any[0]?.message||n.all[0]?.message||""))})),
    passes:r.passes.length, incomplete:r.incomplete.map(v=>v.id),
    overflowX: document.documentElement.scrollWidth > window.innerWidth }))`);
  const r = JSON.parse(out);
  console.log(`== ${label}: ${r.violations.length} violations, ${r.passes} rules passed, incomplete=[${r.incomplete}], page overflowX=${r.overflowX}`);
  for (const v of r.violations) {
    console.log(`  - ${v.id} (${v.impact}): ${v.help}`);
    for (const n of v.nodes) console.log(`      ${n}`);
  }
}
await fetch(`http://127.0.0.1:${port}/json/close/${targets.id}`);
ws.close();
