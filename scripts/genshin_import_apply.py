"""genshin 增量导入 apply：上传 4 个 bundle 到鹿目圆项目 + 写 segments。

镜像 exedra_import_apply.py：临时关 auto_analyze → 上传 → 轮询任务 →
写段（text/JP/指派鹿目圆/locked=True）→ 恢复 auto_analyze。
"""
from __future__ import annotations
import json
import pathlib
import time
import urllib.request

API = "http://127.0.0.1:8765"
PID = "p-2228d82dc9"
ROLE = "char_f4180f57d6"
OUT = pathlib.Path("workdir/imports/genshin/import_bundle")

opener = urllib.request.build_opener()


def api_json(path: str, payload: dict | None = None, method: str = "GET"):
    req = urllib.request.Request(
        API + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method=method)
    with opener.open(req, timeout=120) as r:
        return json.loads(r.read().decode())


def upload(wav: pathlib.Path, name: str) -> str:
    boundary = "----vcimport" + str(int(time.time() * 1000))
    body = [
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{name}.wav"'.encode(),
        b"Content-Type: audio/wav",
        b"",
        wav.read_bytes(),
        f"--{boundary}".encode(),
        b'Content-Disposition: form-data; name="project_id"',
        b"",
        PID.encode(),
        f"--{boundary}--".encode(),
    ]
    req = urllib.request.Request(
        API + "/api/import", data=b"\r\n".join(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST")
    with opener.open(req, timeout=600) as r:
        return json.loads(r.read().decode())["task_id"]


def wait_task(tid: str, timeout: float = 1800) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = api_json(f"/api/tasks/{tid}")
        if t["status"] in ("done", "error", "cancelled"):
            return t
        time.sleep(3)
    raise RuntimeError(f"任务 {tid} 超时")


def main() -> None:
    bundles = json.load(open(OUT / "bundles.json", encoding="utf-8"))
    print(f"待导入: {len(bundles)} 个合并音频")

    st = api_json(f"/api/projects/{PID}/settings", {"auto_analyze": False}, "POST")
    print("auto_analyze 已关闭")

    results = []
    try:
        for b in bundles:
            wav = pathlib.Path(b["wav"])
            print(f"上传 {wav.name} ({wav.stat().st_size//1048576}MB) ...", flush=True)
            tid = upload(wav, b["name"])
            t = wait_task(tid)
            if t["status"] != "done":
                print(f"  导入失败: {t.get('message')}")
                continue
            item_id = (t.get("result") or {}).get("item_id")
            print(f"  导入完成 item={item_id}")
            if not item_id:
                continue
            segs = json.load(open(b["segments"], encoding="utf-8"))
            payload_segs = [{
                "id": f"seg_gs_{b['name'][-4:]}_{i:04d}",
                "start": s["start"], "end": s["end"],
                "text": s["text"], "language": "JP",
                "speakerLabel": "鹿目圆", "characterId": ROLE,
                "locked": True,
            } for i, s in enumerate(segs)]
            api_json(f"/api/items/{item_id}/project",
                     {"segments": payload_segs, "speaker_segments": []}, "POST")
            print(f"  写入 {len(payload_segs)} 片段(locked)")
            results.append({"name": b["name"], "item_id": item_id,
                            "segs": len(payload_segs)})
    finally:
        api_json(f"/api/projects/{PID}/settings", {"auto_analyze": True}, "POST")
        print("auto_analyze 已恢复")

    json.dump(results, open(OUT / "imported.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    total = sum(r["segs"] for r in results)
    print(f"\n导入完成: {len(results)} 素材 / {total} 片段")


if __name__ == "__main__":
    main()
