"""对齐 magireader 剧本与语音：提取「まどか」台词 → 语音 cue → 下载 hca。

阶段:
1. 下载有语音的 1243 个 story 的 jp 剧本
2. 解析每行「角色: 台词」,按 Section 分组
3. 与 story-voice/{id}.json 的 cues 对齐(line ↔ 台词行)
4. 汇总 madoka_lines.json: [{story, section, line, text, cue_ids}]
"""
import json
import pathlib
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = "https://magireader.pages.dev"
ROOT = pathlib.Path("workdir/exedra/story")
TXT = ROOT / "story-jp"
TXT.mkdir(parents=True, exist_ok=True)

opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "Mozilla/5.0 (research)")]

voice_index = json.load(open("workdir/exedra/story_voice_index.json", encoding="utf-8"))["stories"]
story_index = {x["id"]: x for x in json.load(open("workdir/exedra/story_index.json", encoding="utf-8"))}

jobs = []
for sid in voice_index:
    si = story_index.get(sid)
    if si and si.get("path_jp"):
        jobs.append((sid, si["path_jp"]))
print(f"有语音且有日文剧本: {len(jobs)} / 语音 story {len(voice_index)}")


def fetch_txt(sid: str, path: str) -> tuple[str, bool]:
    f = TXT / f"{sid}.txt"
    if f.exists() and f.stat().st_size > 10:
        return sid, True
    url = BASE + urllib.parse.quote(path)
    for a in range(3):
        try:
            with opener.open(url, timeout=45) as r:
                data = r.read()
            f.write_bytes(data)
            return sid, True
        except Exception:  # noqa: BLE001
            if a == 2:
                return sid, False
            time.sleep(1 + a)
    return sid, False


print("=== 下载日文剧本 ===")
ok = fail = 0
with ThreadPoolExecutor(max_workers=8) as ex:
    futs = [ex.submit(fetch_txt, sid, p) for sid, p in jobs]
    for i, fut in enumerate(as_completed(futs), 1):
        sid, good = fut.result()
        ok += good
        fail += not good
        if i % 200 == 0:
            print(f"[{i}/{len(jobs)}] ok={ok} fail={fail}", flush=True)
print(f"txt: ok={ok} fail={fail}")

# ── 解析与对齐 ──
SEC_RE = re.compile(r"^---\[\s*(Section[^\]]*?)\s*\]")
LINE_RE = re.compile(r"^([^:：]{1,20})[:：]\s*(.*)$")


def parse_sections(text: str) -> list[list[dict]]:
    """→ [[{speaker, text}, ...], ...] 按 Section 分块。"""
    blocks: list[list[dict]] = []
    cur: list[dict] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if SEC_RE.match(line):
            if cur:
                blocks.append(cur)
            cur = []
            continue
        if not line.strip():
            continue
        m = LINE_RE.match(line)
        if m:
            cur.append({"speaker": m.group(1).strip(), "text": m.group(2).strip()})
        else:
            # 续行(台词换行 \n 已被 txt 转成真实换行)并入上一句
            if cur:
                cur[-1]["text"] += line.strip()
    if cur:
        blocks.append(cur)
    return blocks


madoka = []
stats = {"stories": 0, "lines": 0, "voiced": 0, "madoka": 0, "madoka_voiced": 0}
for sid in sorted(voice_index):
    tf = TXT / f"{sid}.txt"
    vf = ROOT / "story-voice" / f"{sid}.json"
    if not tf.exists() or not vf.exists():
        continue
    blocks = parse_sections(tf.read_text(encoding="utf-8", errors="replace"))
    vj = json.load(open(vf, encoding="utf-8"))
    vsecs = vj.get("sections") or []
    stats["stories"] += 1
    # 对齐:txt Section i ↔ voice sections[i]
    for bi, block in enumerate(blocks):
        vsec = vsecs[bi] if bi < len(vsecs) else None
        cue_by_line: dict[int, list[str]] = {}
        if vsec:
            for c in vsec.get("cues") or []:
                ln = c.get("line")
                if isinstance(ln, int):
                    cue_by_line.setdefault(ln, []).extend(c.get("ids") or [])
        for li, row in enumerate(block):
            stats["lines"] += 1
            cues = cue_by_line.get(li) or []
            if cues:
                stats["voiced"] += 1
            if row["speaker"] in ("まどか", "鹿目まどか", "まどか(先輩)"):
                stats["madoka"] += 1
                if cues:
                    stats["madoka_voiced"] += 1
                madoka.append({"story": sid, "section": bi, "line": li,
                               "speaker": row["speaker"], "text": row["text"],
                               "cues": cues})

json.dump(madoka, open("workdir/exedra/story/madoka_lines.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print()
print("=== 对齐结果 ===")
print(f"story 处理: {stats['stories']}")
print(f"台词总行: {stats['lines']} | 有配音: {stats['voiced']}")
print(f"まどか 台词: {stats['madoka']} | 其中有配音: {stats['madoka_voiced']}")
print(f"输出: workdir/exedra/story/madoka_lines.json")
