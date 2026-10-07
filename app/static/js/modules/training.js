// VoiceCut 前端 — 训练交付页（GPT-SoVITS 管线：导出/预处理/S2/S1/试听）
// 由 createTraining(ctx) 创建；ctx 注入共享依赖（util + state + 主流程 trackTask），
// 避免与主流程模块形成循环 import。返回的 API 供 setPage / window.__vc 使用。
export function createTraining(ctx) {
  const { $, esc, ico, shortName, fmtDur, api, state, toast, trackTask } = ctx;

  // ── 训练交付页 ──
  const train = { roles: [], selected: null, settings: null, logTimer: null,
                  webui: { running: false, port: 9874 } };
  function trainRoleSel() { return train.roles.find(r => r.id === train.selected) || null; }

  async function loadTraining(full) {
    try {
      // 跟随剪辑页当前项目——不传 pid 后端会落到默认项目，角色池就和剪辑页对不上了
      const pid = state.currentProject ? state.currentProject.id : "";
      const j = await api("/api/training/status"
        + (pid ? `?project_id=${encodeURIComponent(pid)}` : ""));
      train.roles = j.roles || [];
      train.settings = j.settings || {};
      train.webui = j.webui || { running: false, port: 9874 };
      const gpuEl = $("#train-gpu-state");
      if (gpuEl) gpuEl.textContent = j.api && j.api.running ? "推理服务运行中 (端口 " + j.api.port + ")" : "推理服务未启动";
      renderWebuiState();
      renderTrainRoles();
      renderTrainQueue();
      if (!train.selected || !train.roles.find(rr => rr.id === train.selected)) {
        // 默认选第一个**有片段**的角色：旧识别残留的空角色（0 片段）没有任何
        // 可筛素材，选中只会看到「该角色还没有分配片段的素材」，像筛选坏了
        const best = train.roles.find(rr => (rr.clips || 0) > 0) || train.roles[0] || null;
        train.selected = best ? best.id : null;
        full = true;
      }
      renderTrainPipeline();
      if (full) renderTrainInspector();
    } catch (e) {
      const box = $("#train-role-list");
      if (box) box.innerHTML = '<div class="muted pad">训练状态加载失败: ' + esc(e.message) + '</div>';
    }
  }

  function renderTrainRoles() {
    const box = $("#train-role-list");
    if (!box) return;
    box.innerHTML = "";
    if (!train.roles.length) {
      box.innerHTML = '<div class="muted pad">项目里还没有角色。先导入素材并在「剪辑」页执行「识别说话人」（项目级分析），再回到这里训练。</div>';
      return;
    }
    // 有片段的角色排前面（按片段数降序），旧识别残留的 0 片段角色沉底置灰——
    // 否则空角色把真角色压到列表底部，训练页像「无法筛选素材」
    const ordered = [...train.roles].sort((a, b) => (b.clips || 0) - (a.clips || 0));
    ordered.forEach(r => {
      const empty = !(r.clips || 0);
      const card = document.createElement("div");
      card.className = "train-role-card" + (empty ? " empty" : "")
        + (r.id === train.selected ? " active" : "");
      const w = r.weights || {};
      const tags = [];
      tags.push(`<span class="tag">${r.clips} 片段 · ${fmtDur(r.duration)}</span>`);
      if (empty) tags.push('<span class="tag warn">无片段</span>');
      if (r.dataset && r.dataset.exists) tags.push(`<span class="tag ${r.dataset.preprocessed ? "ok" : "warn"}">${r.dataset.preprocessed ? "已预处理" : "已导出"}</span>`);
      if (w.gpt && w.sovits) tags.push('<span class="tag ok">已训练</span>');
      if (r.pipeline && r.pipeline.running) tags.push('<span class="tag run">训练中</span>');
      card.innerHTML = `<div class="train-role-name"><span class="train-role-dot" style="background:${esc(r.color)}"></span>${esc(r.name)}</div>
        <div class="train-role-meta">${tags.join("")}</div>`;
      card.addEventListener("click", () => {
        train.selected = r.id;
        renderTrainRoles(); renderTrainPipeline(); renderTrainInspector();
      });
      box.appendChild(card);
    });
  }

  function renderTrainQueue() {
    const box = $("#train-queue-items");
    if (!box) return;
    const running = train.roles.filter(r => r.pipeline && r.pipeline.running);
    if (!running.length) { box.textContent = "暂无排队任务"; box.className = "muted"; return; }
    box.className = "";
    box.innerHTML = "";
    running.forEach(r => {
      const chip = document.createElement("span");
      chip.className = "queue-chip";
      chip.innerHTML = `<span class="qc-dot" style="background:${esc(r.color)}"></span>${esc(r.name)} 训练中`;
      box.appendChild(chip);
    });
  }

  function renderTrainPipeline() {
    const title = $("#train-pipeline-title");
    const stepsBox = $("#train-steps");
    const infoBox = $("#train-dataset-info");
    const logBox = $("#train-log");
    if (!title || !stepsBox || !infoBox || !logBox) return;
    const r = trainRoleSel();
    if (!r) {
      title.textContent = "— 选择左侧角色 —";
      stepsBox.innerHTML = ""; infoBox.innerHTML = "";
      const ib = $("#train-items"); if (ib) ib.innerHTML = "";
      logView.exp = null;
      setLogRaw("", LOG_EMPTY);
      stopTrainLogPoll();
      const noRoleBtn = $("#btn-train-run");
      if (noRoleBtn) { noRoleBtn.disabled = true; noRoleBtn.textContent = "开始训练"; }
      return;
    }
    const w = r.weights || {};
    const ds = r.dataset || {};
    const running = !!(r.pipeline && r.pipeline.running);
    title.textContent = "管线 · " + r.name + (running ? "（训练中）" : "");
    infoBox.innerHTML = [
      `角色 <b>${esc(r.name)}</b>`,
      `片段 <b>${r.clips}</b>`,
      `总时长 <b>${fmtDur(r.duration)}</b>`,
      `语言 <b>${esc(r.language)}</b>`,
      `exp <b>${esc(r.exp)}</b>`,
      ds.dir ? `数据集 <b title="${esc(ds.dir)}">${esc(shortName(ds.dir, 46))}</b>` : "数据集 未导出",
    ].join(" · ");
    const steps = [
      { name: "⓪ 训练质检", state: "idle",
        desc: "人声提纯 → 降噪 → 高质量识别 → 评分（导出自动改用提纯音频）", act: "quality" },
      { name: "① 导出数据集", state: ds.exists ? (ds.list_lines ? "ok" : "warn") : "idle",
        desc: ds.exists ? `已导出 ${ds.wavs} wav / ${ds.list_lines} 条 list` : "未导出", act: "export" },
      { name: "② 预处理(文本/SSL/语义)", state: ds.preprocessed ? "ok" : "idle",
        desc: ds.preprocessed ? "2-name2text/3-bert/4-cnhubert/5-wav32k/6-name2semantic 已生成" : "未预处理", act: "preprocess" },
      { name: "③ SoVITS 训练 (S2)", state: w.sovits ? "ok" : "idle",
        desc: w.sovits ? shortName(w.sovits, 56) : "未训练", act: "train-s2" },
      { name: "④ GPT 训练 (S1)", state: w.gpt ? "ok" : "idle",
        desc: w.gpt ? shortName(w.gpt, 56) : "未训练", act: "train-s1" },
    ];
    stepsBox.innerHTML = "";
    steps.forEach(st => {
      const card = document.createElement("div");
      card.className = "step-card";
      card.innerHTML = `<span class="st-name">${st.name}</span>
        <span class="st-state ${st.state}">${st.state === "ok" ? ico("ok") + esc(st.desc) : esc(st.desc)}</span>
        <span class="st-actions"><button class="btn primary" data-step="${st.act}" ${running ? "disabled" : ""}>${st.state === "ok" ? "重跑" : "执行"}</button></span>`;
      card.querySelector("button").addEventListener("click", () => startTrain(st.act));
      stepsBox.appendChild(card);
    });
    const runBtn = $("#btn-train-run");   // 静态元素，钉在标题栏（见 index.html）
    if (runBtn) { runBtn.disabled = running; runBtn.textContent = running ? "训练中" : "开始训练"; }
    renderTrainItems();
    if (running) {
      pollTrainLog(r.pipeline.task_id, r.exp);
      // 只在切换角色时清空：页面每 8s 刷新一次，若无条件写占位文本，日志会被
      // 反复抹掉再填回来（2.5s 轮询的日志区每 8s 闪一次并且滚回顶部）。
      if (logView.exp !== r.exp) { logView.exp = r.exp; setLogRaw("", `（${r.name} 训练中，日志加载中…）`); }
    } else { stopTrainLogPoll(); loadTrainLog(r.exp); }
  }

  function renderTrainItems() {
    const box = $("#train-items");
    if (!box) return;
    const r = trainRoleSel();
    const items = (r && r.items) || [];
    if (!items.length) {
      box.innerHTML = '<div class="muted" style="font-size:12px;padding:2px 0">该角色还没有分配片段的素材</div>';
      return;
    }
    box.innerHTML = "";
    items.forEach(it => {
      const row = document.createElement("label");
      row.className = "train-item-row" + (it.excluded ? " off" : "");
      row.title = it.id;
      const qBadge = it.avg_q != null
        ? ` · <span class="ti-q">${Math.round(it.avg_q)}分</span>` : "";
      row.innerHTML = `<input type="checkbox" ${it.excluded ? "" : "checked"}>
        <span class="ti-name">${esc(it.name || it.id)}</span>
        <span class="ti-meta">${it.clips} 片段 · ${fmtDur(it.duration)}${qBadge}</span>`;
      row.querySelector("input").addEventListener("change", async (ev) => {
        const wantOn = ev.target.checked;
        it.excluded = !wantOn;
        row.classList.toggle("off", !wantOn);
        try {
          // 单素材增量：与服务器已存清单合并。不再全量替换——8s 轮询重渲染
          // 期间点第二个勾、或多开页面时，旧快照整单 POST 会把新勾选抹掉
          // （「勾选后自动取消」的根因）。
          await api(`/api/training/roles/${r.id}/items`, { method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ project_id: state.currentProject ? state.currentProject.id : null,
                                   item_id: it.id, excluded: !wantOn }) });
          await loadTraining(false);   // 刷新过滤后的片段/时长统计
        } catch (e) {
          toast("保存筛选失败: " + e.message, 6000);
          it.excluded = !wantOn;       // 失败回滚 UI
          row.classList.toggle("off", it.excluded);
          row.querySelector("input").checked = !it.excluded;
        }
      });
      box.appendChild(row);
    });
  }

  function stopTrainLogPoll() { if (train.logTimer) { clearInterval(train.logTimer); train.logTimer = null; } }
  function loadTrainLog(exp) {
    api(`/api/training/roles/x/logs?exp=${encodeURIComponent(exp)}`).then(j => {
      logView.exp = exp;
      setLogRaw(j.logs || "");
    }).catch(() => {});
  }
  function pollTrainLog(taskId, exp) {
    stopTrainLogPoll();
    loadTrainLog(exp);
    train.logTimer = setInterval(() => {
      loadTrainLog(exp);
      const r = trainRoleSel();
      if (!r || !(r.pipeline && r.pipeline.running)) stopTrainLogPoll();
    }, 2500);
  }

  // ── 管线日志坞（底部停靠：拖高 / 折叠 / 放大 / 过滤进度行） ──
  // S2/S1 阶段的日志 95% 是 tqdm 与 lightning 的进度条行（实测一次训练 41.7 万行
  // 里 1.5 万行是进度条，尾部几百行几乎全是它），直接铺进 DOM 既看不清也白占宽度。
  // 所以默认只显示关键行 + 最后一条进度读数，「进度条行」按钮可切回全量。
  const LOG_LS = { h: "vc.trainlog.h", follow: "vc.trainlog.follow",
                   bars: "vc.trainlog.bars", collapsed: "vc.trainlog.collapsed" };
  const LOG_DEFAULT_H = 200;
  const LOG_EMPTY = "（选择角色后显示管线日志）";
  const LOG_BAR_RE = /\d+%\|.*\|\s*\d+\/\d+|it\/s|s\/it|^\[\d\d:\d\d:\d\d\]\s*Epoch \d+\/\d+.*\d+:\d\d:\d\d/;
  const logView = { raw: "", text: "", exp: null, follow: true, bars: false,
                    collapsed: false, emptyText: LOG_EMPTY };
  function lsGet(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (e) { return d; } }
  function lsSet(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* 隐私模式忽略 */ } }
  logView.follow = lsGet(LOG_LS.follow, "1") !== "0";
  logView.bars = lsGet(LOG_LS.bars, "0") === "1";
  logView.collapsed = lsGet(LOG_LS.collapsed, "0") === "1";

  function logEls() { return ["#train-log", "#train-log-full"].map(s => $(s)).filter(Boolean); }
  function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight <= 24; }

  // 折叠进度行：最后一条保留——它是「现在跑到哪了」的直观读数（气泡里另有百分比）
  function foldProgress(raw) {
    const lines = raw.split("\n");
    if (logView.bars || lines.length < 3) return { text: raw, hidden: 0 };
    const keep = [], bars = [];
    lines.forEach((ln, i) => (LOG_BAR_RE.test(ln) ? bars : keep).push(i));
    if (!bars.length) return { text: raw, hidden: 0 };
    const show = new Set(keep.concat(bars[bars.length - 1]));
    const head = bars.length > 1
      ? `…（本段折叠 ${bars.length - 1} 行进度输出，点「进度条行」看全量）\n` : "";
    return { text: head + lines.filter((_, i) => show.has(i)).join("\n"), hidden: bars.length };
  }

  function renderLog() {
    const v = foldProgress(logView.raw);
    logView.text = logView.raw ? v.text : logView.emptyText;
    const state = (logView.raw
        ? (logView.follow ? "跟随最新" : "已暂停跟随（滚回底部恢复）")
          + (v.hidden ? ` · 已折叠 ${v.hidden} 行进度` : "")
          + ` · ${logView.text.split("\n").length} 行`
        : logView.emptyText);
    logEls().forEach(el => {
      const stick = logView.follow || nearBottom(el);
      const top = el.scrollTop;
      if (el.textContent !== logView.text) el.textContent = logView.text;
      el.classList.toggle("placeholder", !logView.raw);
      el.scrollTop = stick ? el.scrollHeight : top;
    });
    ["#train-log-state", "#train-log-full-state"].forEach(sel => {
      const el = $(sel); if (el) el.textContent = state;
    });
    syncLogButtons();
  }

  function syncLogButtons() {
    ["#btn-log-follow", "#btn-log-full-follow"].forEach(sel => {
      const b = $(sel); if (b) b.classList.toggle("btn-auto-on", logView.follow);
    });
    ["#btn-log-bars", "#btn-log-full-bars"].forEach(sel => {
      const b = $(sel); if (b) b.textContent = logView.bars ? "进度条行：显示" : "进度条行";
    });
    const cb = $("#btn-log-collapse");
    if (cb) cb.textContent = logView.collapsed ? "展开" : "折叠";
    const dock = $("#train-log-dock");
    if (dock) dock.classList.toggle("collapsed", logView.collapsed);
  }

  function setLogRaw(raw, emptyText) {
    logView.raw = raw || "";
    if (emptyText != null) logView.emptyText = emptyText;
    renderLog();
  }
  function setLogFollow(on) {
    logView.follow = !!on;
    lsSet(LOG_LS.follow, logView.follow ? "1" : "0");
    logEls().forEach(el => { if (logView.follow) el.scrollTop = el.scrollHeight; });
    renderLog();
  }
  function toggleLogBars() {
    logView.bars = !logView.bars;
    lsSet(LOG_LS.bars, logView.bars ? "1" : "0");
    renderLog();
  }
  function toggleLogCollapse() {
    logView.collapsed = !logView.collapsed;
    lsSet(LOG_LS.collapsed, logView.collapsed ? "1" : "0");
    syncLogButtons();
  }
  function openLogModal() {
    const m = $("#modal-train-log");
    if (!m) return;
    m.classList.remove("hidden");
    renderLog();
    if (logView.follow) logEls().forEach(el => { el.scrollTop = el.scrollHeight; });
  }
  async function copyLog() {
    const text = logView.text || "";
    if (!text) { toast("日志为空"); return; }
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制 ${text.split("\n").length} 行日志`);
    } catch (e) {
      const ta = document.createElement("textarea");   // 剪贴板 API 不可用时的兜底
      ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); toast("已复制日志"); }
      catch (e2) { toast("复制失败，请手动选择文本复制", 6000); }
      ta.remove();
    }
  }

  // 每个日志容器各自记滚动位置：谁被手动翻走谁暂停跟随，另一侧不受影响
  logEls().forEach(el => el.addEventListener("scroll", () => {
    const bottom = nearBottom(el);
    if (bottom === logView.follow) return;
    setLogFollow(bottom);
  }));

  // 拖动上沿调高度（双击复位）；高度记忆在 localStorage，刷新后不变
  (function bindLogGrip() {
    const dock = $("#train-log-dock"), grip = dock && dock.querySelector(".log-dock-grip");
    if (!dock || !grip) return;
    const saved = Number(lsGet(LOG_LS.h, "0"));
    if (saved > 0) dock.style.height = clampLogH(saved) + "px";
    function clampLogH(h) {
      return Math.max(60, Math.min(h, Math.max(120, window.innerHeight - 260)));
    }
    let drag = null;
    grip.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      grip.setPointerCapture(e.pointerId);
      grip.classList.add("active");
      drag = { y: e.clientY, h: dock.getBoundingClientRect().height };
      if (logView.collapsed) toggleLogCollapse();
      const onMove = (ev) => {
        if (!drag) return;
        dock.style.height = clampLogH(drag.h - (ev.clientY - drag.y)) + "px";
      };
      const onUp = () => {
        grip.classList.remove("active");
        grip.removeEventListener("pointermove", onMove);
        if (drag) lsSet(LOG_LS.h, String(Math.round(dock.getBoundingClientRect().height)));
        drag = null;
      };
      grip.addEventListener("pointermove", onMove);
      grip.addEventListener("pointerup", onUp);
      grip.addEventListener("pointercancel", onUp);
    });
    grip.addEventListener("dblclick", () => {
      dock.style.height = LOG_DEFAULT_H + "px";
      lsSet(LOG_LS.h, String(LOG_DEFAULT_H));
    });
  })();

  const logMaxBtn = $("#btn-log-max"); if (logMaxBtn) logMaxBtn.addEventListener("click", openLogModal);
  const logCopyBtn = $("#btn-log-copy"); if (logCopyBtn) logCopyBtn.addEventListener("click", copyLog);
  const logFollowBtn = $("#btn-log-follow"); if (logFollowBtn) logFollowBtn.addEventListener("click", () => setLogFollow(!logView.follow));
  const logBarsBtn = $("#btn-log-bars"); if (logBarsBtn) logBarsBtn.addEventListener("click", toggleLogBars);
  const logCollBtn = $("#btn-log-collapse"); if (logCollBtn) logCollBtn.addEventListener("click", toggleLogCollapse);
  const logFullCopy = $("#btn-log-full-copy"); if (logFullCopy) logFullCopy.addEventListener("click", copyLog);
  const logFullFollow = $("#btn-log-full-follow"); if (logFullFollow) logFullFollow.addEventListener("click", () => setLogFollow(!logView.follow));
  const logFullBars = $("#btn-log-full-bars"); if (logFullBars) logFullBars.addEventListener("click", toggleLogBars);
  const logFullClose = $("#btn-log-full-close"); if (logFullClose) logFullClose.addEventListener("click", () => {
    const m = $("#modal-train-log"); if (m) m.classList.add("hidden");
  });
  document.addEventListener("keydown", (e) => {
    const m = $("#modal-train-log");
    if (e.key === "Escape" && m && !m.classList.contains("hidden")) m.classList.add("hidden");
  });
  syncLogButtons();

  function trainBody() {
    const r = trainRoleSel();
    const pick = (s) => { const el = $(s); return el ? el.value : null; };
    return {
      project_id: state.currentProject ? state.currentProject.id : null,
      language: pick("#tf-language") || "ja",
      epochs_s1: pick("#tf-epochs-s1") ? Number(pick("#tf-epochs-s1")) : null,
      epochs_s2: pick("#tf-epochs-s2") ? Number(pick("#tf-epochs-s2")) : null,
      batch_s2: pick("#tf-batch-s2") ? Number(pick("#tf-batch-s2")) : null,
      val_ratio: Number(pick("#tf-val") || 0) || 0,
      version: pick("#tf-version") || undefined,
      exp_name: (pick("#tf-exp") || "").trim() || (r ? r.exp : ""),
    };
  }

  async function startTrain(stage) {
    const r = trainRoleSel();
    if (!r) return toast("请先选择角色");
    const body = trainBody();
    let url = `/api/training/roles/${r.id}/pipeline`;
    // quality（训练前质检链）只在一键全链 / 单独质检时开启；单阶段执行不质检
    if (stage === "pipeline") Object.assign(body, { quality: true, export: true, preprocess: true, train_s2: true, train_s1: true });
    else if (stage === "quality") Object.assign(body, { quality: true, export: false, preprocess: false, train_s2: false, train_s1: false });
    else if (stage === "export") Object.assign(body, { quality: false, export: true, preprocess: false, train_s2: false, train_s1: false });
    else if (stage === "preprocess") { url = `/api/training/roles/${r.id}/preprocess`; Object.assign(body, { export: true }); }
    else if (stage === "train-s2") url = `/api/training/roles/${r.id}/train-s2`;
    else if (stage === "train-s1") url = `/api/training/roles/${r.id}/train-s1`;
    toast("提交训练任务…");
    try {
      const j = await api(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (j.task_id) {
        // quiet：训练不锁界面——训练吃的是导出快照，剪辑页的编辑只进数据库、
        // 下次训练自动纳入，两者互不干扰；进度走左下气泡 + 训练页日志框。
        trackTask(j.task_id, async (result) => {
          toast("训练管线完成：" + ((result && result.exp) || ""));
          stopTrainLogPoll();
          await loadTraining(true);
        }, { quiet: true });
        pollTrainLog(j.task_id, j.exp || r.exp);
        await loadTraining();
      } else toast("已提交");
    } catch (e) { toast("提交训练失败: " + e.message, 6000); }
  }

  function renderTrainInspector() {
    const r = trainRoleSel();
    const cfgBox = $("#train-config-form");
    const infBox = $("#train-infer-panel");
    if (!cfgBox || !infBox) return;
    const s = train.settings || {};
    cfgBox.innerHTML = `
      <label>语言
        <select id="tf-language">
          <option value="ja" ${s.language === "ja" ? "selected" : ""}>ja（日语）</option>
          <option value="zh" ${s.language === "zh" ? "selected" : ""}>zh（中文）</option>
          <option value="en" ${s.language === "en" ? "selected" : ""}>en（英语）</option>
        </select>
      </label>
      <label>GPT-SoVITS 根目录 <input id="tf-root" type="text" value="${esc(s.root || "")}"></label>
      <label>解释器 <input id="tf-python" type="text" value="${esc(s.python || "")}" title="留空=自动探测"></label>
      <label>推理端口 <input id="tf-port" type="number" value="${s.api_port || 9880}"></label>
      <label>底模版本
        <select id="tf-version" title="v2ProPlus 音质最好（需已下载对应预训练模型）；切换后需重新预处理+重训">
          ${["v2", "v2Pro", "v2ProPlus", "v3", "v4"].map(v => `<option value="${v}" ${s.version === v ? "selected" : ""}>${v}</option>`).join("")}
        </select>
      </label>
      <label>S1 训练轮数 <input id="tf-epochs-s1" type="number" value="${s.epochs_s1 || ""}" placeholder="默认用模板"></label>
      <label>S2 训练轮数 <input id="tf-epochs-s2" type="number" value="${s.epochs_s2 || ""}" placeholder="默认用模板"></label>
      <label>S2 批大小 <input id="tf-batch-s2" type="number" min="1" max="64" value="${s.batch_s2 || ""}" placeholder="默认 16" title="16GB 显存：v2/v3 建议 ≤16，v2Pro/v2ProPlus 建议 ≤8（工作集 ~12GB，贴顶会触发 WDDM 换页拖慢数倍）"></label>
      <label>验证集
        <select id="tf-val">
          <option value="0" ${s.val_ratio === 0 ? "selected" : ""}>不分</option>
          <option value="0.05" ${s.val_ratio === 0.05 || s.val_ratio == null ? "selected" : ""}>5%（默认）</option>
          <option value="0.1" ${s.val_ratio === 0.1 ? "selected" : ""}>10%</option>
          <option value="0.2" ${s.val_ratio === 0.2 ? "selected" : ""}>20%</option>
        </select>
      </label>
      <label>导出最低清晰度分
        <input id="tf-min-score" type="number" min="0" max="100" step="1"
               value="${Number(s.min_score || 0)}"
               title="0=不过滤；质检评分低于该分的片段不进训练集">
      </label>
      <label>质检识别模型
        <select id="tf-hq-model">
          <option value="large-v3" ${s.hq_model !== "medium" ? "selected" : ""}>large-v3（最高质量，首次需下载）</option>
          <option value="medium" ${s.hq_model === "medium" ? "selected" : ""}>medium（更快）</option>
        </select>
      </label>
      <label>质检更新自动文本
        <select id="tf-hq-retext">
          <option value="1" ${s.hq_retext !== false ? "selected" : ""}>开（已锁定片段不受影响）</option>
          <option value="0" ${s.hq_retext === false ? "selected" : ""}>关（只评分，不改文本）</option>
        </select>
      </label>
      <label>exp 名（可选覆盖） <input id="tf-exp" type="text" value="" placeholder="${r ? esc(r.exp) : ""}"></label>
      <label>IndexTTS 根目录 <input id="tf-ix-root" type="text" value="${esc(s.indextts_root || "")}" title="IndexTTS-2.5 仓库（混合策略中文引擎）；留空=自动探测 index-tts/"></label>
      <label>IndexTTS 解释器 <input id="tf-ix-python" type="text" value="${esc(s.indextts_python || "")}" title="index-tts 专属 venv 的 python（py3.11 + torch cu128）；留空=自动探测"></label>
      <button id="btn-train-save-cfg" class="btn">保存配置</button>
    `;
    const saveBtn = $("#btn-train-save-cfg");
    if (saveBtn) saveBtn.addEventListener("click", saveTrainConfig);

    if (!r) { infBox.innerHTML = '<div class="muted pad">先选择角色</div>'; return; }
    const refs = (r.dataset && r.dataset.clips) || [];
    const trained = !!(r.weights && r.weights.gpt && r.weights.sovits);
    infBox.innerHTML = `
      <label>参考片段
        <select id="tf-ref">${refs.length ? refs.map((c, i) => `<option value="${i}">${esc(c.wav)}</option>`).join("") : '<option value="">（无导出片段）</option>'}</select>
      </label>
      <label>合成文本 <textarea id="tf-text" placeholder="输入要合成的文本…"></textarea></label>
      <label>合成语言
        <select id="tf-infer-language" title="合成文本的语言；参考音频与提示文本保持日语原文（跨语合成，中文输出会带日语腔）">
          <option value="ja">ja（日语）</option>
          <option value="zh">zh（中文·跨语）</option>
          <option value="en">en（英语·跨语）</option>
        </select>
      </label>
      <label>合成引擎
        <select id="tf-infer-engine" title="自动=中文走 IndexTTS-2.5（母语级韵律）、日/英走 GPT-SoVITS（本尊音色）">
          <option value="auto">自动（中文 IndexTTS·日/英 GPT-SoVITS）</option>
          <option value="gptsovits">仅 GPT-SoVITS</option>
          <option value="indextts">仅 IndexTTS-2.5</option>
        </select>
      </label>
      <label>择优合成
        <select id="tf-best-of-n" title="生成多个候选自动挑最好（CER+音质打分）；N 越大越慢">
          <option value="1">关闭（单次）</option>
          <option value="3">3 候选</option>
          <option value="5">5 候选</option>
        </select>
      </label>
      <button id="btn-train-infer" class="btn primary" ${trained ? "" : "disabled"}>合成试听</button>
      <button id="btn-train-stream" class="btn" ${trained ? "" : "disabled"} title="长文本 2~3 句一段逐段合成，第一段就绪即开始播放">流式合成</button>
      <audio id="train-infer-audio" class="train-infer-audio" controls hidden></audio>
      <div id="stream-status" class="infer-ref" hidden></div>
      <a id="stream-full" class="btn" hidden>下载整段 full.wav</a>
      <div class="infer-ref">${trained ? "" : "需要先训练出 GPT + SoVITS 权重才能试听"}</div>
      <details class="batch-infer-panel" ${trained ? "" : "disabled"}>
        <summary>批量合成（配音导出）</summary>
        <label>合成语言
          <select id="tf-batch-language" title="合成文本的语言；参考音频与提示文本保持日语原文（跨语合成，中文输出会带日语腔）">
            <option value="ja">ja（日语）</option>
            <option value="zh">zh（中文·跨语）</option>
            <option value="en">en（英语·跨语）</option>
          </select>
        </label>
        <label>合成引擎
          <select id="tf-batch-engine" title="自动=中文句走 IndexTTS-2.5、日/英句走 GPT-SoVITS（混合批量逐句分派）">
            <option value="auto">自动（中文 IndexTTS·日/英 GPT-SoVITS）</option>
            <option value="gptsovits">仅 GPT-SoVITS</option>
            <option value="indextts">仅 IndexTTS-2.5</option>
          </select>
        </label>
        <label>台词列表 <textarea id="tf-batch-texts" rows="6" placeholder="每行一句，最多 200 句"></textarea></label>
        <button id="btn-batch-infer" class="btn">开始批量合成</button>
        <div id="batch-infer-status" class="infer-ref"></div>
        <a id="batch-infer-zip" class="btn" hidden>下载 zip</a>
      </details>
    `;
    const inferBtn = $("#btn-train-infer");
    if (inferBtn) inferBtn.addEventListener("click", doInfer);
    const streamBtn = $("#btn-train-stream");
    if (streamBtn) streamBtn.addEventListener("click", doStreamInfer);
    const batchBtn = $("#btn-batch-infer");
    if (batchBtn) batchBtn.addEventListener("click", doBatchInfer);
  }

  // ── 流式合成：分段即就绪即播 ──────────────────────────────
  // 播放队列状态（与角色无关的模块级状态；重开一次合成即重置）
  let streamQueue = [];      // 待播放的 {url, text}（按 index 序）
  let streamPlaying = false;
  let streamSeenIdx = 0;     // 已入队到的 index

  async function doStreamInfer() {
    const r = trainRoleSel();
    if (!r) return;
    const textEl = $("#tf-text");
    const text = textEl ? textEl.value.trim() : "";
    if (!text) return toast("请输入合成文本（长段对话适合流式）");
    const btn = $("#btn-train-stream"), st = $("#stream-status"),
          audio = $("#train-infer-audio"), fullA = $("#stream-full");
    const bonSel = $("#tf-best-of-n");
    const bestOfN = bonSel ? Number(bonSel.value) || 1 : 1;
    if (btn) { btn.disabled = true; btn.textContent = "流式合成中…"; }
    if (st) { st.hidden = false; st.textContent = "提交中…"; }
    if (fullA) fullA.hidden = true;
    streamQueue = []; streamPlaying = false; streamSeenIdx = 0;
    if (audio) { audio.hidden = false; audio.pause(); }
    try {
      const j = await api(`/api/training/roles/${r.id}/stream-infer`, { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: state.currentProject ? state.currentProject.id : null,
          exp_name: r.exp, text,
          text_lang: ($("#tf-infer-language") || {}).value || "ja",
          engine: ($("#tf-infer-engine") || {}).value || "auto",
          best_of_n: bestOfN,
        }) });
      const poll = setInterval(async () => {
        try {
          const s = await api(`/api/training/roles/${r.id}/stream-segments/${j.task_id}`);
          if (st) st.textContent = `第 ${s.ready}/${s.total} 段就绪` +
            (s.status === "running" ? "（合成中…）" : "");
          // 新就绪段按序入队
          const fresh = (s.segments || []).filter(x => x.index > streamSeenIdx);
          if (fresh.length) {
            fresh.sort((a, b) => a.index - b.index);
            streamSeenIdx = fresh[fresh.length - 1].index;
            streamQueue.push(...fresh.map(x => ({ url: x.url, text: x.text })));
            if (!streamPlaying) playNextStreamSegment(audio, st);
          }
          if (s.status === "done" || s.status === "error" || s.status === "cancelled") {
            clearInterval(poll);
            if (s.full) { if (fullA) { fullA.href = s.full; fullA.hidden = false; } }
            if (btn) { btn.disabled = false; btn.textContent = "流式合成"; }
            if (st && s.status === "done") {
              st.textContent = `完成 ${s.ok}/${s.total} 段（播完队列即止）`;
            } else if (st) st.textContent = "失败: " + s.status;
          }
        } catch (e) { /* 下轮再试 */ }
      }, 1200);
    } catch (e) {
      if (st) { st.textContent = ""; st.hidden = true; }
      if (btn) { btn.disabled = false; btn.textContent = "流式合成"; }
      toast("提交失败: " + e.message, 8000);
    }
  }

  function playNextStreamSegment(audio, st) {
    if (!audio) return;
    const next = streamQueue.shift();
    if (!next) { streamPlaying = false; return; }
    streamPlaying = true;
    audio.src = next.url;
    audio.play().catch(() => {});
    if (st) st.textContent = `正在播放：${next.text.slice(0, 18)}…`;
    audio.onended = () => playNextStreamSegment(audio, st);
  }

  async function doBatchInfer() {
    const r = trainRoleSel();
    if (!r) return;
    const el = $("#tf-batch-texts");
    const texts = (el ? el.value : "").split("\n").map(s => s.trim()).filter(Boolean);
    if (!texts.length) return toast("请输入台词（每行一句）");
    if (texts.length > 200) return toast("单批最多 200 句");
    const btn = $("#btn-batch-infer"), st = $("#batch-infer-status"), zipA = $("#batch-infer-zip");
    if (btn) { btn.disabled = true; btn.textContent = "批量合成中…"; }
    if (st) st.textContent = `已提交 ${texts.length} 句，逐句择优合成中（每句约 10~40s）…`;
    if (zipA) zipA.hidden = true;
    try {
      const j = await api(`/api/training/roles/${r.id}/batch-infer`, { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: state.currentProject ? state.currentProject.id : null,
          exp_name: r.exp, texts,
          text_lang: ($("#tf-batch-language") || {}).value || "ja",
          engine: ($("#tf-batch-engine") || {}).value || "auto",
        }) });
      // 轮询任务
      const tid = j.task_id;
      const poll = setInterval(async () => {
        try {
          const t = await api(`/api/tasks/${tid}`);
          if (st) st.textContent = t.message || "合成中…";
          if (t.status === "done") {
            clearInterval(poll);
            const res = t.result || {};
            if (st) st.textContent = `完成 ${res.ok}/${res.total} 句`;
            if (zipA && res.zip) { zipA.href = res.zip; zipA.hidden = false; }
            if (btn) { btn.disabled = false; btn.textContent = "开始批量合成"; }
          } else if (t.status === "error" || t.status === "cancelled") {
            clearInterval(poll);
            if (st) st.textContent = "失败: " + (t.message || t.status);
            if (btn) { btn.disabled = false; btn.textContent = "开始批量合成"; }
          }
        } catch (e) { /* 下轮再试 */ }
      }, 3000);
      toast("批量合成已开始");
    } catch (e) {
      if (st) st.textContent = "";
      if (btn) { btn.disabled = false; btn.textContent = "开始批量合成"; }
      toast("提交失败: " + e.message, 8000);
    }
  }

  async function saveTrainConfig() {
    const pick = (s, d) => { const el = $(s); return el ? el.value : d; };
    const s = {
      root: pick("#tf-root", "").trim() || undefined,
      python: pick("#tf-python", "").trim() || undefined,
      api_port: Number(pick("#tf-port", "9880")) || 9880,
      language: pick("#tf-language", "ja"),
      epochs_s1: pick("#tf-epochs-s1", "") ? Number(pick("#tf-epochs-s1")) : null,
      epochs_s2: pick("#tf-epochs-s2", "") ? Number(pick("#tf-epochs-s2")) : null,
      batch_s2: pick("#tf-batch-s2", "") ? Number(pick("#tf-batch-s2")) : null,
      val_ratio: Number(pick("#tf-val", "0")) || 0,
      version: pick("#tf-version", "v2"),
      min_score: Number(pick("#tf-min-score", "0")) || 0,
      hq_model: pick("#tf-hq-model", "large-v3") || "large-v3",
      hq_retext: pick("#tf-hq-retext", "1") === "1",
      indextts_root: pick("#tf-ix-root", "").trim() || undefined,
      indextts_python: pick("#tf-ix-python", "").trim() || undefined,
    };
    try {
      const j = await api("/api/training/config", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ settings: s }) });
      train.settings = j.settings;
      toast("配置已保存");
    } catch (e) { toast("保存配置失败: " + e.message, 6000); }
  }

  async function doInfer() {
    const r = trainRoleSel();
    if (!r) return;
    const textEl = $("#tf-text");
    const text = textEl ? textEl.value.trim() : "";
    if (!text) return toast("请输入合成文本");
    const refs = (r.dataset && r.dataset.clips) || [];
    const refIdx = Number($("#tf-ref") ? $("#tf-ref").value : 0) || 0;
    const refClip = refs[refIdx] || null;
    const bonSel = $("#tf-best-of-n");
    const bestOfN = bonSel ? Number(bonSel.value) || 1 : 1;
    const btn = $("#btn-train-infer");
    if (btn) { btn.disabled = true; btn.textContent = bestOfN > 1 ? `合成中…（${bestOfN} 候选择优）` : "合成中…（首次加载模型较慢）"; }
    try {
      const j = await api(`/api/training/roles/${r.id}/infer`, { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: state.currentProject ? state.currentProject.id : null,
          exp_name: r.exp,
          text,
          ref_name: refClip ? refClip.wav : null,
          language: $("#tf-language") ? $("#tf-language").value : "ja",
          text_lang: ($("#tf-infer-language") || {}).value || "ja",
          engine: ($("#tf-infer-engine") || {}).value || "auto",
          best_of_n: bestOfN,
        }) });
      const audio = $("#train-infer-audio");
      if (audio) { audio.src = j.audio_url; audio.hidden = false; audio.play().catch(() => {}); }
      toast("合成完成");
    } catch (e) { toast("合成失败: " + e.message, 8000); }
    if (btn) { btn.disabled = false; btn.textContent = "合成试听"; }
  }

  // ── GPT-SoVITS WebUI 快捷启动（页面头部按钮组） ──
  function renderWebuiState() {
    const st = $("#train-webui-state");
    if (!st) return;
    const w = train.webui || { running: false, port: 9874 };
    st.textContent = w.running
      ? `GPT-SoVITS WebUI 运行中 (:${w.port})`
      : "GPT-SoVITS 未启动";
    const show = !!w.running;
    const openBtn = $("#btn-gpt-webui-open"), stopBtn = $("#btn-gpt-webui-stop");
    const launchBtn = $("#btn-gpt-webui-launch");
    if (openBtn) openBtn.classList.toggle("hidden", !show);
    if (stopBtn) stopBtn.classList.toggle("hidden", !show);
    if (launchBtn) launchBtn.classList.toggle("hidden", show);
  }

  async function launchWebui() {
    const btn = $("#btn-gpt-webui-launch");
    if (btn) { btn.disabled = true; btn.textContent = "启动中…"; }
    try {
      // webui.py 自带 inbrowser=True：就绪后自己开浏览器标签，这里不重复开
      const j = await api("/api/training/gpt-webui/launch", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: "{}" });
      toast(j.already ? "GPT-SoVITS WebUI 已在运行：" + j.url
                      : (j.ready ? "GPT-SoVITS WebUI 已就绪：" + j.url
                                 : "GPT-SoVITS WebUI 启动中（首次初始化较慢），就绪后自动打开；地址 " + j.url), 8000);
    } catch (e) { toast("启动失败: " + e.message, 8000); }
    if (btn) { btn.disabled = false; btn.textContent = "启动 GPT"; }
    await loadTraining(false);
  }

  async function stopWebui() {
    if (!confirm("停止 GPT-SoVITS WebUI？界面内未保存的操作会丢失。")) return;
    try {
      const j = await api("/api/training/gpt-webui/stop", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: "{}" });
      toast(j.stopped ? "已停止 GPT-SoVITS WebUI"
            : (j.still_running ? "该 WebUI 不是由本页启动的，无法远程停止，请自行关闭其窗口"
                               : "GPT-SoVITS WebUI 未在运行"));
    } catch (e) { toast("停止失败: " + e.message, 6000); }
    await loadTraining(false);
  }

  // ── 素材面板工具按钮（静态 HTML，创建时绑定） ──
  const preBtn = $("#btn-prefilter-q");
  if (preBtn) preBtn.addEventListener("click", async () => {
    const r = trainRoleSel();
    if (!r) return toast("请先选择角色");
    const raw = prompt("平均清晰度低于该分数的素材将被排除出该角色训练（0~100）：", "80");
    if (raw === null) return;
    const th = Number(raw);
    if (!(th >= 0 && th <= 100)) return toast("请输入 0~100 的分数");
    const scored = (r.items || []).filter(it => it.avg_q != null && it.avg_q < th);
    if (!scored.length) return toast("没有平均分低于 " + th + " 的素材");
    // 批量增量（add）：与服务器已存清单合并，不清掉既有排除项
    try {
      await api(`/api/training/roles/${r.id}/items`, { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: state.currentProject ? state.currentProject.id : null,
                               add: scored.map(it => it.id) }) });
      toast("已排除 " + scored.length + " 个低分素材");
      await loadTraining(true);
    } catch (e) { toast("预筛失败: " + e.message, 6000); }
  });

  const cleanBtn = $("#btn-clean-derived");
  if (cleanBtn) cleanBtn.addEventListener("click", async () => {
    if (!confirm("删除项目内全部「人声/降噪」提纯派生素材以释放磁盘？\n可在回收站恢复（保留 14 天）。\n注意：下次训练会重新提纯与重新识别，耗时较长。")) return;
    try {
      const j = await api("/api/training/cleanup-derivatives", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: state.currentProject ? state.currentProject.id : null }) });
      toast("已清理 " + (j.count || 0) + " 个派生素材（可在回收站恢复）");
      await loadTraining(true);
    } catch (e) { toast("清理失败: " + e.message, 6000); }
  });

  const webuiLaunchBtn = $("#btn-gpt-webui-launch");
  if (webuiLaunchBtn) webuiLaunchBtn.addEventListener("click", launchWebui);
  const trainRunBtn = $("#btn-train-run");
  if (trainRunBtn) trainRunBtn.addEventListener("click", () => startTrain("pipeline"));
  const webuiOpenBtn = $("#btn-gpt-webui-open");
  if (webuiOpenBtn) webuiOpenBtn.addEventListener("click", () => {
    const w = train.webui || {};
    window.open(w.url || `http://127.0.0.1:${w.port || 9874}/`, "_blank");
  });
  const webuiStopBtn = $("#btn-gpt-webui-stop");
  if (webuiStopBtn) webuiStopBtn.addEventListener("click", stopWebui);

  return { loadTraining, startTrain, doInfer, train };
}
