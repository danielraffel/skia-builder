#!/usr/bin/env node
// Loads the built picture page in headless Chrome and judges the result.
// Exit 0 only for a hardware adapter, no WebGPU errors and matching pixels.
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { parseArgs } from "node:util";

const { values: args } = parseArgs({
  options: {
    dir: { type: "string" },
    chrome: { type: "string", default: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" },
    json: { type: "string" },
    screenshot: { type: "string" },
    // Controls, each of which must make the run fail.
    "expect-wrong": { type: "boolean" },
    "draw-nothing": { type: "boolean" },
    "no-webgpu": { type: "boolean" },
    "software-adapter": { type: "boolean" },
  },
});
if (!args.dir) throw new Error("--dir <build output> is required");

const TOLERANCE = 2; // per channel: rounding of the shader output
const expected = {
  background: [32, 96, 160, 255],
  solidRect: [224, 128, 32, 255],
  shaderNear: [140, 156, 64, 255], // pixel centre / 256, scaled to 255
  shaderFar: [220, 200, 64, 255],
  mirrorOfSolid: [32, 96, 160, 255],
  mirrorOfShader: [32, 96, 160, 255],
};
if (args["expect-wrong"]) expected.solidRect = [32, 224, 128, 255];

const types = { html: "text/html", js: "text/javascript", wasm: "application/wasm" };
const served = ["graphite-picture.html", "graphite-picture.js", "graphite-picture.wasm"];
const server = createServer(async (request, response) => {
  const name = new URL(request.url, "http://127.0.0.1").pathname.slice(1);
  if (!served.includes(name)) return response.writeHead(404).end();
  response.writeHead(200, { "Content-Type": types[name.split(".").pop()] });
  response.end(await readFile(join(args.dir, name)));
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

const profile = mkdtempSync(join(tmpdir(), "graphite-picture-"));
const flags = [
  "--headless=new", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
  "--no-first-run", "--no-default-browser-check", "--use-mock-keychain",
  "--disable-background-networking", "--disable-component-update", "--disable-sync",
];
if (args["software-adapter"]) {
  flags.push("--use-webgpu-adapter=swiftshader", "--enable-unsafe-swiftshader", "--enable-unsafe-webgpu");
}
// A bare environment keeps credentials out of the browser.
const chrome = spawn(args.chrome, [...flags, "about:blank"], {
  env: { HOME: profile, TMPDIR: profile, PATH: "/usr/bin:/bin" },
  stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"],
});
const exited = new Promise((resolve) => chrome.once("exit", resolve));

const pending = new Map();
const consoleLines = [];
let nextId = 0;
let buffered = "";
chrome.stdio[4].setEncoding("utf8").on("data", (chunk) => {
  const messages = (buffered + chunk).split("\0");
  buffered = messages.pop();
  for (const message of messages.map((text) => JSON.parse(text))) {
    if (message.id) pending.get(message.id)?.(message);
    else if (message.method === "Runtime.consoleAPICalled") {
      consoleLines.push(message.params.args.map((a) => a.value ?? a.description).join(" "));
    } else if (message.method === "Runtime.exceptionThrown") {
      const detail = message.params.exceptionDetails;
      consoleLines.push("exception: " + (detail.exception?.description ?? detail.text));
    }
  }
});
const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
  const id = ++nextId;
  const timer = setTimeout(() => reject(new Error(`${method} timed out`)), 60000);
  pending.set(id, ({ error, result }) => {
    clearTimeout(timer);
    pending.delete(id);
    error ? reject(new Error(`${method}: ${error.message}`)) : resolve(result);
  });
  chrome.stdio[3].write(JSON.stringify({ id, method, params, sessionId }) + "\0");
});

const failures = [];
let result = null;
try {
  const { product } = await send("Browser.getVersion");
  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
  await send("Runtime.enable", {}, sessionId);
  await send("Page.enable", {}, sessionId);
  if (args["no-webgpu"]) {
    await send("Page.addScriptToEvaluateOnNewDocument", {
      source: "Object.defineProperty(Navigator.prototype, 'gpu', { get: () => undefined });",
    }, sessionId);
  }
  const query = args["draw-nothing"] ? "?draw=none" : "";
  await send("Page.navigate", {
    url: `http://127.0.0.1:${server.address().port}/graphite-picture.html${query}`,
  }, sessionId);
  // The navigation may not have committed yet, so wait for the promise to exist.
  const evaluated = await send("Runtime.evaluate", {
    expression: "new Promise((r) => { const f = () => window.pictureResult ? r(window.pictureResult) : setTimeout(f, 20); f(); })",
    awaitPromise: true, returnByValue: true,
  }, sessionId);
  result = { browser: product, ...evaluated.result.value, console: consoleLines };
  if (args.screenshot) {
    const { data } = await send("Page.captureScreenshot", {
      clip: { x: 0, y: 0, width: 256, height: 256, scale: 1 },
    }, sessionId);
    writeFileSync(args.screenshot, Buffer.from(data, "base64"));
  }
} catch (error) {
  failures.push(error.message);
} finally {
  send("Browser.close").catch(() => {});
  const killer = setTimeout(() => chrome.kill("SIGKILL"), 10000);
  await exited;
  clearTimeout(killer);
  server.close();
  rmSync(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
}

if (result) {
  const { adapter, samples, errors, failure } = result;
  if (failure) failures.push(failure);
  const names = adapter && [adapter.vendor, adapter.architecture, adapter.device, adapter.description].join(" ");
  if (!adapter) failures.push("no WebGPU adapter");
  else if (adapter.isFallbackAdapter !== false || /swiftshader|llvmpipe|software|basic render/i.test(names)) {
    failures.push(`not a hardware adapter: ${JSON.stringify(adapter)}`);
  }
  for (const text of errors) failures.push(`WebGPU error: ${text}`);
  for (const line of consoleLines.filter((l) => /exception:|error|\[graphite\]/i.test(l))) {
    failures.push(`console: ${line}`);
  }
  for (const [name, want] of Object.entries(expected)) {
    const got = samples?.[name]?.rgba;
    if (!got || want.some((c, i) => Math.abs(c - got[i]) > TOLERANCE)) {
      failures.push(`${name}: expected ${want} got ${got ?? "nothing"} (tolerance ${TOLERANCE})`);
    }
  }
}
const report = { passed: failures.length === 0, failures, tolerance: TOLERANCE, expected, ...result };
if (args.json) writeFileSync(args.json, JSON.stringify(report, null, 2) + "\n");
console.log(JSON.stringify(report, null, 2));
process.exit(report.passed ? 0 : 1);
