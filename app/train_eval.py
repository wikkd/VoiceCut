"""训练后自动评估（试金石）：val 集重建 → CER + 声纹相似度 + DNSMOS 音质。

训练结束取 val_list.txt（val_ratio>0 时生成、未参与训练）里最多 ``limit``
条样本（默认 30，分层抽样保证句型覆盖），用指定权重把文本合成出来（重建式
评估：参考音频与提示文本即该样本自身），再
  1. Whisper 回验合成音频 → 与参考文本算字符级 CER（发音/漏字/幻听）；
  2. ECAPA 声纹对合成 vs 原音频算余弦相似度（音色保真）；
  3. DNSMOS 给合成音频打音质分 ovrl_mos（杂音/背景噪声，纯 CPU）。
汇总含分层统计（感叹短句/常规/长句/含人名——把「感叹句截断」从印象变成
指标），写入 training_runs 表与训练日志。

``list_weight_pairs`` 支持自动选版：GPT ckpt 每 epoch 存档、SoVITS pth 每
5 epoch 存档，按 epoch 配对后可对每档跑同一评估 → CER 最低档即推荐版。

依赖全部注入（infer/asr/embed 可替换），本模块不直接碰 GPU，可单测。
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from app.log import get_logger

_log = get_logger()

# 常见标点（中日英）——CER 只看内容字符
_PUNCT_RE = re.compile(
    r"[\s、。！？!?…「」『』“”‘’（()）\[］\[\]{}【】,，.．·：:；;~\-—…]+")

# 分层抽样层名与判定（按优先级，一段只进一层）
_EXCLAIM_RE = re.compile(r"[！?！？]{1,2}$")
_NAME_RE = None  # 由 caller 按角色名集合构造（避免本模块依赖 DB）

# 日文判别特征是假名——日文汉字与中文汉字同在 CJK 表意区间，用汉字区分不了
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
_HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def chars_per_sec(text: str) -> float:
    """按文本内容取语速假设（字/秒）：日文 9（快语速），中文 6。

    中文若沿用日文 9 字/秒，截断闸阈值会低到 0.09s/字——半截句都能通过。
    判别依据：含假名 → 日文；无假名但有汉字 → 中文；其余（拉丁等）沿用
    日文假设，保持保守方向不变。
    """
    t = text or ""
    if _KANA_RE.search(t):
        return 9.0
    if _HAN_RE.search(t):
        return 6.0
    return 9.0


def cer(ref: str, hyp: str) -> float:
    """字符级编辑距离 / 参考长度（NFKC 归一 + 去标点空白后）。

    参考为空：假设也为空 → 0，否则 1。
    """
    def _norm(s: str) -> str:
        return _PUNCT_RE.sub("", unicodedata.normalize("NFKC", s or ""))

    r, h = _norm(ref), _norm(hyp)
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i, rc in enumerate(r, 1):
        cur = [i]
        for j, hc in enumerate(h, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rc != hc)))
        prev = cur
    return prev[-1] / len(r)


def cosine(a, b) -> float:
    import numpy as np

    a = np.asarray(a, dtype=np.float64).ravel()
    b = np.asarray(b, dtype=np.float64).ravel()
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def pick_ref_for_text(segs, sources: dict, text: str, *,
                      ref_dir: "str | Path | None" = None) -> tuple:
    """按合成文本特征挑参考音频：同 tier 优先（感叹句配感叹 ref、长句配长
    ref——情绪与韵律的匹配直接抬声纹相似度），同层内按「时长贴近文本预期
    + 高清晰度分」排序。

    ``segs`` 是 DatasetSegment 列表（app.web.training._pick_ref_clip 同源），
    ``sources`` 是 {item_id: wav路径}（素材级整条 wav）。
    返回 (ref wav 路径, prompt文本)。

    **ref 是按片段 start/end 从素材切出的 3~10s wav**——GPT-SoVITS api 对
    ref_audio_path 指向的整条文件硬性校验 3~10s（librosa.load 后按采样数拒绝），
    整条素材（动辄十几分钟）或 1~2s 感叹段都会 400。切出文件缓存在
    ``ref_dir``（默认 workdir/training/ref_cache），按 (素材,起点,终点) 寻址
    复用。候选先按片段时长筛 3~10s（api 硬约束，感叹 ref 常见 1~2s 必须拦住）；
    无合格候选时放宽到全库最近 3s 的片段再切。"""
    from pathlib import Path as _Path

    import numpy as _np
    import soundfile as _sf

    if not segs:
        raise RuntimeError("没有可用片段可作参考")
    candidates = [s for s in segs if "♪" not in (s.text or "")] or segs
    cps = chars_per_sec(text)
    want_tier = tier_of(text, min(max(len(text or "") / cps, 1.0), 12.0))
    expect = len(text or "") / cps

    def _dur(s) -> float:
        d = float(s.end) - float(s.start)
        return d if d > 0 else 5.0

    # 底噪过滤：零样本克隆（IndexTTS）会连 ref 里的 BGM 残留/环境底噪一起
    # 学进输出（实测动画 ref floor 0.0088 → 输出毛躁；录音棚 ref 0.002 →
    # 输出 floor 0.0000）。score 是 ASR 置信度，低分段常见底噪/混响——
    # 先在 3~10s 合格池里筛 score≥93，整池不足时再放宽（不硬性拒绝）。
    qualified = [s for s in candidates if 3.0 <= _dur(s) <= 10.0]
    if qualified:
        clean = [s for s in qualified if s.score is None or float(s.score) >= 93.0]
        qualified = clean or qualified
    if qualified:
        same = [s for s in qualified if tier_of(s.text or "", _dur(s)) == want_tier]
        pool = same or qualified
    else:
        pool = [min(candidates, key=lambda s: abs(_dur(s) - 3.0))]  # 全不合格→最近 3s

    # 录音棚来源优先（ref_quality 决定性实验 2026-10-06）：TV/剧场素材即使
    # 静态底噪极低（floor 0.002），其混响尾/房间反射仍被零样本克隆学进输出
    # （同文本同服务：TV 3s ref → 输出 floor 0.0108 毛躁；游戏录音棚 9.3s
    # ref → 输出 0.0000 干净）。
    # 声线定案（2026-10-06 用户 A/B 实听）：广播剧人声提纯版（圆本尊声线）
    # 完胜游戏「荧」声线——录音棚来源内部再分层：广播剧提纯版（_人声/_降噪）
    # 最优 +0 加权，游戏素材 +5 轻惩罚，非录音棚 +50 硬压。底噪实测门第二防线。
    _STUDIO_MARKS = ("Genshin", "增量", "Exedra", "magireco", "MagiReco",
                     "_人声", "_降噪")
    _PREFERRED_MARKS = ("_人声", "_降噪")

    def _score(s) -> float:
        pen = abs(min(max(_dur(s), 3.0), 10.0) - max(min(expect, 10.0), 3.0))
        if s.score is not None:
            pen += max(0.0, (85.0 - float(s.score))) * 0.1
        src_name = str(getattr(s, "source_name", "") or "")
        if src_name:
            if not any(m in src_name for m in _STUDIO_MARKS):
                pen += 50.0  # 非录音棚来源：混响会毁零样本克隆
            elif not any(m in src_name for m in _PREFERRED_MARKS):
                pen += 5.0   # 游戏「荧」声线≠圆本尊，广播剧提纯版优先
        return pen

    # 底噪实测门（第二道防线）：q/score 是 ASR 置信度，与底噪不相关——
    # 剧场版对白压 BGM 的段 q=100 照样 floor 0.037。切出后实测帧 RMS
    # 10 分位，>0.004 的候选跳过换次优；全脏时选 floor 最低者兜底。
    ordered = sorted(pool, key=_score)

    cache = (_Path(ref_dir) if ref_dir
             else _Path("workdir") / "training" / "ref_cache").resolve()
    cache.mkdir(parents=True, exist_ok=True)

    def _cut(s) -> tuple[Path, float]:
        """切出片段 ref（缓存复用），返回 (路径, 帧RMS 10分位 floor)。"""
        src_wav = sources[s.item_id]
        t0, t1 = float(s.start), float(s.end)
        ref_path = cache / f"ref_{s.item_id}_{t0:.2f}_{t1:.2f}.wav"
        if ref_path.exists():
            data, sr = _sf.read(str(ref_path), dtype="float32")
        else:
            import soundfile as _sf_probe

            sr = _sf_probe.info(str(src_wav)).samplerate
            data, sr = _sf.read(str(src_wav), dtype="float32",
                                start=int(t0 * sr),
                                frames=max(1, int((t1 - t0) * sr)))
            if data.ndim > 1:
                data = data.mean(axis=1)
            _sf.write(str(ref_path), data, sr, subtype="PCM_16")
        import numpy as _np

        d = _np.asarray(data, dtype=_np.float32)
        if d.ndim > 1:
            d = d.mean(axis=1)
        win = int(0.05 * sr)
        if d.size > win * 4:
            fr = [d[i:i + win] for i in range(0, d.size - win, win)]
            rr = _np.array([float(_np.sqrt((f ** 2).mean())) for f in fr])
            floor = float(_np.percentile(rr, 10))
        else:
            floor = 1.0  # 样本过短无法测 → 视为脏
        return ref_path, floor

    floor_cap = 0.004
    best, ref_path, measured = None, None, None
    for cand in ordered:
        p, fl = _cut(cand)
        if best is None or fl < measured:
            best, ref_path, measured = cand, p, fl
        if fl <= floor_cap:
            break  # 够干净的按序第一个即为所选
    if measured is not None and measured > floor_cap:
        # 全池皆脏：记日志式选择（floor 最低者），调用方自行决定是否可用
        pass
    return str(ref_path.resolve()), best.text


def tier_of(text: str, dur: float, names: "list[str] | None" = None) -> str:
    """给一条样本分层：exclaim（感叹短句）/ long（长句）/ name（含人名）/ normal。

    感叹短句 = ≤4s 且以 ！？!? 结尾（GPT 提前停高发区）；长句 = >8s。
    names 非空时含人名的句子优先归 name 层。
    """
    t = (text or "").strip()
    if names and any(n and n in t for n in names):
        return "name"
    if dur <= 4.0 and _EXCLAIM_RE.search(t):
        return "exclaim"
    if dur > 8.0:
        return "long"
    return "normal"


def pick_val_clips(exp_dir: str | Path, limit: int = 30,
                   names: "list[str] | None" = None,
                   val_name: str = "val_list.txt") -> list[dict]:
    """从 val_list.txt 分层选评估样本：时长 3~10s 优先，感叹/常规/长句/含人名
    四层均匀覆盖（轮转取样），保证 30 条里感叹短句不再被淹没。

    ``val_name``：评估集文件名（冻结评估集传 frozen_val_*.txt）。
    val_list 不存在或无可用行 → []。确定性：同输入同输出。
    """
    from app.audio_ops import wav_duration

    vf = Path(exp_dir) / val_name
    if not vf.exists():
        return []
    cands: list[dict] = []
    for ln in vf.read_text(encoding="utf-8").splitlines():
        parts = ln.split("|")
        if len(parts) < 4:
            continue
        wav = Path(parts[0])
        if not wav.exists():
            continue
        dur = wav_duration(wav) or 0.0
        cands.append({"wav": wav, "text": parts[3].strip(),
                      "lang": (parts[2].strip() or "ja").lower(), "dur": dur})
    good = [c for c in cands if 3.0 <= c["dur"] <= 10.0]
    pool = good or cands
    for c in pool:
        c["tier"] = tier_of(c["text"], c["dur"], names)
    # 分层轮转：每层按文件顺序，各取一条循环直到 limit——比纯顺序更能代表全库
    by_tier: dict[str, list[dict]] = {}
    for c in pool:
        by_tier.setdefault(c["tier"], []).append(c)
    order = ["exclaim", "normal", "long", "name"]
    out: list[dict] = []
    while len(out) < limit:
        progressed = False
        for t in order:
            lst = by_tier.get(t)
            if lst:
                out.append(lst.pop(0))
                progressed = True
                if len(out) >= limit:
                    break
        if not progressed:
            break
    return out


def list_weight_pairs(settings: dict, exp: str) -> list[dict]:
    """发现可评估的 (GPT ckpt, SoVITS pth) 同 epoch 配对，按 epoch 升序。

    GPT 侧每 epoch 存 ``{exp}-e{N}.ckpt``；SoVITS 侧每 5 epoch 存
    ``{exp}_e{N}_s{steps}.pth``（同 epoch 多 steps 时取 mtime 最新）。
    只返回两边都有产物的 epoch 档。
    """
    from app import gptsovits as gptsovits_mod

    root = gptsovits_mod.require_root(settings)
    version = settings.get("version") or "v2"
    gpt_dir = gptsovits_mod._gpt_weight_dir(root, version)
    sov_dir = gptsovits_mod._sovits_weight_dir(root, version)
    if not gpt_dir.exists() or not sov_dir.exists():
        return []
    gpts: dict[int, Path] = {}
    for p in gpt_dir.glob(f"*{exp}*.ckpt"):
        m = re.search(r"e(\d+)", p.name)
        if m:
            n = int(m.group(1))
            if n not in gpts or p.stat().st_mtime > gpts[n].stat().st_mtime:
                gpts[n] = p
    sovs: dict[int, Path] = {}
    for p in sov_dir.glob(f"*{exp}*.pth"):
        m = re.search(r"_e(\d+)_", p.name)
        if m:
            n = int(m.group(1))
            if n not in sovs or p.stat().st_mtime > sovs[n].stat().st_mtime:
                sovs[n] = p
    return [{"epoch": n, "gpt": str(gpts[n]), "sovits": str(sovs[n])}
            for n in sorted(set(gpts) & set(sovs))]


def _infer_unreachable(exc: Exception) -> bool:
    """推理服务连不上（拒绝连接）。

    服务起不来时每条样本都会在 ~2s 内失败：不中止就会烧完
    30 条 × N 档（2026-10-01 空转 6 分钟的教训），必须整档立即放弃。
    """
    s = str(exc)
    return any(k in s for k in ("10061", "Connection refused",
                                "拒绝", "Failed to establish"))


def _call_infer(fn, exp_, text, ref, prompt, lang, attempt: int = 0):
    """调用 infer_fn：增强协议支持 ``attempt`` 关键字（固定 seed 的调用方据此
    换 seed 重试）；旧 5 参协议（含多数测试替身）回落原样调用。"""
    try:
        return fn(exp_, text, ref, prompt, lang, attempt=attempt)
    except TypeError:
        return fn(exp_, text, ref, prompt, lang)


def _default_infer(settings, exp, text, ref_wav, prompt_text, lang,
                   weights: dict | None = None, *, attempt: int = 0) -> bytes:
    from app import gptsovits as gptsovits_mod

    return gptsovits_mod.infer(settings, exp, text=text, ref_wav=ref_wav,
                               prompt_text=prompt_text, text_lang=lang,
                               prompt_lang=lang, weights=weights,
                               seed=-1 if attempt == 0 else attempt,
                               log_cb=lambda s: _log.info("%s", s))


def _default_asr(wav_path: Path, lang: str, model: str) -> str:
    from app import transcribe as transcribe_mod
    from app.audio_ops import wav_duration

    dur = wav_duration(wav_path) or 0.0
    if dur <= 0:
        return ""
    texts = transcribe_mod.transcribe_clips_full(
        str(wav_path), [(0.0, dur)], language=lang, model=model)
    return texts[0] if texts else ""


def _default_embed(wav_path: Path):
    from app import speakers as speakers_mod
    from app.audio_ops import read_wav

    mono, sr = read_wav(wav_path)
    return speakers_mod._ecapa_embedding(mono, sr, 0.0, len(mono) / sr)


def dnsmos_score(wav_path: Path) -> float | None:
    """合成音频的 DNSMOS ovrl_mos（杂音/噪声总体感受，1~5）；失败 → None。

    纯 CPU（onnxruntime），12s 截断足够稳定，16k 重采样由 dnsmos 内部要求。
    """
    try:
        import librosa
        from speechmos import dnsmos as _dnsmos

        data, sr = librosa.load(str(wav_path), sr=16000, mono=True,
                                duration=12.0)
        if len(data) < sr:  # <1s 没法打分
            return None
        res = _dnsmos.run(data, 16000, model_type="dnsmos", return_df=False,
                          verbose=False)
        return round(float(res["ovrl_mos"]), 3)
    except Exception as exc:  # noqa: BLE001
        _log.debug("DNSMOS 失败 %s: %s", wav_path, exc)
        return None


def run_eval(settings, exp: str, *, workdir: str | Path, limit: int = 30,
             weights: dict | None = None, names: "list[str] | None" = None,
             infer_fn=None, asr_fn=None, embed_fn=None,
             log=None) -> dict | None:
    """评估一个 exp；返回 {samples, cer, sim, mos, tiers, lines}，无可用样本 → None。

    ``weights``：{"gpt": path, "sovits": path}——指定评估哪一档权重（自动
    选版时对每档各跑一遍）；None 用 discover_weights 的当前最新档。
    任何一条样本失败只跳过该条；全部失败 → samples=0。
    推理服务连不上（拒绝连接）则整档立即中止——单条重试无意义。
    """
    from app import gptsovits as gptsovits_mod

    log = log or (lambda s: None)
    exp_dir = gptsovits_mod.exp_dir(settings, exp)
    # ⑥ 冻结评估集：workdir/training/frozen_val_{exp}.txt 优先——首训后冻结，
    # 之后所有版本用同一批 val（跨数据版本的 CER 才可比）。冻结文件缺失
    # （老版本/未导出过）回落 exp 目录的 val_list.txt。
    vf = Path(workdir) / "training" / f"frozen_val_{exp}.txt"
    if vf.exists():
        clips = pick_val_clips(vf.parent, limit=limit, names=names,
                               val_name=vf.name)
    else:
        clips = pick_val_clips(exp_dir, limit=limit, names=names)
    if not clips:
        return None
    if infer_fn is None:
        # weights 必须真传进合成：start_api 按权重指纹换档重启 api。
        # 2026-10-01 教训：只拿 weights 命名输出目录、不进 infer →
        # 自动选版每档评的都是同一份 e30，档位差异全是采样噪声。
        infer_fn = (lambda exp_, text, ref, prompt, lang:
                    _default_infer(settings, exp_, text, ref, prompt, lang,
                                   weights=weights))
    asr_fn = asr_fn or (lambda p, lang: _default_asr(p, lang,
                                                     settings.get("hq_model") or "large-v3"))
    embed_fn = embed_fn or _default_embed
    tag = f"e{weights['epoch']}" if weights and "epoch" in weights else "cur"
    out_dir = Path(workdir) / "training" / f"eval_{exp}_{tag}"
    out_dir.mkdir(parents=True, exist_ok=True)

    lines: list[dict] = []
    from app.audio_ops import wav_duration as _wdur
    for i, clip in enumerate(clips):
        rec = {"text": clip["text"], "wav": clip["wav"].name,
               "tier": clip.get("tier")}
        try:
            # 截断重试：GPT 采样随机性会让感叹短句偶发「半句就停」（实测 25% 概率）。
            # 合成时长 < 参考音频时长 60% 视为截断，最多重试 2 次。固定 seed 下
            # GPT-SoVITS 采样是确定性的——同参数重试拿到一模一样的音频（实测
            # md5 相同），所以重试必须换 seed（生产 infer 同源逻辑）。
            expect = clip.get("dur") or 0
            wav_bytes = None
            for attempt in range(3):
                wav_bytes = _call_infer(infer_fn, str(exp), clip["text"],
                                        str(clip["wav"]), clip["text"],
                                        clip["lang"], attempt=attempt)
                synth_try = out_dir / f"eval_{i:02d}.wav"
                synth_try.write_bytes(wav_bytes)
                got = _wdur(synth_try) or 0
                if not expect or got >= expect * 0.6:
                    break
                log(f"评估 {i + 1}/{len(clips)} 疑似截断（{got:.1f}s < 期望 {expect:.1f}s），重试 {attempt + 1}/2")
            synth = out_dir / f"eval_{i:02d}.wav"
            synth.write_bytes(wav_bytes)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = str(exc)[:200]
            lines.append(rec)
            log(f"评估 {i + 1}/{len(clips)} 合成失败：{exc}")
            if _infer_unreachable(exc):
                raise RuntimeError(f"推理服务不可用，中止本档评估：{exc}") from exc
            continue
        try:
            hyp = asr_fn(synth, clip["lang"])
            rec["hyp"] = hyp
            rec["cer"] = round(cer(clip["text"], hyp), 4)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"asr: {exc}"[:200]
        try:
            emb_ref = embed_fn(clip["wav"])
            emb_syn = embed_fn(synth)
            if emb_ref is not None and emb_syn is not None:
                rec["sim"] = round(cosine(emb_ref, emb_syn), 4)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"embed: {exc}"[:200]
        rec["mos"] = dnsmos_score(synth)
        lines.append(rec)
        log(f"评估 {i + 1}/{len(clips)}[{rec.get('tier')}]：CER {rec.get('cer')} · "
            f"相似度 {rec.get('sim')} · MOS {rec.get('mos')}")

    ok = [r for r in lines if "cer" in r]
    sims = [r["sim"] for r in lines if "sim" in r]
    moss = [r["mos"] for r in lines if r.get("mos") is not None]
    # 分层统计：每层 cer 中位 + 截断率（截断=error 提到 asr 前的合成失败已重试
    # 仍 <60% 时长——attempts 耗尽仍存疑的，这里按 hyp 明显短于 ref 粗判）
    tiers: dict[str, dict] = {}
    for t in ("exclaim", "normal", "long", "name"):
        grp = [r for r in ok if r.get("tier") == t]
        if not grp:
            continue
        cers = sorted(r["cer"] for r in grp)
        cut = [r for r in grp if _looks_truncated(r)]
        tiers[t] = {
            "n": len(grp),
            "cer_med": round(cers[len(cers) // 2], 4),
            "truncated": len(cut),
        }
    summary = {
        "samples": len(lines),
        "cer": round(sum(r["cer"] for r in ok) / len(ok), 4) if ok else None,
        "cer_med": round(sorted(r["cer"] for r in ok)[len(ok) // 2], 4) if ok else None,
        "sim": round(sum(sims) / len(sims), 4) if sims else None,
        "mos": round(sum(moss) / len(moss), 3) if moss else None,
        "tiers": tiers,
        "lines": lines,
        "dir": str(out_dir),
        "weights": dict(weights) if weights else None,
    }
    try:  # 逐句明细落盘：问题定位不用再对合成音频重跑 ASR
        (out_dir / "detail.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return summary


def _looks_truncated(rec: dict) -> bool:
    """粗判一条评估记录是否截断：hyp 字符数 < ref 的 60%（去标点后）。"""
    hyp = rec.get("hyp") or ""
    ref = rec.get("text") or ""
    hn = len(_PUNCT_RE.sub("", unicodedata.normalize("NFKC", hyp)))
    rn = len(_PUNCT_RE.sub("", unicodedata.normalize("NFKC", ref)))
    return bool(rn) and hn < rn * 0.6
