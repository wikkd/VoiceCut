"""genshin-voice Heroine.zip 增量导入（2026-09-30 下载的第一梯队素材）。

fresh_with_text.json：与旧库去重后的 687 条新语音（69.9 min），全部带官方转写。
文本清洗：#{M#男主}{F#女主} 成对标记取 F 侧（荧=女主人公）、PLAYERAVATAR/
MATEAVATAR 代词标记映射荧语境（GIRLFIRST→私、YING→蛍、KONG→空）、
REALNAME→フリナ、NICKNAME→蛍。清洗不干净的条目丢弃（宁缺毋滥）。
合并为若干长 wav（exedra_import_prepare 同款打包）→ 上传 → 写 segments
（locked=True，指派鹿目圆）。

流程：prepare（本机合并）→ apply（上传+写段）。
"""
from __future__ import annotations
import json
import re
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
WORKDIR = Path(__file__).resolve().parent.parent / "workdir"
SRC = WORKDIR / "imports" / "genshin"
UNPACK = SRC / "unpack"
OUT = SRC / "import_bundle"
SR = 48000
GAP = 0.35          # 片段间静音（比 exedra 的 0.4 略紧：片段短、数量多）
PER_BUNDLE = 200    # 每个合并 wav 装 200 条，687 条 → 4 个 bundle
PID = "p-2228d82dc9"
ROLE = "char_f4180f57d6"  # 鹿目圆

_PRONOUN_MAP = {"GIRLFIRST": "私", "YING": "蛍", "KONG": "空"}


def female_text(t: str) -> str:
    """官方转写 → 荧（女主）语境日文文本。返回空串=不可用，跳过。"""
    # 成对 #{M#…}{F#…}（可能多对、可能嵌套一层花括号）取 F 侧
    t = re.sub(r"#?\{M#(?:[^{}]|\{[^{}]*\})*\}#?\{F#((?:[^{}]|\{[^{}]*\})*)\}",
               r"\1", t)
    # 性别代词标记：取 FEMALE 分支的枚举值再映射成实际用词
    def _sexpro(m: re.Match) -> str:
        for p in m.group(1).split("|"):
            if "FEMALE" not in p:
                continue
            v = p.split("PRONOUN_")[-1].split("PLAYER_")[-1]
            return _PRONOUN_MAP.get(v, "" if "END" in v else v)
        return ""
    t = re.sub(r"\{[MP][A-Z]*AVATAR#SEXPRO\[([^\]]*)\]\}", _sexpro, t)
    t = re.sub(r"\{REALNAME\[ID\(1\)\|HOSTONLY\(true\)\]\}", "フリナ", t)
    t = t.lstrip("#").replace("{NICKNAME}", "蛍")
    t = re.sub(r"\s+", " ", t).strip()
    if "{" in t or "}" in t:
        return ""
    return t


def prepare() -> None:
    fresh = json.load(open(SRC / "fresh_with_text.json", encoding="utf-8"))
    items: list[tuple[Path, str, float, str]] = []  # (wav, text, dur, src)
    n_skip = 0
    for x in fresh:
        ft = female_text(x["text"])
        wav = UNPACK / x["file"]
        if not ft or not wav.exists():
            n_skip += 1
            print(f"  跳过 {x['file']}: {'文本不可用' if not ft else 'wav 缺失'}"
                  f"  {x['text'][:40]}")
            continue
        items.append((wav, ft, x["dur"], x["src"]))
    print(f"可用 {len(items)} / 跳过 {n_skip}（合计 {sum(i[2] for i in items)/60:.1f} min）")

    # 时长升序分桶再轮转装 bundle（每桶时长均匀，短句不扎堆在同一个 wav）
    items.sort(key=lambda i: i[2])
    bundles_items: list[list] = [[] for _ in range((len(items) + PER_BUNDLE - 1) // PER_BUNDLE)]
    for k, it in enumerate(items):
        bundles_items[k % len(bundles_items)].append(it)

    OUT.mkdir(parents=True, exist_ok=True)
    manifest = []
    for bi, bitems in enumerate(bundles_items, 1):
        name = f"Genshin_荧JP增量{bi:02d}"
        segs = []
        chunks = [np.zeros(int(SR * GAP), dtype="float32")]
        cursor = float(GAP)
        for wav, text, dur, src in bitems:
            data, sr = sf.read(str(wav), dtype="float32")
            if sr != SR:
                raise RuntimeError(f"采样率不符 {wav}: {sr}")
            if data.ndim > 1:
                data = data.mean(axis=1)
            real_dur = len(data) / SR
            segs.append({"start": round(cursor, 3), "end": round(cursor + real_dur, 3),
                         "dur": round(real_dur, 3), "text": text, "src": src})
            chunks.append(data)
            chunks.append(np.zeros(int(SR * GAP), dtype="float32"))
            cursor += real_dur + GAP
        merged = np.concatenate(chunks)
        wav_out = OUT / f"{name}.wav"
        sf.write(wav_out, merged, SR, subtype="PCM_16")
        segj = OUT / f"{name}.segments.json"
        json.dump(segs, open(segj, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        manifest.append({"name": name, "wav": str(wav_out),
                         "segments": str(segj), "count": len(segs)})
        print(f"{name}: {len(segs)} 段 / {cursor/60:.1f} min → {wav_out.name}")
    json.dump(manifest, open(OUT / "bundles.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(f"\n打包完成：{len(manifest)} bundle，下一步 genshin_import_apply.py")


if __name__ == "__main__":
    prepare()
