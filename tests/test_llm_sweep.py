"""llm_sweep 离线单测：问题守护过滤、重复分桶广播、增量缓存续跑（不联网）。"""
from __future__ import annotations

import json

import pytest

import app.llm_sweep as m
from app.llm_sweep import clean_issues


def test_clean_issues_guards() -> None:
    raw = {"issues": [
        {"id": "a1", "type": "typo", "suggest": "正しい", "why": "ok"},
        {"id": "不存在", "type": "typo", "suggest": "x"},       # id 不在批内
        {"id": "a2", "type": "野_Type", "suggest": "x"},          # type 枚举外
        {"id": "a3", "type": "split", "suggest": ""},            # 空 suggest
        {"id": "a4", "type": "name", "suggest": "ほむら", "why": "x" * 100},
        "垃圾条目",
    ]}
    out = clean_issues(raw, {"a1", "a2", "a3", "a4"})
    assert [i["id"] for i in out] == ["a1", "a4"]
    assert len(out[1]["why"]) <= 40


def test_clean_issues_cap() -> None:
    raw = {"issues": [{"id": f"a{i}", "type": "typo", "suggest": "x"}
                      for i in range(20)]}
    assert len(clean_issues(raw, {f"a{i}" for i in range(20)})) == m.MAX_FIX_PER_BATCH


@pytest.fixture
def fake_db(tmp_path, monkeypatch):
    """给 sweep 用的最小库：素材 m1 两段重复文本 + 一段独文本。"""
    import sqlite3
    conn = sqlite3.connect(tmp_path / "voicecut.db")
    CHAR = "char_f4180f57d6"
    segs = [
        {"id": "s1", "start": 0.0, "end": 2.0, "text": "こんにちは", "characterId": CHAR},
        {"id": "s2", "start": 3.0, "end": 5.0, "text": "こんにちは", "characterId": CHAR},
        {"id": "s3", "start": 6.0, "end": 9.0, "text": "ずっとずっと歩いていた", "characterId": CHAR},
        {"id": "s4", "start": 9.0, "end": 10.0, "text": "短い", "characterId": CHAR},  # <0.5s 排除
    ]
    conn.execute("create table item_projects (item_id text, segments text)")
    conn.execute("insert into item_projects values ('m1', ?)",
                 (json.dumps(segs, ensure_ascii=False),))
    conn.commit()
    conn.close()
    return tmp_path


def test_sweep_dedup_broadcast_and_cache(fake_db, monkeypatch) -> None:
    """重复文本只审一次、结果广播两段；缓存命中后重跑不再发请求。"""
    calls = []

    def fake_chat(settings, messages):
        calls.append(messages[1]["content"])
        # 报批内第一行（id 动态取）——真实 LLM 只会报批内存在的编号
        first_id = messages[1]["content"].split(":")[0]
        return json.dumps({"issues": [{"id": first_id, "type": "typo",
                                       "suggest": "修正后。",
                                       "why": "缺标点"}]}), \
            {"prompt_cache_miss_tokens": 100, "prompt_cache_hit_tokens": 50,
             "completion_tokens": 20}

    monkeypatch.setattr(m, "chat", fake_chat)
    settings = {"llm": {"api_key": "k"}}
    st = m.sweep(fake_db, settings, batch_size=10, log=lambda s: None)
    assert len(calls) == 1          # 三种唯一文本只发一批
    assert st["issues"] == 2        # 首条文本（重复×2）广播回 s1+s2
    assert st["types"] == {"typo": 2}

    # 重跑：全部命中缓存，零请求
    calls.clear()
    st2 = m.sweep(fake_db, settings, batch_size=10, log=lambda s: None)
    assert calls == []
    assert st2["issues"] == 0       # 没有新审（不重复报）


def test_sweep_clean_batches_cached_too(fake_db, monkeypatch) -> None:
    """全干净的批也必须写缓存（否则重跑重复烧钱）。"""
    calls = []

    def fake_chat(settings, messages):
        calls.append(messages[1]["content"])
        return json.dumps({"issues": []}), {"prompt_cache_miss_tokens": 10,
                                            "prompt_cache_hit_tokens": 0,
                                            "completion_tokens": 5}

    monkeypatch.setattr(m, "chat", fake_chat)
    settings = {"llm": {"api_key": "k"}}
    m.sweep(fake_db, settings, batch_size=2, log=lambda s: None)
    assert len(calls) == 2
    calls.clear()
    m.sweep(fake_db, settings, batch_size=2, log=lambda s: None)
    assert calls == []              # 重跑零请求


def test_sweep_resumes_after_failure(fake_db, monkeypatch) -> None:
    """中途失败：已成功批次入缓存，重跑只补失败批。"""
    state = {"n": 0}

    def fake_chat(settings, messages):
        state["n"] += 1
        if state["n"] == 1:
            return json.dumps({"issues": []}), {"prompt_cache_miss_tokens": 10,
                                                "prompt_cache_hit_tokens": 0,
                                                "completion_tokens": 5}
        raise RuntimeError("网络炸了")

    monkeypatch.setattr(m, "chat", fake_chat)
    settings = {"llm": {"api_key": "k"}}
    m.sweep(fake_db, settings, batch_size=1, log=lambda s: None)
    assert state["n"] >= 2          # 第一批成功、第二批炸

    # 重跑：只剩没审过的文本
    state["n"] = 0
    monkeypatch.setattr(m, "chat", fake_chat)  # 第二次起不再炸
    st2 = m.sweep(fake_db, settings, batch_size=1, log=lambda s: None)
    assert state["n"] == 2          # 只补了失败的两批
    assert st2["batches"] == 2


def test_sweep_text_change_retriggers(fake_db, monkeypatch) -> None:
    """库中文本变了（用户改过）→ 缓存失效自动重审。"""
    import sqlite3
    calls = []

    def fake_chat(settings, messages):
        calls.append(messages[1]["content"])
        return json.dumps({"issues": []}), {}

    monkeypatch.setattr(m, "chat", fake_chat)
    settings = {"llm": {"api_key": "k"}}
    m.sweep(fake_db, settings, batch_size=10, log=lambda s: None)
    n1 = len(calls)

    # 用户改了 s3 的文本
    conn = sqlite3.connect(fake_db / "voicecut.db")
    segs = json.loads(conn.execute("select segments from item_projects").fetchone()[0])
    for s in segs:
        if s["id"] == "s3":
            s["text"] = "ずっとずっと歩いていたんだ"
    conn.execute("update item_projects set segments=?",
                 (json.dumps(segs, ensure_ascii=False),))
    conn.commit(); conn.close()

    m.sweep(fake_db, settings, batch_size=10, log=lambda s: None)
    assert len(calls) == n1 + 1     # 只多审了改过的那条
