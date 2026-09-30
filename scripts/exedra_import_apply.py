"""上传合并音频到 VoiceCut「鹿目圆」项目并写入 segments。

- 临时关闭 auto_analyze(避免对已确认素材跑无用聚类)
- 上传 → 轮询导入任务 → 写 segments(文本/JP/指派鹿目圆/locked)
- 完成后恢复 auto_analyze
"""
import json
import pathlib
import sys
import time
import urllib.request

API = "http://127.0.0.1:8765"
PID = "p-2228d82dc9"
ROLE = "char_f4180f57d6"
OUT = pathlib.Path("workdir/exedra/import_bundle")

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
    body = []
    body.append(f"--{boundary}".encode())
    body.append(f'Content-Disposition: form-data; name="file"; filename="{wav.name}"'.encode())
    body.append(b"Content-Type: audio/wav")
    body.append(b"")
    body.append(wav.read_bytes())
    body.append(f"--{boundary}".encode())
    body.append(b'Content-Disposition: form-data; name="project_id"')
    body.append(b"")
    body.append(PID.encode())
    body.append(f"--{boundary}--".encode())
    data = b"\r\n".join(body)
    req = urllib.request.Request(
        API + "/api/import", data=data,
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

    # 1. 关自动分析
    st = api_json(f"/api/projects/{PID}/settings", {"auto_analyze": False}, "POST")
    print("auto_analyze 已关闭:", st)

    results = []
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
        # 2. 写 segments
        segs = json.load(open(b["segments"], encoding="utf-8"))
        payload_segs = []
        for i, s in enumerate(segs):
            payload_segs.append({
                "id": f"seg_ex_{b['name'][:6]}_{i:04d}",
                "start": s["start"], "end": s["end"],
                "text": s["text"], "language": "JP",
                "speakerLabel": "鹿目圆", "characterId": ROLE,
                "locked": True,
            })
        api_json(f"/api/items/{item_id}/project",
                 {"segments": payload_segs, "speaker_segments": []}, "POST")
        print(f"  写入 {len(payload_segs)} 片段(locked)")
        results.append({"name": b["name"], "item_id": item_id, "segs": len(payload_segs)})

    # 3. 恢复自动分析
    api_json(f"/api/projects/{PID}/settings", {"auto_analyze": True}, "POST")
    print("auto_analyze 已恢复")

    json.dump(results, open(OUT / "imported.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    total = sum(r["segs"] for r in results)
    print(f"\n导入完成: {len(results)} 素材 / {total} 片段")


if __name__ == "__main__":
    main()
