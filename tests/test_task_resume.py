"""任务自动恢复：重跑载荷持久化 / 中断行读取 / 注册表重建 / 旧库迁移。"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app import db
from app import project as pr
from app.config import AppConfig
from app.log import get_logger
from app.media_store import MediaStore
from app.tasks import TaskManager
from app.web import projects as projects_bp
from app.web import resume as resume_mod
from app.web.context import WebContext


@pytest.fixture()
def tm(tmp_path):
    conn = db.get_conn(tmp_path)
    return TaskManager(conn=conn, gpu_workers=1, cpu_workers=1), conn


def test_resume_payload_persisted(tm) -> None:
    manager, conn = tm
    tid = manager.submit(lambda: 1, kind="x", resume={"item_id": "it1", "n": 2})
    for _ in range(100):
        if manager.get(tid)["status"] == "done":
            break
        time.sleep(0.01)
    row = conn.execute("SELECT resume_json FROM tasks WHERE id=?", (tid,)).fetchone()
    assert row["resume_json"] is not None and "it1" in row["resume_json"]


def test_unserializable_resume_still_submits(tm) -> None:
    manager, conn = tm
    tid = manager.submit(lambda: 1, kind="x", resume={"bad": object()})
    for _ in range(100):
        if manager.get(tid)["status"] == "done":
            break
        time.sleep(0.01)
    row = conn.execute("SELECT resume_json FROM tasks WHERE id=?", (tid,)).fetchone()
    assert row["resume_json"] is None                # 载荷坏 → 降级不可恢复，任务照常


def test_interrupted_payloads_after_crash(tm) -> None:
    manager, conn = tm
    gate = threading.Event()
    tid = manager.submit(gate.wait, kind="rescan", resume={"project_id": "p1"})
    for _ in range(200):
        if manager.get(tid)["status"] == "running":
            break
        time.sleep(0.01)
    # 模拟崩溃后重启：_recover_interrupted 标记 + 读载荷
    manager._recover_interrupted()
    gate.set()
    rows = manager.interrupted_resume_payloads()
    assert [r["kind"] for r in rows] == ["rescan"]
    assert rows[0]["payload"] == {"project_id": "p1"}
    # 链式任务（有上游依赖）不参与恢复
    conn.execute("INSERT OR REPLACE INTO tasks"
                 " (id, kind, status, progress, created, depends_on, resume_json)"
                 " VALUES ('dep1', 'rescan', 'interrupted', 0, ?, 'gone', '{}')",
                 (time.time(),))
    conn.commit()
    assert all(r["id"] != "dep1" for r in manager.interrupted_resume_payloads())


def test_resume_registry_resubmits(tmp_path) -> None:
    rows_fixed = [
        {"id": "old1", "kind": "rescan", "payload": {"project_id": "p1"}},
        {"id": "old2", "kind": "speakers", "payload": {"item_id": "it1"}},
        {"id": "old3", "kind": "mystery", "payload": {}},
        {"id": "old4", "kind": "train",
         "payload": {"auto": True, "project_id": "p1", "role": {"id": "r1"}}},
    ]

    class _StubTasks:
        def __init__(self) -> None:
            self.calls: list = []
            self.rows: list = []

        def interrupted_resume_payloads(self) -> list:
            return self.rows

        def submit(self, fn, *a, **kw):
            self.calls.append((fn, a, kw))
            return "new-tid"

        def mark_resumed(self, task_id: str, new_task_id: str) -> None:
            self.resumed_marks.append((task_id, new_task_id))

    c = WebContext(AppConfig(workdir=tmp_path), MediaStore(tmp_path),
                   _StubTasks(), get_logger())
    out = resume_mod.resume_interrupted(c)
    assert out == []                                  # 无中断行 → 无事发生

    c.tasks.rows = rows_fixed
    c.tasks.resumed_marks = []
    out = resume_mod.resume_interrupted(c)
    kinds = [s.split(":")[0] for s in out]
    assert kinds == ["rescan", "speakers", "train"]   # mystery 被跳过
    calls = c.tasks.calls
    assert calls[0][0] is projects_bp._speakers_rescan_worker
    assert calls[0][2]["gpu_small"] is True           # 冷缓存 → GPU 小任务副道
    assert calls[0][2]["resume"]["project_id"] == "p1"
    assert calls[1][0] is projects_bp._speakers_worker
    assert calls[2][0] is projects_bp._auto_role_worker
    # 重提成功后旧行必须被转出 interrupted（防恢复雪球）
    assert c.tasks.resumed_marks == [("old1", "new-tid"), ("old2", "new-tid"),
                                     ("old4", "new-tid")]


def test_resume_rescan_worker_runs(tmp_path, monkeypatch) -> None:
    """端到端：中断行 → resume → 真正执行（worker 打桩验证参数贯通）。"""
    cfg = AppConfig(workdir=tmp_path)
    manager = TaskManager(conn=db.get_conn(tmp_path), gpu_workers=1, cpu_workers=1)
    c = WebContext(cfg, MediaStore(tmp_path), manager, get_logger())
    pid = db.ensure_default_project(db.get_conn(tmp_path))
    ran: list = []
    monkeypatch.setattr(projects_bp, "_speakers_rescan_worker",
                        lambda cc, project_id, samples, use_cpu_embed=False:
                        ran.append((project_id, samples)) or {"moved": 0})
    db.exec_write(db.get_conn(tmp_path),
                  "INSERT OR REPLACE INTO tasks (id, kind, status, progress,"
                  " created, resume_json) VALUES ('old1','rescan','interrupted',0,?,?)",
                  (time.time(), '{"project_id": "%s", "samples": []}' % pid))
    out = resume_mod.resume_interrupted(c)
    assert out == [f"rescan:{out[0].split(':')[1]}"]
    for _ in range(200):
        if ran:
            break
        time.sleep(0.01)
    assert ran and ran[0][0] == pid


def test_migrate_v3_adds_resume_column(tmp_path) -> None:
    """旧库（无 resume_json 列）挂接后自动补列。"""
    d = tmp_path / "old"
    d.mkdir()
    conn = sqlite3.connect(str(d / "voicecut.db"))
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, kind TEXT,"
                 " status TEXT, progress REAL, message TEXT, error TEXT,"
                 " result TEXT, depends_on TEXT, created REAL, started REAL,"
                 " finished REAL)")
    conn.commit()
    conn.close()
    fresh = db.get_conn(d)
    cols = [r["name"] for r in fresh.execute("PRAGMA table_info(tasks)")]
    assert "resume_json" in cols


def test_old_rows_resume_null_ignored(tmp_path) -> None:
    manager = TaskManager(conn=db.get_conn(tmp_path), gpu_workers=1, cpu_workers=1)
    db.exec_write(db.get_conn(tmp_path),
                  "INSERT OR REPLACE INTO tasks (id, kind, status, progress, created)"
                  " VALUES ('legacy', 'speakers', 'interrupted', 0, ?)", (time.time(),))
    assert manager.interrupted_resume_payloads() == []   # 旧任务无载荷 → 不恢复


def test_rescan_resume_recomputes_warm(tmp_path, monkeypatch) -> None:
    """恢复 rescan 时按当前缓存冷暖重算 use_cpu_embed，不沿用崩溃前的值。"""
    warm = {"v": False}

    def _fake_warm(cc, project_id):
        return warm["v"]

    monkeypatch.setattr(projects_bp, "_emb_cache_warm", _fake_warm)
    c = WebContext(AppConfig(workdir=tmp_path),
                   MediaStore(tmp_path),
                   TaskManager(conn=db.get_conn(tmp_path), gpu_workers=1,
                               cpu_workers=1), get_logger())
    pid = db.ensure_default_project(db.get_conn(tmp_path))
    pr.set_pool_emb_model(tmp_path, pid, "m")          # 池有 tag + 当前源不同 → 守卫拦截，安全跑完
    warm["v"] = True
    db.exec_write(db.get_conn(tmp_path),
                  "INSERT OR REPLACE INTO tasks (id, kind, status, progress,"
                  " created, resume_json) VALUES ('o','rescan','interrupted',0,?,?)",
                  (time.time(), '{"project_id": "%s", "samples": []}' % pid))
    out = resume_mod.resume_interrupted(c)
    assert out and out[0].startswith("rescan:")


def test_mark_resumed_prevents_reecho(tm) -> None:
    """回归：恢复重提后旧 interrupted 行必须转出该状态——否则每次重启
    都会把同一批任务再捞一遍（恢复雪球，曾一次堆出 15 个重复训练）。"""
    manager, conn = tm
    gate = threading.Event()
    tid = manager.submit(gate.wait, kind="rescan", resume={"project_id": "p1"})
    for _ in range(200):
        if manager.get(tid)["status"] == "running":
            break
        time.sleep(0.01)
    gate.set()
    for _ in range(100):
        if manager.get(tid)["status"] == "done":
            break
        time.sleep(0.01)
    # 模拟进程崩溃后下次启动：残留 pending/running 行被标 interrupted
    conn.execute("UPDATE tasks SET status='interrupted', message='服务重启，任务中断'"
                 " WHERE id=?", (tid,))
    assert any(r["id"] == tid for r in manager.interrupted_resume_payloads())
    # 重提成功 → mark_resumed → 旧行不再被捞回
    manager.mark_resumed(tid, "newtask1")
    assert all(r["id"] != tid for r in manager.interrupted_resume_payloads())
    row = conn.execute("SELECT status, message FROM tasks WHERE id=?", (tid,)).fetchone()
    assert row["status"] == "cancelled" and "newtask1" in row["message"]


def test_archive_stale_checkpoints_recreates_dir(tmp_path) -> None:
    """归档搬走断点目录后必须原地重建再写指纹。

    回归：2026-10-01 归档后 sig_file.write_text 打在被搬空的原路径上 →
    FileNotFoundError，连续两次提交死在同一处；S2 的 2 小时断点也被
    误归档。修复后：归档 → 重建空目录 → 写入当前 sig，且下次指纹命中
    不再归档。
    """
    import json

    from app.web import training as training_mod

    root = tmp_path / "gsv"
    expd = root / "logs" / "exp1"
    (expd / "logs_s2_v2ProPlus").mkdir(parents=True)
    (expd / "logs_s2_v2ProPlus" / "G_590.pth").write_bytes(b"x")
    # 断点目录里记录的是上一轮的旧指纹
    (expd / "logs_s2_v2ProPlus" / ".vc_train_sig").write_text("oldsig", encoding="utf-8")
    (expd / ".vc_export_done.json").write_text(
        json.dumps({"sig": "cursig"}), encoding="utf-8")
    settings = {"root": str(root), "exp_root": "logs"}

    logs: list[str] = []
    training_mod._archive_stale_checkpoints(settings, "exp1", logs.append)

    assert any("归档" in ln for ln in logs)
    assert (expd / "logs_s2_v2ProPlus" / ".vc_train_sig").read_text(
        encoding="utf-8") == "cursig"          # 新指纹落在原路径，不再 FileNotFoundError
    assert not (expd / "logs_s2_v2ProPlus" / "G_590.pth").exists()  # 旧断点已归档
    archived = list(expd.glob("logs_s2_v2ProPlus.pre*"))
    assert len(archived) == 1 and (archived[0] / "G_590.pth").exists()

    # 二次运行：指纹命中，不再归档
    logs2: list[str] = []
    training_mod._archive_stale_checkpoints(settings, "exp1", logs2.append)
    assert logs2 == []
    assert len(list(expd.glob("logs_s2_v2ProPlus.pre*"))) == 1
