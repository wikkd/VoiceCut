"""Exedra 语音 → VoiceCut 训练格式：转 wav、拼接、生成片段清单。

输出（workdir/exedra/import/）：
- clips/{NNN}.wav      单条 32k mono wav（与清单下标对应）
- merged.wav           全部拼接（VoiceCut 素材模型：长音频+时间轴片段）
- segments.json        [{idx, start, end, dur, text, file, kioku}]
"""
import json
import pathlib
import subprocess
import sys

VOICES = pathlib.Path("workdir/exedra/voices")
OUT = pathlib.Path("workdir/exedra/import")
CLIPS = OUT / "clips"
CLIPS.mkdir(parents=True, exist_ok=True)
VGM = "workdir/exedra/vgmstream/vgmstream-cli.exe"
FFMPEG = "D:/ffmpeg/ffmpeg.exe"

manifest = json.load(open("workdir/exedra_madoka_voice_manifest.json", encoding="utf-8"))
# 按文件名分组：同文件的多个 label(少数)取第一条(通常文本相同)
by_file = {}
for x in manifest:
    f = x.get("file")
    if not f:
        continue
    if f not in by_file or (not by_file[f]["text"] and x["text"]):
        by_file[f] = x

files = sorted(by_file)
print(f"唯一语音 {len(files)}")

import numpy as np
import soundfile as sf

SR = 32000
segs = []
merged = []
cursor = 0.0
idx = 0
fail = []
for f in files:
    src = VOICES / f
    if not src.exists():
        fail.append((f, "missing"))
        continue
    wav_tmp = OUT / f"{f}.tmp.wav"
    # vgmstream 解 ogg → wav(48k)，再 ffmpeg 重采样 32k mono
    r = subprocess.run([VGM, "-o", str(wav_tmp), str(src)],
                       capture_output=True, text=True, timeout=120)
    if not wav_tmp.exists():
        fail.append((f, (r.stderr or r.stdout)[:100]))
        continue
    out_clip = CLIPS / f"{idx:03d}.wav"
    r2 = subprocess.run([FFMPEG, "-y", "-i", str(wav_tmp), "-ar", str(SR),
                         "-ac", "1", "-c:a", "pcm_s16le", str(out_clip)],
                        capture_output=True, timeout=120)
    wav_tmp.unlink(missing_ok=True)
    if not out_clip.exists():
        fail.append((f, "ffmpeg fail"))
        continue
    data, sr = sf.read(out_clip, dtype="float32")
    dur = len(data) / sr
    # 去掉首尾静音再拼（保持片段边界干净）
    segs.append({"idx": idx, "start": round(cursor, 3), "end": round(cursor + dur, 3),
                 "dur": round(dur, 3), "text": by_file[f].get("text", ""),
                 "label": by_file[f].get("label", ""), "kioku": by_file[f].get("kioku", ""),
                 "file": f})
    merged.append(data)
    cursor += dur
    idx += 1

print(f"转换成功 {len(segs)}, 失败 {len(fail)}")
if fail:
    for f, e in fail[:8]:
        print("  失败:", f, e)

allwav = np.concatenate(merged) if merged else np.zeros(1, dtype="float32")
sf.write(OUT / "merged.wav", allwav, SR, subtype="PCM_16")
json.dump(segs, open(OUT / "segments.json", "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print(f"merged.wav: {len(allwav)/SR:.1f}s ({len(allwav)/SR/60:.1f}min)")
print(f"总时长(片段): {sum(s['dur'] for s in segs):.1f}s")
durs = sorted(s["dur"] for s in segs)
print(f"时长分布: min={durs[0]:.2f} p25={durs[len(durs)//4]:.2f} "
      f"p50={durs[len(durs)//2]:.2f} p75={durs[3*len(durs)//4]:.2f} max={durs[-1]:.2f}")
