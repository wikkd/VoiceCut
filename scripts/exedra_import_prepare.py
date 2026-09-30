"""把 Exedra 素材导入 VoiceCut「鹿目圆」项目。

三条线各合并成一个长音频(片段间 0.4s 静音),上传后写入 segments:
- text = 日文台词, language=JP, characterId=鹿目圆, locked=True(用户已审查确认)
产物: workdir/exedra/import_bundle/{name}.wav + {name}.segments.json
"""
import json
import pathlib
import sys

import numpy as np
import soundfile as sf

sys.path.insert(0, ".")
WORKDIR = pathlib.Path("workdir")
OUT = WORKDIR / "exedra" / "import_bundle"
OUT.mkdir(parents=True, exist_ok=True)
SR = 32000
GAP = 0.4
PID = "p-2228d82dc9"
ROLE = "char_f4180f57d6"  # 鹿目圆


def concat(items: list[tuple[pathlib.Path, str]], name: str) -> dict:
    """items: [(wav_path, text)] → 合并 wav + segments。"""
    segs = []
    chunks = [np.zeros(int(SR * GAP), dtype="float32")]
    cursor = float(GAP)
    n_bad = 0
    for wav, text in items:
        if not wav.exists():
            n_bad += 1
            continue
        try:
            x, sr = sf.read(str(wav), dtype="float32")
        except Exception:  # noqa: BLE001
            n_bad += 1
            continue
        if sr != SR:
            n_bad += 1
            continue
        if x.ndim > 1:
            x = x.mean(axis=1)
        dur = len(x) / SR
        segs.append({"start": round(cursor, 3), "end": round(cursor + dur, 3),
                     "dur": round(dur, 3), "text": text})
        chunks.append(x)
        chunks.append(np.zeros(int(SR * GAP), dtype="float32"))
        cursor += dur + GAP
    merged = np.concatenate(chunks)
    wav_out = OUT / f"{name}.wav"
    sf.write(wav_out, merged, SR, subtype="PCM_16")
    segj = OUT / f"{name}.segments.json"
    json.dump(segs, open(segj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"{name}: {len(segs)} 片段 / {cursor/60:.1f} 分钟 / 跳过 {n_bad} → {wav_out.name}")
    return {"name": name, "wav": str(wav_out), "segments": str(segj), "count": len(segs)}


bundles = []

# ① exedra.wiki 系统语音
man1 = json.load(open(WORKDIR / "exedra_madoka_voice_manifest.json", encoding="utf-8"))
files1 = sorted({x["file"] for x in man1 if x.get("file")})
txt1 = {}
for x in man1:
    f = x.get("file")
    if f and (f not in txt1 or len(x["text"]) > len(txt1[f])):
        txt1[f] = x["text"]
items1 = [(WORKDIR / "exedra/import/clips" / f"{i:03d}.wav", txt1.get(f, ""))
          for i, f in enumerate(files1)]
bundles.append(concat(items1, "Exedra_系统语音"))

# ② 剧情语音
lines = json.load(open(WORKDIR / "exedra/story/madoka_lines.json", encoding="utf-8"))
items2 = []
for x in lines:
    if not x["cues"]:
        continue
    key = f"{x['story']}_{x['section']}_{x['line']}_0"
    w = WORKDIR / "exedra/story/audio_wav" / f"{key}.wav"
    if w.exists():
        items2.append((w, x["text"].replace("\\n", " ")))
bundles.append(concat(items2, "Exedra_剧情语音"))

# ③ 手游通用(general voice,Whisper 转写)
t3 = json.load(open(WORKDIR / "exedra/general_voice/transcripts.json", encoding="utf-8"))
items3 = []
seen = set()
for x in t3:
    if not x.get("jp"):
        continue
    key = f"{x['card']}_{x['cue']}"
    if x["cue"] in seen:      # 跨卡面同一 cue 去重
        continue
    w = WORKDIR / "exedra/general_voice/wav" / f"{key}.wav"
    if w.exists():
        items3.append((w, x["jp"]))
        seen.add(x["cue"])
bundles.append(concat(items3, "MagiReco_通用语音"))

json.dump(bundles, open(OUT / "bundles.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("\n合并完成。下一步: 上传 + 写 segments。")
