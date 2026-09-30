"""llm_agent 离线单测：假 LLM / 假 ASR 驱动工具循环、预算与守护（不联网）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.llm_agent as m
from app.llm_agent import LlmAgentError, make_asr_fn, run_agent


def _settings() -> dict:
    return {"llm": {"api_key": "k", "model": "m", "base_url": "http://x"}}


def _msg(content=None, tool_calls=None) -> dict:
    d = {"role": "assistant", "content": content}
    if tool_calls:
        d["tool_calls"] = tool_calls
    return d


def _call(cid: str, name: str, t0: float, t1: float) -> dict:
    return {"id": cid, "type": "function",
            "function": {"name": name,
                         "arguments": json.dumps({"t0": t0, "t1": t1})}}


# 时间线：0-4 他人台词前的まどか句（在 5s 窗外）、10-18 目标、18-22 他人接话
TL = [
    {"start": 0.0, "end": 4.0, "text": "前のセリフ。", "char": "まどか"},
    {"start": 10.0, "end": 18.0, "text": "今日まで魔女と戦ってきた。", "char": "まどか"},
    {"start": 18.0, "end": 22.0, "text": "あと続くセリフ。", "char": "他人"},
]
# 原始识别字幕：含「用户已从项目删掉」的 18.4-22.2 段文字
SUBS = [
    {"start": 9.8, "end": 18.4, "text": "今日まで魔女と戦ってきたみんなを。"},
    {"start": 18.4, "end": 22.2, "text": "ユーザーが削除したセリフ。"},
]

_FINAL = json.dumps({"lines": [{"text": "第一句。", "seg": 0},
                               {"text": "第二句。", "seg": 1}],
                     "corrections": [], "name_errors": [],
                     "needs_recut": False})


def test_agent_tool_roundtrip_and_final() -> None:
    """工具调用回填 → 拿到「被删片段」文字 → 最终 JSON 与单发模式同构。"""
    rounds = [
        _msg(tool_calls=[_call("c1", "get_timeline", 5.0, 25.0)]),
        _msg(tool_calls=[_call("c2", "get_original_subs", 5.0, 25.0)]),
        _msg(_FINAL),
    ]
    state = {"n": 0}
    last_user = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        last_user[i] = messages[-1]
        assert tools is not None  # 三轮都在工具模式（final 由 tool_calls 缺席触发）
        return rounds[i]

    out = run_agent(_settings(), text="粘连文本", seg_durs=[4.0, 2.0],
                    dur=6.0, seg_start=10.0, seg_end=16.0, item_name="素材",
                    item_dur=100.0, timeline=TL, orig_subs=SUBS,
                    asr_fn=lambda t0, t1: [], chat_fn=chat_fn)
    assert state["n"] == 3
    assert out["lines"] == [{"text": "第一句。", "seg": 0},
                            {"text": "第二句。", "seg": 1}]
    # 时间线窗口过滤：0-4 的段在 [5,25] 外，不应出现；18-22 的他人段应在
    tl_result = last_user[1]["content"]
    assert "前のセリフ" not in tl_result and "あと続くセリフ" in tl_result
    # 原始字幕回填：用户删掉的片段文字能到 LLM 手里
    subs_result = last_user[2]["content"]
    assert "ユーザーが削除したセリフ" in subs_result


def test_agent_asr_evidence_reaches_model() -> None:
    """asr_window 的识别结果必须以 role=tool 回填给模型。"""
    rounds = [
        _msg(tool_calls=[_call("c1", "asr_window", 130.0, 136.0)]),
        _msg(_FINAL),
    ]
    state = {"n": 0}
    tool_payload = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 1:
            tool_payload["content"] = messages[-1]["content"]
        return rounds[i]

    def asr_fn(t0, t1):
        return [{"start": t0, "end": t1, "text": "最後まで笑顔でいてほしい。"}]

    run_agent(_settings(), text="x", seg_durs=[6.0], dur=6.0, seg_start=130.0,
              seg_end=136.0, item_name="素材", item_dur=200.0, timeline=TL,
              orig_subs=SUBS, asr_fn=asr_fn, chat_fn=chat_fn)
    assert "最後まで笑顔でいてほしい" in tool_payload["content"]


def test_agent_no_asr_tool_reports_disabled() -> None:
    """asr_fn=None 时工具返回明确错误，模型改用其他证据收尾。"""
    rounds = [
        _msg(tool_calls=[_call("c1", "asr_window", 10.0, 14.0)]),
        _msg(_FINAL),
    ]
    state = {"n": 0}
    tool_payload = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 1:
            tool_payload["content"] = messages[-1]["content"]
        return rounds[i]

    run_agent(_settings(), text="x", seg_durs=[4.0], dur=4.0, seg_start=10.0,
              seg_end=14.0, item_name="素材", item_dur=50.0, timeline=TL,
              orig_subs=SUBS, asr_fn=None, chat_fn=chat_fn)
    assert "未启用" in tool_payload["content"]


def test_agent_unknown_tool_keeps_going() -> None:
    rounds = [
        _msg(tool_calls=[_call("c1", "get_weather", 0.0, 1.0)]),
        _msg(_FINAL),
    ]
    state = {"n": 0}
    tool_payload = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 1:
            tool_payload["content"] = messages[-1]["content"]
        return rounds[i]

    run_agent(_settings(), text="x", seg_durs=[2.0], dur=2.0, seg_start=0,
              seg_end=2, item_name="素材", item_dur=50.0, timeline=TL,
              orig_subs=SUBS, asr_fn=lambda t0, t1: [], chat_fn=chat_fn)
    assert "未知工具" in tool_payload["content"]


def test_agent_forced_finish_after_max_rounds(monkeypatch) -> None:
    """超轮数：禁用工具强制收敛，最终 JSON 仍走同一守护。"""
    monkeypatch.setattr(m, "MAX_ROUNDS", 2)
    state = {"n": 0}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i < 2:
            assert tools is not None
            return _msg(tool_calls=[_call("c", "get_timeline", 0.0, 10.0)])
        assert tools is None  # 收尾轮必须已禁用工具
        return _msg(json.dumps({"lines": [{"text": "一句。", "seg": 0}],
                                "corrections": [], "name_errors": [],
                                "needs_recut": True}))

    out = run_agent(_settings(), text="x", seg_durs=[2.0], dur=2.0,
                    seg_start=0, seg_end=2, item_name="素材", item_dur=50.0,
                    timeline=TL, orig_subs=SUBS, asr_fn=lambda t0, t1: [],
                    chat_fn=chat_fn)
    assert out["needs_recut"] is True
    assert state["n"] == 3


def test_agent_natural_finish_non_json_gets_forced_retry() -> None:
    """工具轮次里模型回了非 JSON（无 response_format 约束）→ 强制补一轮 JSON。"""
    rounds = [
        _msg(tool_calls=[_call("c1", "get_timeline", 0.0, 10.0)]),
        _msg("好的，根据取证结果，这段应该拆成两句。"),   # 非 JSON 收尾
    ]
    state = {"n": 0}
    forced = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 2:
            forced["tools"] = tools
            forced["last"] = messages[-1]["content"]
        if i < len(rounds):
            return rounds[i]
        return _msg(_FINAL)

    out = run_agent(_settings(), text="x", seg_durs=[2.0, 2.0], dur=4.0,
                    seg_start=0, seg_end=4, item_name="素材", item_dur=50.0,
                    timeline=TL, orig_subs=SUBS, asr_fn=lambda t0, t1: [],
                    chat_fn=chat_fn)
    assert out["lines"][0]["seg"] == 0
    assert forced["tools"] is None        # 补收轮必须禁用工具（走 json_object）
    assert "纯 JSON" in forced["last"]


def test_hardsub_tool_roundtrip_and_disabled(tmp_path) -> None:
    """read_hardsub：OCR 结果回填给模型；无视频时报错信息明确。"""
    rounds = [
        _msg(tool_calls=[_call("c1", "read_hardsub", 100.0, 104.0)]),
        _msg(_FINAL),
    ]
    state = {"n": 0}
    tool_payload = {}

    def chat_fn(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 1:
            tool_payload["content"] = messages[-1]["content"]
        return rounds[i]

    def ocr_impl(video, t0, t1, tmp_dir, prefix="hs"):
        return [{"t0": t0, "t1": 102.0, "lines": ["すべての宇宙のすべての魔女"]},
                {"t0": 102.0, "t1": t1, "lines": ["由我亲手"]},
                {"t0": 102.0, "t1": t1, "lines": []}]

    hs = m.make_hardsub_fn("fake.mp4", 200.0, tmp_dir=tmp_path,
                           ocr_impl=ocr_impl)
    run_agent(_settings(), text="x", seg_durs=[4.0], dur=4.0, seg_start=100.0,
              seg_end=104.0, item_name="素材", item_dur=200.0, timeline=TL,
              orig_subs=SUBS, asr_fn=lambda t0, t1: [], hardsub_fn=hs,
              chat_fn=chat_fn)
    assert "由我亲手" in tool_payload["content"]
    assert "すべての宇宙" in tool_payload["content"]

    # 无视频：工具报「没有本地视频」而不是崩
    rounds2 = [
        _msg(tool_calls=[_call("c1", "read_hardsub", 100.0, 104.0)]),
        _msg(_FINAL),
    ]
    state["n"] = 0
    tool_payload.clear()

    def chat_fn2(settings, messages, tools=None):
        i = state["n"]
        state["n"] += 1
        if i == 1:
            tool_payload["content"] = messages[-1]["content"]
        return rounds2[i]

    run_agent(_settings(), text="x", seg_durs=[4.0], dur=4.0, seg_start=100.0,
              seg_end=104.0, item_name="素材", item_dur=200.0, timeline=TL,
              orig_subs=SUBS, asr_fn=lambda t0, t1: [], hardsub_fn=None,
              chat_fn=chat_fn2)
    assert "没有本地视频" in tool_payload["content"]


def test_hardsub_budget_and_range(sample_wav, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(m, "HARDSUB_MAX_CALLS", 1)
    calls = []

    def ocr_impl(video, t0, t1, tmp_dir, prefix="hs"):
        calls.append((t0, t1))
        return []

    hs = m.make_hardsub_fn("fake.mp4", 3.0, tmp_dir=tmp_path, ocr_impl=ocr_impl)
    assert hs(0.0, 2.0) == []
    err = hs(2.0, 2.9)
    assert isinstance(err, dict) and "预算" in err["error"]
    assert len(calls) == 1
    # 越界窗口被夹到素材时长内
    monkeypatch.setattr(m, "HARDSUB_MAX_CALLS", 4)
    calls.clear()
    hs2 = m.make_hardsub_fn("fake.mp4", 3.0, tmp_dir=tmp_path, ocr_impl=ocr_impl)
    hs2(2.0, 99.0)
    assert calls == [(2.0, 3.0)]


def test_finalize_guards() -> None:
    with pytest.raises(LlmAgentError):
        m._finalize("不是 JSON", 2)
    with pytest.raises(LlmAgentError):
        m._finalize(json.dumps([1, 2]), 2)
    out = m._finalize(json.dumps(
        {"lines": [{"text": "越界", "seg": 9}, {"text": "ok", "seg": 1}],
         "corrections": [{"from": "x", "to": "x"}],
         "name_errors": [], "needs_recut": False}), 2)
    assert out["lines"] == [{"text": "ok", "seg": 1}]
    assert out["corrections"] == []


def test_asr_window_slice_and_offset(sample_wav, tmp_path, monkeypatch) -> None:
    """窗口切片时长正确、结果换算成绝对时间、切片用完即删。"""
    seen_paths: list[str] = []

    def fake_impl(path, model):
        seen_paths.append(str(path))
        assert Path(path).exists()
        return [{"start": 0.2, "end": 1.0, "text": "テスト"}]

    asr = make_asr_fn(sample_wav, item_dur=3.0, model="medium",
                      tmp_dir=tmp_path, asr_impl=fake_impl)
    res = asr(0.5, 2.5)
    assert res == [{"start": 0.7, "end": 1.5, "text": "テスト"}]
    assert not Path(seen_paths[0]).exists()   # 切片文件已清理


def test_asr_budget_exhaustion(sample_wav, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(m, "ASR_MAX_CALLS", 2)
    calls = []

    def fake_impl(path, model):
        calls.append(1)
        return [{"start": 0.0, "end": 0.5, "text": "x"}]

    asr = make_asr_fn(sample_wav, item_dur=3.0, model="medium",
                      tmp_dir=tmp_path, asr_impl=fake_impl)
    assert isinstance(asr(0.0, 1.0), list)
    assert isinstance(asr(1.0, 2.0), list)
    err = asr(2.0, 2.8)
    assert isinstance(err, dict) and "预算" in err["error"]
    assert len(calls) == 2


def test_asr_window_limits(sample_wav, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(m, "ASR_MAX_WINDOW_S", 1.0)
    asr = make_asr_fn(sample_wav, item_dur=3.0, model="medium",
                      tmp_dir=tmp_path, asr_impl=lambda p, m: [])
    err = asr(0.0, 2.0)
    assert isinstance(err, dict) and "上限" in err["error"]
    # 越界窗口被夹到素材时长内
    ok = asr(2.0, 99.0)
    assert isinstance(ok, list)
