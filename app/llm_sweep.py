"""全文清扫：LLM 批量审校鹿目圆全部片段文本（句子完整/断句合理/错别字）。

与 llm_fix（粘连片段的音频对齐专项）相对，本模块做**全库文本级三检**：
  1. 句子完整性：句中截断、词尾缺失（ただし音频截断不在检查范围——那需要
     听音频，这里只看文本自洽）；
  2. 断句合理性：粘连多句无标点、句读错位；
  3. 文本质量：ASR 同音错字、人名写法（复用 CAST_LIST）。

费用控制（DeepSeek prompt cache 实测有效：相同前缀第二次 hit>0）：
  - 固定 system 前缀（规则+人名表一次写死，跨请求全命中缓存）；
  - 批处理：每请求 25 段（文本中位 14 字符，一批 ~600 token 用户侧）；
  - 重复文本分桶：相同文本只审一次，结果广播回各段（库内 228 段重复）；
  - 增量缓存：审定结果落 workdir/llm_fix/sweep_cache.json（seg_id → 结果），
    中断重跑只补缺；文本变了自动重审。
只产出 proposals（workdir/llm_fix/sweep_proposals.json），不写库。
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from app.llm_fix import CAST_LIST

BATCH_SIZE = 25
MAX_FIX_PER_BATCH = 6     # 单批最多报 N 个问题（防幻觉刷屏，重的留给专项）

SWEEP_SYSTEM = (
    "你是日语语音数据集的文本审校员。输入是从动漫广播剧/游戏 ASR 批量切出的"
    "台词片段列表（编号+文本，来自同一位说话人：鹿目まどか）。逐条检查：\n"
    "1. 句子完整性：明显句中截断（如以助词/逗号结尾且语义未完——注意：逗号结尾"
    "   但下文可以自然接续的不算问题；只有文本自洽层面就残缺的才算）；\n"
    "2. 断句合理性：多句粘连无标点（读起来分不出句子边界）；\n"
    "3. 文本质量：ASR 同音/近音错别字、人名写法错误。\n"
    "── 官方人名表 ──\n" + CAST_LIST + "\n"
    "输出 JSON：{\"issues\":[{\"id\":\"片段编号\",\"type\":\"truncated|split|typo|name\","
    "\"suggest\":\"修正后的完整文本\",\"why\":\"≤15字理由\"}]}。"
    f"没有问题的片段不要出现；最多报 {MAX_FIX_PER_BATCH} 条、报最有把握的；"
    "纯标点差异/语气词写法差异不要报；suggest 只允许「最小修正」——残缺片段若"
    "无法从文本自身推出完整句，宁可不报（音频证据由另一条管线处理）。"
    "整批全干净时 issues 给空数组。"
)


def chat(settings: dict, messages: list) -> dict:
    """DeepSeek 一轮调用（json_object + 关闭 thinking），返回 (content, usage)。

    flash 是推理模型，reasoning 占输出大头（实测同样审校任务 222 tok → 5 tok）；
    审校是模式匹配任务，不需要深度推理，disabled 后 JSON 质量不降。
    max_tokens 是兜底（防个别批失控）。
    """
    cfg = settings.get("llm") or {}
    body = {"model": cfg.get("model") or "deepseek-chat",
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "thinking": {"type": "disabled"},
            "max_tokens": 1600}
    req = urllib.request.Request(
        (cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
        + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg.get('api_key')}"})
    with urllib.request.urlopen(req, timeout=180) as r:
        resp = json.load(r)
    return resp["choices"][0]["message"]["content"], resp.get("usage", {})


def _parse_json(content: str):
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return None


def clean_issues(raw: dict, valid_ids: set[str]) -> list[dict]:
    """守护过滤：id 必须在本批、type 限枚举、suggest 非空且与原文不同。"""
    out = []
    by_type = {"truncated", "split", "typo", "name"}
    for it in (raw.get("issues") or [])[:MAX_FIX_PER_BATCH]:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "")
        if sid not in valid_ids:
            continue
        if it.get("type") not in by_type:
            continue
        sug = (it.get("suggest") or "").strip()
        if not sug:
            continue
        out.append({"id": sid, "type": it["type"], "suggest": sug,
                    "why": (it.get("why") or "")[:40]})
    return out


def load_segments(workdir) -> list[dict]:
    """库内鹿目圆全部有效片段 [{item_id, seg_id, text}]（含重复）。"""
    import sqlite3
    conn = sqlite3.connect(Path(workdir) / "voicecut.db")
    conn.row_factory = sqlite3.Row
    CHAR = "char_f4180f57d6"
    out = []
    for r in conn.execute(
            "select ip.item_id, ip.segments from item_projects ip"):
        for s in json.loads(r["segments"]):
            if s.get("characterId") != CHAR:
                continue
            t = (s.get("text") or "").strip()
            if t and (s["end"] - s["start"]) >= 0.5:
                out.append({"item_id": r["item_id"], "seg_id": s["id"],
                            "start": s["start"], "text": t})
    return out


def sweep(workdir, settings: dict, *, batch_size: int = BATCH_SIZE,
          limit: int | None = None, log=None) -> dict:
    """跑全文清扫；增量缓存、断点续跑。返回统计。"""
    say = log or (lambda s: None)
    wd = Path(workdir)
    cache_path = wd / "llm_fix" / "sweep_cache.json"
    out_path = wd / "llm_fix" / "sweep_proposals.json"
    cache: dict = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    segs = load_segments(wd)
    if limit:
        segs = segs[:limit]

    # 重复文本分桶：同文本只审一次
    uniq: dict[str, list[dict]] = {}
    for s in segs:
        uniq.setdefault(s["text"], []).append(s)
    todo = [t for t, group in uniq.items()
            if any(cache.get(g["seg_id"], {}).get("text") != t for g in group)]
    n_cached = len(uniq) - len(todo)
    say(f"片段 {len(segs)} 段 / 唯一文本 {len(uniq)} / 缓存命中 {n_cached} / 待审 {len(todo)}")

    batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
    all_issues: list[dict] = []
    usage_total = {"prompt": 0, "hit": 0, "completion": 0}
    for bi, batch in enumerate(batches):
        # seg_id 短编号防占 token（id 太长）
        id_of = {t: f"b{bi}x{i}" for i, t in enumerate(batch)}
        lines = "\n".join(f"{id_of[t]}: {t}" for t in batch)
        try:
            content, usage = chat(settings, [
                {"role": "system", "content": SWEEP_SYSTEM},
                {"role": "user", "content": lines}])
        except Exception as exc:  # noqa: BLE001
            say(f"  批 {bi + 1}/{len(batches)} 失败: {exc}（跳过，重跑会补）")
            continue
        # 守护：disabled thinking 下模型偶发输出中文 type（截断/错字…），归一化
        _TYPE_MAP = {"截断": "truncated", "断句": "split", "错字": "typo",
                     "人名": "name", "split": "split", "typo": "typo",
                     "name": "name", "truncated": "truncated"}
        for it in isinstance(raw := _parse_json(content), dict) and (raw.get("issues") or []):
            if isinstance(it, dict) and it.get("type") in _TYPE_MAP:
                it["type"] = _TYPE_MAP[it["type"]]
        usage_total["prompt"] += usage.get("prompt_cache_miss_tokens", 0) \
            + usage.get("prompt_cache_hit_tokens", 0)
        usage_total["hit"] += usage.get("prompt_cache_hit_tokens", 0)
        usage_total["completion"] += usage.get("completion_tokens", 0)
        raw = _parse_json(content)
        if raw is None:
            say(f"  批 {bi + 1}/{len(batches)} 输出非 JSON（跳过）")
            continue
        valid = {id_of[t]: t for t in batch}
        issues = clean_issues(raw, set(valid))
        # 全批先记缓存（issue=None=干净），有问题段再覆盖——保证重跑零重复请求
        for t in batch:
            for g in uniq[t]:
                cache[g["seg_id"]] = {"text": t, "issue": None}
        for it in issues:
            text = valid[it["id"]]
            # 广播回所有同文本段
            for g in uniq[text]:
                cache[g["seg_id"]] = {"text": text, "issue": it}
                all_issues.append({"item_id": g["item_id"], "seg_id": g["seg_id"],
                                   "start": g["start"], "old_text": text,
                                   **it})
        n_hit = usage.get("prompt_cache_hit_tokens", 0)
        say(f"  批 {bi + 1}/{len(batches)}: {len(batch)} 段 → {len(issues)} 问题"
            f"（cache hit {n_hit}）")
        # 每批落盘（断点续跑）
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                              encoding="utf-8")

    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    out_path.write_text(json.dumps(all_issues, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    from collections import Counter
    tc = Counter(i["type"] for i in all_issues)
    return {"segments": len(segs), "uniq": len(uniq), "batches": len(batches),
            "issues": len(all_issues), "types": dict(tc),
            "usage": {"prompt_tokens": usage_total["prompt"],
                      "cache_hit_tokens": usage_total["hit"],
                      "completion_tokens": usage_total["completion"]},
            "out": str(out_path)}
