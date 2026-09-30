"""训练前质检链：纯规则 + 门流程集成（demucs / 降噪 / whisper 全部替身，不碰 GPU）。"""
from __future__ import annotations

import struct
import wave
from pathlib import Path

import pytest

from app import project as pr
from app import trainprep
from app.config import AppConfig
from app.db import ensure_default_project, get_conn
from app.media_store import MediaItem, MediaStore
from app.tasks import TaskCancelled, TaskManager
from app.web import training as training_bp
from app.web.context import WebContext


# ── 纯函数 ───────────────────────────────────────────────────
class _It:
    def __init__(self, iid: str, created: float, kind: str = "vocal",
                 derived_from: str = "src") -> None:
        self.id, self.created, self.kind, self.derived_from = iid, created, kind, derived_from


def test_find_latest_prefers_newest() -> None:
    items = [_It("a", 1.0), _It("b", 3.0), _It("c", 2.0, kind="denoised")]
    assert trainprep.find_latest(items, "src", "vocal").id == "b"
    assert trainprep.find_latest(items, "src", "denoised").id == "c"
    assert trainprep.find_latest(items, "other", "vocal") is None


def test_adopt_hq_text_rules() -> None:
    locked = {"text": "人工", "locked": True}
    assert trainprep.adopt_hq_text(locked, "新") is False
    assert locked["text"] == "人工"          # locked 绝不动
    assert trainprep.adopt_hq_text({"text": "旧"}, "") is False   # 识别为空不抹原文
    assert trainprep.adopt_hq_text({"text": "旧"}, "旧") is False  # 相同不写
    seg = {"text": "旧"}
    assert trainprep.adopt_hq_text(seg, " 新 ") is True and seg["text"] == "新"
    empty = {"text": ""}
    assert trainprep.adopt_hq_text(empty, "补齐") is True and empty["text"] == "补齐"


def test_quality_windows_filters_short() -> None:
    segs = [{"start": 0, "end": 0.4, "text": "短"}, {"start": 0, "end": 1.0, "text": ""},
            {"start": "x", "end": 2.0}]
    out = trainprep.quality_windows(segs)
    assert len(out) == 1 and out[0]["text"] == ""   # 含空文本（识别补齐后可导出）


def test_separate_resolve_device() -> None:
    from app.separate import resolve_device
    assert resolve_device("cuda") == "cuda" and resolve_device("cpu") == "cpu"
    assert resolve_device("auto") in ("cuda", "cpu")   # 不再把 auto 透传给 demucs CLI


class _Wav:
    def __init__(self, iid: str, created: float, kind: str = "vocal",
                 derived_from: str | None = "src", wav: str = "w.wav") -> None:
        self.id, self.created, self.kind = iid, created, kind
        self.derived_from, self.wav_path = derived_from, wav


def test_resolve_purified_rules() -> None:
    """导出换源：全链→降噪末端；链末端可得者用最深；派生项→自身；trimmed 不参与。"""
    src = _Wav("src", 0.0, kind="audio", derived_from=None, wav="src.wav")
    voc = _Wav("v1", 1.0, kind="vocal", derived_from="src", wav="v.wav")
    den = _Wav("d1", 2.0, kind="denoised", derived_from="v1", wav="d.wav")
    assert trainprep.resolve_purified([src, voc, den], "src") == "d.wav"
    assert trainprep.resolve_purified([src, voc, den], "v1") == "v.wav"  # 派生项片段在自身时间轴
    assert trainprep.resolve_purified([src, voc, den], "d1") == "d.wav"  # 派生项用自身
    assert trainprep.resolve_purified([src, voc, den], "missing") is None
    assert trainprep.resolve_purified([src], "src") is None              # 无链 → 原始
    # 只有 vocal 没有 denoised → 用 vocal（链末端可得者）
    assert trainprep.resolve_purified([src, voc], "src") == "v.wav"
    # 去静音会移时间轴，永不换源
    trim = _Wav("t1", 3.0, kind="trimmed", derived_from="src")
    assert trainprep.resolve_purified([src, trim], "src") is None


def test_majority_language() -> None:
    segs = [{"language": "JP"}, {"language": "JA-JP"}, {"language": "zh"}]
    assert trainprep.majority_language(segs) == "ja"
    assert trainprep.majority_language([{"language": "EN"}]) == "en"
    assert trainprep.majority_language([], default="zh") == "zh"
    assert trainprep.majority_language([{}]) == "ja"   # 无语言字段按 JP→ja


def test_run_proc_cancel_does_not_wait_for_output() -> None:
    """静默子进程也能被及时取消（轮询线程杀进程，不依赖下一行 stdout）。"""
    import os
    import sys
    import time

    from app import gptsovits
    t0 = time.monotonic()
    with pytest.raises(TaskCancelled):
        gptsovits._run_proc(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            cwd=os.getcwd(), env=dict(os.environ), label="测试",
            cancelled_cb=lambda: True)
    assert time.monotonic() - t0 < 15


# ── 门流程集成 ───────────────────────────────────────────────
SR = 48000


def _pcm_wav(path: Path, seconds: float = 3.0) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"".join(
            struct.pack("<h", 8000 * ((i // SR % 2) * 2 - 1))
            for i in range(int(SR * seconds))))


@pytest.fixture()
def ctx(tmp_path):
    cfg = AppConfig(workdir=tmp_path)
    c = WebContext(cfg, MediaStore(cfg.workdir),
                   TaskManager(gpu_workers=1, cpu_workers=1), None)
    pid = ensure_default_project(get_conn(cfg.workdir))
    wav = tmp_path / "a.wav"
    _pcm_wav(wav)
    c.store.add(MediaItem(id="it1", name="a", wav_path=wav, duration=3.0,
                          sample_rate=SR, project_id=pid, kind="audio"))
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 0.0, "end": 1.0, "text": "旧自动", "characterId": "r1"},
        {"id": "s2", "start": 1.0, "end": 2.0, "text": "", "characterId": "r1"},
        {"id": "s3", "start": 2.0, "end": 3.0, "text": "人工", "characterId": "r1",
         "locked": True},
        {"id": "s4", "start": 0.5, "end": 1.5, "text": "别的角色", "characterId": "r2"},
    ]})
    return cfg, c, pid


_SETTINGS = {"hq_model": "large-v3", "hq_retext": True}


def test_gate_full_flow(ctx, monkeypatch) -> None:
    cfg, c, pid = ctx
    sep_calls, den_calls, asr_calls, ext_calls = [], [], [], []

    def _fake_sep(wav, out_dir, *, device="auto", task_id=None, tasks=None):
        sep_calls.append(1)
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        v, n = out_dir / "vocals.wav", out_dir / "no_vocals.wav"
        v.write_bytes(Path(wav).read_bytes())
        n.write_bytes(Path(wav).read_bytes())
        return {"vocals": str(v), "no_vocals": str(n), "device": device}

    def _fake_den(src, dst, **kw):
        den_calls.append(1)
        Path(dst).write_bytes(Path(src).read_bytes())
        return Path(dst)

    def _fake_ext(src, dst, *, sample_rate=48000, channels=1, codec="pcm_s16le"):
        ext_calls.append(1)
        Path(dst).write_bytes(Path(src).read_bytes())
        return Path(dst)

    def _fake_asr(wav, clips, *, language="ja", model="medium", progress_cb=None,
                  cancelled_cb=None, cache=None, item_id=None):
        asr_calls.append({"model": model, "item_id": item_id, "clips": list(clips),
                          "language": language})
        return ["新识别一", "新识别二", "新识别三"][:len(clips)]

    # 自适应降噪的 A/B 评分：提纯原声 50 分 → 降噪后 92 分（收益 42 → 采纳）
    score_calls = []

    def _fake_score(wav, wins):
        score_calls.append(1)
        return ([50.0] if len(score_calls) == 1 else [92.0]) * len(wins)

    monkeypatch.setattr(training_bp.separate_mod, "run_separation", _fake_sep)
    monkeypatch.setattr(training_bp.denoise_mod, "denoise_wav", _fake_den)
    monkeypatch.setattr(training_bp, "extract_audio", _fake_ext)
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full", _fake_asr)
    monkeypatch.setattr(training_bp.vq_mod, "score_wav_windows", _fake_score)

    logs: list[str] = []
    purified, finals = training_bp._quality_gate(
        c, None, pid, "r1", _SETTINGS, logs.append, lambda p: None,
        lambda: False)

    # 提纯链建立：vocal + denoised 派生项已登记，导出源指向 denoised
    kinds = {it.kind: it for it in c.store.by_project(pid)}
    assert set(kinds) >= {"vocal", "denoised"}
    den_item = kinds["denoised"]
    assert purified == {"it1": str(den_item.wav_path)}
    assert finals == {"it1": {"item_id": den_item.id, "lang": "ja"}}
    assert kinds["vocal"].derived_from == "it1"
    assert den_item.derived_from == kinds["vocal"].id
    assert sep_calls == [1] and den_calls == [1] and ext_calls == [1]

    # 高质量识别跑在 denoised 素材上、模型来自设置、语言按片段多数（无字段→ja）
    assert asr_calls[0]["model"] == "large-v3"
    assert asr_calls[0]["item_id"] == den_item.id
    assert asr_calls[0]["language"] == "ja"
    assert len(asr_calls[0]["clips"]) == 3  # 含空文本片段（补齐后可导出）

    # 文本：自动→采纳，空→补齐，locked 人工→不动；评分全部写回
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["s1"]["text"] == "新识别一"
    assert segs["s2"]["text"] == "新识别二"
    assert segs["s3"]["text"] == "人工" and segs["s3"]["q"] is not None
    assert all(segs[k]["q"] is not None for k in ("s1", "s2"))
    assert segs["s4"].get("q") is None  # 其他角色的片段不在质检范围
    assert any("质检" in ln for ln in logs)

    # 第二轮：提纯链复用（不再跑 demucs/降噪），识别仍执行（替身不走缓存）
    training_bp._quality_gate(c, None, pid, "r1", _SETTINGS, logs.append,
                              lambda p: None, lambda: False)
    assert sep_calls == [1] and den_calls == [1] and len(asr_calls) == 2


def test_gate_retext_off_only_scores(ctx, monkeypatch) -> None:
    cfg, c, pid = ctx
    monkeypatch.setattr(training_bp.separate_mod, "run_separation",
                        lambda wav, out_dir, **kw: (
                            Path(out_dir).mkdir(parents=True, exist_ok=True),
                            (Path(out_dir) / "vocals.wav").write_bytes(
                                Path(wav).read_bytes()),
                            {"vocals": str(Path(out_dir) / "vocals.wav"),
                             "no_vocals": "x", "device": "cpu"})[-1])
    monkeypatch.setattr(training_bp.denoise_mod, "denoise_wav",
                        lambda src, dst, **kw: (Path(dst).write_bytes(
                            Path(src).read_bytes()), Path(dst))[-1])
    monkeypatch.setattr(training_bp, "extract_audio",
                        lambda src, dst, **kw: (Path(dst).write_bytes(
                            Path(src).read_bytes()), Path(dst))[-1])
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full",
                        lambda wav, clips, **kw: ["新A", "新B", "新C"][:len(clips)])
    training_bp._quality_gate(
        c, None, pid, "r1", {"hq_model": "large-v3", "hq_retext": False},
        lambda ln: None, lambda p: None, lambda: False)
    segs = {s["id"]: s for s in pr.load_project(cfg.workdir, "it1")["segments"]}
    assert segs["s1"]["text"] == "旧自动"   # 关闭更新 → 只评分
    assert segs["s1"]["q"] is not None


def test_gate_cancelled_raises(ctx, monkeypatch) -> None:
    cfg, c, pid = ctx
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full",
                        lambda *a, **k: pytest.fail("取消后不应识别"))
    with pytest.raises(TaskCancelled):
        training_bp._quality_gate(c, None, pid, "r1", _SETTINGS,
                                  lambda ln: None, lambda p: None,
                                  lambda: True)


def test_gate_derived_item_used_as_is(ctx, monkeypatch) -> None:
    """派生素材（denoised 等，带 derived_from）直接用自身——提纯判据不是 kind。"""
    cfg, c, pid = ctx
    wav2 = cfg.workdir / "d.wav"
    _pcm_wav(wav2)
    c.store.add(MediaItem(id="it2", name="d", wav_path=wav2, duration=3.0,
                          sample_rate=SR, project_id=pid, kind="denoised",
                          derived_from="it1"))
    # it1 的片段改成别的角色，让 r1 只有派生素材 it2
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 0.0, "end": 1.0, "text": "x", "characterId": "r2"}]})
    pr.save_project(cfg.workdir, "it2", {"segments": [
        {"id": "t1", "start": 0.0, "end": 1.0, "text": "旧", "characterId": "r1"}]})
    monkeypatch.setattr(training_bp.separate_mod, "run_separation",
                        lambda *a, **k: pytest.fail("派生素材不应再提纯"))
    monkeypatch.setattr(training_bp.denoise_mod, "denoise_wav",
                        lambda *a, **k: pytest.fail("派生素材不应再降噪"))
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full",
                        lambda wav, clips, *, model="medium", item_id=None, **kw:
                            ["新"] * len(clips) if item_id == "it2"
                            else pytest.fail(f"识别应跑在派生素材上: {item_id}"))
    purified, _finals = training_bp._quality_gate(
        c, None, pid, "r1", _SETTINGS, lambda ln: None, lambda p: None,
        lambda: False)
    assert purified == {"it2": str(wav2)}   # 直接用派生素材自身 wav


# ── 训练素材筛选（按角色排除素材） ─────────────────────────────

def test_role_clips_excludes_items(ctx) -> None:
    cfg, c, pid = ctx
    segs, sources, _mj = c.role_clips(pid, "r1")
    assert {s.item_id for s in segs} == {"it1"} and list(sources) == ["it1"]
    segs2, sources2, _mj = c.role_clips(pid, "r1", exclude_items={"it1"})
    assert segs2 == [] and sources2 == {}


def test_role_item_stats(ctx) -> None:
    cfg, c, pid = ctx
    stats = c.role_item_stats(pid, "r1")
    assert len(stats) == 1
    st = stats[0]
    assert st["id"] == "it1" and st["clips"] == 2   # s1+s3（s2 空文本不计）
    assert st["duration"] == 2.0                    # 1.0s + 1.0s


def test_gate_skips_excluded_items(ctx, monkeypatch) -> None:
    """训练筛选：被排除的素材整个跳出质检门（不提纯/不识别/不评分）。"""
    cfg, c, pid = ctx
    monkeypatch.setattr(training_bp.separate_mod, "run_separation",
                        lambda *a, **k: pytest.fail("排除素材不应提纯"))
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full",
                        lambda *a, **k: pytest.fail("排除素材不应识别"))
    purified, _finals = training_bp._quality_gate(
        c, None, pid, "r1", _SETTINGS, lambda ln: None, lambda p: None,
        lambda: False, excluded={"it1"})
    assert purified == {}


# ── 优化批：评分接线 / 平均分 / 派生链清理 ─────────────────────

def test_role_clips_carries_q_score(ctx) -> None:
    """role_clips 把片段 q 带进 DatasetSegment.score——min_score 过滤与
    分数降序导出由此真正生效（此前一直传 None，整套机制空转）。"""
    cfg, c, pid = ctx
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 0.0, "end": 1.0, "text": "有分",
         "characterId": "r1", "q": 91.5},
        {"id": "s2", "start": 1.0, "end": 2.0, "text": "无分",
         "characterId": "r1"},
    ]})
    segs, _sources, _mj = c.role_clips(pid, "r1")
    by_text = {s.text: s for s in segs}
    assert by_text["有分"].score == 91.5
    assert by_text["无分"].score is None


def test_role_item_stats_avg_q(ctx) -> None:
    cfg, c, pid = ctx
    pr.save_project(cfg.workdir, "it1", {"segments": [
        {"id": "s1", "start": 0.0, "end": 1.0, "text": "a",
         "characterId": "r1", "q": 90.0},
        {"id": "s3", "start": 2.0, "end": 3.0, "text": "b",
         "characterId": "r1", "q": 80.0},
    ]})
    st = c.role_item_stats(pid, "r1")[0]
    assert st["avg_q"] == 85.0


def test_cleanup_project_derivatives(ctx) -> None:
    """清理派生链：只删 vocal/denoised，走回收站（快照可恢复）；其他派生不动。"""
    from app import db as db_mod

    cfg, c, pid = ctx

    def _mk(iid: str, kind: str, derived: str, base: str) -> None:
        w = cfg.workdir / f"{base}.wav"
        _pcm_wav(w)
        c.store.add(MediaItem(id=iid, name=base, wav_path=w, duration=3.0,
                              sample_rate=SR, project_id=pid, kind=kind,
                              derived_from=derived))

    _mk("v1", "vocal", "it1", "v1")
    _mk("d1", "denoised", "v1", "d1")
    _mk("i1", "instrumental", "it1", "i1")
    n = training_bp._cleanup_project_derivatives(c, pid)
    assert n == 2
    ids = {it.id for it in c.store.by_project(pid)}
    assert "v1" not in ids and "d1" not in ids and "i1" in ids
    conn = db_mod.get_conn(cfg.workdir)
    assert db_mod.trash_files(conn, "v1") is not None   # 快照在 → 可恢复
    assert db_mod.trash_files(conn, "d1") is not None
    assert db_mod.trash_files(conn, "i1") is None


def test_gate_adaptive_denoise_skips_when_gain_low(ctx, monkeypatch) -> None:
    """自适应降噪：降噪前后收益不足阈值 → 丢弃降噪结果，用提纯原声。"""
    cfg, c, pid = ctx
    calls = []

    def _fake_score(wav, wins):
        calls.append(1)
        # 第 1 次 = 提纯原声 60 分；第 2 次 = 降噪后 61 分（收益 1.0 < 1.5）
        return ([60.0] if len(calls) == 1 else [61.0]) * len(wins)

    def _fake_sep(wav, out_dir, *, device="auto", task_id=None, tasks=None):
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        v = out_dir / "vocals.wav"
        v.write_bytes(Path(wav).read_bytes())
        return {"vocals": str(v), "no_vocals": "x", "device": device}

    den_calls = []

    def _fake_den(src, dst, **kw):
        den_calls.append(1)
        Path(dst).write_bytes(Path(src).read_bytes())
        return Path(dst)

    monkeypatch.setattr(training_bp.vq_mod, "score_wav_windows", _fake_score)
    monkeypatch.setattr(training_bp.separate_mod, "run_separation", _fake_sep)
    monkeypatch.setattr(training_bp.denoise_mod, "denoise_wav", _fake_den)
    monkeypatch.setattr(training_bp, "extract_audio",
                        lambda src, dst, **kw: (Path(dst).write_bytes(
                            Path(src).read_bytes()), Path(dst))[-1])
    monkeypatch.setattr(training_bp.transcribe_mod, "transcribe_clips_full",
                        lambda wav, clips, **kw: ["x"] * len(clips))

    logs: list[str] = []
    purified, _finals = training_bp._quality_gate(
        c, None, pid, "r1", _SETTINGS, logs.append, lambda p: None,
        lambda: False)
    kinds = {it.kind: it for it in c.store.by_project(pid)}
    assert "denoised" not in kinds                       # 降噪产物未登记
    assert purified == {"it1": str(kinds["vocal"].wav_path)}  # 用提纯原声
    assert any("采用提纯原声" in ln for ln in logs)
    assert not list((cfg.workdir / "items").glob("*.denoise_tmp.wav"))  # 临时文件已清


# ── 超长片段切分 ─────────────────────────────────────────────

def test_split_sentences() -> None:
    assert trainprep.split_sentences("あ。い！う。") == ["あ。", "い！", "う。"]
    assert trainprep.split_sentences("こんにちは。世界") == ["こんにちは。世界"]  # 短尾巴并入
    assert trainprep.split_sentences("読点、は切らない。") == ["読点、は切らない。"]
    assert trainprep.split_sentences("") == []


def test_split_long_segments_balances() -> None:
    from app.dataset import DatasetSegment

    seg = DatasetSegment(start=0.0, end=20.0, text="一。二。三。四。",
                         item_id="m1", language="ja", score=88.0)
    out = trainprep.split_long_segments([seg])
    assert len(out) == 2
    a, b = out
    assert (a.start, a.end) == (0.0, 10.0) and (b.start, b.end) == (10.0, 20.0)
    assert a.text + b.text == "一。二。三。四。"      # 文本只被切分、不丢失
    assert a.score == 88.0 and a.item_id == "m1"     # 评分/归属继承
    # 短片段原样保留
    short = DatasetSegment(start=0, end=3.0, text="x", item_id="m1")
    assert trainprep.split_long_segments([short]) == [short]


def test_split_long_segments_word_gap_cuts() -> None:
    from app.dataset import DatasetSegment

    seg = DatasetSegment(start=0.0, end=20.0, text="あ。い。う。え。お。",
                         item_id="m1", language="ja")
    words = [(float(i), float(i) + 0.5, "w") for i in range(20)]  # 词间 0.5s 空隙
    out = trainprep.split_long_segments([seg], {"m1": words})
    a, b = out
    # 比例切点 10.0 附近的词间隙中点 = 9.75（词 9.5→10.0 之间的停顿）
    assert a.end == 9.75 and b.start == 9.75
    assert a.text == "あ。い。う。" and b.text == "え。お。"


def test_split_long_segments_single_sentence_kept() -> None:
    """无句可切（单句）→ 原样保留，交由导出校验以「过长」拒绝。"""
    from app.dataset import DatasetSegment

    seg = DatasetSegment(start=0.0, end=20.0, text="一句到底没有句号", item_id="m1")
    out = trainprep.split_long_segments([seg])
    assert out == [seg]


def test_split_long_segments_short_then_very_long_sentence() -> None:
    """回归：短句在前、超长句在后的句长分布曾让贪心分组返回 < n 组，
    调用方 texts[k] 越界 → IndexError 炸掉整条训练管线（trainprep.py:189）。"""
    from app.dataset import DatasetSegment

    seg = DatasetSegment(
        start=0.0, end=40.0, item_id="m1", language="ja", score=None,
        text="あ。"
             + "とてもとてもとても長い文章がここに入ります、句読点が最後まで一切現れないので"
               "一つの文として処理されます。")
    out = trainprep.split_long_segments([seg])
    assert out, "至少要产出切分结果"
    for piece in out:
        assert float(piece.end) > float(piece.start)
        assert piece.text


def test_group_sentences_always_n_groups() -> None:
    """_group_sentences 承诺 n ≤ len(sentences) 时恰好返回 n 组。"""
    cases = [
        (["あ。", "い" * 50], 2),
        (["あ。", "い" * 50, "う。", "え" * 80], 4),
        (["a" * 30, "b。", "c。", "d。"], 4),
    ]
    for sentences, n in cases:
        groups = trainprep._group_sentences(sentences, n)
        assert len(groups) == n, (sentences, n, groups)
        assert all(g for g in groups)
        assert "".join(sentences) == "".join(groups)  # 不丢字
