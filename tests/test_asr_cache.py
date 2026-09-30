"""asr_cache：转写结果持久缓存的行为测试（Whisper 全部用假替身，不碰 GPU）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import asr_cache, db, transcribe
from app.tasks import TaskCancelled


# ── 假 Whisper 输出替身 ──────────────────────────────────────
class _FakeWord:
    def __init__(self, start: float, end: float, word: str) -> None:
        self.start, self.end, self.word = start, end, word


class _FakeSegWords:  # 词级流（transcribe_clips_full 消费 .words）
    def __init__(self, start: float, end: float, words: list) -> None:
        self.start, self.end, self.words = start, end, words


class _FakeSegText:  # 分段流（transcribe_timed 消费 .text）
    def __init__(self, start: float, end: float, text: str) -> None:
        self.start, self.end, self.text = start, end, text


_WORDS = [
    _FakeSegWords(0.0, 2.0, [_FakeWord(0.0, 0.5, " a"), _FakeWord(1.0, 1.5, " b")]),
    _FakeSegWords(4.0, 6.0, [_FakeWord(4.1, 4.4, " c")]),
]
_SEGS = [_FakeSegText(0.0, 2.0, " あいう。"), _FakeSegText(4.0, 6.0, "　")]  # 第二段仅空白


def _patch_words(monkeypatch, calls: list) -> None:
    def _call(model, task, wav_path, *, language, word_timestamps, batched_ok):
        assert word_timestamps is True and batched_ok is True
        calls.append(1)
        return iter(_WORDS), SimpleNamespace(duration=6.0)
    monkeypatch.setattr(transcribe, "_whisper_call", _call)
    monkeypatch.setattr(transcribe, "_init_runtime", lambda: None)


def _patch_segs(monkeypatch, calls: list) -> None:
    def _call(model, task, wav_path, *, language, word_timestamps, batched_ok):
        assert word_timestamps is False and batched_ok is False
        calls.append(1)
        return iter(_SEGS), SimpleNamespace(duration=6.0)
    monkeypatch.setattr(transcribe, "_whisper_call", _call)
    monkeypatch.setattr(transcribe, "_init_runtime", lambda: None)


def _wav(tmp_path: Path) -> Path:
    wav = tmp_path / "x.wav"
    wav.write_bytes(b"x")  # 替身路径：sig 只 stat，不解码
    return wav


# ── AsrCache 存取本体 ────────────────────────────────────────
def test_store_load_roundtrip(tmp_path) -> None:
    wav = _wav(tmp_path)
    c = asr_cache.AsrCache(tmp_path)
    assert c.load("it1", wav, "medium", "ja", "transcribe", "words") is None
    c.store("it1", wav, "medium", "ja", "transcribe", "words",
            [(0.0, 0.5, " a"), (1.0, 1.5, " b")])
    assert c.load("it1", wav, "medium", "ja", "transcribe", "words") \
        == [(0.0, 0.5, " a"), (1.0, 1.5, " b")]
    # 键任一分量不同 → 不命中
    assert c.load("it1", wav, "small", "ja", "transcribe", "words") is None
    assert c.load("it1", wav, "medium", "zh", "transcribe", "words") is None
    assert c.load("it1", wav, "medium", "ja", "translate", "words") is None
    assert c.load("it1", wav, "medium", "ja", "transcribe", "segs") is None
    assert c.load("it2", wav, "medium", "ja", "transcribe", "words") is None


def test_sig_mismatch_invalidates_and_overwrites(tmp_path) -> None:
    wav = _wav(tmp_path)
    c = asr_cache.AsrCache(tmp_path)
    c.store("it1", wav, "medium", "ja", "transcribe", "words", [(0.0, 0.5, " a")])
    os.utime(wav, ns=(1_000_000_000, 1_000_000_000))  # 指纹变化 → 旧行失效
    assert c.load("it1", wav, "medium", "ja", "transcribe", "words") is None
    c.store("it1", wav, "medium", "ja", "transcribe", "words", [(2.0, 3.0, " b")])
    assert c.load("it1", wav, "medium", "ja", "transcribe", "words") == [(2.0, 3.0, " b")]
    with db.lock():
        n = c.conn.execute("SELECT COUNT(*) AS n FROM asr_cache").fetchone()["n"]
    assert n == 1  # 同键覆盖，不残留


def test_store_without_stat_skipped(tmp_path) -> None:
    c = asr_cache.AsrCache(tmp_path)
    c.store("it1", tmp_path / "nope.wav", "medium", "ja", "transcribe", "words",
            [(0.0, 0.5, " a")])  # 文件不存在 → 静默跳过
    with db.lock():
        n = c.conn.execute("SELECT COUNT(*) AS n FROM asr_cache").fetchone()["n"]
    assert n == 0


# ── transcribe_clips_full 集成 ───────────────────────────────
def test_clips_full_hit_skips_whisper_and_remaps(monkeypatch, tmp_path) -> None:
    calls: list = []
    _patch_words(monkeypatch, calls)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    clips = [(0.0, 1.2), (1.2, 2.0)]  # 词中点 a=0.25, b=1.25

    r1 = transcribe.transcribe_clips_full(
        wav, clips, cache=cache, item_id="it1")
    assert r1 == ["a", "b"] and len(calls) == 1

    r2 = transcribe.transcribe_clips_full(
        wav, clips, cache=cache, item_id="it1")
    assert r2 == r1 and len(calls) == 1  # 同切分：命中，不跑 Whisper

    r3 = transcribe.transcribe_clips_full(
        wav, [(0.0, 2.0), (3.0, 5.0), (8.0, 9.0)], cache=cache, item_id="it1")
    # 同 clip 内词间空格保留（" a"+" b" → "a b"）——与直播跑产物一致
    assert r3 == ["a b", "c", ""] and len(calls) == 1  # 换切分：仍然命中，重映射


def test_clips_full_empty_words_still_cached(monkeypatch, tmp_path) -> None:
    calls: list = []
    monkeypatch.setattr(transcribe, "_whisper_call",
                        lambda *a, **k: (calls.append(1) or
                                         (iter([_FakeSegWords(0.0, 2.0, [])]),
                                          SimpleNamespace(duration=2.0))))
    monkeypatch.setattr(transcribe, "_init_runtime", lambda: None)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    assert transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it") == [""]
    assert transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it") == [""]
    assert len(calls) == 1  # 静音素材的空结果也是合法缓存，不重复过 GPU


def test_clips_full_fp_change_reruns(monkeypatch, tmp_path) -> None:
    calls: list = []
    _patch_words(monkeypatch, calls)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it")
    os.utime(wav, ns=(1_000_000_000, 1_000_000_000))
    transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it")
    assert len(calls) == 2  # 素材重新生成 → 强制重转写
    transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it")
    assert len(calls) == 2  # 新结果已入库


def test_clips_full_cancelled_not_stored(monkeypatch, tmp_path) -> None:
    calls: list = []
    _patch_words(monkeypatch, calls)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    with pytest.raises(TaskCancelled):
        transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it",
                                         cancelled_cb=lambda: True)
    assert cache.load("it", wav, "medium", "ja", "transcribe", "words") is None
    # 收齐后的取消：仍抛 TaskCancelled，但词流已入库 → 恢复后的重跑直接命中
    checks = {"n": 0}

    def cancel_after_done() -> bool:
        checks["n"] += 1
        return checks["n"] > 2  # 每段检查一次（_WORDS 共 2 段）→ 第 3 次（收齐后）取消

    with pytest.raises(TaskCancelled):
        transcribe.transcribe_clips_full(wav, [(0, 2)], cache=cache, item_id="it",
                                         cancelled_cb=cancel_after_done)
    assert cache.load("it", wav, "medium", "ja", "transcribe", "words") is not None


# ── transcribe_timed 集成 ────────────────────────────────────
def test_timed_roundtrip_raw_payload(monkeypatch, tmp_path) -> None:
    calls: list = []
    _patch_segs(monkeypatch, calls)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    s1 = transcribe.transcribe_timed(wav, cache=cache, item_id="it")
    assert s1 == [{"start": 0.0, "end": 2.0, "text": "あいう。"}]  # 空白段被过滤
    assert len(calls) == 1
    s2 = transcribe.transcribe_timed(wav, cache=cache, item_id="it")
    assert s2 == s1 and len(calls) == 1  # 命中，产物一致
    with db.lock():
        row = cache.conn.execute("SELECT payload FROM asr_cache").fetchone()
    assert json.loads(row["payload"])[0][2] == " あいう。"  # 入库的是未规范化原文


def test_timed_progress_cb_on_hit(monkeypatch, tmp_path) -> None:
    calls: list = []
    _patch_segs(monkeypatch, calls)
    wav = _wav(tmp_path)
    cache = asr_cache.AsrCache(tmp_path)
    transcribe.transcribe_timed(wav, cache=cache, item_id="it")
    seen: list = []
    transcribe.transcribe_timed(wav, cache=cache, item_id="it",
                                progress_cb=seen.append)
    assert seen == [1.0]


# ── 与 DB 生命周期的联动 ─────────────────────────────────────
def test_delete_item_cascades(tmp_path) -> None:
    wav = _wav(tmp_path)
    c = asr_cache.AsrCache(tmp_path)
    c.store("it1", wav, "medium", "ja", "transcribe", "words", [(0.0, 0.5, " a")])
    db.delete_item_row(db.get_conn(tmp_path), "it1")
    assert c.load("it1", wav, "medium", "ja", "transcribe", "words") is None


def test_old_db_recreates_table(tmp_path) -> None:
    wav = _wav(tmp_path)
    c = asr_cache.AsrCache(tmp_path)
    c.store("it1", wav, "medium", "ja", "transcribe", "words", [(0.0, 0.5, " a")])
    with db.lock():
        c.conn.execute("DROP TABLE asr_cache")
        c.conn.commit()
    db.reset_conns()  # 模拟旧库重启：新连接的 _init_db 会补建缺表
    c2 = asr_cache.AsrCache(tmp_path)
    assert c2.load("it1", wav, "medium", "ja", "transcribe", "words") is None
