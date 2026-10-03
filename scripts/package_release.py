"""打包 鹿目圆-v3-final（g4v15）正式发布包。

从 weight_registry 取 best 权重、ref_cache 取精选参考音频（自动回查提示文本）、
batch_鹿目圆-v3-final_* 取验收样音，组装 workdir/release/ 发布目录并压 zip。
纯只读素材与训练产物，不碰 DB、不碰运行中的服务。"""

import hashlib
import json
import re
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "workdir" / "voicecut.db"
TRAINING = ROOT / "workdir" / "training"
RELEASE_ROOT = ROOT / "workdir" / "release"

EXP = "鹿目圆-v3-final"
TAG = "madoka-v3-final_g4v15"
DATE = time.strftime("%Y-%m-%d")

# 评估结论（与 workdir/training/reeval60_20261002-221651.json 对账，不一致即报警不打包）
EVAL_CONST = {"cer_mean": 0.0528, "cer_med": 0.037, "sim": 0.5656, "mos": 2.713,
              "v2_cer_mean": 0.0773, "v2_cer_med": 0.0476}


def md5(p: Path) -> str:
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def best_weights(conn) -> dict:
    rows = conn.execute(
        "select path, kind, epoch from weight_registry where exp=? and is_best=1",
        (EXP,)).fetchall()
    out = {}
    for path, kind, epoch in rows:
        out[kind] = {"path": ROOT / path, "epoch": epoch}
    assert {"gpt", "sovits"} <= out.keys(), f"best 权重登记不全: {out.keys()}"
    for v in out.values():
        assert v["path"].exists(), f"权重缺失: {v['path']}"
    return out


def ref_prompt_texts(conn) -> dict:
    """ref_cache 文件名 ref_<item>_<start>_<end>.wav → (提示文本, 素材名)。"""
    out = {}
    for f in sorted((TRAINING / "ref_cache").glob("ref_*.wav")):
        m = re.match(r"ref_(.+)_(\d+\.\d+)_(\d+\.\d+)\.wav", f.name)
        if not m:
            continue
        item_id, t0 = m.group(1), float(m.group(2))
        text, src = "（未查到片段文本）", item_id
        row = conn.execute(
            "select segments from item_projects where item_id=?", (item_id,)).fetchone()
        if row and row[0]:
            src_row = conn.execute("select name from items where id=?", (item_id,)).fetchone()
            src = src_row[0] if src_row else item_id
            for seg in json.loads(row[0]):
                if abs(float(seg.get("start", -1)) - t0) < 0.01 and seg.get("text"):
                    text = seg["text"]
                    break
        out[f.name] = {"text": text, "source": src}
    return out


def pick_samples() -> tuple[Path, list[dict]]:
    """取最新的含成品 wav 的批量验收目录（其余只有 zip+manifest 的跳过）。"""
    for d in sorted(TRAINING.glob(f"batch_{EXP}_*"), key=lambda p: p.stat().st_mtime,
                    reverse=True):
        wavs = sorted(d.glob("[0-9][0-9][0-9].wav"))
        mf = d / "manifest.json"
        if wavs and mf.exists():
            return d, json.loads(mf.read_text(encoding="utf-8"))["lines"]
    raise SystemExit("找不到含成品 wav 的批量验收目录")


README = f"""# 鹿目圆 GPT-SoVITS 语音模型 v3-final（g4v15）

基于 GPT-SoVITS v2ProPlus 训练的鹿目圆（まどか）日语语音合成模型。
训练素材 3651 段 / 308.4 分钟：《魔法少女まどか☆マギカ》TV・剧场版・广播剧 + 游戏《原神》荧（日配）。
仅供个人学习与研究使用，素材版权归原权利方所有。

## 文件清单
- `GPT_weights_v2ProPlus/{{gpt_name}}` — GPT 权重（epoch 4）
- `SoVITS_weights_v2ProPlus/{{svs_name}}` — SoVITS v2ProPlus 权重（epoch 15，step 4965）
- `refs/` — 精选参考音频 4 条（3~10s），`prompt_texts.tsv` 为各条对应的提示文本
- `samples/` — 未调参直出的验收样音 5 条（同号 .txt 为合成文本）
- `EVALUATION.md` — 评估方法与结果
- `CHECKSUMS.txt` / `RELEASE.json` — 校验和与元数据

## 独立 GPT-SoVITS 环境使用
1. 两个权重分别放入 GPT-SoVITS 的 `GPT_weights_v2ProPlus/` 与 `SoVITS_weights_v2ProPlus/`；
2. WebUI「推理」页选择该组权重（v2ProPlus），加载；
3. 参考音频从 `refs/` 取，提示文本必须与 ref 内容一字不差；
4. 推荐参数：top_k 15 / top_p 1.0 / temperature 1.0 / 文本切分 cut5 / 语速 1.0；
5. 感叹短句（≤25 字、！?结尾）建议 temperature 0.85；出现截断或半句换 seed 重试。

## VoiceCut 内使用
已在训练页登记为 best 权重（gpt e4 + sovits e15），直接合成即可：
- 感叹短句自动 Best-of-N=3 择优 + t0.85 采样档，失败自动换 seed 重试；
- 合成文本自动按层级（感叹/普通/长句）挑选同类参考音频；
- 输出默认 EBU R128 -16 LUFS 响度归一。

## 已知限制
- 外来语人名（アリョーシャ/ディシア/ナヒーダ 等）偶发错读——训练语料外来语密度低，需后续补素材；
- 「わたし/私」「身体/体」等同音异写在 CER 统计中计为错误，实际发音正确（测量假阳性）；
- 情绪幅度整体偏稳（DNSMOS 2.71），极端情绪样本密度不足。
"""

EVALUATION = f"""# 评估报告 — 鹿目圆-v3-final（g4v15）

## 选版
固定 30 条 val（seed 20261002），交叉配对 GPT{{4,6,8}}×SoVITS{{10,15,20}} 共 9 组
+ 上一代 v2-clean 同卷对照，g4v15 优胜。
明细：`workdir/training/v3final_scan_20261002-220446.json`。

## 60 条扩容复核（2026-10-02）
| 版本 | CER 均值 | CER 中位 | 声纹相似度 | DNSMOS |
|---|---|---|---|---|
| **v3-final g4v15（本版）** | 5.3% | **3.7%** | 0.566 | 2.71 |
| v2-clean g8v20（上一代） | 7.7% | 4.8% | 0.562 | 2.68 |

分层（g4v15）：exclaim 13.6%（n=6，截断 0）／ normal 3.7%（n=37，截断 0）／ long 3.9%（n=17，截断 0）。
原始数据：`workdir/training/reeval60_20261002-221651.json`。

## 口径
- CER：faster-whisper（large-v3）转写 vs 人工标注，NFKC 归一去标点后编辑距离；
- 声纹相似度：合成音频与参考音频的说话人嵌入余弦；
- MOS：DNSMOS（speechmos，onnxruntime CPU，12s 截断）；
- 评估链合成走与生产一致的兜底（感叹自动择优、截断换 seed 重试）；
- 同音异写（わたし/私 等）计入 CER，属测量假阳性，实际发音正确。
"""


def main() -> None:
    conn = sqlite3.connect(DB)
    best = best_weights(conn)

    # 对账评估常量与权威 JSON
    reeval = TRAINING / "reeval60_20261002-221651.json"
    if reeval.exists():
        j = json.loads(reeval.read_text(encoding="utf-8"))
        v = next(x for x in j["versions"] if "g4v15" in x["name"])
        v2 = next(x for x in j["versions"] if "v2clean" in x["name"])
        for k, vv in [("cer_mean", v["cer"]), ("cer_med", v["cer_med"]),
                      ("sim", v["sim"]), ("mos", v["mos"]),
                      ("v2_cer_mean", v2["cer"]), ("v2_cer_med", v2["cer_med"])]:
            assert abs(EVAL_CONST[k] - vv) < 1e-4, f"评估常量 {k} 与 JSON 不一致"

    rel = RELEASE_ROOT / TAG
    if rel.exists():
        shutil.rmtree(rel)
    gpt_dir = rel / "GPT_weights_v2ProPlus"
    svs_dir = rel / "SoVITS_weights_v2ProPlus"
    gpt_dir.mkdir(parents=True)
    svs_dir.mkdir(parents=True)
    refs_dir = rel / "refs"
    samples_dir = rel / "samples"
    refs_dir.mkdir()
    samples_dir.mkdir()

    weights_meta = {}
    for kind, info in best.items():
        dst = (gpt_dir if kind == "gpt" else svs_dir) / info["path"].name
        shutil.copy2(info["path"], dst)
        weights_meta[kind] = {"file": dst.name, "epoch": info["epoch"],
                              "md5": md5(dst), "bytes": dst.stat().st_size}

    ref_meta = ref_prompt_texts(conn)
    for name, meta in ref_meta.items():
        shutil.copy2(TRAINING / "ref_cache" / name, refs_dir / name)
    with open(refs_dir / "prompt_texts.tsv", "w", encoding="utf-8") as f:
        f.write("file\tprompt_text\tsource\n")
        for name, meta in ref_meta.items():
            f.write(f"{name}\t{meta['text']}\t{meta['source']}\n")

    sample_dir, lines = pick_samples()
    sample_files = []
    for ln in lines:
        wav = sample_dir / ln["file"]
        if wav.exists() and ln.get("ok"):
            shutil.copy2(wav, samples_dir / ln["file"])
            (samples_dir / (wav.stem + ".txt")).write_text(ln["text"], encoding="utf-8")
            sample_files.append(ln["file"])

    (rel / "README.md").write_text(
        README.format(gpt_name=best["gpt"]["path"].name,
                      svs_name=best["sovits"]["path"].name), encoding="utf-8")
    (rel / "EVALUATION.md").write_text(EVALUATION, encoding="utf-8")

    commit = ""
    try:
        import subprocess
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                                capture_output=True, text=True).stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    release_meta = {
        "release": TAG, "exp": EXP, "date": DATE, "git_commit": commit,
        "weights": weights_meta,
        "training_data": {"segments": 3651, "minutes": 308.4,
                          "base": "GPT-SoVITS v2ProPlus"},
        "eval": {"val_n": 60, "seed": 20261002, **EVAL_CONST,
                 "tiers": {"exclaim": {"cer_med": 0.1364, "n": 6},
                           "normal": {"cer_med": 0.037, "n": 37},
                           "long": {"cer_med": 0.0385, "n": 17}}},
        "samples": sample_files, "refs": sorted(ref_meta),
    }
    (rel / "RELEASE.json").write_text(
        json.dumps(release_meta, ensure_ascii=False, indent=2), encoding="utf-8")

    with open(rel / "CHECKSUMS.txt", "w", encoding="utf-8") as f:
        for p in sorted(rel.rglob("*")):
            if p.is_file() and p.name != "CHECKSUMS.txt":
                f.write(f"{md5(p)}  {p.relative_to(rel).as_posix()}\n")

    zip_path = RELEASE_ROOT / f"{TAG}_release_{time.strftime('%Y%m%d')}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(rel.rglob("*")):
            zf.write(p, (TAG / p.relative_to(rel)).as_posix())
    print(f"OK {zip_path}  {zip_path.stat().st_size / 1e6:.1f} MB")
    print(f"dir {rel}")
    for p in sorted(rel.rglob("*")):
        if p.is_file():
            print(f"  {p.relative_to(rel).as_posix()}  {p.stat().st_size / 1e6:.1f}MB")


if __name__ == "__main__":
    main()
