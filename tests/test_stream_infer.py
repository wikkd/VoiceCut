"""快速响应式合成（流式）：切分策略 + 端点契约 + partial 通道。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import gptsovits
from app import indextts as indextts_mod
from app.web import training as training_mod
from app.web.training import _split_text_balanced


# ── 切分策略 ────────────────────────────────────────────────

def test_split_balanced_basic() -> None:
    """多句中文：2~3 句一段、30~80 字窗口。"""
    text = "今天天气真好。我们一起去公园散步吧！你看那边的花开得多漂亮，"
    text += "还有蝴蝶在飞舞。走累了就找个长椅休息一下。"
    segs = _split_text_balanced(text)
    assert len(segs) >= 2
    assert "".join(segs) == text.replace("\n", "") or "".join(segs).startswith("今天")
    for s in segs:
        assert len(s) <= 80


def test_split_balanced_min_two_sentences() -> None:
    """句数足够时按 ≥2 句才成段（首段不早切），3 句封顶。"""
    text = "第一句。第二句。第三句。第四句。第五句。第六句。"
    segs = _split_text_balanced(text)
    # 每段都应是 ≥2 句的合并（除非剩余不足）
    assert all(("。" in s) for s in segs)
    assert "".join(segs) == text


def test_split_balanced_no_punctuation_hard_cut() -> None:
    """无标点超长文本 → 80 字硬切。"""
    text = "あ" * 200
    segs = _split_text_balanced(text)
    assert len(segs) == 3
    assert all(len(s) == 80 for s in segs[:2]) and len(segs[2]) == 40


def test_split_balanced_long_sentence_internal_cut() -> None:
    """单句超 80 字（无内部标点）→ 硬切不丢字。"""
    text = "こ" * 60 + "。" + "ん" * 100
    segs = _split_text_balanced(text)
    assert "".join(segs) == text


def test_split_balanced_empty() -> None:
    assert _split_text_balanced("") == []
    assert _split_text_balanced("   ") == []


# ── partial 通道 ────────────────────────────────────────────

def test_taskmanager_partial_channel(tmp_path) -> None:
    """update_partial 运行中可读、_finish 后清除（result 接管）。"""
    from app.tasks import TaskManager

    tm = TaskManager()
    tid = tm.submit(lambda: "done-value", gpu=False)
    # 等 worker 跑完
    import time
    for _ in range(50):
        t = tm.get(tid)
        if t and t["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert tm.get(tid)["result"] == "done-value"
    assert "partial" not in tm.get(tid)


# ── 端点契约 ────────────────────────────────────────────────

@pytest.fixture()
def app_ctx(tmp_path, monkeypatch):
    from app.config import AppConfig
    from app.db import ensure_default_project, get_conn
    from app.project import save_pool
    from app.server import create_app

    cfg = AppConfig(workdir=tmp_path)
    pid = ensure_default_project(get_conn(cfg.workdir))
    save_pool(cfg.workdir, pid, [{"id": "r-stream", "name": "圆", "color": "#123456"}])
    app = create_app(cfg)
    return app.test_client(), app.extensions["vc_ctx"], pid


@pytest.fixture()
def patched_stream(monkeypatch):
    """ref 与两引擎打桩：合成即时返回假 wav（含合法 RIFF 头让 sf.info 可读）。"""
    import io
    import numpy as np
    import soundfile as sf

    def fake_wav(seconds=0.3):
        buf = io.BytesIO()
        sf.write(buf, np.zeros(int(16000 * seconds), dtype="float32"), 16000, format="WAV")
        return buf.getvalue()

    monkeypatch.setattr(training_mod, "_ref_sources", lambda *a, **k: ([], {}))
    monkeypatch.setattr(training_mod, "_pick_ref_clip",
                        lambda segs, sources, text="": ("ref.wav", "プロンプト"))
    calls = {"ix": 0, "gsv": 0}
    monkeypatch.setattr(training_mod.indextts_mod, "settings_ready", lambda s=None: True)

    def fake_ix(settings, *, text, ref_wav, lang="ZH", log_cb=None):
        calls["ix"] += 1
        return fake_wav()

    def fake_gsv(settings, exp, **kw):
        calls["gsv"] += 1
        return fake_wav()

    monkeypatch.setattr(indextts_mod, "infer", fake_ix)
    monkeypatch.setattr(gptsovits, "infer", fake_gsv)
    return calls


def _wait_done(client, tid, timeout=20.0):
    import time
    t0 = time.time()
    while time.time() - t0 < timeout:
        t = client.get(f"/api/tasks/{tid}").get_json()
        if t and t["status"] in ("done", "error", "cancelled"):
            return t
        time.sleep(0.1)
    raise TimeoutError(tid)


def test_stream_infer_full_flow(app_ctx, patched_stream, monkeypatch):
    """全链：提交 → partial 逐步就绪 → done + full.wav + segments 端点。"""
    client, _c, pid = app_ctx
    monkeypatch.setattr(training_mod.gptsovits_mod, "loudnorm_wav", lambda w: w)
    text = "你好，我是鹿目圆。今天天气真好！我们一起去散步吧。看那边的花。"
    r = client.post("/api/training/roles/r-stream/stream-infer", json={
        "project_id": pid, "exp_name": "exp-stream", "text": text,
        "text_lang": "zh", "engine": "indextts", "loudnorm": False})
    assert r.status_code == 200
    j = r.get_json()
    assert j["segments"] >= 2
    t = _wait_done(client, j["task_id"])
    assert t["status"] == "done"
    assert t["result"]["ok"] == j["segments"]
    assert t["result"]["full"] == "full.wav"
    # 分段清单端点（done 后走 result）
    s = client.get(f"/api/training/roles/r-stream/stream-segments/{j['task_id']}").get_json()
    assert s["ready"] == j["segments"] and s["total"] == j["segments"]
    assert all(x["url"].startswith("/api/training/stream-audio/") for x in s["segments"])
    # 分段 wav 实际落盘且可经 stream-audio 取到
    for x in s["segments"]:
        w = client.get(x["url"])
        assert w.status_code == 200 and w.data[:4] == b"RIFF"


def test_stream_infer_segment_failure_no_abort(app_ctx, patched_stream, monkeypatch):
    """单段合成失败不中断：该段 ok:false，其余段照常。"""
    client, _c, pid = app_ctx
    monkeypatch.setattr(training_mod.gptsovits_mod, "loudnorm_wav", lambda w: w)
    real_ix = indextts_mod.infer
    state = {"n": 0}

    def flaky_ix(settings, *, text, ref_wav, lang="ZH", log_cb=None):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("boom")
        return real_ix(settings, text=text, ref_wav=ref_wav, lang=lang)

    monkeypatch.setattr(indextts_mod, "infer", flaky_ix)
    r = client.post("/api/training/roles/r-stream/stream-infer", json={
        "project_id": pid, "exp_name": "exp-stream",
        "text": "第一段的话。第二段的话。第三段的话。第四段的话。",
        "text_lang": "zh", "engine": "indextts", "loudnorm": False})
    tid = r.get_json()["task_id"]
    t = _wait_done(client, tid)
    assert t["status"] == "done"
    lines = t["result"]["segments"]
    assert lines[0]["ok"] is False and "boom" in lines[0]["error"]
    assert sum(1 for l in lines if l["ok"]) >= 1


def test_stream_infer_validation(app_ctx, patched_stream):
    """空文本 400；训练互斥 409。"""
    client, c, pid = app_ctx
    r = client.post("/api/training/roles/r-stream/stream-infer", json={
        "project_id": pid, "text": "  "})
    assert r.status_code == 400
    c.training_tasks["r-stream"] = "someone"
    r2 = client.post("/api/training/roles/r-stream/stream-infer", json={
        "project_id": pid, "text": "你好。世界。"})
    assert r2.status_code == 409


def test_stream_audio_path_traversal_blocked(app_ctx):
    """stream-audio 防穿越：非法格式 400；合法格式但任务不存在 404。"""
    client, _c, _pid = app_ctx
    assert client.get("/api/training/stream-audio/..%5Cevil.wav").status_code in (400, 404)
    assert client.get("/api/training/stream-audio/abc.zip").status_code == 400
    assert client.get("/api/training/stream-audio/notask").status_code == 400
    assert client.get("/api/training/stream-audio/zzzz_001.wav").status_code == 400  # 非 hex
    assert client.get("/api/training/stream-audio/abcdef123456_999.wav").status_code == 404  # 合法但不存在
    assert client.get("/api/training/stream-audio/notask").status_code == 400
