// 剪辑页缩放路径内存探针：真实页面（127.0.0.1:8765，只读）反复 Ctrl+滚轮缩放，
// 记录 heap / canvas / 时间轴 notch 数，验证 zoom 封顶修复后不再出现巨量渲染对象。
// 用法: node scripts/diag_zoom.js
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const CHROME = "C:/Program Files/Google/Chrome/Application/chrome.exe";
const PORT = 9394;
const PROF = path.join(os.tmpdir(), "vc-cdp-zoom-" + Date.now());
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const child = spawn(CHROME, ["--headless=new", "--disable-gpu", "--no-first-run",
    "--remote-debugging-port=" + PORT, "--user-data-dir=" + PROF,
    "--window-size=1600,900", "--enable-precise-memory-info",
    "http://127.0.0.1:8765/"], { stdio: "ignore" });
  try {
    let target = null;
    for (let i = 0; i < 40 && !target; i++) {
      try {
        const l = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
        target = l.find((t) => t.type === "page") || null;
      } catch (e) {}
      if (!target) await sleep(500);
    }
    if (!target) throw new Error("chrome 未就绪");
    const ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
    let msgId = 0; const pending = new Map();
    const send = (method, params = {}) => new Promise((res) => {
      const id = ++msgId; pending.set(id, res); ws.send(JSON.stringify({ id, method, params }));
    });
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    };
    const evalJs = async (expr, awaitPromise = true) => {
      const r = await send("Runtime.evaluate", { expression: expr, awaitPromise, returnByValue: true });
      if (r.result && r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails).slice(0, 300));
      return r.result && r.result.result ? r.result.result.value : undefined;
    };
    for (let i = 0; i < 60; i++) { if (await evalJs("!!(window.__vc && window.__vc.state && window.__vc.state.ws)", false)) break; await sleep(500); }

    const stat = () => evalJs(`(() => {
      const tl = document.querySelector('#timeline');
      const notches = tl ? tl.querySelectorAll('[part^=timeline-notch]').length : -1;
      const canvases = document.querySelectorAll('#waveform canvas').length;
      const widest = (() => { let w = 0;
        document.querySelectorAll('#waveform canvas, #timeline div').forEach(c => { const cw = c.width || c.scrollWidth || 0; if (cw > w) w = cw; });
        return w; })();
      return { heap: performance.memory.usedJSHeapSize / 1048576 | 0,
               zoom: window.__vc.state.zoomLevel, canvases, notches, widest };
    })()`, false);

    const dur = await evalJs("window.__vc.state.currentItem.duration", false);
    console.log(`当前素材时长 ${dur.toFixed(1)}s（zoom 封顶 = ${Math.min(200, Math.max(4, 80000 / dur | 0))}）`);

    // 连续放大 40 次（模拟按住 Ctrl+滚轮）：走真实快捷键路径 Ctrl+=（app.js keydown）
    for (let i = 0; i < 40; i++) {
      await send("Input.dispatchKeyEvent", { type: "keyDown", key: "=", code: "Equal",
        windowsVirtualKeyCode: 187, modifiers: 2 });
      await send("Input.dispatchKeyEvent", { type: "keyUp", key: "=", code: "Equal", windowsVirtualKeyCode: 187, modifiers: 2 });
      await sleep(60);
    }
    await sleep(1200);
    const sMax = await stat();
    console.log(`放大 40 后: heap=${sMax.heap}MB zoom=${sMax.zoom} canvases=${sMax.canvases} notches=${sMax.notches} widestNode=${sMax.widest}px`);
    if (sMax.widest > 0) console.log(`  最大节点宽 ${sMax.widest}px（修复前同场景可达数百万 px）`);

    // 再缩小回 0（Ctrl+- 快捷键路径）
    for (let i = 0; i < 40; i++) {
      await send("Input.dispatchKeyEvent", { type: "keyDown", key: "-", code: "Minus",
        windowsVirtualKeyCode: 189, modifiers: 2 });
      await send("Input.dispatchKeyEvent", { type: "keyUp", key: "-", code: "Minus", windowsVirtualKeyCode: 189, modifiers: 2 });
      await sleep(40);
    }
    await sleep(800);
    const sMin = await stat();
    console.log(`缩小 40 后: heap=${sMin.heap}MB zoom=${sMin.zoom} notches=${sMin.notches}`);
    ws.close();
  } finally {
    child.kill();
  }
})().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });
