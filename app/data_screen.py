"""训练数据体检（导出前）：声纹离群段检测 + 质量分布报告。

「min_score 一刀切」之外的第二道关：每段 ECAPA 嵌入与角色质心比余弦相似度，
显著离群（低于 mean-2.5σ 或绝对值低于离群阈值）的段点名——混进来的杂音段、
误指派段不用人耳逐段听就能揪出来。只报告不剔除（用户决定，人工 locked 段
照常标注）；质量分布报告给出 q 分五档直方图，min_score 设多少有依据。

纯函数（embed_fn 注入），不直接碰 GPU；可单测。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from app.log import get_logger

_log = get_logger()

def screen_segments(segs: list, sources: dict, *, embed_fn,
                    decode_fn=None, log=None) -> dict:
    """对角色全部候选段做声纹离群体检。

    ``segs``：dataset.DatasetSegment 列表（start/end/item_id/locked/score）；
    ``sources``：{item_id: wav_path}；
    ``embed_fn(mono, sr, t0, t1)``：段级嵌入（app.speakers 的批量路径）；
    ``decode_fn(wav_path) -> (mono, sr)``：默认 app.speakers.read_mono16k
    （测试注入假解码，不碰真实音频）。

    返回报告 dict：
      n / outliers=[{item_id, start, end, text?, sim, locked}] /
      sims 分布（mean/median/p5） / score_hist（q 五档直方图）
    失败（无嵌入路径/全部嵌入失败）→ {"error": ...}，调用方照常继续导出。
    """
    log = log or (lambda s: None)
    if decode_fn is None:
        from app.speakers import read_mono16k as decode_fn
    by_item: dict[str, list] = {}
    for s in segs:
        if s.item_id in sources:
            by_item.setdefault(s.item_id, []).append(s)
    if not by_item:
        return {"error": "无可体检段"}

    vecs: list[tuple[object, float]] = []
    for item_id, grp in by_item.items():
        wav_path = sources[item_id]
        try:
            mono, sr = decode_fn(wav_path)
        except Exception as exc:  # noqa: BLE001
            log(f"体检：{item_id} 音频读取失败跳过（{exc}）")
            continue
        for s in grp:
            try:
                emb = embed_fn(mono, sr, s.start, s.end)
            except Exception as exc:  # noqa: BLE001
                log(f"体检：段嵌入失败 {item_id} {s.start:.1f}s（{exc}）")
                continue
            if emb is not None:
                vecs.append((np.asarray(emb, dtype=np.float32), s))

    if len(vecs) < 8:
        return {"error": f"嵌入样本不足（{len(vecs)}），跳过离群检测"}

    X = np.stack([v for v, _ in vecs])
    X = X / (np.linalg.norm(X, axis=1, keepdims=True) + 1e-9)
    # 多质心打分：混音色池（荧+圆 双主音色）单质心会把均值/σ/分位全拉散，
    # 2.5σ 曾误判 72%（2611/3639）。改为贪心 2-means（≤4 轮，余弦）感知簇数，
    # 分数 = 段到「所属簇中心」的 cos——每簇内部再抓 0.5% 尾部。
    centers = X[:2].copy()
    assign = np.zeros(len(X), dtype=int)
    for _ in range(8):
        sim_m = X @ centers.T
        new_assign = sim_m.argmax(axis=1)
        for k in (0, 1):
            m = new_assign == k
            if m.any():
                centers[k] = X[m].mean(axis=0)
                centers[k] /= (np.linalg.norm(centers[k]) + 1e-9)
        if (new_assign == assign).all():
            break
        assign = new_assign
    # 单簇退化：两中心几乎重合 → 全并为一簇
    if float(centers[0] @ centers[1]) > 0.999:
        assign[:] = 0
    # 小簇不可信：<8 段的簇（典型=少数同类离群互抱团）并回主簇，
    # 让它们在主簇分位里现形（2-means 曾让两个互似离群自成簇躲过检测）。
    big = max(np.unique(assign), key=lambda k: (assign == k).sum())
    for k in np.unique(assign):
        if k != big and (assign == k).sum() < 8:
            assign[assign == k] = big
    sims = np.einsum("ij,ij->i", X, centers[assign])
    # 稳健阈值：每簇内 0.5% 分位（尾部极值）。大样本 3645 段 → ~18 段复查量；
    # 小样本下 0.5% 分位≈「最低 1 个」会漏抓——用 med-0.35 下限兜底（同簇真实
    # 段间 cos 波动远小于 0.35，真异类通常低于此线）。
    med = float(np.median(sims))
    thr = float(np.quantile(sims, 0.005))
    for k in np.unique(assign):
        m = assign == k
        if m.sum() >= 8:
            thr = min(thr, float(np.quantile(sims[m], 0.005)))
    thr = min(max(thr, med - 0.40), med - 0.10)

    outliers = []
    for (vec, s), sim in zip(vecs, sims):
        if sim < thr:
            outliers.append({
                "item_id": s.item_id, "start": round(float(s.start), 2),
                "end": round(float(s.end), 2), "text": s.text,
                "sim": round(float(sim), 4), "locked": bool(s.locked),
                "why": "离群",
            })
    outliers.sort(key=lambda o: o["sim"])

    hist = {"<70": 0, "70-85": 0, "85-92": 0, "92-97": 0, "≥97": 0}
    for s in segs:
        q = s.score
        if q is None:
            hist.setdefault("无分", 0)
            hist["无分"] += 1
        elif q < 70:
            hist["<70"] += 1
        elif q < 85:
            hist["70-85"] += 1
        elif q < 92:
            hist["85-92"] += 1
        elif q < 97:
            hist["92-97"] += 1
        else:
            hist["≥97"] += 1

    report = {
        "n": len(vecs),
        "sims": {"mean": round(float(sims.mean()), 4), "median": round(med, 4),
                 "threshold": round(thr, 4)},
        "outliers": outliers,
        "score_hist": hist,
        "ts": time.time(),
    }
    log(f"体检：{len(vecs)} 段扫完，质心相似度 mean {float(sims.mean()):.3f} / 中位 {med:.3f}；"
        f"离群可疑 {len(outliers)} 段（阈值 {thr:.3f} = 0.5% 分位）")
    for o in outliers[:10]:
        log(f"  离群 {o['sim']:.3f} {o['item_id']} {o['start']:.0f}-{o['end']:.0f}s "
            f"{'[锁定]' if o['locked'] else ''} {o['text'][:30]}")
    if len(outliers) > 10:
        log(f"  … 其余 {len(outliers) - 10} 段见报告文件")
    return report


def save_report(workdir: str | Path, exp: str, report: dict) -> Path:
    out = Path(workdir) / "training" / f"screen_{exp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    return out
