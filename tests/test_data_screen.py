"""数据体检（app/data_screen）：声纹离群检测 + 质量直方图（嵌入注入，不碰 GPU）。"""
from __future__ import annotations

import numpy as np

from app import data_screen


class Seg:
    def __init__(self, start, end, item_id, text="テスト", locked=False,
                 score=90.0, sim_target=0.95):
        self.start = start
        self.end = end
        self.item_id = item_id
        self.text = text
        self.locked = locked
        self.score = score
        self.sim_target = sim_target


def _mk(segs, dim=192, seed=7):
    """构造嵌入注入：正常段贴近 base 向量，离群段 sim_target 低。"""
    rng = np.random.default_rng(seed)
    base = rng.normal(size=dim).astype(np.float32)
    base /= np.linalg.norm(base)

    def decode_fn(_path):
        return np.zeros(1600, dtype=np.float32), 16000

    def embed_fn(_mono, _sr, t0, t1):
        seg = segs[(round(t0, 2), round(t1, 2))]
        v = (base * seg.sim_target
             + rng.normal(size=dim).astype(np.float32)
             * (1 - seg.sim_target) * 0.3)
        return v / (np.linalg.norm(v) + 1e-9)

    return decode_fn, embed_fn


def test_screen_flags_outliers() -> None:
    segs = {}
    for i in range(20):
        s = Seg(i * 10.0, i * 10.0 + 3.0, "it1")
        segs[(round(s.start, 2), round(s.end, 2))] = s
    for i in range(2):
        s = Seg(1000 + i * 10.0, 1000 + i * 10.0 + 3.0, "it1", sim_target=0.3)
        segs[(round(s.start, 2), round(s.end, 2))] = s
    decode_fn, embed_fn = _mk(segs)
    rep = data_screen.screen_segments(
        list(segs.values()), {"it1": "x.wav"},
        embed_fn=embed_fn, decode_fn=decode_fn, log=lambda s: None)
    assert rep["n"] == 22
    assert len(rep["outliers"]) == 2
    assert all(o["sim"] < rep["sims"]["threshold"] for o in rep["outliers"])
    assert rep["score_hist"]["85-92"] == 22


def test_screen_respects_min_samples_and_errors(tmp_path) -> None:
    # 样本不足 → error，不抛
    segs = [Seg(0.0, 1.0, "it1")]
    decode_fn, embed_fn = _mk({})
    rep = data_screen.screen_segments(segs, {"it1": "x.wav"},
                                      embed_fn=embed_fn, decode_fn=decode_fn)
    assert "error" in rep
    # 解码失败 → error
    rep2 = data_screen.screen_segments(
        [Seg(i * 10.0, i * 10.0 + 2.0, "it1") for i in range(10)],
        {"it1": "x.wav"}, embed_fn=embed_fn,
        decode_fn=lambda p: (_ for _ in ()).throw(RuntimeError("no file")))
    assert "error" in rep2


def test_save_report(tmp_path) -> None:
    p = data_screen.save_report(tmp_path, "expX", {"n": 5, "outliers": []})
    assert p.exists() and p.name == "screen_expX.json"


def test_screen_bimodal_clusters(tmp_path=None) -> None:
    """双主音色池（如 荧+圆）：多质心打分不该把 72% 段误判离群（回归 2611/3639）。"""
    class CSeg:
        def __init__(s, st, en, item, cluster):
            s.start, s.end, s.item_id, s.text, s.locked, s.score = st, en, item, "テスト", False, 90.0
            s.cluster = cluster

    rng = np.random.default_rng(7)
    c1 = rng.normal(size=192).astype(np.float32)
    c1 /= np.linalg.norm(c1)
    c2 = rng.normal(size=192).astype(np.float32)
    c2 /= np.linalg.norm(c2)
    emb = {}

    def decode_fn(_p):
        return np.zeros(1600, dtype=np.float32), 16000

    def embed_fn(_mono, _sr, t0, t1):
        seg = emb[(round(t0, 2), round(t1, 2))]
        if seg.cluster == 9:      # 真离群：随机向量
            v = rng.normal(size=192).astype(np.float32)
        else:
            base = c1 if seg.cluster == 0 else c2
            v = base + rng.normal(size=192).astype(np.float32) * 0.15
        return v / (np.linalg.norm(v) + 1e-9)

    segs = []
    for i in range(1200):
        s = CSeg(i * 10.0, i * 10.0 + 3.0, "it1", cluster=i % 2)
        segs.append(s)
        emb[(round(s.start, 2), round(s.end, 2))] = s
    for i in range(3):
        s = CSeg(100000 + i * 10.0, 100000 + i * 10.0 + 3.0, "it1", cluster=9)
        segs.append(s)
        emb[(round(s.start, 2), round(s.end, 2))] = s
    rep = data_screen.screen_segments(
        segs, {"it1": "x.wav"}, embed_fn=embed_fn, decode_fn=decode_fn,
        log=lambda s: None)
    assert len(rep["outliers"]) <= 10          # 人工可复查量（旧算法 2611）
    assert all(o["start"] >= 100000 for o in rep["outliers"][:3])  # 真离群全中


def test_db_v5_meta_and_weight_registry(tmp_path) -> None:
    """training_runs.meta 列 + weight_registry 登记/best 切换（迁移幂等）。"""
    import json

    from app.db import get_best_weight, get_conn, insert_training_run, register_weight

    conn = get_conn(tmp_path)
    insert_training_run(conn, "expA", 10, 0.1, 0.7, "[]",
                        meta=json.dumps({"git_rev": "abc1234"}))
    row = conn.execute("SELECT meta FROM training_runs WHERE exp='expA'").fetchone()
    assert json.loads(row["meta"])["git_rev"] == "abc1234"

    register_weight(conn, "/w/e10.ckpt", "expA", "gpt", epoch=10,
                    cer_med=0.12, mos=3.9)
    register_weight(conn, "/w/e20.ckpt", "expA", "gpt", epoch=20,
                    cer_med=0.09, mos=4.1, is_best=True)
    best = get_best_weight(conn, "expA", "gpt")
    assert best["path"] == "/w/e20.ckpt" and best["is_best"] == 1
    # 重复登记同 path = 更新（幂等）
    register_weight(conn, "/w/e20.ckpt", "expA", "gpt", epoch=20,
                    cer_med=0.095, is_best=True)
    rows = conn.execute("SELECT * FROM weight_registry WHERE exp='expA'").fetchall()
    assert len(rows) == 2
    # 换 best：e10 上位，旧 best 自动清零
    register_weight(conn, "/w/e10.ckpt", "expA", "gpt", epoch=10,
                    cer_med=0.05, is_best=True)
    assert get_best_weight(conn, "expA", "gpt")["path"] == "/w/e10.ckpt"
    old = conn.execute("SELECT is_best FROM weight_registry WHERE path='/w/e20.ckpt'").fetchone()
    assert old["is_best"] == 0
