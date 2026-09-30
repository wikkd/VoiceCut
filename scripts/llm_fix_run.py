"""粘连片段修复 runner：扫描 → 停顿预切 → DeepSeek 分句对齐 → 复核提案 → 验证 → 写回。
用法:
  python scripts/llm_fix_run.py scan                # 列出候选（>6s 无句尾标点的锁定片段）
  python scripts/llm_fix_run.py scan <item_id>      # 只看某条素材的候选
  python scripts/llm_fix_run.py run [N] [item_id] [--redo] [--no-agent] [--no-asr]
  python scripts/llm_fix_run.py verify [item_id]    # LLM 逐条验证 pending 提案（音频证据复核）
  python scripts/llm_fix_run.py apply [item_id]     # 写回验证通过的提案（文本合并，段原位保留）
默认 agent 模式：LLM 可调用工具自行取证（项目时间线 / 原始识别字幕——含用户
删掉的片段文字 / 视频硬字幕 OCR / 按时间窗重跑 Whisper）；--no-agent 退回单发
模式。--redo 丢弃目标片段的既有 pending 提案重新检测。GPU 忙（训练中）时建议
--no-asr。
提案落在 workdir/llm_fix/proposals.json；锁定片段是人工成果，自动化只提案，
verify+apply 双确认后才写回。写回语义与历次一致：段原位保留（locked/q 不动），
文本=各行拼接（含 corrections/name_errors 修正），不物理拆段。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import db as db_mod  # noqa: E402
from app.audio_ops import read_wav_windows  # noqa: E402
from app.config import AppConfig  # noqa: E402
from app.llm_agent import LlmAgentError, make_asr_fn, run_agent  # noqa: E402
from app.llm_fix import build_proposals, find_pauses, llm_split, pause_segments  # noqa: E402

CHAR_ID = "char_f4180f57d6"
MIN_DUR = 6.0
def _tail_char(t: str) -> bool:
    return bool(t) and t[-1] in "。！？…!?ー～〜」』）"
def scan_candidates(cfg: AppConfig, item_id: str | None = None) -> list[dict]:
    """锁定 + 指派鹿目圆 + 时长>6s + 文本无句尾标点 的粘连嫌疑片段。"""
    conn = db_mod.get_conn(cfg.workdir)
    conn.row_factory = __import__("sqlite3").Row
    sql = ("select ip.item_id, i.name, i.wav_path, ip.segments from item_projects ip "
           "join items i on i.id = ip.item_id")
    args: tuple = ()
    if item_id:
        sql += " where ip.item_id = ?"
        args = (item_id,)
    rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        segs = json.loads(r["segments"])
        # 同素材内按时间排序取前后段文本，给 LLM 当上下文
        ordered = sorted((s for s in segs if s.get("text")), key=lambda s: s["start"])
        for s in segs:
            if s.get("characterId") != CHAR_ID or not s.get("locked"):
                continue
            dur = s["end"] - s["start"]
            text = s.get("text") or ""
            if dur >= MIN_DUR and not _tail_char(text):
                prev = next((o["text"] for o in reversed(ordered) if o["end"] <= s["start"]), "")
                nxt = next((o["text"] for o in ordered if o["start"] >= s["end"]), "")
                out.append({"item_id": r["item_id"], "item_name": r["name"],
                            "wav_path": r["wav_path"], "seg_id": s["id"],
                            "start": s["start"], "end": s["end"], "dur": round(dur, 1),
                            "text": text, "prev": prev, "next": nxt})
    out.sort(key=lambda x: -x["dur"])
    return out
def _item_ctx(cfg: AppConfig, item_id: str) -> dict | None:
    """agent 取证原料：素材元数据 + 项目时间线 + 原始识别字幕 + 视频路径。"""
    conn = db_mod.get_conn(cfg.workdir)
    conn.row_factory = __import__("sqlite3").Row
    r = conn.execute(
        "select i.name, i.wav_path, i.duration, i.extra, i.preview_mp4, "
        "ip.segments from item_projects ip join items i on i.id = ip.item_id "
        "where ip.item_id = ?", (item_id,)).fetchone()
    if not r:
        return None
    segs = json.loads(r["segments"])
    timeline = sorted(
        ({"start": float(s["start"]), "end": float(s["end"]),
          "text": s.get("text") or "",
          "char": "まどか" if s.get("characterId") == CHAR_ID else "他人"}
         for s in segs), key=lambda x: x["start"])
    subs: list[dict] = []
    extra = json.loads(r["extra"] or "{}") or {}
    subs_file = extra.get("subs_file")
    if subs_file and Path(subs_file).exists():
        from app import subtitles as subtitles_mod
        subs = sorted(({"start": s.start, "end": s.end, "text": s.text}
                       for s in subtitles_mod.parse_subtitle_file(subs_file)),
                      key=lambda x: x["start"])
    video = extra.get("video_file") or r["preview_mp4"]
    if video and not Path(video).exists():
        video = None
    return {"name": r["name"], "wav_path": r["wav_path"],
            "dur": float(r["duration"] or 0.0), "video": video,
            "timeline": timeline, "orig_subs": subs}


def _agent_split(cfg: AppConfig, settings: dict, c: dict,
                 seg_durs: list[float], use_asr: bool) -> dict:
    ctx = _item_ctx(cfg, c["item_id"])
    if ctx is None:
        raise LlmAgentError("素材不存在")
    tmp_dir = cfg.workdir / "llm_fix" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    asr_fn = None
    if use_asr and ctx["dur"] > 0:
        asr_fn = make_asr_fn(c["wav_path"], ctx["dur"],
                             model=os.environ.get("VC_LLM_FIX_ASR_MODEL", "medium"),
                             tmp_dir=tmp_dir)
    hardsub_fn = None
    if ctx["video"]:
        from app.llm_agent import make_hardsub_fn
        hardsub_fn = make_hardsub_fn(ctx["video"], ctx["dur"], tmp_dir=tmp_dir)
    return run_agent(settings, text=c["text"], seg_durs=seg_durs,
                     dur=c["dur"], seg_start=c["start"], seg_end=c["end"],
                     item_name=ctx["name"], item_dur=ctx["dur"],
                     timeline=ctx["timeline"], orig_subs=ctx["orig_subs"],
                     asr_fn=asr_fn, hardsub_fn=hardsub_fn,
                     log=lambda s: print(f"    {s.strip()}"))


def run(n: int, item_id: str | None = None, *, agent: bool = True,
        use_asr: bool = True, redo: bool = False) -> None:
    cfg = AppConfig(workdir=ROOT / "workdir")
    cands = scan_candidates(cfg, item_id)
    mode = "agent" if agent else "单发"
    print(f"候选 {len(cands)} 段，本次处理前 {n} 段（{mode}模式）")
    from app import gptsovits as gptsovits_mod
    settings = gptsovits_mod.load_settings(cfg.workdir)
    if not (settings.get("llm") or {}).get("api_key"):
        raise SystemExit("settings.json 缺少 llm.api_key")
    proposals_path = cfg.workdir / "llm_fix" / "proposals.json"
    proposals_path.parent.mkdir(parents=True, exist_ok=True)
    existing = []
    if proposals_path.exists():
        existing = json.loads(proposals_path.read_text(encoding="utf-8"))
    if redo:
        redo_ids = {c["seg_id"] for c in cands}
        existing = [p for p in existing if p["seg_id"] not in redo_ids]
    done_ids = {p["seg_id"] for p in existing}
    out = list(existing)
    ok = 0
    for c in cands:
        if ok >= n:
            break
        if c["seg_id"] in done_ids:
            continue
        import soundfile as sf
        with sf.SoundFile(c["wav_path"]) as f:
            sr = f.samplerate
        pcm = read_wav_windows(c["wav_path"], [(c["start"], c["end"])])[0]
        cuts = find_pauses(pcm, sr)
        seg_durs = pause_segments([pcm], sr, cuts)
        out_llm = None
        if agent:
            try:
                out_llm = _agent_split(cfg, settings, c, seg_durs, use_asr)
            except Exception as exc:  # noqa: BLE001
                print(f"  ⚠ {c['seg_id']} agent 失败（{exc}），回退单发模式")
        if out_llm is None:
            try:
                out_llm = llm_split(settings, c["text"], seg_durs,
                                    prev_ctx=c.get("prev") or "",
                                    next_ctx=c.get("next") or "",
                                    dur=c["dur"])
            except Exception as exc:  # noqa: BLE001
                print(f"  ✗ {c['seg_id']} LLM 失败: {exc}")
                continue
        prop = build_proposals(cfg.workdir, c["item_id"], c["seg_id"],
                               c["start"], c["end"], c["item_name"],
                               c["text"], out_llm, cuts)
        out.append(prop)
        ok += 1
        recut = "（需重切）" if prop["needs_recut"] else ""
        print(f"  [{ok}/{n}] {c['dur']}s {c['item_name'][:18]} :: {c['text'][:30]}…"
              f" → {len(prop['new_lines'])} 句 {recut}")
        time.sleep(0.3)   # 温和限速
    proposals_path.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    print(f"提案已写入 {proposals_path}（共 {len(out)} 条，pending 待复核）")


# ── verify：LLM 带证据复核提案 ──────────────────────────────
from app.llm_fix import CAST_LIST as _CAST  # noqa: E402

VERIFY_SYSTEM = (
    "你是日语语音数据集修复提案的复核员。给你一条「粘连片段拆分提案」和该片段的"
    "取证能力（时间线/原始识别字幕/视频硬字幕/重识别），请独立核验：\n"
    "1. 拆分后的句子是否忠实于音频内容（不得有无中生有的词；补标点/补截断词必须有"
    "   证据）；\n"
    "2. corrections/name_errors 修正是否正确（对照官方人名表与日语语感）；\n"
    "3. 每句的 seg 归属是否合理。\n"
    "裁定 verdict：approve（通过）/ fix（给出修正后的完整 JSON，字段同提案）/ "
    "reject（提案错误，保留原文本，说明理由）。\n"
    "只输出 JSON：{\"verdict\":\"approve|fix|reject\", "
    "\"reason\":\"一句话理由\", \"fixed\":{...仅 verdict=fix 时给完整提案 JSON...}}。\n"
    "── 官方人名表 ──\n" + _CAST
)


def _verify_one(settings: dict, cfg: AppConfig, p: dict, use_asr: bool) -> dict:
    """对单条提案跑 LLM 复核；返回 {verdict, reason, fixed?}。"""
    from app.llm_agent import chat
    text = p["old_text"]
    lines = "、".join(f"句{i}(段{ln['seg']})={ln['text']}"
                      for i, ln in enumerate(p["new_lines"]))
    user = (
        f"待复核提案：素材「{p['source']}」{p['start']:.1f}-{p['end']:.1f}s，"
        f"片段原文本：{text}\n提案拆分：{lines}\n"
        f"提案 corrections：{json.dumps(p.get('corrections') or [], ensure_ascii=False)}\n"
        f"提案 name_errors：{json.dumps(p.get('name_errors') or [], ensure_ascii=False)}\n"
        f"needs_recut：{p.get('needs_recut')}\n"
        "可用工具独立取证后再裁定。")
    messages = [{"role": "system", "content": VERIFY_SYSTEM},
                {"role": "user", "content": user}]

    ctx = _item_ctx(cfg, p["item_id"])
    if ctx is None:
        return {"verdict": "reject", "reason": "素材不在库"}
    tmp_dir = cfg.workdir / "llm_fix" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    asr_fn = None
    if use_asr and ctx["dur"] > 0 and ctx.get("wav_path"):
        asr_fn = make_asr_fn(ctx["wav_path"], ctx["dur"],
                             model=os.environ.get("VC_LLM_FIX_ASR_MODEL", "medium"),
                             tmp_dir=tmp_dir)
    hardsub_fn = None
    if ctx.get("video"):
        from app.llm_agent import make_hardsub_fn
        hardsub_fn = make_hardsub_fn(ctx["video"], ctx["dur"], tmp_dir=tmp_dir)

    # 复用 run_agent 的工具实现注册（时间线/原始字幕），复用 chat 循环的简化版
    from app.llm_agent import TOOLS
    def _win(items, keys):
        def impl(t0, t1):
            t0 = max(0.0, float(t0 or 0))
            t1 = min(float(ctx["dur"]), float(t1 or 0))
            if t1 <= t0:
                return {"error": "范围无效"}
            return [{k: it[k] for k in keys} for it in items
                    if float(it["end"]) > t0 and float(it["start"]) < t1][:120]
        return impl
    impls = {
        "get_timeline": _win(ctx["timeline"], ("start", "end", "text", "char")),
        "get_original_subs": _win(ctx["orig_subs"], ("start", "end", "text")),
        "read_hardsub": hardsub_fn or (lambda t0, t1: {"error": "无本地视频"}),
        "asr_window": asr_fn or (lambda t0, t1: {"error": "未启用重识别"}),
    }
    for _ in range(6):
        msg = chat(settings, messages, tools=TOOLS)
        calls = msg.get("tool_calls") or []
        if not calls:
            try:
                out = json.loads(msg.get("content") or "")
            except json.JSONDecodeError:
                messages.append({"role": "user", "content": "请立即输出裁定 JSON（纯 JSON）。"})
                continue
            break
        messages.append(msg)
        for tc in calls:
            fn_obj = tc.get("function") or {}
            try:
                args = json.loads(fn_obj.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            try:
                result = impls[fn_obj.get("name", "")](args.get("t0"), args.get("t1"))
            except KeyError:
                result = {"error": "未知工具"}
            except Exception as exc:  # noqa: BLE001
                result = {"error": f"{type(exc).__name__}: {exc}"}
            n = f"{len(result)} 条" if isinstance(result, list) \
                else ("错误：" + result.get("error", "")) if isinstance(result, dict) else "ok"
            print(f"    复核取证 {fn_obj.get('name')}({args.get('t0')},{args.get('t1')}) → {n}")
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                             "content": json.dumps(result, ensure_ascii=False)})
    else:
        return {"verdict": "reject", "reason": "复核 agent 未产出裁定"}
    if not isinstance(out, dict) or out.get("verdict") not in ("approve", "fix", "reject"):
        return {"verdict": "reject", "reason": f"裁定字段异常: {out!r}"}
    return out


def verify(item_id: str | None = None, *, use_asr: bool = True) -> None:
    """LLM 逐条验证 pending 提案；approve/fix 直接标记 verified，reject 留人工。"""
    cfg = AppConfig(workdir=ROOT / "workdir")
    from app import gptsovits as gptsovits_mod
    settings = gptsovits_mod.load_settings(cfg.workdir)
    if not (settings.get("llm") or {}).get("api_key"):
        raise SystemExit("settings.json 缺少 llm.api_key")
    path = cfg.workdir / "llm_fix" / "proposals.json"
    props = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    targets = [p for p in props if p.get("status") == "pending"
               and (not item_id or p["item_id"] == item_id)]
    print(f"待验证提案 {len(targets)} 条")
    for i, p in enumerate(targets):
        print(f"  [{i + 1}/{len(targets)}] {p['seg_id']} :: {p['old_text'][:26]}…")
        try:
            r = _verify_one(settings, cfg, p, use_asr)
        except Exception as exc:  # noqa: BLE001
            r = {"verdict": "reject", "reason": f"复核异常 {type(exc).__name__}: {exc}"}
        v = r.get("verdict")
        p["verify"] = {"verdict": v, "reason": r.get("reason", "")}
        if v == "fix" and isinstance(r.get("fixed"), dict):
            fixed = r["fixed"]
            # 守护：fix 结果必须仍覆盖同一片段；lines 归属合法才采纳
            from app.llm_agent import LlmAgentError
            try:
                from app.llm_fix import normalize_split
                n_segs = max(1, len(p.get("cuts") or []) + 1)
                ok_fixed = normalize_split(fixed, n_segs)
                if ok_fixed["lines"]:
                    p["new_lines"] = ok_fixed["lines"]
                    p["corrections"] = ok_fixed["corrections"]
                    p["name_errors"] = ok_fixed["name_errors"]
                    p["needs_recut"] = ok_fixed["needs_recut"]
                    p["verify"]["reason"] += "（已按 fix 修正）"
                else:
                    p["verify"]["verdict"] = "reject"
                    p["verify"]["reason"] += "；fix 结果无有效行，转 reject"
            except LlmAgentError:
                p["verify"]["verdict"] = "reject"
                p["verify"]["reason"] += "；fix 结果非法，转 reject"
        mark = {"approve": "✓", "fix": "↻", "reject": "✗"}[p["verify"]["verdict"]]
        print(f"    {mark} {p['verify']['verdict']}: {p['verify']['reason'][:60]}")
        path.write_text(json.dumps(props, ensure_ascii=False, indent=1),
                        encoding="utf-8")
        time.sleep(0.3)
    n_ok = sum(1 for p in targets if p.get("verify", {}).get("verdict") == "approve")
    n_fix = sum(1 for p in targets if p.get("verify", {}).get("verdict") == "fix")
    n_rej = sum(1 for p in targets if p.get("verify", {}).get("verdict") == "reject")
    print(f"验证完成：approve {n_ok} / fix {n_fix} / reject {n_rej}"
          f"（reject 仅标记不写回，等你人工裁）")


# ── apply：写回（与历次 applied 同语义）─────────────────────
def apply(item_id: str | None = None, *, include_reject: bool = False) -> None:
    cfg = AppConfig(workdir=ROOT / "workdir")
    path = cfg.workdir / "llm_fix" / "proposals.json"
    props = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    todo = [p for p in props
            if (not item_id or p["item_id"] == item_id)
            and p.get("status") == "pending"
            and (include_reject or p.get("verify", {}).get("verdict") in ("approve", "fix",
                                                                          None))]
    if include_reject:
        todo = [p for p in props
                if (not item_id or p["item_id"] == item_id)
                and p.get("status") == "pending"]
    print(f"写回 {len(todo)} 条提案")
    conn = db_mod.get_conn(cfg.workdir)
    conn.row_factory = __import__("sqlite3").Row
    applied_path = cfg.workdir / "llm_fix" / "proposals_applied.json"
    applied = json.loads(applied_path.read_text(encoding="utf-8")) \
        if applied_path.exists() else []
    n_ok = 0
    for p in todo:
        r = conn.execute("select segments from item_projects where item_id=?",
                         (p["item_id"],)).fetchone()
        if not r:
            print(f"  ✗ {p['seg_id']} 素材不在库，跳过")
            continue
        segs = json.loads(r[0])
        seg = next((s for s in segs if s["id"] == p["seg_id"]), None)
        if seg is None:
            print(f"  ✗ {p['seg_id']} 片段已不存在（可能被你重剪），跳过")
            continue
        if (seg.get("text") or "") != p["old_text"]:
            print(f"  ✗ {p['seg_id']} 片段文本已变（人工改过），跳过——现值："
                  f"{(seg.get('text') or '')[:30]}")
            continue
        new_text = "".join(ln["text"] for ln in p["new_lines"])
        if not new_text.strip():
            print(f"  ✗ {p['seg_id']} 提案文本为空，跳过")
            continue
        seg["text"] = new_text
        conn.execute("update item_projects set segments=? where item_id=?",
                     (json.dumps(segs, ensure_ascii=False), p["item_id"]))
        p["status"] = "applied"
        p["applied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        applied.append(p)
        n_ok += 1
        print(f"  ✓ {p['seg_id']} → {new_text[:44]}")
    if n_ok:
        conn.commit()
        applied_path.write_text(json.dumps(applied, ensure_ascii=False, indent=1),
                                encoding="utf-8")
        path.write_text(json.dumps(props, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    print(f"写回完成：{n_ok}/{len(todo)} 条")


if __name__ == "__main__":
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "scan"
    if cmd == "scan":
        cfg = AppConfig(workdir=ROOT / "workdir")
        cands = scan_candidates(cfg, argv[1] if len(argv) > 1 else None)
        print(f"粘连候选共 {len(cands)} 段：")
        for c in cands[:30]:
            print(f"  {c['dur']:>5}s {c['item_name'][:22]} :: {c['text'][:38]}")
        if len(cands) > 30:
            print(f"  … 其余 {len(cands)-30} 段")
    elif cmd == "run":
        rest = [a for a in argv[1:] if not a.startswith("--")]
        flags = {a for a in argv[1:] if a.startswith("--")}
        run(int(rest[0]) if rest else 10,
            rest[1] if len(rest) > 1 else None,
            agent="--no-agent" not in flags,
            use_asr="--no-asr" not in flags,
            redo="--redo" in flags)
    elif cmd == "verify":
        rest = [a for a in argv[1:] if not a.startswith("--")]
        flags = {a for a in argv[1:] if a.startswith("--")}
        verify(rest[0] if rest else None, use_asr="--no-asr" not in flags)
    elif cmd == "apply":
        rest = [a for a in argv[1:] if not a.startswith("--")]
        flags = {a for a in argv[1:] if a.startswith("--")}
        apply(rest[0] if rest else None,
              include_reject="--include-reject" in flags)
    elif cmd == "sweep":
        # 全文文本级三检（不碰音频）：固定前缀吃 prompt cache + 重复分桶 + 断点续跑
        rest = [a for a in argv[1:] if not a.startswith("--")]
        from app import gptsovits as gptsovits_mod
        from app.llm_sweep import sweep
        cfg = AppConfig(workdir=ROOT / "workdir")
        settings = gptsovits_mod.load_settings(cfg.workdir)
        if not (settings.get("llm") or {}).get("api_key"):
            raise SystemExit("settings.json 缺少 llm.api_key")
        st = sweep(cfg.workdir, settings,
                   limit=int(rest[0]) if rest else None,
                   log=lambda s: print(f"  {s}"))
        print(f"清扫完成：{st['segments']} 段（唯一 {st['uniq']}）→ 问题 {st['issues']} 条 {st['types']}")
        u = st["usage"]
        hit_pct = 100 * u["cache_hit_tokens"] // max(1, u["prompt_tokens"])
        print(f"费用：prompt {u['prompt_tokens']} tok（cache hit {hit_pct}%）"
              f"+ completion {u['completion_tokens']} tok")
        print(f"提案 → {st['out']}")
    else:
        raise SystemExit(__doc__)
