"""回收站（可撤销删除）/ DB 滚动备份 / 孤儿文件清扫 的行为测试。"""
from __future__ import annotations

import os
import sqlite3
import time
import wave
from pathlib import Path

from app import db
from app.config import AppConfig
from app.media_store import MediaItem, MediaStore
from app.web import create_app


def _pcm_wav(path: Path, seconds: float = 1.0, sr: int = 16000) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * int(sr * seconds))


def _mk_item(workdir: Path, store: MediaStore, pid: str, iid: str) -> Path:
    wav = workdir / "items" / f"{iid}.wav"
    wav.parent.mkdir(parents=True, exist_ok=True)
    _pcm_wav(wav)
    store.add(MediaItem(id=iid, name="t", wav_path=wav, duration=1.0,
                        sample_rate=16000, project_id=pid))
    from app import project as pr
    pr.save_project(workdir, iid, {"segments": [
        {"id": "s1", "start": 0.0, "end": 1.0, "text": "x", "characterId": "c1"}]})
    return wav


# ── 回收站往返（HTTP 层）─────────────────────────────────────
def test_delete_moves_to_trash_and_restore_roundtrip(tmp_path) -> None:
    app = create_app(AppConfig(workdir=tmp_path), background=False)
    client = app.test_client()
    store = app.extensions["vc_store"]
    pid = db.ensure_default_project(db.get_conn(tmp_path))
    wav = _mk_item(tmp_path, store, pid, "m-t1")
    (tmp_path / "demucs" / "m-t1" / "htdemucs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "demucs" / "m-t1" / "htdemucs" / "vocals.wav").write_bytes(b"x")

    r = client.delete("/api/items/m-t1")
    assert r.status_code == 200 and r.get_json()["restorable"] is True
    # 文件进回收站、DB 主行删、demucs 中间目录直接清
    assert not wav.exists()
    trashed = list((tmp_path / "trash" / "m-t1").glob("*.wav"))
    assert len(trashed) == 1
    assert not (tmp_path / "demucs" / "m-t1").exists()
    assert store.get("m-t1") is None
    with db.lock():
        n = db.get_conn(tmp_path).execute(
            "SELECT COUNT(*) AS n FROM deleted_items WHERE item_id='m-t1'"
        ).fetchone()["n"]
    assert n == 1

    # 恢复：文件回原位 + 快照重插 + 片段完整
    r = client.post("/api/items/m-t1/restore")
    assert r.status_code == 200
    assert wav.exists() and store.get("m-t1") is not None
    from app import project as pr
    segs = pr.load_project(tmp_path, "m-t1")["segments"]
    assert len(segs) == 1 and segs[0]["characterId"] == "c1"

    # 再删一次 → 仍可恢复（幂等路径）
    assert client.delete("/api/items/m-t1").status_code == 200
    assert client.post("/api/items/m-t1/restore").status_code == 200


def test_restore_unknown_returns_404(tmp_path) -> None:
    app = create_app(AppConfig(workdir=tmp_path), background=False)
    r = app.test_client().post("/api/items/m-nope/restore")
    assert r.status_code == 404


# ── 超期清理 ────────────────────────────────────────────────
def test_purge_trash_ttl(tmp_path) -> None:
    app = create_app(AppConfig(workdir=tmp_path), background=False)
    store = app.extensions["vc_store"]
    pid = db.ensure_default_project(db.get_conn(tmp_path))
    conn = db.get_conn(tmp_path)
    for iid, age in (("m-old", 20 * 86400), ("m-new", 3600)):
        _mk_item(tmp_path, store, pid, iid)
        row = dict(conn.execute(
            "SELECT * FROM items WHERE id=?", (iid,)).fetchone())
        db.trash_item(conn, row, [], time.time() - age)
    gone = db.purge_trash(conn, time.time() - 14 * 86400)
    assert gone == ["m-old"]
    rows = list(conn.execute("SELECT item_id FROM deleted_items"))
    assert [r["item_id"] for r in rows] == ["m-new"]


# ── 滚动备份 ────────────────────────────────────────────────
def test_backup_db_rotation(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    create_app(AppConfig(workdir=tmp_path), background=False)  # 首连自动备份
    bdir = tmp_path / "backups"
    # 注意：备份文件名是秒级时间戳——自动备份与手动 backup_db 同秒时同名
    # 覆盖（少一份、不触发轮转），跨秒时各一份（触发轮转）。两种情形下
    # 「数量收敛到 keep + 最新备份存活 + 快照可用」都必须成立，断言不绑定
    # 具体文件名。
    autos = sorted(bdir.glob("voicecut-*.db"))
    assert len(autos) == 1 and autos[0].exists()
    for i in range(4):
        (bdir / f"voicecut-2020010{i+1}-000000.db").write_bytes(b"")
    out = db.backup_db(tmp_path, keep=5)
    assert out is not None and out.exists()
    assert len(list(bdir.glob("voicecut-*.db"))) == 5
    # 再塞 4 份假历史 → 必然超额 → 轮转收敛回 keep，且真实备份（最新）存活
    for i in range(4):
        (bdir / f"voicecut-2020010{i+5}-000000.db").write_bytes(b"")
    db.backup_db(tmp_path, keep=5)
    backups = sorted(bdir.glob("voicecut-*.db"))
    assert len(backups) == 5
    assert out.name in {p.name for p in backups}
    # 备份文件是可用 SQLite 快照
    probe = sqlite3.connect(str(out))
    tables = {r[0] for r in probe.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    probe.close()
    assert "items" in tables


def test_pytest_env_skips_auto_backup(tmp_path) -> None:
    assert "PYTEST_CURRENT_TEST" in os.environ  # 本仓库 pytest 全局设置
    before = list((tmp_path / "backups").glob("*.db")) if (
        tmp_path / "backups").exists() else []
    create_app(AppConfig(workdir=tmp_path), background=False)
    after = list((tmp_path / "backups").glob("*.db")) if (
        tmp_path / "backups").exists() else []
    assert before == after == []      # 测试环境不自动备份


# ── 孤儿清扫 ────────────────────────────────────────────────
def test_cleanup_orphan_files(tmp_path) -> None:
    app = create_app(AppConfig(workdir=tmp_path), background=False)
    store = app.extensions["vc_store"]
    pid = db.ensure_default_project(db.get_conn(tmp_path))
    keep = _mk_item(tmp_path, store, pid, "m-live")       # 被引用 → 保留
    old_orphan = tmp_path / "items" / "m-orphan1.wav"
    _pcm_wav(old_orphan)
    fresh = tmp_path / "items" / "m-fresh.wav"            # 刚产生（疑似导入中）→ 保留
    _pcm_wav(fresh)
    two_h_ago = time.time() - 7200
    os.utime(old_orphan, (two_h_ago, two_h_ago))

    removed = db.cleanup_orphan_files(tmp_path)
    assert [p.name for p in removed] == ["m-orphan1.wav"]
    assert keep.exists() and fresh.exists() and not old_orphan.exists()
