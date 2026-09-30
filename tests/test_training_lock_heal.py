"""训练角色锁自愈测试：排队中被取消 / resume 的 pending 占位残留等泄漏，
不得让「开始训练」按钮永远显示训练中（pipeline.running 恒 true）。

泄漏形态（回归）：
- worker 的 finally 按 ``training_tasks[role_id] == tid`` 清锁——任务在排队时
  被取消则 worker 从未开跑，锁永久残留；
- resume 路径曾把占位 'pending' 留在锁里，与真实 tid 永不相等，同样清不掉。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from app import db
from app.config import AppConfig
from app.media_store import MediaStore
from app.tasks import TaskManager
from app.web.context import WebContext
from app.web.training import _heal_training_locks


def _mkctx(tmp_path: Path):
    cfg = AppConfig(workdir=tmp_path)
    store = MediaStore(cfg.workdir)
    tm = TaskManager(gpu_workers=1, cpu_workers=1)
    return cfg, WebContext(cfg, store, tm, None)


def test_heal_drops_finished_and_pending_locks(tmp_path: Path) -> None:
    cfg, c = _mkctx(tmp_path)
    db.ensure_default_project(db.get_conn(cfg.workdir))
    done_id = c.tasks.submit(lambda: "ok", kind="x")
    deadline = time.time() + 5
    while time.time() < deadline and c.tasks.get(done_id)["status"] != "done":
        time.sleep(0.02)
    c.training_tasks["r_done"] = done_id        # 已终态任务 → 死锁
    c.training_tasks["r_phantom"] = "no-such"   # 任务不存在 → 死锁
    c.training_tasks["r_pending"] = "pending"   # 占位 → 保留（提交中间态）

    _heal_training_locks(c)

    assert set(c.training_tasks) == {"r_pending"}


def test_heal_keeps_running_lock(tmp_path: Path) -> None:
    cfg, c = _mkctx(tmp_path)
    db.ensure_default_project(db.get_conn(cfg.workdir))
    ev = threading.Event()
    live_id = c.tasks.submit(ev.wait, kind="x")  # 阻塞到 set() 才结束
    try:
        deadline = time.time() + 5
        while time.time() < deadline and c.tasks.get(live_id)["status"] != "running":
            time.sleep(0.02)
        c.training_tasks["r_live"] = live_id
        c.training_tasks["r_dead"] = "phantom"

        _heal_training_locks(c)

        assert c.training_tasks == {"r_live": live_id}
    finally:
        ev.set()


def test_heal_noop_when_all_live(tmp_path: Path) -> None:
    cfg, c = _mkctx(tmp_path)
    db.ensure_default_project(db.get_conn(cfg.workdir))
    ev = threading.Event()
    live_id = c.tasks.submit(ev.wait, kind="x")
    try:
        deadline = time.time() + 5
        while time.time() < deadline and c.tasks.get(live_id)["status"] != "running":
            time.sleep(0.02)
        c.training_tasks["r_live"] = live_id
        before = dict(c.training_tasks)

        _heal_training_locks(c)

        assert c.training_tasks == before
    finally:
        ev.set()
