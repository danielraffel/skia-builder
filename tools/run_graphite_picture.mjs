#!/usr/bin/env node
// Loads the built picture page in headless Chrome and judges every scene and
// every control. A scene passes only with a hardware adapter, no WebGPU errors
// and matching pixels. A control passes only if it fails for its stated reason
// and for nothing that reason does not explain.
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdirSync, mkdtempSync, rmSync, statSync, writeFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { loadavg, tmpdir } from "node:os";
import { join } from "node:path";
import { parseArgs } from "node:util";

const { values: args } = parseArgs({
  options: {
    dir: { type: "string" },
    chrome: { type: "string", default: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" },
    out: { type: "string" }, // directory for per-case JSON and screenshots
    only: { type: "string" }, // one case by name
  },
});
if (!args.dir) throw new Error("--dir <build output> is required");
for (const name of ["graphite-picture.html", "graphite-picture.js", "graphite-picture.wasm"]) {
  if (!statSync(join(args.dir, name)).size) throw new Error(`${name} is empty`);
}

const TOLERANCE = 2; // per channel: rounding of the shader output
const bg = [32, 96, 160, 255];
const ink = [250, 250, 250, 255];
const square = [224, 128, 32, 255];
const expected = {
  rects: {
    background: bg,
    solidRect: square,
    shaderNear: [140, 156, 64, 255], // pixel centre / 256, scaled to 255
    shaderFar: [220, 200, 64, 255],
    mirrorOfSolid: bg,
    mirrorOfShader: bg,
  },
  text: {
    background: bg, stemOfL: ink, footOfL: ink, openCornerOfL: bg,
    barOfT: ink, stemOfT: ink, openCornerOfT: bg, belowBaseline: bg,
  },
  images: {
    rawTopLeft: [220, 40, 20, 255], rawTopRight: [30, 180, 50, 255],
    rawBottomLeft: [40, 60, 210, 255], rawBottomRight: [240, 240, 240, 255],
    leftOfRaw: bg, rightOfRaw: bg,
    pngTopLeft: [10, 200, 120, 255], pngTopRight: [240, 30, 60, 255],
    pngBottomLeft: [20, 40, 220, 255], pngBottomRight: [250, 220, 30, 255],
    rightOfPng: bg,
  },
  animation: {
    frame0: square, frame40: square, left40: bg, frame80: square, left80: bg,
    frame120: square, left120: bg, frame160: square, left160: bg, textAtEnd: ink,
  },
};
const INK_PIXELS = 1680; // area of the L (816) plus the T (864)
const FRAMES = 161;
const WARM_UP = 40; // frames before wasm memory has to stop growing
// Allocated bytes move in steps of about 64 KiB (up to two seen under load), so
// allow four: a leak below about 2 KiB per frame would pass.
const HEAP_SLACK = 256 * 1024;
const MAX_TIMING_LOAD = 28;

const noPixels = /: expected .* got nothing /;
const cases = [
  ...Object.keys(expected).map((scene) => ({ name: scene, scene })),
  // reason must appear; also lists what follows from it.
  { name: "draw-nothing", scene: "rects", query: "draw-nothing",
    reason: /^solidRect: expected 224,128,32,255 got 0,0,0,255 /, also: [/: expected .* got 0,0,0,255 /] },
  { name: "wrong-colour", scene: "rects", want: { solidRect: [32, 224, 128, 255] },
    reason: /^solidRect: expected 32,224,128,255 got 224,128,32,255 /, also: [] },
  { name: "no-webgpu", scene: "rects", noWebgpu: true,
    reason: /^WebGPU unavailable$/, also: [/^no WebGPU adapter$/, noPixels] },
  { name: "software-adapter", scene: "rects",
    flags: ["--use-webgpu-adapter=swiftshader", "--enable-unsafe-swiftshader", "--enable-unsafe-webgpu"],
    reason: /^not a hardware adapter: .*swiftshader/, also: [] },
  { name: "wrong-text", scene: "text", query: "wrong-text",
    // "TL" must be seen, not merely "LT" missing: ink in the corner that L leaves open.
    reason: /^openCornerOfL: expected 32,96,160,255 got 250,250,250,255 /,
    also: [/^(stemOfL|stemOfT): expected 250,250,250,255 got 32,96,160,255 /,
      /^openCornerOfT: expected 32,96,160,255 got 250,250,250,255 /] },
  { name: "missing-font", scene: "text", query: "no-font",
    reason: /^typeface creation failed$/, also: [noPixels, /^ink: .* got nothing$/] },
  { name: "swapped-channels", scene: "images", query: "swap-channels",
    reason: /^rawTopLeft: expected 220,40,20,255 got 20,40,220,255 /,
    also: [/^raw(TopRight|BottomLeft): expected /] },
  { name: "frozen-animation", scene: "animation", query: "freeze",
    reason: /^left40: expected 32,96,160,255 got 224,128,32,255 /,
    also: [/^(frame|left)(40|80|120|160): expected /] },
  { name: "leak", scene: "animation", query: "leak",
    reason: /^wasm heap in use grew after warm-up/, also: [/^wasm memory grew after warm-up/] },
  { name: "gpu-error", scene: "animation", query: "gpu-error",
    reason: /^WebGPU error: Buffer usages must not be 0/, also: [] },
];
const selected = cases.filter((c) => !args.only || c.name === args.only);
if (!selected.length) throw new Error(`no case named ${args.only}`);
if (args.out) mkdirSync(args.out, { recursive: true });

const types = { html: "text/html", js: "text/javascript", wasm: "application/wasm" };
const served = ["graphite-picture.html", "graphite-picture.js", "graphite-picture.wasm"];
const server = createServer(async (request, response) => {
  const name = new URL(request.url, "http://127.0.0.1").pathname.slice(1);
  if (!served.includes(name)) return response.writeHead(404).end();
  response.writeHead(200, { "Content-Type": types[name.split(".").pop()] });
  response.end(await readFile(join(args.dir, name)));
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));

function judge(testCase, result, failures, loadBefore) {
  const want = { ...expected[testCase.scene], ...testCase.want };
  if (result) {
    const { adapter, samples, errors, failure, inkPixels, animation } = result;
    if (failure) failures.push(failure);
    const names = adapter && [adapter.vendor, adapter.architecture, adapter.device, adapter.description].join(" ");
    if (!adapter) failures.push("no WebGPU adapter");
    else if (adapter.isFallbackAdapter !== false || /swiftshader|llvmpipe|software|basic render/i.test(names)) {
      failures.push(`not a hardware adapter: ${JSON.stringify(adapter)}`);
    }
    for (const text of errors) failures.push(`WebGPU error: ${text}`);
    for (const line of result.console.filter((l) => /exception:|error|\[graphite\]/i.test(l))) {
      failures.push(`console: ${line}`);
    }
    for (const [name, rgba] of Object.entries(want)) {
      const got = samples?.[name]?.rgba;
      if (!got || rgba.some((c, i) => Math.abs(c - got[i]) > TOLERANCE)) {
        failures.push(`${name}: expected ${rgba} got ${got ?? "nothing"} (tolerance ${TOLERANCE})`);
      }
    }
    if (testCase.scene === "text" && inkPixels !== INK_PIXELS) {
      failures.push(`ink: expected ${INK_PIXELS} pixels got ${inkPixels ?? "nothing"}`);
    }
    if (testCase.scene === "animation") judgeAnimation(result, animation, failures, loadBefore);
  }
  return want;
}

function judgeAnimation(result, animation, failures, loadBefore) {
  if (animation?.frames !== FRAMES) {
    return failures.push(`animation drew ${animation?.frames ?? 0} frames, expected ${FRAMES}`);
  }
  const { timestamps, frameMs, heap } = animation;
  if (timestamps.some((t, i) => i && t <= timestamps[i - 1])) {
    failures.push("frames did not each get their own animation timestamp");
  }
  const warm = heap[WARM_UP];
  const later = heap.slice(WARM_UP);
  const bytes = Math.max(...later.map((h) => h.bytes));
  const inUse = Math.max(...later.map((h) => h.inUse));
  if (bytes !== warm.bytes) failures.push(`wasm memory grew after warm-up: ${warm.bytes} to ${bytes} bytes`);
  if (inUse - warm.inUse > HEAP_SLACK) {
    failures.push(`wasm heap in use grew after warm-up by ${inUse - warm.inUse} bytes`);
  }
  const load = Math.max(loadBefore, loadavg()[0]);
  const sorted = [...frameMs].sort((a, b) => a - b);
  const at = (q) => Number(sorted[Math.floor(q * (sorted.length - 1))].toFixed(3));
  result.animation = {
    frames: animation.frames,
    durationMs: timestamps.at(-1) - timestamps[0],
    memory: { warmUpFrame: WARM_UP, warmUp: warm, maxAfter: { bytes, inUse }, last: heap.at(-1),
      inUseByFrame: heap.map((h) => h.inUse).join(" ") },
    // Information only: main-thread time per frame, without the readbacks.
    frameMs: load > MAX_TIMING_LOAD ? `omitted: load ${load.toFixed(1)}`
      : { min: at(0), median: at(0.5), p95: at(0.95), max: at(1), load: Number(load.toFixed(1)) },
  };
}

async function run(testCase) {
  const profile = mkdtempSync(join(tmpdir(), "graphite-picture-"));
  const flags = [
    "--headless=new", "--remote-debugging-pipe", `--user-data-dir=${profile}`,
    "--no-first-run", "--no-default-browser-check", "--use-mock-keychain",
    "--disable-background-networking", "--disable-component-update", "--disable-sync",
  ];
  flags.push(...(testCase.flags ?? []));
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
    if (testCase.noWebgpu) {
      await send("Page.addScriptToEvaluateOnNewDocument", {
        source: "Object.defineProperty(Navigator.prototype, 'gpu', { get: () => undefined });",
      }, sessionId);
    }
    const query = `?scene=${testCase.scene}${testCase.query ? "&" + testCase.query : ""}`;
    await send("Page.navigate", {
      url: `http://127.0.0.1:${server.address().port}/graphite-picture.html${query}`,
    }, sessionId);
    // The navigation may not have committed yet, so wait for the promise to exist.
    const evaluated = await send("Runtime.evaluate", {
      expression: "new Promise((r) => { const f = () => window.pictureResult ? r(window.pictureResult) : setTimeout(f, 20); f(); })",
      awaitPromise: true, returnByValue: true,
    }, sessionId);
    result = { browser: product, ...evaluated.result.value, console: consoleLines };
    if (args.out) {
      const { data } = await send("Page.captureScreenshot", {
        clip: { x: 0, y: 0, width: 256, height: 256, scale: 1 },
      }, sessionId);
      writeFileSync(join(args.out, `${testCase.name}.png`), Buffer.from(data, "base64"));
    }
  } catch (error) {
    failures.push(error.message);
  } finally {
    send("Browser.close").catch(() => {});
    const killer = setTimeout(() => chrome.kill("SIGKILL"), 10000);
    await exited;
    clearTimeout(killer);
    rmSync(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  }
  return { result, failures };
}

const summary = [];
for (const testCase of selected) {
  const loadBefore = loadavg()[0];
  const { result, failures } = await run(testCase);
  const want = judge(testCase, result, failures, loadBefore);
  const control = Boolean(testCase.reason);
  const unexplained = control
    ? failures.filter((f) => ![testCase.reason, ...testCase.also].some((r) => r.test(f))) : failures;
  const passed = control
    ? failures.some((f) => testCase.reason.test(f)) && !unexplained.length : !failures.length;
  const report = { case: testCase.name, control, passed, failures, tolerance: TOLERANCE, expected: want, ...result };
  if (args.out) writeFileSync(join(args.out, `${testCase.name}.json`), JSON.stringify(report, null, 2) + "\n");
  summary.push({ case: testCase.name, control, passed, failures });
  console.log(`${passed ? "ok" : "FAILED"} ${control ? "control" : "scene"} ${testCase.name}`);
  for (const text of control && passed ? failures.filter((f) => testCase.reason.test(f)) : failures) {
    console.log(`    ${text}`);
  }
}
server.close();
const passed = summary.every((s) => s.passed);
if (args.out) writeFileSync(join(args.out, "summary.json"), JSON.stringify({ passed, summary }, null, 2) + "\n");
process.exit(passed ? 0 : 1);
