"""段级声纹持久缓存（workdir/voicecut.db 的 ``seg_embeddings`` 表）。

声纹嵌入只取决于「音频内容 + 模型」，与角色池无关：同素材同区间的嵌入不会变，
每轮重扫都重新过 GPU 纯属浪费——反馈重匹配是 O(全部段) 次 GPU 前向 × 每轮，
这正是「进化追不上人工修正」的根源。此缓存把它降为「只算新出现的区间」。

键 = item_id + (t_start, t_end) + model；行内带 wav 指纹（mtime_ns, size），
素材被重新生成/替换后旧行自动失效（读时过滤 + 写时清理）。嵌入以 float32
BLOB 落盘（ECAPA 原生精度；相对 float64 的 ~1e-7 误差远小于管线判定余量）。

调用方以 ``emb_fn is speakers._ECAPA_EMBED_IMPL`` 把门：测试替身与 MFCC 降级
不入库，避免污染真实声纹缓存（见 speakers.rescan_assignments / emb_with_cache）。
"""
from __future__ import annotations

import time
from pathlib import Path

import numpy as np

from app import db


class EmbStore:
    """按「素材 + 区间 + 模型」读写声纹缓存；wav 指纹用于素材变更失效。"""

    def __init__(self, workdir, model: str):
        self.conn = db.get_conn(workdir)
        self.model = model or "unknown"

    @staticmethod
    def sig(wav_path) -> tuple[int, int] | None:
        """wav 指纹 (mtime_ns, size)；取不到 stat（文件不存在）返回 None。"""
        try:
            st = Path(wav_path).stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def load(self, item_id: str, wav_sig, ranges: list) -> dict:
        """批量查缓存，返回命中且指纹一致的 {(t0, t1): emb}。

        一次取回该素材+模型的全部行再在内存里筛（区间数远小于行数开销）；
        wav_sig 为 None（文件不可 stat）时不命中，调用方自行全量计算。
        """
        if wav_sig is None or not ranges:
            return {}
        want = {(float(a), float(b)) for a, b in ranges}
        mtime, size = wav_sig
        out: dict = {}
        with db.lock():
            rows = self.conn.execute(
                "SELECT t_start, t_end, sig_mtime, sig_size, emb FROM seg_embeddings "
                "WHERE item_id=? AND model=?", (item_id, self.model)).fetchall()
        for r in rows:
            key = (float(r["t_start"]), float(r["t_end"]))
            if key in want and r["sig_mtime"] == mtime and r["sig_size"] == size:
                out[key] = np.frombuffer(r["emb"], dtype=np.float32).copy()
        return out

    def save(self, item_id: str, wav_sig, pairs: list) -> None:
        """UPSERT 声纹（pairs: [((t0, t1), emb)]），并清理同素材同模型下
        指纹不一致的旧行——素材重生成后一次性淘汰，表不会无限膨胀。"""
        if wav_sig is None or not pairs:
            return
        mtime, size = wav_sig
        now = time.time()
        with db.lock():
            self.conn.execute(
                "DELETE FROM seg_embeddings WHERE item_id=? AND model=? "
                "AND NOT (sig_mtime=? AND sig_size=?)",
                (item_id, self.model, mtime, size))
            self.conn.executemany(
                "INSERT INTO seg_embeddings (item_id, t_start, t_end, model, "
                "sig_mtime, sig_size, emb, created) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(item_id, t_start, t_end, model) DO UPDATE SET "
                "sig_mtime=excluded.sig_mtime, sig_size=excluded.sig_size, "
                "emb=excluded.emb, created=excluded.created",
                [(item_id, float(a), float(b), self.model, mtime, size,
                  np.asarray(e, dtype=np.float32).tobytes(), now)
                 for (a, b), e in pairs])
            self.conn.commit()
