"""抓 magireader general_voice:鹿目圆本体卡面 → cue 列表 → R2 下载 HCA → 转 wav。

卡面白名单(圆的正常声线,悠木碧):
  200100 基础 / 200151 泳装18 / 200152 睡衣 / 210000 晴着
  210100 圆神 / 210500 / 210600 / 210401(双人卡分体·圆单独)
排除: まどか先輩系(搞笑声线)、环彩羽、鹿目阿罗哈、组合合声卡。
"""
import json
import pathlib
import re
import subprocess
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

MR = "https://magireader.pages.dev"
R2 = "https://pub-70a248f1a6fe4ca597e7a10f8b95dfd8.r2.dev"
ROOT = pathlib.Path("workdir/exedra/general_voice")
RAW = ROOT / "raw"
WAV = ROOT / "wav"
TXT = ROOT / "txt"
for d in (RAW, WAV, TXT):
    d.mkdir(parents=True, exist_ok=True)
VGM = "workdir/exedra/vgmstream/vgmstream-cli.exe"
FFMPEG = "D:/ffmpeg/ffmpeg.exe"

CARDS = ["200100", "200151", "200152", "210000", "210100", "210500", "210600", "210401"]

opener = urllib.request.build_opener()
opener.addheaders = [("User-Agent", "Mozilla/5.0 (research)")]

CUE_RE = re.compile(r"(vo_[a-z0-9_]+?)(?:｜|\|)([\d.]+)秒")


def get(url: str, timeout: int = 45) -> bytes | None:
    for a in range(3):
        try:
            with opener.open(url, timeout=timeout) as r:
                return r.read()
        except Exception:  # noqa: BLE001
            if a == 2:
                return None
            time.sleep(1 + a)
    return None


# 阶段 1: 抓 cn.txt 并提取 cue
all_cues = []
for card in CARDS:
    tf = TXT / f"{card}_cn.txt"
    if not tf.exists():
        data = get(f"{MR}/data/general_voice/{card}/{card}_cn.txt")
        if data is None:
            print(f"{card}: txt 下载失败")
            continue
        tf.write_bytes(data)
    text = tf.read_text(encoding="utf-8", errors="replace")
    cues = CUE_RE.findall(text)
    print(f"{card}: {len(cues)} 条 cue")
    for cue, dur in cues:
        all_cues.append({"card": card, "cue": cue, "dur": float(dur)})

print(f"总 cue: {len(all_cues)}")
json.dump(all_cues, open(ROOT / "cues.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)


# 阶段 2: 下载 + 转码
def fetch(item: dict) -> tuple[str, bool, str]:
    cue, card = item["cue"], item["card"]
    key = f"{card}_{cue}"
    raw_f = RAW / f"{key}.hca"
    if not raw_f.exists() or raw_f.stat().st_size < 500:
        data = get(f"{R2}/voice/{cue}_hca.hca")
        if data is None or len(data) < 500:
            return key, False, "download fail"
        raw_f.write_bytes(data)
    wav_f = WAV / f"{key}.wav"
    if wav_f.exists() and wav_f.stat().st_size > 1000:
        return key, True, "cached"
    tmp = RAW / f"{key}.tmp.wav"
    subprocess.run([VGM, "-o", str(tmp), str(raw_f)], capture_output=True, timeout=120)
    if not tmp.exists():
        return key, False, "vgmstream fail"
    subprocess.run([FFMPEG, "-y", "-i", str(tmp), "-ar", "32000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(wav_f)], capture_output=True, timeout=120)
    tmp.unlink(missing_ok=True)
    return (key, True, "") if wav_f.exists() else (key, False, "ffmpeg fail")


print("=== 下载 + 转码 ===")
ok = fail = 0
fails = []
with ThreadPoolExecutor(max_workers=6) as ex:
    futs = [ex.submit(fetch, c) for c in all_cues]
    for i, fut in enumerate(as_completed(futs), 1):
        key, good, info = fut.result()
        ok += good
        if not good:
            fail += 1
            fails.append((key, info))
        if i % 50 == 0 or i == len(all_cues):
            print(f"[{i}/{len(all_cues)}] ok={ok} fail={fail}", flush=True)

print(f"完成: ok={ok} fail={fail}")
for k, e in fails[:10]:
    print("  失败:", k, e)
print("wav 总大小:", sum(p.stat().st_size for p in WAV.glob("*.wav")) // 1024, "KB")
