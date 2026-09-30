"""LLM 检测的 agent 模式：给模型取证工具，上下文自己拿。

与 llm_fix.llm_split（单发、上下文由调用方喂死）相对，本模块让模型在出
结论前自主取证，三个只读工具：

  - get_timeline(t0, t1)：项目时间线。含其他角色台词；**时间线上没有片段
    的区间就是被删/未切的内容**。
  - get_original_subs(t0, t1)：最初整段识别的字幕产物。用户在剪辑页删掉的
    片段只从项目里消失，这份原始识别还在——「拿回删了的片段文字」主要靠
    它，零 GPU 成本。
  - asr_window(t0, t1)：对素材任意时间窗重跑 Whisper（本地 GPU，有次数/
    总秒数预算），用于核实截断边界外是否有延续文本、独立复核可疑文本。

最终输出与 llm_split 同构（lines/corrections/name_errors/needs_recut，
lines[].seg 仍指停顿小段下标），下游 build_proposals 不感知模式差异。
LLM 通道（chat_fn）与识别实现（asr_impl）都可注入，离线可测。
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from app.llm_fix import CAST_LIST, TASK_RULES, normalize_split

MAX_ROUNDS = 8               # agent 轮数上限（每轮一次 LLM 调用）
ASR_MAX_CALLS = 5            # asr_window 次数预算
ASR_MAX_WINDOW_S = 45.0      # 单窗上限（秒）
ASR_TOTAL_BUDGET_S = 150.0   # 识别总秒数预算
TOOL_RANGE_MAX_S = 300.0     # 取证时间窗跨度上限
HARDSUB_MAX_CALLS = 4        # read_hardsub 次数预算

AGENT_FRAMING = (
    "你是日语语音数据集的文本修复助手，工作在 agent 模式：除了目标片段信息，"
    "你还可以调用工具自行取证——\n"
    "  get_timeline(t0,t1)：看该素材的项目时间线（各片段文本与角色；时间线上"
    "没有片段的区间就是被删/未切的内容）；\n"
    "  get_original_subs(t0,t1)：看最初整段语音识别的字幕产物（用户后来删掉的"
    "片段文字仍在这份产物里）；\n"
    "  read_hardsub(t0,t1)：截取视频对应时段的画面并 OCR 烧录字幕（慢、帧数"
    "有限）。素材视频若是中日双语，日文行可核对写法；若是纯中文，译文行可作"
    "语义旁证。字幕显示时间可能有 ±1s 迟滞；\n"
    "  asr_window(t0,t1)：对该素材音频窗重新识别（慢、有次数预算），用于核实"
    "片段边界外是否有延续文本、独立复核可疑文本。\n"
    "你的任务：\n"
)
AGENT_RULES_EXTRA = (
    "7. agent 守则：先取证再下结论；get_timeline / get_original_subs 免费优先"
    "用；read_hardsub 与 asr_window 留给字幕也覆盖不到的疑点，硬字幕先试"
    "（不占 GPU）——但硬字幕是上传者配的，与音频不同源，与 asr_window 冲突时"
    "以 asr_window 为准并登记 corrections；证据足够后立即输出规则 6 的最终 "
    "JSON，不要再调用工具、不要输出 JSON 以外的文本。\n"
)
SYSTEM_PROMPT_AGENT = (AGENT_FRAMING + TASK_RULES + AGENT_RULES_EXTRA
                       + "── 官方人名表 ──\n" + CAST_LIST)


def _tool(name: str, desc: str) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": {
            "t0": {"type": "number", "description": "窗口起点（秒，素材内绝对时间）"},
            "t1": {"type": "number", "description": "窗口终点（秒）"}},
            "required": ["t0", "t1"]}}}


TOOLS = [
    _tool("get_timeline", "查看项目时间线：该素材 [t0,t1] 内的项目片段"
          "（含其他角色台词）；没有片段的区间即被删/未切内容"),
    _tool("get_original_subs", "查看最初整段识别的字幕条目（含用户后来删掉的"
          "片段文字），[t0,t1] 内"),
    _tool("read_hardsub", "截取视频对应时段画面并 OCR 烧录字幕（慢，帧数有限）。"
          "返回各时间段显示的字幕行；中日双语视频的日文行可核对写法，"
          "纯中文视频的译文行作语义旁证"),
    _tool("asr_window", "对该素材 [t0,t1] 音频窗重新跑语音识别（慢，次数"
          "有限），核实边界外延续文本或独立复核可疑文本"),
]


def chat(settings: dict, messages: list, tools: list | None = None) -> dict:
    """DeepSeek chat completions 一轮；返回 assistant message dict。"""
    cfg = settings.get("llm") or {}
    body = {"model": cfg.get("model") or "deepseek-chat",
            "messages": messages, "temperature": 0.1}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    else:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        (cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
        + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg.get('api_key')}"})
    with urllib.request.urlopen(req, timeout=180) as r:
        resp = json.load(r)
    return resp["choices"][0]["message"]


def _default_asr_impl(wav_path, model: str) -> list[dict]:
    from app import transcribe as transcribe_mod
    return transcribe_mod.transcribe_timed(wav_path, language="ja", model=model)


def make_asr_fn(wav_path, item_dur: float, *, model: str = "medium",
                tmp_dir, asr_impl=None):
    """构造 asr 工具闭包：窗口切片 → 识别 → 绝对时间返回。

    预算（次数/单窗/总秒数）超限返回 {"error": ...} 让模型自行收敛而不是
    中断整个 agent；切片文件用完即删。``asr_impl(path, model)`` 可注入
    （测试替身），默认真实 faster-whisper（模型按需加载，GPU 闲时才用）。
    """
    state = {"calls": 0, "seconds": 0.0}
    tmp_dir = Path(tmp_dir)

    def asr_fn(t0, t1):
        t0 = max(0.0, float(t0))
        t1 = min(float(item_dur), float(t1))
        win = t1 - t0
        if win < 0.2:
            return {"error": "窗口太短"}
        if win > ASR_MAX_WINDOW_S:
            return {"error": f"单窗超上限 {ASR_MAX_WINDOW_S:.0f}s，请缩小范围"}
        if state["calls"] >= ASR_MAX_CALLS \
                or state["seconds"] + win > ASR_TOTAL_BUDGET_S:
            return {"error": "识别预算已用完，请基于已有证据输出最终 JSON"}
        import soundfile as sf
        with sf.SoundFile(str(wav_path)) as f:
            sr = f.samplerate
            f.seek(int(t0 * sr))
            pcm = f.read(int(win * sr), dtype="float32", always_2d=True)
        tmp = tmp_dir / f"asr_win_{state['calls'] + 1}.wav"
        sf.write(str(tmp), pcm, sr)
        state["calls"] += 1
        state["seconds"] += win
        try:
            segs = (asr_impl or _default_asr_impl)(tmp, model)
        finally:
            tmp.unlink(missing_ok=True)
        return [{"start": round(s["start"] + t0, 2),
                 "end": round(s["end"] + t0, 2),
                 "text": s["text"]} for s in segs]

    return asr_fn


def make_hardsub_fn(video_path, item_dur: float, *, tmp_dir,
                    ocr_impl=None):
    """构造 read_hardsub 工具闭包：窗口抽帧 OCR → 时间段合并。

    ``ocr_impl(video, t0, t1, tmp_dir) -> [{"t0","t1","lines"}]`` 可注入
    （测试替身），默认 app.video_ocr.ocr_window。次数超限返回 error。
    """
    state = {"calls": 0}
    tmp_dir = Path(tmp_dir)

    def hardsub_fn(t0, t1):
        t0 = max(0.0, float(t0))
        t1 = min(float(item_dur), float(t1))
        if t1 - t0 < 0.2:
            return {"error": "窗口太短"}
        if t1 - t0 > TOOL_RANGE_MAX_S:
            return {"error": f"范围跨度超 {TOOL_RANGE_MAX_S:.0f}s，请缩小"}
        if state["calls"] >= HARDSUB_MAX_CALLS:
            return {"error": "OCR 预算已用完，请基于已有证据输出最终 JSON"}
        state["calls"] += 1
        impl = ocr_impl
        if impl is None:
            from app.video_ocr import ocr_window as impl
        return impl(video_path, t0, t1, tmp_dir=tmp_dir,
                    prefix=f"hs{state['calls']}")

    return hardsub_fn


class LlmAgentError(RuntimeError):
    """agent 无法产出合法最终 JSON。"""


def _finalize(content: str | None, n_segs: int) -> dict:
    try:
        out = json.loads(content or "")
    except json.JSONDecodeError as exc:
        raise LlmAgentError(f"最终输出不是合法 JSON: {exc}") from exc
    if not isinstance(out, dict):
        raise LlmAgentError(f"最终输出不是 JSON 对象: {type(out).__name__}")
    return normalize_split(out, n_segs)


def run_agent(settings: dict, *, text: str, seg_durs: list[float],
              dur: float, seg_start: float, seg_end: float,
              item_name: str, item_dur: float,
              timeline: list[dict], orig_subs: list[dict],
              asr_fn=None, hardsub_fn=None, chat_fn=None,
              max_rounds: int | None = None, log=None) -> dict:
    """跑一轮 agent 检测；返回与 llm_split 同构的结果。

    ``timeline``：素材全部项目片段 [{start,end,text,char}]；
    ``orig_subs``：原始识别字幕 [{start,end,text}]（可为空）；
    ``asr_fn(t0,t1)``：重识别工具（None 表示本环境未启用）；
    ``hardsub_fn(t0,t1)``：视频硬字幕 OCR 工具（None 表示素材无视频）；
    ``log(str)``：可选，逐条汇报工具调用（可观测性）。
    """
    chat_call = chat_fn or chat
    if max_rounds is None:
        max_rounds = MAX_ROUNDS
    say = log or (lambda s: None)
    seg_desc = "、".join(f"段{i}={d:.1f}s" for i, d in enumerate(seg_durs))
    user = (
        f"目标片段：素材「{item_name}」{seg_start:.1f}-{seg_end:.1f}s"
        f"（素材总长 {item_dur:.1f}s），片段时长 {dur:.1f}s。\n"
        f"内部停顿切成 {len(seg_durs)} 小段：{seg_desc}\n"
        f"项目里的当前文本：{text}\n"
        "请先取证（时间线/原始字幕/必要时重识别）再输出最终 JSON。")
    messages = [{"role": "system", "content": SYSTEM_PROMPT_AGENT},
                {"role": "user", "content": user}]

    def _win(items: list[dict], keys: tuple):
        def impl(t0, t1):
            t0 = max(0.0, float(t0))
            t1 = min(float(item_dur), float(t1))
            if t1 <= t0:
                return {"error": "范围无效"}
            if t1 - t0 > TOOL_RANGE_MAX_S:
                return {"error": f"范围跨度超 {TOOL_RANGE_MAX_S:.0f}s，请缩小"}
            return [{k: it[k] for k in keys} for it in items
                    if float(it["end"]) > t0 and float(it["start"]) < t1][:120]
        return impl

    impls = {
        "get_timeline": _win(timeline, ("start", "end", "text", "char")),
        "get_original_subs": _win(orig_subs, ("start", "end", "text")),
        "read_hardsub": hardsub_fn or (lambda t0, t1:
                                       {"error": "该素材没有本地视频，无法读取硬字幕"}),
        "asr_window": asr_fn or (lambda t0, t1:
                                 {"error": "本环境未启用重识别，请改用其他证据"}),
    }

    force_note = ""
    for _ in range(max_rounds):
        msg = chat_call(settings, messages, tools=TOOLS)
        calls = msg.get("tool_calls") or []
        if not calls:
            try:
                return _finalize(msg.get("content"), len(seg_durs))
            except LlmAgentError:
                # 工具轮次没有 response_format 约束，模型收尾可能夹带说明文字；
                # 补一轮禁用工具 + json_object 强制输出，再失败才真报错
                force_note = "请立即输出规则 6 的最终 JSON（纯 JSON，不要其他文本）。"
                break
        messages.append(msg)
        for tc in calls:
            fn_obj = tc.get("function") or {}
            fn = fn_obj.get("name", "")
            try:
                args = json.loads(fn_obj.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            try:
                result = impls[fn](args.get("t0"), args.get("t1"))
            except KeyError:
                result = {"error": f"未知工具 {fn}"}
            except Exception as exc:  # noqa: BLE001
                result = {"error": f"{type(exc).__name__}: {exc}"}
            n = f"{len(result)} 条" if isinstance(result, list) \
                else ("错误：" + result.get("error", "")) if isinstance(result, dict) \
                else "ok"
            say(f"  取证 {fn}({args.get('t0')},{args.get('t1')}) → {n}")
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                             "content": json.dumps(result, ensure_ascii=False)})
    messages.append({"role": "user",
                     "content": force_note or "工具额度已用完，请立即输出最终 JSON（纯 JSON）。"})
    msg = chat_call(settings, messages, tools=None)
    return _finalize(msg.get("content"), len(seg_durs))
