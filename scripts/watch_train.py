"""训练管线监控：任务状态 + 关键阶段日志行（跳过进度条刷屏）。

用法: python scripts/watch_train.py [task_id] [日志行数]
默认 task_id=725cc79cf0eb（2026-09-29 v2ProPlus 重训）。
"""
import json
import re
import sys
import urllib.request

TASK = sys.argv[1] if len(sys.argv) > 1 else "725cc79cf0eb"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 25

t = json.load(urllib.request.urlopen(
    f"http://127.0.0.1:8765/api/tasks/{TASK}", timeout=8))
print(f"status: {t['status']} | progress: {round(t.get('progress', 0)*100, 1)}%")
print(f"message: {t.get('message')}")

j = json.load(urllib.request.urlopen(
    f"http://127.0.0.1:8765/api/training/roles/char_f4180f57d6/logs?task={TASK}", timeout=8))
lines = (j.get("logs") or "").splitlines()
keep = [ln for ln in lines
        if not re.search(r"\d+%\|", ln) and "it/s" not in ln]
for ln in keep[-N:]:
    print(" ", ln)
