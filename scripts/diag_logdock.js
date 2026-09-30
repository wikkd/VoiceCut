// 训练页日志坞诊断：真实页面（127.0.0.1:8765）量布局 + 截图。
// 只读：只在浏览器本地切页/点自己新增的按钮，日志接口用 Fetch 拦截喂合成数据
// （不写服务器、不提交任务、不碰训练的 32MB 真实日志文件）。
// 用法: node scripts/diag_logdock.js [宽] [高] [项目id]
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const os = require("os");

const CHROME = "C:/Program Files/Google/Chrome/Application/chrome.exe";
const PORT = 9392;
const PROF = path.join(os.tmpdir(), "vc-cdp-logdock-" + Date.now());
const OUT = path.join(os.tmpdir(), "vc-logdock");
const W = Number(process.argv[2] || 1600);
const H = Number(process.argv[3] || 900);
const PID = process.argv[4] || "p-2228d82dc9";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 合成日志：360 行里 300 行是 tqdm/lightning 进度条，关键行只有 61 行——
// 与真实日志构成一致（实测 41.7 万行里 1.5 万行是进度条的那段更极端）。
function syntheticLog() {
  const lines = ["[21:00:00] 开始训练管线：角色=鹿目圆 exp=鹿目圆 lang=ja（筛选：排除 11 个素材）"];
  for (let i = 1; i <= 60; i++) {
    lines.push(`[21:0${i % 10}:0${i % 10}]   Epoch ${i}/15 ---------------------------- 140/140 0:00:${10 + i} • 0:00:00 1.93it/s v_num: 0.000`);
    for (let j = 0; j < 5; j++) {
      lines.push(`[21:0${i % 10}:0${i % 10}]  ${60 + j * 5}%|██████████| ${j * 28}/140 [00:${20 + j}:00<00:${40 - j},  1.93it/s]`);
    }
    lines.push(`[21:0${i % 10}:0${i % 10}] 评估 ${i}/60：CER 0.0769 · 相似度 0.6773`);
  }
  lines.push("[21:59:59] 评估汇总：CER 13.7% · 声纹相似度 0.691（5 条 val 重建）");
  return lines.join("\n");
}
const SYNTH = syntheticLog();
const SYNTH_LINES = SYNTH.split("\n").length;

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const child = spawn(CHROME, ["--headless=new", "--disable-gpu", "--no-first-run",
    "--remote-debugging-port=" + PORT, "--user-data-dir=" + PROF,
    `--window-size=${W},${H}`, "http://127.0.0.1:8765/"], { stdio: "ignore" });
  const problems = [];
  const httpFail = [];
  let intercepted = 0;
  try {
    let target = null;
    for (let i = 0; i < 40 && !target; i++) {
      try {
        const l = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
        target = l.find((t) => t.type === "page") || null;
      } catch (e) { /* 还没起来 */ }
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
      if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); return; }
      if (m.method === "Runtime.exceptionThrown") {
        problems.push("EXCEPTION: " + (m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
      }
      if (m.method === "Runtime.consoleAPICalled" && ["error", "warning"].includes(m.params.type)) {
        problems.push("CONSOLE " + m.params.type + ": " + m.params.args.map(a => a.value ?? a.description ?? "").join(" "));
      }
      if (m.method === "Network.responseReceived" && m.params.response.status >= 400) {
        httpFail.push(`${m.params.response.status} ${m.params.response.url}`);
      }
      if (m.method === "Fetch.requestPaused") {
        intercepted += 1;
        send("Fetch.fulfillRequest", {
          requestId: m.params.requestId, responseCode: 200,
          responseHeaders: [{ name: "Content-Type", value: "application/json; charset=utf-8" },
                            { name: "Cache-Control", value: "no-store" }],
          body: Buffer.from(JSON.stringify({ logs: SYNTH, path: "(synthetic)", truncated: false, size: SYNTH.length }), "utf8").toString("base64"),
        });
      }
    };
    const evalJs = async (expr, awaitPromise = true) => {
      const r = await send("Runtime.evaluate", { expression: expr, awaitPromise, returnByValue: true });
      if (r.result && r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails));
      return r.result && r.result.result ? r.result.result.value : undefined;
    };
    const shot = async (name) => {
      const r = await send("Page.captureScreenshot", { format: "png" });
      const f = path.join(OUT, name);
      fs.writeFileSync(f, Buffer.from(r.result.data, "base64"));
      return f;
    };

    await send("Runtime.enable"); await send("Log.enable"); await send("Network.enable");
    await send("Emulation.setDeviceMetricsOverride", { width: W, height: H, deviceScaleFactor: 1, mobile: false });
    // 固定到「鹿目圆」项目（新 profile 的 localStorage 是空的，否则会落到默认项目）。
    // 必须先等文档落到目标源：about:blank 上访问 localStorage 会 SecurityError。
    for (let i = 0; i < 40; i++) {
      const href = await evalJs("location.href", false);
      if (href && href.includes("127.0.0.1:8765")) break;
      await sleep(250);
    }
    await evalJs(`localStorage.setItem('vc.project.v1', ${JSON.stringify(PID)})`, false);
    await send("Page.reload");
    for (let i = 0; i < 60; i++) { if (await evalJs("!!(window.__vc && window.__vc.state && window.__vc.state.currentProject)", false)) break; await sleep(500); }
    const boot = await evalJs("({ pid: window.__vc.state.currentProject.id, name: window.__vc.state.currentProject.name })", false);
    console.log("BOOT:", JSON.stringify(boot));

    // 拦截日志接口 → 合成日志（先 enable，避免第一次轮询打到真实文件）
    await send("Fetch.enable", { patterns: [{ urlPattern: "*/api/training/roles/*/logs*" }] });
    await evalJs("window.__vc.setPage('train')", false);
    await sleep(9000);

    const measure = () => evalJs(`(() => {
      const q = (s) => document.querySelector(s);
      const rect = (s) => { const e = q(s); if (!e) return null; const r = e.getBoundingClientRect();
        return { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }; };
      const log = q('#train-log'); const logF = q('#train-log-full');
      const items = q('#train-items');
      const rows = [...document.querySelectorAll('.train-item-row')];
      const shell = (el) => el ? { w: Math.round(el.getBoundingClientRect().width), h: Math.round(el.clientHeight),
        scrollH: el.scrollHeight, lines: el.textContent.split('\\n').length,
        scrollTop: Math.round(el.scrollTop),
        atBottom: el.scrollHeight - el.scrollTop - el.clientHeight <= 24 } : null;
      return {
        viewport: { w: innerWidth, h: innerHeight },
        gridCols: getComputedStyle(q('#train-grid')).gridTemplateColumns,
        roles: rect('#train-roles'), pipeline: rect('#train-pipeline'), inspector: rect('#train-inspector'),
        inspectorOnScreen: (() => { const r = q('#train-inspector').getBoundingClientRect();
          return r.right <= innerWidth + 1 && r.width > 240; })(),
        steps: rect('#train-steps'),
        itemsBox: rect('#train-items'), itemRows: rows.length,
        rowH: rows.length ? Math.round(rows[0].getBoundingClientRect().height) : null,
        rowsClearOfEachOther: rows.length > 1 ? rows[0].getBoundingClientRect().bottom <= rows[1].getBoundingClientRect().top + 1 : null,
        itemsScrollable: items ? items.scrollHeight > items.clientHeight + 1 : null,
        dock: rect('#train-log-dock'), dockH: Math.round(q('#train-log-dock').getBoundingClientRect().height),
        queue: rect('#train-queue'),
        pageBottom: Math.round(q('#page-train').getBoundingClientRect().bottom),
        statusbarTop: Math.round(q('#statusbar').getBoundingClientRect().top),
        collapseLabel: q('#btn-log-collapse').textContent, barsLabel: q('#btn-log-bars').textContent,
        log: shell(log), logFull: shell(logF),
        logState: q('#train-log-state').textContent, logFullState: q('#train-log-full-state').textContent,
        followOn: q('#btn-log-follow').classList.contains('btn-auto-on'),
        modalOpen: !q('#modal-train-log').classList.contains('hidden'),
        logFontSize: getComputedStyle(log).fontSize,
      };
    })()`, true);

    const m0 = await measure();
    console.log(`SYNTH: 合成日志 ${SYNTH_LINES} 行（其中进度条行 300）`);
    console.log("MEASURE_默认:", JSON.stringify(m0, null, 1));
    console.log("SHOT:", await shot("01-default.png"));

    // 进度条行：关（默认）→ 开 → 关，看行数变化
    await evalJs("document.querySelector('#btn-log-bars').click()", false);
    await sleep(2800);
    const mBarsOn = await measure();
    await evalJs("document.querySelector('#btn-log-bars').click()", false);
    await sleep(2800);
    const mBarsOff = await measure();
    console.log(`BARS: 折叠态 ${mBarsOff.barsLabel} 显示 ${mBarsOff.log.lines} 行 / 可滚动=${mBarsOff.log.scrollH > mBarsOff.log.h}`
      + ` → 全量 ${mBarsOn.barsLabel} 显示 ${mBarsOn.log.lines} 行 / 可滚动=${mBarsOn.log.scrollH > mBarsOn.log.h}`);
    console.log("  状态条:", mBarsOff.logState);
    console.log("  首行:", (await evalJs("document.querySelector('#train-log').textContent.split('\\n')[0]", false)).slice(0, 80));
    console.log("  末行:", (await evalJs("document.querySelector('#train-log').textContent.split('\\n').slice(-1)[0]", false)).slice(0, 80));
    console.log("SHOT:", await shot("02-log-folded.png"));

    // 跟随：往上滚 → 自动暂停；点跟随 → 回到底部
    const scrolled = await evalJs(`(() => { const log = document.querySelector('#train-log');
      log.scrollTop = 0; log.dispatchEvent(new Event('scroll')); return Math.round(log.scrollTop); })()`, false);
    await sleep(500);
    const mScroll = await measure();
    console.log(`FOLLOW: 手动滚到顶(top=${scrolled}) → 跟随按钮=${mScroll.followOn ? "仍开" : "已自动暂停"} · 状态=${mScroll.logState}`);
    await evalJs("document.querySelector('#btn-log-follow').click()", false);
    await sleep(2900);
    const mFollowBack = await measure();
    console.log(`FOLLOW 恢复: 跟随=${mFollowBack.followOn} · 贴底=${mFollowBack.log.atBottom} · state=${mFollowBack.logState}`);
    console.log("SHOT:", await shot("03-follow-back.png"));

    // 拖动上沿：往上拖 140px → 坞变高约 140
    const grip = await evalJs("(() => { const g = document.querySelector('.log-dock-grip').getBoundingClientRect();"
      + " return { x: Math.round(g.x + g.width / 2), y: Math.round(g.y + g.height / 2) }; })()", false);
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: grip.x, y: grip.y, button: "none", buttons: 0 });
    await send("Input.dispatchMouseEvent", { type: "mousePressed", x: grip.x, y: grip.y, button: "left", buttons: 1, clickCount: 1 });
    for (let dy = 20; dy <= 140; dy += 20) {
      await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: grip.x, y: grip.y - dy, button: "left", buttons: 1 });
      await sleep(50);
    }
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: grip.x, y: grip.y - 140, button: "left", buttons: 0, clickCount: 1 });
    await sleep(400);
    const mDrag = await measure();
    console.log(`DRAG: 坞 ${m0.dockH} → ${mDrag.dockH}px（拖 140）· 素材框 ${m0.itemsBox.h} → ${mDrag.itemsBox.h}px`);
    console.log("SHOT:", await shot("04-dragged.png"));

    // 双击复位
    await evalJs(`(() => { const g = document.querySelector('.log-dock-grip');
      g.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })); })()`, false);
    await sleep(400);
    console.log(`DBLCLICK 复位: 坞高 ${(await measure()).dockH}px`);

    // 放大视图
    await evalJs("document.querySelector('#btn-log-max').click()", false);
    await sleep(800);
    const mModal = await measure();
    console.log(`MODAL: open=${mModal.modalOpen} 日志区 ${mModal.logFull.w}x${mModal.logFull.h} 行数=${mModal.logFull.lines} 状态=${mModal.logFullState}`);
    console.log("SHOT:", await shot("05-modal.png"));
    // 轮询期间放大视图也应更新（等一轮 2.5s 轮询后行数不变、贴底保持）
    await sleep(3000);
    const mModal2 = await measure();
    console.log(`MODAL 刷新后: 贴底=${mModal2.logFull.atBottom} 跟随=${mModal2.followOn}`);
    await evalJs("document.querySelector('#btn-log-full-close').click()", false);
    await sleep(300);
    console.log(`MODAL 关闭: open=${(await measure()).modalOpen}`);

    // ESC 关闭路径
    await evalJs("document.querySelector('#btn-log-max').click()", false);
    await sleep(300);
    await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
    await sleep(300);
    console.log(`ESC 关闭: open=${(await measure()).modalOpen}`);

    // 折叠 → 素材列表拿回空间
    await evalJs("document.querySelector('#btn-log-collapse').click()", false);
    await sleep(400);
    const mColl = await measure();
    console.log(`COLLAPSE: 坞高 ${mColl.dockH}（标签=${mColl.collapseLabel}）素材框 ${mDrag.itemsBox.h} → ${mColl.itemsBox.h}px`);
    console.log("SHOT:", await shot("06-collapsed.png"));
    await evalJs("document.querySelector('#btn-log-collapse').click()", false);
    await sleep(300);

    // 小窗口（半屏 / 笔记本）
    for (const [w, h] of [[1280, 720], [1024, 640]]) {
      await send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile: false });
      await sleep(900);
      const m = await measure();
      console.log(`MEASURE_${w}x${h}:`, JSON.stringify({ gridCols: m.gridCols, roles: m.roles.w, pipeline: m.pipeline.w,
        inspector: m.inspector.w, inspectorOnScreen: m.inspectorOnScreen, steps: m.steps.h, itemsBox: m.itemsBox.h,
        dockH: m.dockH, logH: m.log.h, logLines: m.log.lines, logScrollable: m.log.scrollH > m.log.h }, null, 1));
      console.log("SHOT:", await shot(`07-${w}x${h}.png`));
    }

    console.log("Fetch 拦截次数:", intercepted);
    console.log("HTTP 4xx/5xx:", httpFail.length ? httpFail : "（无）");
    console.log("PROBLEMS:", problems.length ? problems : "（无 JS 报错）");
    ws.close();
  } finally {
    child.kill();
  }
})().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });
