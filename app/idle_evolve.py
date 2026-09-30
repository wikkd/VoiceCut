"""闲置进化：电脑长时间无人使用时，逐项目把声纹底座升级到最强模型。

动机：声纹质量受 embedder 能力限制（默认 ECAPA，更强的 ERES2Net 需要先下载
且全量重建质心，正是「代价高、平时没空做」的活）。电脑空闲时这些代价接近零。

设计：
- 触发：Windows ``GetLastInputInfo``（系统级键鼠空闲，即「电脑无人使用」的
  字面含义；在别的窗口打字也算有人）。阈值 ``VC_IDLE_EVOLVE_MIN``（分钟，
  默认 20，0/负值关闭）。另要求没有任何运行中/排队任务——闲置进化永不与
  正经任务抢资源。
- 单位：每次闲置窗口只做一个项目（GPU small lane，~1GB 显存，与主 lane 并行
  安全）；池子记 ``emb_model`` tag 后自动轮到下一个，全部升完自动闲置。
- 回来即撤：键鼠一有输入，下一跳（≤60s）取消运行中的闲置任务。写回是按素材
  粒度在 DB 锁内落盘的，取消只停剩余扫描，已写部分完好。
- 失败退避：单个项目失败（典型为离线下载失败）冷却 2 小时，不热重试。
- 正确性：worker 全程用私有强源实例，成功收尾才 adopt 切全局 + 记池 tag；
  与用户操作的并发安全见 projects._idle_evolve_worker / _voiceprint_gate。
"""
from __future__ import annotations

import os
import sys
import threading
import time

from app import db as db_mod
from app import project as project_mod
from app import speakers as speakers_mod
from app.log import get_logger

_KIND = "idle_evolve"
_TICK = 60.0          # 守护线程跳间隔（秒）：取消延迟上限
_BACKOFF = 2 * 3600.0  # 单项目失败冷却（秒）

_state_lock = threading.Lock()
_state: dict = {"tid": None, "pid": None}
_backoff: dict[str, float] = {}
_started = False


def threshold_seconds() -> float:
    """闲置阈值（秒）：``VC_IDLE_EVOLVE_MIN`` 分钟，默认 20；0/负值 = 关闭。"""
    try:
        return max(0.0, float(os.environ.get("VC_IDLE_EVOLVE_MIN", "20")) * 60.0)
    except ValueError:
        return 20.0 * 60.0


def is_running() -> bool:
    """当前是否有闲置进化任务在跑（诊断/测试用）。"""
    with _state_lock:
        return _state["tid"] is not None


def _input_idle_seconds() -> float:
    """系统级键鼠空闲秒数；非 Windows 或接口不可用返回 0（视为有人在用）。"""
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes

        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(lii)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        now = ctypes.windll.kernel32.GetTickCount()
        return ((now - lii.dwTime) & 0xFFFFFFFF) / 1000.0  # GetTickCount 49.7 天回绕
    except Exception:  # noqa: BLE001  探测失败 ≡ 有人在用，绝不误触发
        return 0.0


def _next_project(c) -> str | None:
    """下一个待升级项目（按创建序）；已完成/退避中的跳过。"""
    target = speakers_mod.strong_target()
    now = time.time()
    conn = db_mod.get_conn(c.cfg.workdir)
    for rec in db_mod.fetch_project_records(conn):
        pid = rec["id"]
        if _backoff.get(pid, 0) > now:
            continue
        if project_mod.get_pool_emb_model(c.cfg.workdir, pid) == target:
            continue
        return pid
    return None


def _run(c, pid: str) -> dict:
    """任务入口：转调 projects._idle_evolve_worker（延迟导入避免环）。"""
    from app.web import projects as projects_mod

    return projects_mod._idle_evolve_worker(c, pid)


def _tick(c) -> None:
    thr = threshold_seconds()
    idle = _input_idle_seconds()
    with _state_lock:
        cur = dict(_state)
    if cur["tid"]:
        t = c.tasks.get(cur["tid"])
        if t is not None and t["status"] in ("pending", "running"):
            if 0 < thr and idle < thr:
                c.tasks.cancel(cur["tid"])  # 用户回来了 → 撤
            return
        # 终态：error → 该项目冷却；done/cancelled → 直接让位
        if t is not None and t["status"] == "error":
            _backoff[cur["pid"]] = time.time() + _BACKOFF
        with _state_lock:
            if _state.get("tid") == cur["tid"]:
                _state.update({"tid": None, "pid": None})
        return
    if thr <= 0 or idle < thr:
        return
    if any(t["status"] in ("pending", "running") for t in c.tasks.active()):
        return  # 有正经任务在跑，闲置进化永不掺和
    pid = _next_project(c)
    if not pid:
        return
    tid = c.tasks.submit(_run, c, pid, gpu_small=True, kind=_KIND)
    with _state_lock:
        _state.update({"tid": tid, "pid": pid})


def _loop(c) -> None:
    log = get_logger()
    while True:
        time.sleep(_TICK)
        try:
            _tick(c)
        except Exception:  # noqa: BLE001  守护线程永不因单跳异常退出
            log.exception("idle evolve tick failed")


def start(c) -> None:
    """启动守护线程（幂等）。pytest 环境不自动启动（测试显式调 _tick）。"""
    global _started
    if _started or "PYTEST_CURRENT_TEST" in os.environ:
        return
    with _state_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, args=(c,), daemon=True,
                     name="vc-idle-evolve").start()
