"""下载 madoka 剧情语音(414 条,三种 cue 体系)+ 解码为 wav。

URL 规则(逆向自 magireader reader JS):
- fullvoice/section_*/vo_full_* → R2: /{cue}_hca.hca
- vo_*                        → R2: /voice/{cue}_hca.hca
- cv_*                        → magireader /audio/exedra-local/{cue}.ogg
输出: workdir/exedra/story/audio_raw/ + audio_wav/
"""
import json
import pathlib
import subprocess
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

R2 = "https://pub-70a248f1a6fe4ca597e7a10f8b95dfd8.r2.dev"
MR = "https://magireader.pages.dev"
RAW = pathlib.Path("workdir/exedra/story/audio_raw")
WAV = pathlib.Path("workdir/exedra/story/audio_wav")
RAW.mkdir(parents=True, exist_ok=True)
WAV.mkdir(parents=True, exist_ok=True)
VGM = "workdir/exedra/vgmstream/vgmstream-cli.exe"
FFMPEG = "D:/ffmpeg/ffmpeg.exe"

opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "Mozilla/5.0 (research)")]

lines = json.load(open("workdir/exedra/story/madoka_lines.json", encoding="utf-8"))
voiced = [x for x in lines if x["cues"]]
# 展平: 一条台词可能多个 cue(极少),各存
items = []
for x in voiced:
    for ci, cue in enumerate(x["cues"]):
        items.append((x, ci, cue))
print(f"待下载音频: {len(items)}")


def url_for(cue: str) -> tuple[list[str], str]:
    """→ (候选 URL 列表, 扩展名)。cv_* 先站内后 exedra.wiki 兜底。"""
    if cue.startswith("fullvoice/"):
        return [f"{R2}/{urllib.parse.quote(cue)}_hca.hca"], "hca"
    if cue.startswith("vo_"):
        return [f"{R2}/voice/{cue}_hca.hca"], "hca"
    if cue.startswith("cv_"):
        return [f"{MR}/audio/exedra-local/{cue}.ogg",
                f"https://exedra.wiki/wiki/Special:Redirect/file/{cue}.ogg"], "ogg"
    return [], ""


def fetch(x, ci, cue) -> tuple[str, bool, str]:
    key = f"{x['story']}_{x['section']}_{x['line']}_{ci}"
    urls, ext = url_for(cue)
    if not urls:
        return key, False, "unknown cue"
    raw_f = RAW / f"{key}.{ext}"
    if not raw_f.exists() or raw_f.stat().st_size < 500:
        got = False
        last_err = ""
        for url in urls:
            for a in range(2):
                try:
                    with opener.open(url, timeout=45) as r:
                        data = r.read()
                    if len(data) < 500:
                        last_err = f"small {len(data)}"
                        continue
                    raw_f.write_bytes(data)
                    got = True
                    break
                except Exception as e:  # noqa: BLE001
                    last_err = str(e)[:60]
                    time.sleep(1 + a)
            if got:
                break
        if not got:
            return key, False, last_err
    # 解码 → 32k mono wav
    wav_f = WAV / f"{key}.wav"
    if wav_f.exists() and wav_f.stat().st_size > 1000:
        return key, True, "cached"
    tmp = RAW / f"{key}.tmp.wav"
    r1 = subprocess.run([VGM, "-o", str(tmp), str(raw_f)], capture_output=True, timeout=120)
    if not tmp.exists():
        return key, False, "vgmstream: " + (r1.stderr or b"").decode("utf-8", "replace")[:60]
    subprocess.run([FFMPEG, "-y", "-i", str(tmp), "-ar", "32000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(wav_f)], capture_output=True, timeout=120)
    tmp.unlink(missing_ok=True)
    if not wav_f.exists():
        return key, False, "ffmpeg fail"
    # 记录元数据(时长)
    return key, True, f"{raw_f.stat().st_size}B"


ok = fail = 0
fails = []
with ThreadPoolExecutor(max_workers=6) as ex:
    futs = [ex.submit(fetch, x, ci, cue) for x, ci, cue in items]
    for i, fut in enumerate(as_completed(futs), 1):
        key, good, info = fut.result()
        ok += good
        if not good:
            fail += 1
            fails.append((key, info))
        if i % 100 == 0 or i == len(items):
            print(f"[{i}/{len(items)}] ok={ok} fail={fail}", flush=True)

print(f"完成: ok={ok} fail={fail}")
for k, e in fails[:20]:
    print("  失败:", k, e)
json.dump(fails, open("workdir/exedra/story/audio_failed.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("wav 总大小:",
      sum(p.stat().st_size for p in WAV.glob("*.wav")) // 1024, "KB")
