"""Whisper 转写结果持久缓存（workdir/voicecut.db 的 ``asr_cache`` 表）。

转写只取决于「音频内容 + 模型 + 语言 + 任务方向」，与片段切分无关：片段文本
是词流映射出来的（transcribe._map_words_to_clips），因此缓存 Whisper 的
**原始输出**而不是片段文本——换切分、重跑识别、崩溃恢复后的重跑都不必再过
GPU。键 = item_id + model + language + task + kind；行内带 wav 指纹
(mtime_ns, size)，素材重新生成后读时失效、写时覆盖。

payload 统一为 [start, end, text] 三元组 JSON：kind="words" 存词级流
（transcribe_clips_full 用），kind="segs" 存分段流（transcribe_timed 用）。
缓存里永远是不含后处理的原始文本——词→片段映射、日文规范化等轻量步骤每次
调用都重做（毫秒级纯 CPU），保证命中路径与未命中路径产物逐位一致。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from app import db


class AsrCache:
    """按「素材 + 模型 + 语言 + 任务 + 输出形态」读写转写缓存。"""

    def __init__(self, workdir):
        self.conn = db.get_conn(workdir)

    @staticmethod
    def sig(wav_path) -> tuple[int, int] | None:
        """wav 指纹 (mtime_ns, size)，语义与 EmbStore.sig 一致；stat 不到返回 None。"""
        try:
            st = Path(wav_path).stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def load(self, item_id: str, wav_path, model: str, language: str,
             task: str, kind: str) -> list | None:
        """命中且指纹一致 → 三元组列表（空列表 = 静音素材的合法结果）；未命中 → None。"""
        st = self.sig(wav_path)
        if st is None:
            return None
        mtime, size = st
        with db.lock():
            row = self.conn.execute(
                "SELECT payload, sig_mtime, sig_size FROM asr_cache "
                "WHERE item_id=? AND model=? AND language=? AND task=? AND kind=?",
                (item_id, model, language, task, kind)).fetchone()
        if row is None or row["sig_mtime"] != mtime or row["sig_size"] != size:
            return None
        try:
            data = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        return [(float(s), float(e), str(t)) for s, e, t in data]

    def store(self, item_id: str, wav_path, model: str, language: str,
              task: str, kind: str, triples: list) -> None:
        """UPSERT 原始输出；键唯一，素材重生成（指纹变化）后同键覆盖。"""
        st = self.sig(wav_path)
        if st is None:
            return
        mtime, size = st
        with db.lock():
            self.conn.execute(
                "INSERT INTO asr_cache (item_id, model, language, task, kind, "
                "sig_mtime, sig_size, payload, created) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(item_id, model, language, task, kind) DO UPDATE SET "
                "sig_mtime=excluded.sig_mtime, sig_size=excluded.sig_size, "
                "payload=excluded.payload, created=excluded.created",
                (item_id, model, language, task, kind, mtime, size,
                 json.dumps(triples, ensure_ascii=False), time.time()))
            self.conn.commit()
