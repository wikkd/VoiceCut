"""编排层基准：任务轮询 / 刷新挂接 / 提交+进度 的端到端耗时。

临时 workdir + 独立端口无关（HTTP 走 Flask test client，无 socket 开销），
不触碰用户正在跑的实例。数字供重构前后对比：

    .venv/Scripts/python.exe scripts/bench_orchestration.py

测量项（对应真实使用路径）：
- poll        ：前端每 800ms 对每个活动任务打的 GET /api/tasks/<id>（内存快路径）
- refresh     ：刷新页面 / 断线重挂时打的 GET /api/tasks/active（走 all() 全量合并）
- full list   ：GET /api/tasks（外部调用/排查用，同样是 all()）
- cleanup     ：TaskManager.cleanup() 单独成本（终态清理 + DB TTL 删除）
- submit cycle：提交一个带 10 次 update 进度上报的任务并等完（落库成本）
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db as db_mod  # noqa: E402
from app.config import AppConfig  # noqa: E402
from app.web import create_app  # noqa: E402


def _bench(label: str, n: int, fn) -> float:
    fn()  # 预热（连接/代码路径缓存）
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    dt = (time.perf_counter() - t0) / n * 1000.0
    print(f"{label:<34} {dt:8.3f} ms/次  (x{n})")
    return dt


def main() -> None:
    cfg = AppConfig(workdir=Path(tempfile.mkdtemp(prefix="vc_bench_")))
    conn = db_mod.get_conn(cfg.workdir)
    app = create_app(cfg)
    client = app.test_client()
    tm = app.extensions["vc_tasks"]

    # 200 条历史终态任务：模拟长期使用后的 tasks 表规模
    now = time.time()
    rows = [(f"hist{i:04d}", "import", "done", 1.0, "done", '{"n":1}',
             now - 100000 - i, now - 100000 - i) for i in range(200)]
    with db_mod.lock():
        conn.executemany(
            "INSERT OR REPLACE INTO tasks"
            " (id, kind, status, progress, message, result, created, finished)"
            " VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.commit()

    # 一个已完成任务作为轮询目标（前端 poll 打的就是 get 内存快路径）
    tid = tm.submit(lambda: "ok", kind="bench")
    while tm.get(tid)["status"] != "done":
        time.sleep(0.01)

    def _work() -> int:
        my = tm.current_task_id()
        for i in range(10):
            tm.update(my, progress=i / 10.0, message=f"step {i}")
        return 1

    print(f"workdir = {cfg.workdir}")
    _bench("poll   GET /api/tasks/<id>", 500,
           lambda: client.get(f"/api/tasks/{tid}"))
    _bench("refresh GET /api/tasks/active", 50,
           lambda: client.get("/api/tasks/active"))
    _bench("full   GET /api/tasks", 20,
           lambda: client.get("/api/tasks"))
    _bench("cleanup() 单独", 50, tm.cleanup)
    _bench("submit+10次update+finish", 20,
           lambda: (_wait(tm.submit(_work, kind="bench"), tm)))


def _wait(tid: str, tm) -> None:
    while tm.get(tid)["status"] not in ("done", "error"):
        time.sleep(0.005)


if __name__ == "__main__":
    main()
