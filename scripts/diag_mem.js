// 剪辑页内存探针：真实页面（127.0.0.1:8765，只读）反复切换素材 N 轮，
// 每轮记录 performance.memory.usedJSHeapSize / DOM 节点数 / canvas 数 / audio 数，
// 定位「剪辑中崩溃（STATUS_BREAKPOINT）」的内存来源。不提交任何写请求。
// 用法: node scripts/diag_mem.js [轮数=24]
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const CHROME = "C:/Program Files/Google/Chrome/Application/chrome.exe";
const PORT = 9393;
const PROF = path.join(os.tmpdir(), "vc-cdp-mem-" + Date.now());
const ROUNDS = Number(process.argv[2] || 24);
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
      if (r.result && r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails).slice(0, 400));
      return r.result && r.result.result ? r.result.result.value : undefined;
    };
    const snap = () => evalJs(`(async () => {
      const count = (sel) => document.querySelectorAll(sel).length;
      let audioBuf = 0;
      document.querySelectorAll("audio, video").forEach(a => {
        try { audioBuf += a.buffered.length ? Array.from({length: a.buffered.length}, (_, i) => a.buffered.end(i) - a.buffered.start(i)).reduce((x,y)=>x+y,0) : 0; } catch(e) {}
      });
      const mem = performance.memory ? { used: performance.memory.usedJSHeapSize, limit: performance.memory.jsHeapSizeLimit } : null;
      return {
        mem, dom: document.getElementsByTagName("*").length,
        canvas: count("canvas"), audio: count("audio"), video: count("video"),
        shadowRoots: (() => { let n = 0; const walk = (el) => { if (el.shadowRoot) { n++; el.shadowRoot.querySelectorAll("*").forEach(walk); } el.childNodes.forEach(c => c.nodeType===1 && walk(c)); }; walk(document.body); return n; })(),
        audioBufferedSec: Math.round(audioBuf),
        item: (window.__vc && window.__vc.state.currentItem || {}).id || null,
      };
    })()`, true);

    for (let i = 0; i < 60; i++) { if (await evalJs("!!(window.__vc && window.__vc.state && window.__vc.state.items && window.__vc.state.items.length)", false)) break; await sleep(500); }
    const itemCount = await evalJs("window.__vc.state.items.length", false);
    console.log(`items: ${itemCount} · 轮数: ${ROUNDS}`);
    const rows = [];
    rows.push({ round: 0, ...(await snap()) });
    const ids = await evalJs("window.__vc.state.items.map(i => i.id)", false);
    for (let r = 1; r <= ROUNDS; r++) {
      const id = ids[r % ids.length];
      await evalJs(`(async () => { const it = window.__vc.state.items.find(i => i.id === ${JSON.stringify(id)});
        await window.__vc.selectItem(it); })()`, true);
      await sleep(1200);   // 让解码/渲染稳定
      const s = await snap();
      rows.push({ round: r, id, ...(s) });
      console.log(`#${String(r).padStart(2)} heap=${(s.mem.used/1048576).toFixed(0)}MB dom=${s.dom} canvas=${s.canvas} audio=${s.audio} buf=${s.audioBufferedSec}s item=${(id||"").slice(-6)}`);
    }
    // 泄漏判定：前 3 轮均值 vs 后 3 轮均值
    const head = rows.slice(1, 4), tail = rows.slice(-3);
    const avg = (arr, k) => arr.reduce((x, r) => x + r[k], 0) / arr.length;
    console.log("\n==== 判定 ====");
    console.log(`heap: ${avg(head, "mem").used / 1048576 | 0}MB → ${avg(tail, "mem").used / 1048576 | 0}MB`);
    console.log(`dom : ${avg(head, "dom") | 0} → ${avg(tail, "dom") | 0}`);
    console.log(`canvas: ${avg(head, "canvas") | 0} → ${avg(tail, "canvas") | 0}`);
    console.log(`audio: ${avg(head, "audio") | 0} → ${avg(tail, "audio") | 0}`);
    console.log(`heapLimit: ${(rows[0].mem.limit / 1073741824).toFixed(2)} GB`);
    ws.close();
  } finally {
    child.kill();
  }
})().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });
