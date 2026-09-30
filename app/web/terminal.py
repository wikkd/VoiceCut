"""内置终端路由：把 vc CLI 挂进网页窗口。

前端「终端」页把一行命令 POST 给 /exec，这里以子进程跑 ``python vc.py …``
（与命令行行为完全一致，纯 HTTP 客户端、无业务逻辑），输出增量回传：

    POST /api/terminal/exec        {cmd: "tasks"}          → {job_id}
    GET  /api/terminal/poll/<jid>?offset=N                  → {output, offset, done, returncode}
    POST /api/terminal/kill/<jid>                           → {ok}

设计要点：
- **任务模型**：长命令（train --wait、infer）不该占死 HTTP 请求——exec 立即
  返回 job_id，前端 400ms 轮询增量。offset 按字符计，读过的不再重发。
- **只跑 vc.py**：argv 由 shlex 拆分后拼到 vc.py 之后，不是任意 shell——
  终端页的能力边界 = CLI 的能力边界，服务器文件系统不被直接暴露。
  可选的 ``vc`` / ``vc.py`` 前缀会被剥掉（网页提示符就是 vc>）。
- **编码**：子进程强制 PYTHONIOENCODING=utf-8 + PYTHONUNBUFFERED=1，
  读端用增量解码器——跨 chunk 的多字节字符不会被截断成乱码。
- **回收**：并发上限 MAX_JOBS（超出 429，前端提示先 Ctrl+C）；已结束任务
  保留 DONE_TTL 秒供取尾部输出，之后被 GC；输出缓冲超 BUF_CAP 从头丢弃。
"""
from __future__ import annotations

import codecs
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

bp = Blueprint("terminal", __name__)

VC_ROOT = str(Path(__file__).resolve().parents[2])
VC_SCRIPT = Path(VC_ROOT) / "vc.py"
MAX_JOBS = 4
DONE_TTL = 600.0
BUF_CAP = 200_000  # 字符数；超出从头丢（训练日志远低于此）

_JOBS: dict = {}
_JOBS_LOCK = threading.Lock()


class _Job:
    __slots__ = ("id", "cmd", "proc", "chunks", "lock", "done", "rc",
                 "created", "finished")

    def __init__(self, jid: str, cmd: str, proc) -> None:
        self.id, self.cmd, self.proc = jid, cmd, proc
        self.chunks: list[str] = []
        self.lock = threading.Lock()
        self.done = False
        self.rc: int | None = None
        self.created = time.time()
        self.finished: float | None = None

    @property
    def size(self) -> int:
        return sum(len(c) for c in self.chunks)


def ctx():
    return current_app.extensions["vc_ctx"]


def _build_argv(cmdline: str) -> list[str]:
    """拆分一行命令 → vc.py 的 argv。posix=False 保住 Windows 反斜杠路径。"""
    parts = shlex.split(cmdline, posix=False)
    parts = [(p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p)
             for p in parts if p.strip()]
    while parts and parts[0].lower() in ("vc", "vc.py", "./vc.py"):
        parts.pop(0)
    if not parts:
        raise ValueError("空命令")
    return [sys.executable, VC_SCRIPT, *parts]


def _pump(job: _Job) -> None:
    """读线程：增量解码 stdout（stderr 已并入）→ chunks；退出后记录返回码。"""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    proc = job.proc
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            text = decoder.decode(chunk)
            with job.lock:
                job.chunks.append(text)
                if job.size > BUF_CAP:  # 从头丢弃，防长日志撑爆内存
                    drop = job.size - BUF_CAP
                    while drop > 0 and job.chunks:
                        drop -= len(job.chunks[0])
                        job.chunks.pop(0)
    finally:
        try:
            if proc.stdout:
                tail = decoder.decode(b"", final=True)
                if tail:
                    with job.lock:
                        job.chunks.append(tail)
        except Exception:  # noqa: BLE001
            pass
        rc = proc.wait()
        with job.lock:
            job.rc = rc
            job.done = True
            job.finished = time.time()


def _gc_jobs() -> None:
    """清掉超时的已结束任务；总量超 2×MAX_JOBS 时把最老的已结束任务挤掉。"""
    now = time.time()
    with _JOBS_LOCK:
        for jid in [j for j, job in _JOBS.items()
                    if job.done and job.finished and now - job.finished > DONE_TTL]:
            _JOBS.pop(jid, None)
        done = sorted(((job.finished or job.created, j)
                       for j, job in _JOBS.items() if job.done))
        while len(done) > MAX_JOBS:
            _, jid = done.pop(0)
            _JOBS.pop(jid, None)


@bp.post("/api/terminal/exec")
def api_term_exec() -> object:
    c = ctx()
    body = request.get_json(force=True, silent=True) or {}
    cmdline = (body.get("cmd") or "").strip()
    if not cmdline:
        return jsonify({"error": "空命令"}), 400
    if cmdline in ("clear", "cls"):  # 前端本地处理，这里兜底
        return jsonify({"error": "clear 由前端处理"}), 400
    try:
        argv = _build_argv(cmdline)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    # vc.py 默认打 127.0.0.1:8765；注入 --base=当前服务 host——终端页永远与
    # 提供页面的实例对话（多实例/测试随机端口也不会打错门）。
    argv += ["--base", request.host_url.rstrip("/")]
    _gc_jobs()
    with _JOBS_LOCK:
        running = sum(1 for j in _JOBS.values() if not j.done)
        if running >= MAX_JOBS:
            return jsonify({"error": f"并发命令已达上限 {MAX_JOBS}，先等当前命令结束（Ctrl+C 中断）"}), 429
        try:
            proc = subprocess.Popen(
                argv, cwd=VC_ROOT, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env={**os.environ, "PYTHONIOENCODING": "utf-8",
                     "PYTHONUNBUFFERED": "1"})
        except OSError as exc:
            c.log.warning("terminal exec 启动失败: %s", exc)
            return jsonify({"error": f"无法启动 vc: {exc}"}), 500
        job = _Job(uuid.uuid4().hex[:12], cmdline, proc)
        _JOBS[job.id] = job
    c.log.info("terminal exec: %s (job=%s)", cmdline, job.id)
    threading.Thread(target=_pump, args=(job,), daemon=True).start()
    return jsonify({"job_id": job.id})


@bp.get("/api/terminal/poll/<jid>")
def api_term_poll(jid: str) -> object:
    job = _JOBS.get(jid)
    if job is None:
        return jsonify({"error": "job 不存在（服务重启或已过期）"}), 404
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        return jsonify({"error": "offset 应为整数"}), 400
    with job.lock:
        text = "".join(job.chunks)
        out = text[offset:] if offset < len(text) else ""
        return jsonify({"output": out, "offset": len(text),
                        "done": job.done, "returncode": job.rc})


@bp.post("/api/terminal/kill/<jid>")
def api_term_kill(jid: str) -> object:
    job = _JOBS.get(jid)
    if job is None:
        return jsonify({"error": "job 不存在"}), 404
    killed = False
    if not job.done:
        try:
            job.proc.kill()  # vc.py 是无子进程的 HTTP 客户端，杀单进程即整树
            killed = True
        except OSError:
            pass
    return jsonify({"ok": True, "killed": killed})
