"""Windows → Mac 监视数据推送线程（副屏监视页，docs/HANDOVER-MAC-WORKER.md §10）。

Mac worker 的 /monitor 页只从 Mac 本机取数（浏览器无论在哪打开都没有跨机 /
CORS 问题），Windows 侧数据由本线程每 ~5s POST /stats/win 推过去：
- sysperf（CPU/内存/GPU/路由状态）直接调 app.web.sysinfo.collect()（不走 HTTP 自调）；
- 任务列表（活动优先 + 最近终态，裁剪字段）；
- workdir/voicecut.log 尾部 + WARNING+ 环形缓冲（与 /api/logs/recent 同源）。

红线：纯观测通道——任何失败静默（60s 限频记一次日志），绝不影响业务任务；
VC_MONITOR_PUSH=0 关闭；VC_REMOTE=0（pytest、Mac worker 自身）不启动。
"""
from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
from pathlib import Path

from app.log import get_logger, recent_errors

_START_T = time.time()
_started = False
_start_lock = threading.Lock()


def _tail_lines(path: Path, n: int, max_bytes: int = 96 * 1024) -> list:
    """文件尾部 n 行（只读末尾 max_bytes，防日志轮转大文件全量载入）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - max_bytes))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


_TASK_FIELDS = ("id", "kind", "status", "progress", "message", "error",
                "lane", "created", "finished")


def _trim_task(t: dict) -> dict:
    return {k: t.get(k) for k in _TASK_FIELDS}


def _pick_tasks(tasks: list, cap: int = 15) -> list:
    """活动任务置顶（最新 5 条）+ 最近 10 条终态，按创建时间倒序。"""
    active = [t for t in tasks if t.get("status") in ("pending", "running")]
    term = sorted((t for t in tasks
                   if t.get("status") not in ("pending", "running")),
                  key=lambda t: t.get("created") or 0)[-10:]
    out = sorted(active, key=lambda t: t.get("created") or 0,
                 reverse=True)[:5]
    out.extend(term)
    out.sort(key=lambda t: t.get("created") or 0, reverse=True)
    return [_trim_task(t) for t in out[:cap]]


def _proxy_status() -> dict:
    """独立代理工具 vc-net-proxy（Desktop\\vc-net-proxy，HANDOVER §11）的观测。

    本项目不持有代理代码，只做两个无侵入调用：存活 = 对监听地址建一次 TCP
    连接即断（<1s）；近期 = 代理日志尾部 200 行中成功 CONNECT 的条数（日志
    1MB 截断，tail 读取有界）。任何异常都返回 alive=False——观测通道绝不抛错。
    """
    host = os.environ.get("VC_SOCKS_BIND", "192.168.137.1")
    try:
        port = int(os.environ.get("VC_SOCKS_PORT", "7890"))
    except ValueError:
        port = 7890
    alive = False
    try:
        with socket.create_connection((host, port), timeout=0.8):
            alive = True
    except OSError:
        pass
    log_path = Path(os.environ.get(
        "VC_SOCKS_LOG",
        Path(tempfile.gettempdir()) / "vc_socks5.log"))
    recent, age = 0, None
    try:
        age = round(time.time() - log_path.stat().st_mtime)
        for line in _tail_lines(log_path, 200, 48 * 1024):
            if " CONNECT " in line and line.rstrip().endswith(" ok"):
                recent += 1
    except OSError:
        pass
    return {"alive": alive, "recent_ok": recent, "log_age_s": age}


def gather_payload(ctx) -> dict:
    """当前快照。ctx 需提供 cfg.workdir 与 tasks（TaskManager）。"""
    from app.web import sysinfo as sysinfo_mod

    tasks = ctx.tasks.all() if getattr(ctx, "tasks", None) is not None else []
    return {
        "ts": time.time(),
        "host": socket.gethostname(),
        "uptime_s": round(time.time() - _START_T, 1),
        "sysperf": sysinfo_mod.collect(),
        "tasks": _pick_tasks(tasks),
        "logs": _tail_lines(Path(ctx.cfg.workdir) / "voicecut.log", 120),
        "errors": recent_errors()[-20:],
        "proxy": _proxy_status(),
    }


def _loop(ctx, interval: float) -> None:
    log = get_logger()
    _fail_n = 0
    while True:
        time.sleep(interval)
        try:
            from app import remote as remote_mod

            ok = remote_mod.push_monitor_stats(gather_payload(ctx))
            if ok:
                if _fail_n:
                    log.info("监视推送恢复（此前连续失败 %d 次）", _fail_n)
                _fail_n = 0
            else:
                _fail_n += 1
                if _fail_n == 1:
                    log.info("监视推送不可达（Mac worker 离线? 连续失败将静默）")
                elif _fail_n % 20 == 0:
                    log.debug("监视推送仍不可达（连续 %d 次）", _fail_n)
        except Exception as exc:  # noqa: BLE001  观测通道绝不影响业务
            _fail_n += 1
            if _fail_n == 1:
                log.info("监视推送异常（忽略，连续失败将静默）: %s", exc)
            elif _fail_n % 20 == 0:
                log.debug("监视推送仍异常（连续 %d 次）: %s", _fail_n, exc)


def enabled() -> bool:
    """VC_MONITOR_PUSH 开关（默认开）。"""
    return os.environ.get("VC_MONITOR_PUSH", "1").strip().lower() not in (
        "0", "false", "no", "off")


def start(ctx) -> None:
    """启动推送线程（幂等）。VC_REMOTE=0 时无推送目标，不启动。"""
    global _started
    if not enabled():
        return
    from app import remote as remote_mod

    if not remote_mod.enabled():
        return
    with _start_lock:
        if _started:
            return
        _started = True
    try:
        interval = max(2.0, float(
            os.environ.get("VC_MONITOR_PUSH_INTERVAL", "") or 5.0))
    except ValueError:
        interval = 5.0
    threading.Thread(target=_loop, args=(ctx, interval),
                     name="vc-monitor-push", daemon=True).start()
