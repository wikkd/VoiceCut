"""训练前质检流水线的纯函数层（不 import flask，可单测）。

「一键全链」训练前强制执行：人声提纯（demucs）→ 降噪 → 高质量识别 → 评分。
本模块只放**无副作用**的判定/合并规则；编排（跑 demucs / whisper / 写库）在
``app/web/training.py`` 的 ``_quality_gate``。

文本合并契约与全库一致：``locked`` 片段 = 人工成果（前端改文本/改指派都会置
locked），任何自动流程不得覆盖——高质量识别只更新**未锁定**的自动文本。
"""
from __future__ import annotations

import math
from dataclasses import replace

from app.gptsovits import LANG_MAP


def find_latest(items: list, derived_from: str, kind: str):
    """在素材列表里找 ``derived_from=src 且 kind`` 的**最新**派生项（复用已有提纯链）。

    手工「人声分离 / 降噪」可能对同一素材跑过多次，取 created 最新的一条，
    避免用到被用户淘汰的旧产物。没有 → None。
    """
    cands = [it for it in items
             if it.derived_from == derived_from and it.kind == kind]
    if not cands:
        return None
    return max(cands, key=lambda it: float(getattr(it, "created", 0) or 0))


def adopt_hq_text(seg: dict, hq_text: str) -> bool:
    """质检识别文本合并规则；返回是否真的修改了 ``seg["text"]``。

    - locked（人工锁定）→ 绝不动；
    - 识别结果为空（纯静音窗口）→ 保留原文（空文本不进训练集，但不抹掉已有文本）；
    - 其余（自动文本）→ 采纳高质量识别结果（含把空文本补齐 → 片段变为可导出）。
    """
    if seg.get("locked"):
        return False
    text = (hq_text or "").strip()
    if not text or text == (seg.get("text") or "").strip():
        return False
    seg["text"] = text
    return True


def quality_windows(segments: list[dict]) -> list[dict]:
    """该角色可参与质检/导出的片段：时长 ≥0.5s（与 role_clips 导出门槛一致）。

    **包含空文本片段**——高质量识别会把它们补齐，从而变为可导出。
    """
    out = []
    for s in segments:
        try:
            if float(s.get("end", 0)) - float(s.get("start", 0)) >= 0.5:
                out.append(s)
        except (TypeError, ValueError):
            continue
    return out


def resolve_purified(items: list, item_id: str) -> str | None:
    """导出换源解析：该素材已有的「人声→降噪」提纯链末端 wav，无链则 None。

    与 ``_quality_gate`` 同一复用判据（find_latest 取最新）；素材本身是派生项
    （其片段标注在自身时间轴上）则直接用自身。只认 vocal→denoised 链——
    去静音（trimmed）会移动时间轴，永不参与换源。
    """
    it = next((x for x in items if x.id == item_id), None)
    if it is None or not getattr(it, "wav_path", None):
        return None
    if it.derived_from:
        return it.wav_path
    voc = find_latest(items, item_id, "vocal")
    if voc is None:
        return None
    den = find_latest(items, voc.id, "denoised")
    return (den or voc).wav_path


def majority_language(segments: list[dict], default: str = "ja") -> str:
    """片段多数语言（映射成 whisper 语言码 ja/zh/en），质检识别按素材内多数走。"""
    counts: dict[str, int] = {}
    for s in segments:
        code = str(s.get("language") or "JP")
        lang = LANG_MAP.get(code.upper(), code.lower())
        counts[lang] = counts.get(lang, 0) + 1
    return max(counts, key=counts.get) if counts else default


# ── 超长片段切分（导出前，纯内存） ────────────────────────────
# GPT-SoVITS 建议 1~15s（主力 2~8s）；导出校验会把 >15s 拒之门外，
# 与其丢数据，不如按句子均衡拆分。音频切点优先取词流缓存里的词间隙。
_SPLIT_OVER = 15.0
_SPLIT_TARGET = 10.0
_SENT_END = "。！？!?…"


def split_sentences(text: str) -> list[str]:
    """按句末标点切句（保留标点）；无标点的尾巴太短并入上一句。"""
    text = (text or "").strip()
    if not text:
        return []
    parts: list[str] = []
    buf: list[str] = []
    for ch in text:
        buf.append(ch)
        if ch in _SENT_END:
            if "".join(buf).strip():
                parts.append("".join(buf).strip())
            buf = []
    tail = "".join(buf).strip()
    if tail:
        if parts and len(tail) < 6:
            parts[-1] += tail
        else:
            parts.append(tail)
    return parts


def _group_sentences(sentences: list[str], n: int) -> list[str]:
    """把句子均衡分成 n 组（按字符数贪心，每组至少一句；n ≤ len(sentences)）。

    除字符数达标外，剩余句子数恰好等于剩余组数时**强制收组**——否则末尾
    超长句会把余量全部吞进最后一组，返回组数 < n，调用方按 n 索引就越界
    （trainprep 长片段切分 IndexError 的根因）。
    """
    if n <= 1:
        return ["".join(sentences)]
    total = sum(len(s) for s in sentences)
    target = total / n
    groups: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for i, s in enumerate(sentences):
        cur.append(s)
        cur_len += len(s)
        remaining_sentences = len(sentences) - i - 1
        remaining_groups = n - len(groups) - 1
        if (remaining_groups >= 1 and remaining_sentences >= remaining_groups
                and (cur_len >= target
                     or remaining_sentences == remaining_groups)):
            groups.append("".join(cur))
            cur, cur_len = [], 0
    if cur:
        groups.append("".join(cur))
    return groups


def _word_gap_cuts(words: list, start: float, end: float) -> list[float]:
    """窗口内词间隙的中点（≈停顿位置），按时间升序；gap 宽度阈值 0.2s。"""
    inside = sorted((float(ws), float(we)) for ws, we, _t in words
                    if float(we) > start and float(ws) < end)
    return [((e1 + s2) / 2.0) for (s1, e1), (s2, e2) in zip(inside, inside[1:])
            if s2 - e1 >= 0.2]


def split_long_segments(segs: list, words_by_item: dict | None = None, *,
                        max_dur: float = _SPLIT_OVER,
                        target: float = _SPLIT_TARGET) -> list:
    """把超长片段按句子均衡切分（纯内存，不改项目文件）。

    - 只处理时长 > ``max_dur`` 的片段，切成 ceil(dur/target) 份；
    - 文本按句子均衡分配（人工文本只被切分、从不替换），score/language 继承；
    - 切点优先取词流缓存里最接近比例位置的词间隙（容差 1.5s），无词流则
      按时长比例硬切；
    - 句子数不足份数时减少份数；只剩一句可切 → 原样保留（交由导出校验
      以「过长」拒绝）。
    """
    out: list = []
    for seg in segs:
        dur = float(seg.end) - float(seg.start)
        if dur <= max_dur:
            out.append(seg)
            continue
        sentences = split_sentences(seg.text)
        n = max(2, math.ceil(dur / target))
        n = min(n, len(sentences))
        if n < 2:
            out.append(seg)
            continue
        cuts = [float(seg.start) + dur * k / n for k in range(1, n)]
        gaps = _word_gap_cuts((words_by_item or {}).get(seg.item_id) or [],
                              float(seg.start), float(seg.end))
        if gaps:
            fixed = []
            for t in cuts:
                best = min(gaps, key=lambda g: abs(g - t))
                fixed.append(best if abs(best - t) <= 1.5 else t)
            cuts = fixed
        bounds = [float(seg.start)] + cuts + [float(seg.end)]
        texts = _group_sentences(sentences, n)
        if len(texts) < n:
            # 兜底：极端句长/空句下分组仍可能不足 n——按实际组数收紧切点，
            # 宁可少切几段也不让 IndexError 炸掉整条训练管线
            n = len(texts)
            bounds = [float(seg.start)] + cuts[:n - 1] + [float(seg.end)]
        for k in range(n):
            out.append(replace(seg, start=bounds[k], end=bounds[k + 1],
                               text=texts[k]))
    return out
