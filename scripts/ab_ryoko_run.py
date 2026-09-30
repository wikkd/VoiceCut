"""A/B 实验：带荧 vs 不带荧 哪个拟合更好（串行两版全链训练+自动选版）。

A = 鹿目圆-ab-full     全量 3576 段（含荧 1038）
B = 鹿目圆-ab-noRyoko  排除 旅行者荧_JP_01/02/03 → 2538 段

用法：.venv/Scripts/python.exe scripts/ab_ryoko_run.py
幂等：training_runs 已有 {exp}-best 记录的版本跳过；中断后重跑续。
前提：8765 实例已以 --no-reload 启动；GPU 空闲；训练页排除清单为空。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
BASE = "http://127.0.0.1:8765"
ROLE = "char_f4180f57d6"
PROJECT = "p-2228d82dc9"
EPOCHS = 30
POLL = 60.0


def api(method: str, path: str, body: dict | None = None):
    import urllib.request

    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def find_ryoko_ids() -> list[str]:
    con = sqlite3.connect(os.path.abspath("workdir/voicecut.db"))
    rows = con.execute(
        "SELECT id FROM items WHERE name LIKE '旅行者荧_JP%' AND kind='audio'").fetchall()
    con.close()
    return sorted(r[0] for r in rows)


def vinyl_id() -> str:
    """ClariS 黑胶（音乐，永久排除）——两版共同基线。"""
    con = sqlite3.connect(os.path.abspath("workdir/voicecut.db"))
    row = con.execute(
        "SELECT id FROM items WHERE name LIKE '%黑胶%'").fetchone()
    con.close()
    return row[0]


def set_exclude(ids: list[str]) -> None:
    """全量替换语义：POST /api/training/roles/<id>/items {"excluded": [...]}。"""
    api("POST", f"/api/training/roles/{ROLE}/items",
        {"project_id": PROJECT, "excluded": list(ids)})


def wait_task(tid: str, label: str) -> dict:
    t0 = time.time()
    last = ""
    while True:
        t = api("GET", f"/api/tasks/{tid}")
        st = t.get("status")
        msg = (t.get("message") or "")[:90]
        if msg != last or st != "running":
            last = msg
            print(f"[{label}] {time.strftime('%H:%M:%S')} {st} "
                  f"{t.get('progress', 0) * 100:.0f}% {msg}", flush=True)
        if st in ("done", "error", "cancelled"):
            return t
        if time.time() - t0 > 12 * 3600:
            raise SystemExit(f"{label} 超时（12h）")
        time.sleep(POLL)


def ensure_idle() -> None:
    """提交前 GPU 守卫：有活动任务一律不叠（等它结束）。"""
    while True:
        act = api("GET", "/api/tasks/active")
        if not act:
            return
        print(f"等待活动任务结束: {act[0]['id']} {act[0].get('message', '')[:60]}", flush=True)
        time.sleep(POLL)


def submit(exp_name: str) -> str:
    body = {"project_id": PROJECT,
            "exp_name": exp_name,
            "epochs_s1": EPOCHS, "epochs_s2": EPOCHS,
            "quality": False, "export": True, "preprocess": True,
            "train_s2": True, "train_s1": True}
    r = api("POST", f"/api/training/roles/{ROLE}/pipeline", body)
    print("提交:", r, flush=True)
    return r["task_id"]


def best_recorded(exp: str) -> bool:
    con = sqlite3.connect(os.path.abspath("workdir/voicecut.db"))
    n = con.execute("SELECT COUNT(*) FROM training_runs WHERE exp=?",
                    (f"{exp}-best",)).fetchone()[0]
    con.close()
    return n > 0


def main() -> None:
    ryoko = find_ryoko_ids()
    print("荧素材 id:", ryoko, flush=True)
    assert len(ryoko) == 3, f"应找到 3 个荧素材，实际 {ryoko}"

    vinyl = vinyl_id()
    print("黑胶（永久排除）:", vinyl, flush=True)
    if best_recorded("鹿目圆-ab-full"):
        print("A 版已有 best 记录，跳过", flush=True)
    else:
        ensure_idle()
        set_exclude([vinyl])                  # A = 全量除黑胶
        tid = submit("鹿目圆-ab-full")
        t = wait_task(tid, "A-full")
        if t["status"] != "done":
            raise SystemExit(f"A 版失败: {t.get('error')}")

    if best_recorded("鹿目圆-ab-noRyoko"):
        print("B 版已有 best 记录，跳过", flush=True)
    else:
        set_exclude([vinyl] + ryoko)          # B = 无荧无黑胶
        try:
            ensure_idle()
            tid = submit("鹿目圆-ab-noRyoko")
            t = wait_task(tid, "B-noRyoko")
            if t["status"] != "done":
                raise SystemExit(f"B 版失败: {t.get('error')}")
        finally:
            set_exclude([vinyl])              # 恢复：只留黑胶排除（历史基线）
    print("两版全部完成 → scripts/ab_ryoko_report.py 出对比报告", flush=True)


if __name__ == "__main__":
    main()
