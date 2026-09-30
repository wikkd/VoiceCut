"""抓取 magireader 全部故事数据：voice json + jp 剧本,提取「まどか」台词及其语音 cue。

产出:
- workdir/exedra/story/story-voice/{id}.json    (cue 映射)
- workdir/exedra/story/story-jp/{id}.txt        (日文剧本)
- workdir/exedra/story/madoka_lines.json        ([{story, line, text, cues, section}])
"""
import json
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = "https://magireader.pages.dev"
ROOT = pathlib.Path("workdir/exedra/story")
VOICE = ROOT / "story-voice"
TXT = ROOT / "story-jp"
VOICE.mkdir(parents=True, exist_ok=True)
TXT.mkdir(parents=True, exist_ok=True)

opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "Mozilla/5.0 (research)")]

index = json.load(open("workdir/exedra/story_voice_index.json", encoding="utf-8"))["stories"]
print(f"story 总数: {len(index)}")


def get(url: str, retries: int = 3) -> bytes | None:
    for a in range(retries):
        try:
            with opener.open(url, timeout=45) as r:
                return r.read()
        except Exception:  # noqa: BLE001
            if a == retries - 1:
                return None
            time.sleep(1 + a)
    return None


def fetch_voice(sid: str, path: str) -> tuple[str, bool]:
    f = VOICE / f"{sid}.json"
    if f.exists() and f.stat().st_size > 10:
        return sid, True
    data = get(BASE + path)
    if data is None:
        return sid, False
    f.write_bytes(data)
    return sid, True


print("=== 阶段 1: 下载 story-voice json ===")
ok = fail = 0
with ThreadPoolExecutor(max_workers=8) as ex:
    futs = [ex.submit(fetch_voice, sid, v["path"]) for sid, v in index.items()]
    for i, fut in enumerate(as_completed(futs), 1):
        sid, good = fut.result()
        ok += good
        fail += not good
        if i % 200 == 0:
            print(f"[{i}/{len(index)}] ok={ok} fail={fail}", flush=True)
print(f"voice json: ok={ok} fail={fail}")

# 阶段 2: 找到含对话的 txt 路径。reader URL 用 cn/jp 路径,但 txt 的真实路径需要推导。
# 从任意一个 story 页面抓取。先试常见模式。
print("=== 阶段 2: 剧本 txt 路径探测 ===")
sample = get(BASE + "/reader/000001")
if sample:
    m = re.search(rb'/data/main_story/[^"&\\]+\.txt', sample)
    print("发现 txt 路径样例:", m.group(0)[:120].decode("utf-8", "replace") if m else "无")
