// 终端页：vc CLI 的网页前端（exec/poll/kill；无外部依赖）。
//
// 后端 app/web/terminal.py 以子进程跑与命令行同一份 vc.py——网页终端与
// PowerShell 里的 vc 行为完全一致。长命令（train --wait / infer）走任务
// 模型：exec 立即返回 job_id，400ms 轮询增量输出；Ctrl+C 杀掉当前命令。
export function createTerminal({ $, api }) {
  const out = $("#term-out");
  const input = $("#term-in");
  const HIST_KEY = "vc.termhist.v1";

  const COMMANDS = [
    "status", "projects", "create-project", "project", "items", "item", "segs",
    "import", "transcribe", "subs", "subs-gen", "denoise", "separate", "trim",
    "autosplit", "align", "identify", "scan", "tasks", "task", "cancel", "wait",
    "errors", "roles", "train", "weights", "tlog", "infer", "webui", "config",
    "api", "open", "settings", "delete-item", "restore-item", "help",
  ];
  const RC_HINT = { 1: "HTTP/参数错误", 2: "任务失败", 3: "任务已取消",
    4: "任务曾中断", 5: "等待超时", 130: "已被 Ctrl+C 中断" };

  let jobId = null;      // 运行中的后端 job id（null=空闲）
  let offset = 0;        // 已取到的输出字符数
  let timer = 0;         // 轮询定时器
  let streamEl = null;   // 当前命令的流式输出块
  let history = [];
  let histIdx = -1;
  try { history = JSON.parse(localStorage.getItem(HIST_KEY) || "[]") || []; } catch (e) { history = []; }

  function scrollBottom() { out.scrollTop = out.scrollHeight; }

  function append(text, cls) {
    const el = document.createElement("div");
    if (cls) el.className = cls;
    el.textContent = text;
    out.appendChild(el);
    scrollBottom();
  }

  function streamText(text) {
    if (!text) return;
    if (!streamEl) {
      streamEl = document.createElement("div");
      out.appendChild(streamEl);
    }
    streamEl.textContent += text;
    scrollBottom();
  }

  function saveHistory(cmd) {
    history = history.filter((x) => x !== cmd);
    history.push(cmd);
    if (history.length > 100) history = history.slice(-100);
    try { localStorage.setItem(HIST_KEY, JSON.stringify(history)); } catch (e) { /* 隐私模式忽略 */ }
  }

  function setIdle() {
    jobId = null;
    offset = 0;
    streamEl = null;
    if (timer) { clearInterval(timer); timer = 0; }
    input.disabled = false;
    input.focus();
  }

  function poll() {
    api(`/api/terminal/poll/${jobId}?offset=${offset}`).then((j) => {
      if (j.output) streamText(j.output);
      offset = j.offset || 0;
      if (!j.done) return;
      const rc = j.returncode;
      if (rc === 0) append("↳ 退出码 0", "t-ok");
      else append(`↳ 退出码 ${rc}${RC_HINT[rc] ? "（" + RC_HINT[rc] + "）" : ""}`, "t-err");
      setIdle();
    }).catch((e) => {
      append(`✗ 轮询失败: ${e.message}`, "t-err");
      setIdle();
    });
  }

  async function exec(line) {
    const cmd = (line || "").trim();
    if (!cmd || jobId) return;
    if (cmd === "clear" || cmd === "cls") { clearTerm(); return; }
    append(`vc> ${cmd}`, "t-cmd");
    saveHistory(cmd);
    histIdx = -1;
    offset = 0;
    streamEl = null;
    try {
      const j = await api("/api/terminal/exec", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cmd }),
      });
      jobId = j.job_id;
      input.disabled = true;
      timer = setInterval(poll, 400);
    } catch (e) {
      append(`✗ ${e.message}`, "t-err");
      if (timer) { clearInterval(timer); timer = 0; }
      jobId = null;
    }
  }

  function killCurrent() {
    if (!jobId) return;
    append("^C", "t-dim");
    const jid = jobId;
    api(`/api/terminal/kill/${jid}`, { method: "POST" })
      .catch(() => { /* 进程可能刚自己结束 */ });
  }

  function clearTerm() { out.textContent = ""; streamEl = null; }

  function complete() {
    const v = input.value;
    const tokens = v.split(/\s+/).filter(Boolean);
    if (tokens.length > 1 || !v) return;  // 只补全首个词（动词）
    const hits = COMMANDS.filter((c) => c.startsWith(tokens[0] || ""));
    if (hits.length === 1) {
      input.value = hits[0] + " ";
    } else if (hits.length > 1) {
      append(`vc> ${v}`, "t-cmd");
      append(hits.join("  "), "t-dim");
    }
  }

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      exec(input.value);
      input.value = "";
      return;
    }
    if (e.ctrlKey && (e.key === "c" || e.key === "C")) {
      if (jobId) { e.preventDefault(); killCurrent(); }
      return;  // 空闲时放行：让 Ctrl+C 走浏览器复制
    }
    if (e.key === "Tab") { e.preventDefault(); complete(); return; }
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault();
      if (!history.length) return;
      if (e.key === "ArrowUp") {
        histIdx = histIdx === -1 ? history.length - 1 : Math.max(0, histIdx - 1);
        input.value = history[histIdx] || "";
      } else {
        if (histIdx === -1) return;
        histIdx += 1;
        if (histIdx >= history.length) { histIdx = -1; input.value = ""; }
        else input.value = history[histIdx];
      }
    }
  });

  function focusInput() { input.focus(); }

  append("VoiceCut 终端 — 与命令行 vc.py 同一份实现（tasks / roles / train / infer / help…）", "t-dim");

  return { exec, clearTerm, focusInput, get busy() { return !!jobId; } };
}
