"""批量下载 Exedra 圆的语音(321 个 ogg,源:exedra.wiki Special:Redirect)。

- 输入: workdir/exedra_madoka_voice_manifest.json(文件名 + 日文台词)
- 输出: workdir/exedra/voices/{file}
- 并发 6,失败重试 3 次,断点续传(已存在的跳过)
"""
import json
import pathlib
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.request
import urllib.error
import time

MANIFEST = pathlib.Path("workdir/exedra_madoka_voice_manifest.json")
OUT = pathlib.Path("workdir/exedra/voices")
OUT.mkdir(parents=True, exist_ok=True)

BASE = "https://exedra.wiki/wiki/Special:Redirect/file/"
opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "Mozilla/5.0 (research; contact local)")]

files = sorted({x["file"] for x in json.load(open(MANIFEST, encoding="utf-8")) if x.get("file")})
todo = [f for f in files if not (OUT / f).exists() or (OUT / f).stat().st_size < 1000]
print(f"总文件 {len(files)},待下载 {len(todo)}")


def fetch(fn: str) -> tuple[str, bool, str]:
    url = BASE + urllib.parse.quote(fn)
    for attempt in range(3):
        try:
            with opener.open(url, timeout=40) as r:
                data = r.read()
            if len(data) < 1000:
                return fn, False, f"too small {len(data)}"
            (OUT / fn).write_bytes(data)
            return fn, True, f"{len(data)}B"
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                return fn, False, str(e)[:80]
            time.sleep(1.5 * (attempt + 1))
    return fn, False, "unreachable"


ok = fail = 0
failed = []
with ThreadPoolExecutor(max_workers=6) as ex:
    futs = {ex.submit(fetch, f): f for f in todo}
    for i, fut in enumerate(as_completed(futs), 1):
        fn, good, info = fut.result()
        if good:
            ok += 1
        else:
            fail += 1
            failed.append((fn, info))
        if i % 25 == 0 or i == len(todo):
            print(f"[{i}/{len(todo)}] ok={ok} fail={fail}", flush=True)

print(f"完成: 成功 {ok}, 失败 {fail}")
if failed:
    for fn, info in failed[:10]:
        print("  失败:", fn, info)
    json.dump(failed, open("workdir/exedra/voices_failed.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
print("总大小:", sum(p.stat().st_size for p in OUT.glob("*.ogg")) // 1024, "KB")
