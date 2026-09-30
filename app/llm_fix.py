"""LLM 辅助数据修复：粘连片段的「停顿预切 → 分句对齐 → 复核提案」流水线。

背景：字幕自动切分把多句台词粘进一个片段（>6s 且无句尾标点），音频时间轴与
文本逐句对不齐，训练学到的韵律拖泥带水。修复分三层：

  1. 停顿预切（本地，`find_pauses`）：能量门限扫描片段波形找静音谷，
     产出「候选切点 + 每小段时长」；
  2. LLM 分句对齐（`split_and_align`，DeepSeek deepseek-flash）：
     输入粘连文本 + 前后片段上下文 + 候选切点，输出拆分后的句子及其
     对应小段索引。LLM 只做「语义归属」，绝不发明音频中不存在的切点；
  3. 复核提案（`build_proposals`）：全部结果进 workdir/llm_fix/proposals.json，
     人工确认后才写回项目（locked 片段是人工成果，自动化只提案不覆盖）。

LLM key 存 workdir/settings.json 的 `llm` 键（workdir 在 .gitignore）。
"""
from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path

import numpy as np

# ── 1. 停顿预切 ─────────────────────────────────────────
PAUSE_WIN_S = 0.05      # 能量窗（秒）
PAUSE_TH_REL = 0.12     # 静音门限 = max(全局峰值) × 相对系数
PAUSE_MIN_S = 0.18      # 谷的最短持续时间（短于它的不算停顿，防抖）
PAUSE_EDGE_S = 0.02     # 谷两侧的保护边距


def find_pauses(mono: np.ndarray, sr: int) -> list[float]:
    """在单声道波形里找显著停顿，返回候选切点（秒，相对片段起点）。"""
    win = max(1, int(PAUSE_WIN_S * sr))
    n = len(mono) // win
    if n < 4:
        return []
    energy = np.abs(mono[: n * win].reshape(n, win)).max(axis=1)
    th = energy.max() * PAUSE_TH_REL
    if th <= 0:
        return []
    quiet = energy < th
    # 连续静音段 → 中点即切点（索引单位是能量窗，换算秒 = 窗序号 × PAUSE_WIN_S）
    cuts: list[float] = []
    start = None
    for i, q in enumerate(quiet):
        if q and start is None:
            start = i
        elif not q and start is not None:
            dur = (i - start) * PAUSE_WIN_S
            if dur >= PAUSE_MIN_S:
                cuts.append((start + i) / 2 * PAUSE_WIN_S + PAUSE_EDGE_S)
            start = None
    if start is not None:
        dur = (len(quiet) - start) * PAUSE_WIN_S
        if dur >= PAUSE_MIN_S:
            cuts.append((start + len(quiet)) / 2 * PAUSE_WIN_S + PAUSE_EDGE_S)
    return cuts


def pause_segments(pcm_windows: list[np.ndarray], sr: int,
                   cuts: list[float]) -> list[float]:
    """按切点切出的每小段时长（秒），供 LLM 做句段对齐参考。"""
    total = sum(len(w) for w in pcm_windows) / sr
    bounds = [0.0] + list(cuts) + [total]
    return [bounds[i + 1] - bounds[i] for i in range(len(bounds) - 1)]


# ── 2. LLM 分句对齐 ─────────────────────────────────────
# ── 2. LLM 分句对齐 ─────────────────────────────────────
# 剧中人名表（写法以官方为准）。ASR 对「同音异写」的人名最容易错（ほむら/ホムラ、
# 仁美/ひとみ…），所以显式交给 LLM 一份「官方写法清单 + 已知错误变体」，让它
# 优先对照人名处；人名错误单独登记 name_errors（与普通纠错分开，复核更聚焦）。
CAST_LIST = (
    "本作品是《魔法少女まどか☆マギカ》系列（含 Magia Exedra / マギレコ）：\n"
    "主要人名（官方写法）：鹿目まどか（まどか／円）、暁美ほむら（ほむらちゃん）、"
    "美樹さやか（さやかちゃん）、巴マミ（マミさん）、佐倉杏子（杏子ちゃん）、"
    "志筑仁美（仁美ちゃん）、キュゥべえ、上条恭介（恭介さん）、"
    "まどか的弟弟：鹿目タツヤ（タツヤ）。\n"
    "已知常见 ASR 错写：キュゥべえ→クーベー/丘比/qb/キュウべえ 等都是错的；"
    "ほむら→ほむラ/ホムラ(片假名混用)；タツヤ→たつや/達也( unofficial 汉字)。"
    "称呼级也常错：マミさん→マミさん OK / 真美さん 錯。"
)

# 任务规则（单发与 agent 模式共用；agent 在前后各加自己的框架段）
TASK_RULES = (
    "1. 把文本还原成一句或多句完整的日语台词（补标点；补被吞的语气词仅限于"
    "   明显听写遗漏，不得改写措辞或意译）；\n"
    "2. 纠正 ASR 同音/近音错别字：日语同音词选「在该语境下最自然的写法」"
    "   （例：ずっと→ずっと 不动；きった→切った 等）。改写必须保守："
    "   只修「确定或高度疑似」的错误；每处修改在 corrections 里登记"
    "   （原文片段→改后，及置信度 high/low）；拿不准的一律不改、标 low 并留原样；\n"
    "3. 人名专项检查：对照下方官方人名表，逐句核对每个人名出现处的写法。"
    "   人名是 ASR 最易错的地方（同音汉字/片假名混淆），人名错误单独登记到"
    "   name_errors（字段：from→to，conf），并同步把正确写法落到对应句子文本里；"
    "   不在表中的人名按普通纠错处理，不要把表外词硬套成表内人名；\n"
    "4. 把每句台词归属到最可能的停顿小段（用小段下标）；若两句话共享一个"
    "   小段（停顿没切在句间），用相同下标并加 needs_recut=true；\n"
    "5. 说话人人数无法确定时按最小假设（1 人）；\n"
    "6. 只输出 JSON：{\"lines\":[{\"text\":..., \"seg\":0}], "
    "\"corrections\":[{\"from\":..., \"to\":..., \"conf\":\"high\"}], "
    "\"name_errors\":[{\"from\":..., \"to\":..., \"conf\":\"high\"}], "
    "\"needs_recut\":false}。没有错别字时 corrections/name_errors 给空数组。\n"
)

SYSTEM_PROMPT = (
    "你是日语语音数据集的文本修复助手。输入是一段从动漫广播剧/游戏截取的"
    "「粘连文本」：自动字幕（语音识别）把多句话切进了同一个片段，标点丢失、"
    "句子边界不明，还可能有同音字/近音字听写错误。"
    "同时给出该片段音频内检测到的停顿切点（每小段的秒数）和前后台词上下文。"
    "你的任务：\n" + TASK_RULES + "── 官方人名表 ──\n" + CAST_LIST
)


def normalize_split(out: dict, n_segs: int) -> dict:
    """LLM 输出守护（单发/agent 共用）：空文本与越界 seg 丢弃、纠错登记去幻觉。"""
    valid = []
    for ln in out.get("lines") or []:
        t = re.sub(r"\s+", "", ln.get("text") or "")
        seg_i = ln.get("seg")
        if t and isinstance(seg_i, int) and 0 <= seg_i < n_segs:
            valid.append({"text": t, "seg": seg_i})

    # 纠错登记守护：from/to 非空且不同、conf 限定枚举（丢弃幻觉条目）
    def _clean_reg(items: list) -> list:
        out_c = []
        for c_ in items or []:
            f, t2 = (c_.get("from") or "").strip(), (c_.get("to") or "").strip()
            conf = c_.get("conf") if c_.get("conf") in ("high", "low") else "low"
            if f and t2 and f != t2:
                out_c.append({"from": f, "to": t2, "conf": conf})
        return out_c

    return {"lines": valid,
            "corrections": _clean_reg(out.get("corrections")),
            "name_errors": _clean_reg(out.get("name_errors")),
            "needs_recut": bool(out.get("needs_recut"))}


def llm_split(settings: dict, text: str, seg_durs: list[float],
              prev_ctx: str, next_ctx: str, dur: float) -> dict:
    """调 DeepSeek 做分句对齐；返回 {"lines": [...], "needs_recut": bool}。"""
    cfg = settings.get("llm") or {}
    seg_desc = "、".join(f"段{i}={d:.1f}s" for i, d in enumerate(seg_durs))
    user = (
        f"片段总时长 {dur:.1f}s，内部停顿切成 {len(seg_durs)} 小段：{seg_desc}\n"
        f"前文：{prev_ctx or '（无）'}\n"
        f"后文：{next_ctx or '（无）'}\n"
        f"粘连文本：{text}\n"
        "请按系统要求输出 JSON。"
    )
    body = {
        "model": cfg.get("model") or "deepseek-chat",
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
    }
    req = urllib.request.Request(
        (cfg.get("base_url") or "https://api.deepseek.com").rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg.get('api_key')}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        resp = json.load(r)
    content = resp["choices"][0]["message"]["content"]
    return normalize_split(json.loads(content), len(seg_durs))


# ── 3. 复核提案 ─────────────────────────────────────────
def build_proposals(workdir: str | Path, item_id: str, seg_id: str,
                    seg_start: float, seg_end: float, source_name: str,
                    old_text: str, llm_out: dict, cuts: list[float]) -> dict:
    """把一条片段的 LLM 结果打包成复核提案（不动库）。"""
    return {
        "item_id": item_id, "seg_id": seg_id,
        "start": seg_start, "end": seg_end, "source": source_name,
        "old_text": old_text,
        "new_lines": llm_out["lines"],
        "corrections": llm_out.get("corrections") or [],
        "name_errors": llm_out.get("name_errors") or [],
        "cuts": cuts,                      # 相对片段起点的切点（秒）
        "needs_recut": llm_out["needs_recut"],
        "status": "pending",               # pending / approved / rejected
    }
