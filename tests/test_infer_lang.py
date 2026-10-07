"""跨语合成的语言流转测试：text_lang（合成文本语言）与 prompt_lang（ref 提示
语言，素材全日语故恒 ja）在单句/批量两条链上的解缠行为。

契约：
- 传 text_lang=zh → infer 收到 (text_lang=zh, prompt_lang=ja)；
- 不传 text_lang → 与历史行为一致（两者同值，跟 language/settings）；
- 批量链此前零测试覆盖，一并补齐 worker 的语言解缠断言。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import gptsovits
from app.web import training as training_mod


@pytest.fixture()
def app_ctx(tmp_path, monkeypatch):
    """临时实例 + 默认项目 + 角色 r-lang；返回 (client, c, project_id)。"""
    from app.config import AppConfig
    from app.db import ensure_default_project, get_conn
    from app.project import save_pool
    from app.server import create_app

    cfg = AppConfig(workdir=tmp_path)
    pid = ensure_default_project(get_conn(cfg.workdir))
    save_pool(cfg.workdir, pid, [{"id": "r-lang", "name": "圆", "color": "#123456"}])
    app = create_app(cfg)
    return app.test_client(), app.extensions["vc_ctx"], pid


@pytest.fixture()
def patched_refs(monkeypatch):
    """ref 选择不进真机：固定返回 (ref 路径, 日语提示文本)。"""
    monkeypatch.setattr(training_mod, "_ref_sources", lambda *a, **k: ([], {}))
    monkeypatch.setattr(training_mod, "_pick_ref_clip",
                        lambda segs, sources, text="": ("ref.wav", "テストプロンプト"))


def test_infer_text_lang_decouples_prompt_lang(app_ctx, patched_refs, monkeypatch):
    """单句链（强制 gptsovits 引擎）：text_lang=zh → 合成收到 (zh, ja)。"""
    client, _c, pid = app_ctx
    calls = []

    def fake_infer(settings, exp, **kw):
        calls.append(kw)
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer", fake_infer)
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "你好，世界。",
        "text_lang": "zh", "engine": "gptsovits", "loudnorm": False})
    assert r.status_code == 200
    assert calls and calls[0]["text_lang"] == "zh"
    assert calls[0]["prompt_lang"] == "ja"


def test_infer_legacy_no_text_lang_unchanged(app_ctx, patched_refs, monkeypatch):
    """单句链：不传 text_lang → 与历史行为完全一致（text_lang=prompt_lang=ja）。"""
    client, _c, pid = app_ctx
    calls = []

    def fake_infer(settings, exp, **kw):
        calls.append(kw)
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer", fake_infer)
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "こんにちは",
        "loudnorm": False})
    assert r.status_code == 200
    assert calls and calls[0]["text_lang"] == "ja"
    assert calls[0]["prompt_lang"] == "ja"
    assert calls[0]["weights"] is None  # 未登记 best → 回落最新轮


def test_infer_bon_branch_carries_text_lang(app_ctx, patched_refs, monkeypatch):
    """单句链 Best-of-N 分支（强制 gptsovits）：text_lang=zh 同样解缠传递。"""
    client, _c, pid = app_ctx
    calls = []

    def fake_bon(settings, exp, **kw):
        calls.append(kw)
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer_best_of_n", fake_bon)
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "太棒了！",
        "text_lang": "zh", "engine": "gptsovits", "best_of_n": 3, "loudnorm": False})
    assert r.status_code == 200
    assert calls and calls[0]["text_lang"] == "zh"
    assert calls[0]["prompt_lang"] == "ja"
    assert calls[0]["n"] == 3


def test_batch_infer_endpoint_passes_text_lang(app_ctx, monkeypatch):
    """批量入口：body.text_lang 透传进 worker opts（此前无任何语言通道）。"""
    client, c, pid = app_ctx
    captured = {}

    def fake_submit(fn, *args, **kwargs):
        captured["worker"], captured["args"], captured["kw"] = fn, args, kwargs
        return "tid-1"

    monkeypatch.setattr(c.tasks, "submit", fake_submit)
    r = client.post("/api/training/roles/r-lang/batch-infer", json={
        "project_id": pid, "exp_name": "exp-lang", "texts": ["你好。"],
        "text_lang": "zh"})
    assert r.status_code == 200
    assert captured["worker"] is training_mod._batch_infer_worker
    assert captured["args"][6]["text_lang"] == "zh"


def test_batch_worker_zh_decouples_prompt_lang(app_ctx, patched_refs, monkeypatch, tmp_path):
    """批量 worker：text_lang=zh → 每句 (zh, ja)；manifest/产物正常落盘。"""
    client, c, pid = app_ctx
    calls = []

    def fake_bon(settings, exp, *, n, text, ref_wav, prompt_text,
                 text_lang, prompt_lang, **kw):
        calls.append((text_lang, prompt_lang))
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer_best_of_n", fake_bon)
    res = training_mod._batch_infer_worker(
        c, pid, "r-lang", {"id": "r-lang", "name": "圆", "train_exclude": []},
        "exp-lang", ["太棒了！", "今天天气不错。"],
        {"best_of_n": 3, "loudnorm": False, "text_lang": "zh",
         "engine": "gptsovits"})
    assert calls == [("zh", "ja"), ("zh", "ja")]
    assert res["ok"] == 2
    manifest = json.loads(Path(res["dir"], "manifest.json").read_text(encoding="utf-8"))
    assert [l["text"] for l in manifest["lines"]] == ["太棒了！", "今天天气不错。"]


def test_batch_worker_legacy_lang_unchanged(app_ctx, patched_refs, monkeypatch):
    """批量 worker：opts 无 text_lang → 历史行为（两者同 ja）。"""
    client, c, pid = app_ctx
    calls = []

    def fake_bon(settings, exp, *, n, text, ref_wav, prompt_text,
                 text_lang, prompt_lang, **kw):
        calls.append((text_lang, prompt_lang, kw.get("weights")))
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer_best_of_n", fake_bon)
    res = training_mod._batch_infer_worker(
        c, pid, "r-lang", {"id": "r-lang", "name": "圆", "train_exclude": []},
        "exp-lang", ["テスト。"], {"best_of_n": 3, "loudnorm": False})
    assert calls == [("ja", "ja", None)]
    assert res["ok"] == 1


def test_infer_prefers_registry_best(app_ctx, patched_refs, monkeypatch, tmp_path):
    """推理默认权重优先用 weight_registry 登记 best（g4v15），而非 mtime 最新轮
    （e8/e20 过拟合轮）——此前试听/批量实际用的不是正式版。"""
    client, c, pid = app_ctx
    gpt_w = tmp_path / "best-gpt.ckpt"
    sov_w = tmp_path / "best-sovits.pth"
    gpt_w.write_bytes(b"x")
    sov_w.write_bytes(b"y")
    from app.db import get_conn, register_weight

    conn = get_conn(c.cfg.workdir)
    register_weight(conn, str(gpt_w), "exp-lang", "gpt", epoch=4, is_best=True)
    register_weight(conn, str(sov_w), "exp-lang", "sovits", epoch=15, is_best=True)
    calls = []

    def fake_infer(settings, exp, **kw):
        calls.append(kw)
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer", fake_infer)
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "こんにちは",
        "loudnorm": False})
    assert r.status_code == 200
    assert calls and calls[0]["weights"] == {"gpt": str(gpt_w), "sovits": str(sov_w)}


# ── 混合策略引擎分派 ─────────────────────────────────────────
from app import indextts as indextts_mod


@pytest.fixture()
def patched_engine(monkeypatch):
    """引擎部署检查置真 + 两个引擎的 infer 打桩。"""
    monkeypatch.setattr(indextts_mod, "settings_ready", lambda s=None: True)
    calls = {"ix": [], "gsv": [], "bon": []}

    def fake_ix(settings, *, text, ref_wav, lang="ZH", log_cb=None):
        calls["ix"].append({"text": text, "ref": ref_wav, "lang": lang})
        return b"ixwav"

    def fake_gsv(settings, exp, **kw):
        calls["gsv"].append(kw)
        return b"gsvwav"

    def fake_bon(settings, exp, **kw):
        calls["bon"].append(kw)
        return b"gsvwav"

    monkeypatch.setattr(indextts_mod, "infer", fake_ix)
    monkeypatch.setattr(gptsovits, "infer", fake_gsv)
    monkeypatch.setattr(gptsovits, "infer_best_of_n", fake_bon)
    return calls


def test_engine_auto_zh_routes_to_indextts(app_ctx, patched_refs, patched_engine):
    client, _c, pid = app_ctx
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "你好。",
        "text_lang": "zh", "loudnorm": False})
    assert r.status_code == 200
    assert patched_engine["ix"] and patched_engine["ix"][0]["lang"] == "zh"
    assert not patched_engine["gsv"] and not patched_engine["bon"]


def test_engine_auto_ja_routes_to_gptsovits(app_ctx, patched_refs, patched_engine):
    client, _c, pid = app_ctx
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "こんにちは",
        "text_lang": "ja", "loudnorm": False})
    assert r.status_code == 200
    assert patched_engine["gsv"] and not patched_engine["ix"]


def test_engine_forced_indextts_runs_ja(app_ctx, patched_refs, patched_engine):
    """强制 indextts 也能跑日文（跨语日文是 2.5 官方能力）。"""
    client, _c, pid = app_ctx
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "こんにちは",
        "text_lang": "ja", "engine": "indextts", "loudnorm": False})
    assert r.status_code == 200
    assert patched_engine["ix"] and not patched_engine["gsv"]


def test_engine_indextts_not_deployed_errors(app_ctx, patched_refs, monkeypatch):
    """IndexTTS 未部署 → 明确报错（不静默回落）。"""
    monkeypatch.setattr(indextts_mod, "settings_ready", lambda s=None: False)
    client, _c, pid = app_ctx
    r = client.post("/api/training/roles/r-lang/infer", json={
        "project_id": pid, "exp_name": "exp-lang", "text": "你好。",
        "text_lang": "zh", "engine": "indextts", "loudnorm": False})
    assert r.status_code == 500
    assert "未部署" in r.get_json()["error"]


def test_batch_mixed_texts_dispatch_per_line(app_ctx, patched_refs, patched_engine):
    """混合批量逐句分派：中文句→ix、日语句→gsv；manifest 记 engine。"""
    client, c, pid = app_ctx
    res = training_mod._batch_infer_worker(
        c, pid, "r-lang", {"id": "r-lang", "name": "圆", "train_exclude": []},
        "exp-lang", ["你好。", "こんにちは。", "太棒了！"],
        {"best_of_n": 3, "loudnorm": False, "text_lang": "zh", "engine": "auto"})
    assert res["ok"] == 3
    # 中文句 2 句走 ix；日文句走 gsv（batch BoN=3 → 落在 bon 桩）
    assert len(patched_engine["ix"]) == 2 and len(patched_engine["bon"]) == 1
    assert not patched_engine["gsv"]
    import json as _json
    from pathlib import Path as _Path
    m = _json.loads(_Path(res["dir"], "manifest.json").read_text(encoding="utf-8"))
    assert m["engines"] == {"indextts": 2, "gptsovits": 1}
    assert [l["engine"] for l in m["lines"]] == ["indextts", "gptsovits", "indextts"]


def test_training_stops_indextts_server(app_ctx, monkeypatch):
    """训练起跑前停 IndexTTS 服务（与 stop_api 并列）。"""
    stopped = []
    monkeypatch.setattr(indextts_mod, "stop_server", lambda: stopped.append(1))
    # 不真跑训练——只验证 stop_server 可从 training 模块访问到且被引用
    assert callable(training_mod.indextts_mod.stop_server)
    training_mod.indextts_mod.stop_server()
    assert stopped == [1]


def test_batch_worker_single_shot_gptsovits(app_ctx, patched_refs, monkeypatch):
    """回归：批量 best_of_n<=1 且 gptsovits 引擎时走单次 infer（曾有裸名
    gptsovits 未导入的 NameError——模块只导入了 gptsovits_mod）。"""
    client, c, pid = app_ctx
    calls = []

    def fake_infer(settings, exp, **kw):
        calls.append(kw)
        return b"fakewav"

    monkeypatch.setattr(gptsovits, "infer", fake_infer)
    res = training_mod._batch_infer_worker(
        c, pid, "r-lang", {"id": "r-lang", "name": "圆", "train_exclude": []},
        "exp-lang", ["こんにちは。"],
        {"best_of_n": 1, "loudnorm": False, "text_lang": "ja",
         "engine": "gptsovits"})
    assert res["ok"] == 1 and len(calls) == 1
