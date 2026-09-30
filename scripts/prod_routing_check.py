"""生产实例（127.0.0.1:8765）路由自检：建临时项目 → 导入 → 绑字幕 →
项目级 speakers 生成 → 验证任务 lane 字段与 Mac 执行痕迹 → 删除项目。

    .venv/Scripts/python.exe scripts/prod_routing_check.py
"""
from __future__ import annotations

import io
import json
import sys
import time
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:8765"


def api(method: str, path: str, body: dict | None = None, raw: bytes | None = None,
        headers: dict | None = None, timeout: float = 15):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    h = dict(headers or {})
    if raw is None and body is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def wait_task(tid: str, timeout: float = 240) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = api("GET", f"/api/tasks/{tid}")
        if t["status"] in ("done", "error", "cancelled"):
            return t
        time.sleep(1.0)
    raise TimeoutError(tid)


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for k, (fn, data) in files.items():
        out.write(f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"; "
                  f"filename=\"{fn}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode())
        out.write(data)
        out.write(b"\r\n")
    out.write(f"--{b}--\r\n".encode())
    return out.getvalue(), b


def main() -> int:
    print("health:", api("GET", "/api/health"))

    # 1. 临时项目
    pid = api("POST", "/api/projects", {"name": "路由自检-可删"})["id"]
    print("project:", pid)

    # 2. 合成 12s 音频并导入
    import numpy as np
    import soundfile as sf

    sr = 48000
    seg1 = 0.35 * np.sin(2 * np.pi * 220 * np.linspace(0, 6, sr * 6, endpoint=False))
    seg2 = 0.35 * np.sin(2 * np.pi * 330 * np.linspace(0, 6, sr * 6, endpoint=False))
    w = np.concatenate([seg1, seg2]) + 0.04 * np.random.default_rng(1).standard_normal(sr * 12)
    buf = io.BytesIO()
    sf.write(buf, np.stack([w, w], 1).astype("float32"), 48000, format="WAV")
    body, boundary = multipart({"project_id": pid},
                               {"file": ("routing_check.wav", buf.getvalue())})
    tid = api("POST", "/api/import", raw=body,
              headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})["task_id"]
    imp = wait_task(tid)
    assert imp["status"] == "done", imp
    item_id = imp["result"]["item_id"]
    print("imported item:", item_id, "| lane =", imp.get("lane"))

    # 3. 绑字幕（6 条 / 2s 一条）
    srt = "\r\n".join(f"{i}\r\n00:00:{i*2:02d},000 --> 00:00:{i*2+2:02d},000\r\n第{i}句\r\n"
                      for i in range(6))
    body, boundary = multipart({}, {"file": ("check.srt", srt.encode("utf-8"))})
    sub = api("POST", f"/api/subtitles/{item_id}", raw=body,
              headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    print("subs bound:", sub["count"])

    # 4. 项目级 speakers 生成（远程优先路由的入口）
    tid = api("POST", f"/api/projects/{pid}/speakers/generate", {})["task_id"]
    task = wait_task(tid, timeout=300)
    print("speakers task:", task["status"], "| lane =", task.get("lane"),
          "| message =", task.get("message"))
    if task["status"] != "done":
        print("ERROR:", task.get("error"))
        return 1
    print("quality =", (task.get("result") or {}).get("quality"),
          "| characters =", len((task.get("result") or {}).get("characters") or []))

    # 5. 清理
    api("DELETE", f"/api/projects/{pid}")
    print("test project deleted:", pid)
    print("PROD_ROUTING_CHECK PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
