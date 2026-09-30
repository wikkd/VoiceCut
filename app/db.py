"""SQLite storage layer: projects + media registry + per-item snapshots.

Single file per workdir: workdir/voicecut.db (WAL mode, stdlib sqlite3).
- projects     : project records; ``extra`` holds the project-level character
                 pool as ``{"characters": [...]}`` (characters may carry a
                 base64 ``embedding`` + ``emb_count`` representative voiceprint).
- items        : media item metadata; ``extra`` is a JSON blob (peaks, subs_file, ...).
- item_projects: per-item segments / speaker_segments (JSON blob).
- seg_embeddings: per-range speaker voiceprint cache (see app/emb_cache.py).

v1 -> v2 migration (idempotent, runs at first connect): the old per-item
``projects`` table (item_id -> data) is renamed to ``item_projects``; its
``characters`` are merged into a project-level pool with labels namespaced as
"<item_id>:<label>"; items gain a ``project_id`` column and are attached to a
default project.

A one-time best-effort legacy import (empty DB only) reads the pre-SQLite JSON
layout (workdir/items/*.wav + workdir/projects/*.json). Mapping rule: a wav file
m00N.wav belonged to legacy item id m00(N+1) (an old double-new_id bug);
preview/srt share the wav base name.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_db_lock = threading.RLock()
_conns: dict[str, sqlite3.Connection] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id      TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    extra   TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS items (
    id           TEXT PRIMARY KEY,
    project_id   TEXT,
    name         TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'audio',
    wav_path     TEXT NOT NULL,
    preview_mp4  TEXT,
    source       TEXT,
    derived_from TEXT,
    duration     REAL NOT NULL DEFAULT 0,
    sample_rate  INTEGER NOT NULL DEFAULT 48000,
    created      REAL NOT NULL,
    extra        TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS item_projects (
    item_id TEXT PRIMARY KEY,
    data    TEXT NOT NULL DEFAULT '{}',
    segments TEXT NOT NULL DEFAULT '[]',
    speaker_segments TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS seg_embeddings (
    item_id   TEXT NOT NULL,
    t_start   REAL NOT NULL,
    t_end     REAL NOT NULL,
    model     TEXT NOT NULL,
    sig_mtime INTEGER NOT NULL,
    sig_size  INTEGER NOT NULL,
    emb       BLOB NOT NULL,
    created   REAL NOT NULL,
    PRIMARY KEY (item_id, t_start, t_end, model)
);
CREATE TABLE IF NOT EXISTS asr_cache (
    item_id   TEXT NOT NULL,
    model     TEXT NOT NULL,
    language  TEXT NOT NULL,
    task      TEXT NOT NULL,
    kind      TEXT NOT NULL,
    sig_mtime INTEGER NOT NULL,
    sig_size  INTEGER NOT NULL,
    payload   TEXT NOT NULL,
    created   REAL NOT NULL,
    PRIMARY KEY (item_id, model, language, task, kind)
);
CREATE TABLE IF NOT EXISTS deleted_items (
    item_id          TEXT PRIMARY KEY,
    payload          TEXT NOT NULL,
    project_snapshot TEXT,
    files            TEXT NOT NULL DEFAULT '[]',
    deleted_at       REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS training_runs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    exp     TEXT NOT NULL,
    time    REAL NOT NULL,
    samples INTEGER,
    cer     REAL,
    sim     REAL,
    detail  TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'pending',
    progress    REAL NOT NULL DEFAULT 0,
    message     TEXT,
    error       TEXT,
    result      TEXT,
    depends_on  TEXT,
    created     REAL NOT NULL,
    started     REAL,
    finished    REAL,
    resume_json TEXT,
    lane        TEXT
);
"""

_PROJECT_COLS = ("id", "name", "created", "updated", "extra")
_ITEM_COLS = ("id", "project_id", "name", "kind", "wav_path", "preview_mp4", "source",
              "derived_from", "duration", "sample_rate", "created", "extra")

DEFAULT_PROJECT_NAME = "默认项目"  # default project name


def db_path(workdir: str | Path) -> Path:
    return Path(workdir) / "voicecut.db"


def exec_write(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> None:
    """带锁执行单条写语句并提交（供 TaskManager 等外部模块持久化用）。"""
    with _db_lock:
        conn.execute(sql, params)
        conn.commit()


def exec_query(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    """带锁执行查询，返回 dict 行列表。"""
    with _db_lock:
        return [dict(r) for r in conn.execute(sql, params)]


def get_conn(workdir: str | Path) -> sqlite3.Connection:
    """Get (and cache) a thread-safe connection for a workdir."""
    key = str(Path(workdir).resolve())
    with _db_lock:
        conn = _conns.get(key)
        if conn is None:
            conn = _connect(key)
            _conns[key] = conn
            _init_db(Path(key), conn)
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                backup_db(key)  # 进程首连 = 服务启动时机，滚动备份一次
        return conn


def _connect(key: str) -> sqlite3.Connection:
    path = Path(key) / "voicecut.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    # WAL + NORMAL 是 SQLite 官方推荐档：commit 不再逐次 fsync（Windows 单次
    # ~2ms 且握着全局写锁），进程崩溃不丢任何已提交事务；只有整机断电/OS 崩溃
    # 才可能丢最后一次 checkpoint 后的写入——任务状态本就有 interrupted 恢复兜底。
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    with _db_lock:
        conn.executescript(SCHEMA)
        conn.commit()
    return conn


def _init_db(workdir: Path, conn: sqlite3.Connection) -> None:
    """Idempotent bootstrap: v1->v2 migration, default project, legacy import."""
    with _db_lock:
        _migrate_v1(conn)
        _migrate_v2(conn)
        _migrate_v3(conn)
        _migrate_v4(conn)
        _migrate_v5(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_project ON items(project_id)")
        conn.commit()
        ensure_default_project(conn)
    migrate_legacy(workdir, conn)


def lock() -> threading.RLock:
    """返回全局 db 写锁（可重入）。

    所有 db 写函数都在 ``_db_lock`` 内执行，因此调用方可以 ``with db.lock():``
    把一段「读 → 改 → 写」收进同一临界区，与其它写者（含前端保存 POST）串行化。
    识别 worker 的写回靠它把 load 快照的过期窗口压到 0，见
    ``app.project.save_project_guarding_locked``。
    """
    return _db_lock


def reset_conns() -> None:
    """Close all cached connections (test helper)."""
    global _conns
    with _db_lock:
        for c in _conns.values():
            try:
                c.close()
            except Exception:
                pass
        _conns = {}

def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r["name"] for r in rows}


def _table_cols(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """Rename old per-item ``projects`` -> ``item_projects`` and pool characters."""
    tables = _table_names(conn)
    proj_cols = _table_cols(conn, "projects") if "projects" in tables else []
    if not proj_cols or "item_id" not in proj_cols:
        return  # already v2 (projects holds project records)
    if "item_projects" in tables:
        n = int(conn.execute("SELECT COUNT(*) FROM item_projects").fetchone()[0])
        if n:
            return  # conflicting state; leave as-is rather than drop data
        conn.execute("DROP TABLE item_projects")
    conn.execute("ALTER TABLE projects RENAME TO item_projects")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS projects ("
        " id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " created REAL NOT NULL, updated REAL NOT NULL,"
        " extra TEXT NOT NULL DEFAULT '{}')")
    if "project_id" not in _table_cols(conn, "items"):
        conn.execute("ALTER TABLE items ADD COLUMN project_id TEXT")
    conn.commit()
    _pool_characters_from_item_data(conn)


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """v2 -> v3: item_projects 增 segments/speaker_segments 列并回填。

    幂等：列已存在则跳过 ALTER；只回填仍为默认空数组的列。
    """
    tables = _table_names(conn)
    if "item_projects" not in tables:
        return
    cols = _table_cols(conn, "item_projects")
    if "segments" not in cols:
        conn.execute("ALTER TABLE item_projects ADD COLUMN segments TEXT NOT NULL DEFAULT '[]'")
    if "speaker_segments" not in cols:
        conn.execute("ALTER TABLE item_projects ADD COLUMN speaker_segments TEXT NOT NULL DEFAULT '[]'")
    rows = conn.execute(
        "SELECT item_id, data, segments, speaker_segments FROM item_projects").fetchall()
    for r in rows:
        seg = r["segments"] or "[]"
        spk = r["speaker_segments"] or "[]"
        if seg != "[]" and spk != "[]":
            continue
        try:
            data = json.loads(r["data"] or "{}")
        except Exception:
            data = {}
        new_seg = seg if seg != "[]" else json.dumps(data.get("segments") or [], ensure_ascii=False)
        new_spk = spk if spk != "[]" else json.dumps(data.get("speaker_segments") or [], ensure_ascii=False)
        if new_seg != seg or new_spk != spk:
            conn.execute(
                "UPDATE item_projects SET segments=?, speaker_segments=? WHERE item_id=?",
                (new_seg, new_spk, r["item_id"]))
    conn.commit()


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """v3 -> v4: tasks 表增 resume_json 列（任务自动恢复的重跑载荷）。

    幂等：列已存在跳过。旧库 ALTER 补列后历史行为 NULL ≡ 不可恢复，与语义一致。
    """
    if "tasks" not in _table_names(conn):
        return  # 全新库：SCHEMA 已含该列
    if "resume_json" not in _table_cols(conn, "tasks"):
        conn.execute("ALTER TABLE tasks ADD COLUMN resume_json TEXT")
        conn.commit()


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """v4 -> v5: tasks 表增 lane 列（任务实际执行道，供远程路由统计积压）。

    幂等：列已存在跳过。历史行 lane 为 NULL ≡「未记录」，backlog 统计自然忽略。
    """
    if "tasks" not in _table_names(conn):
        return  # 全新库：SCHEMA 已含该列
    if "lane" not in _table_cols(conn, "tasks"):
        conn.execute("ALTER TABLE tasks ADD COLUMN lane TEXT")
        conn.commit()


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """v5 -> v6: 实验血缘——training_runs.meta 列 + weight_registry 表。

    meta：数据指纹/超参快照/权重路径/git rev/训练时长（JSON），让「这版模型
    吃了什么、怎么训的」可回溯；weight_registry：ckpt 文件 ↔ epoch ↔ 评估
    指标 ↔ 是否推荐版的关联（此前只靠文件名约定）。幂等：列/表已存在跳过。
    """
    if "training_runs" in _table_names(conn) and \
            "meta" not in _table_cols(conn, "training_runs"):
        conn.execute("ALTER TABLE training_runs ADD COLUMN meta TEXT")
        conn.commit()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS weight_registry (
            path        TEXT PRIMARY KEY,
            exp         TEXT NOT NULL,
            kind        TEXT NOT NULL,          -- 'gpt' | 'sovits'
            epoch       INTEGER,
            cer_med     REAL,
            sim         REAL,
            mos         REAL,
            is_best     INTEGER NOT NULL DEFAULT 0,
            registered  REAL NOT NULL
        )""")
    conn.commit()


def _pool_characters_from_item_data(conn: sqlite3.Connection) -> None:
    """Move per-item characters into a project pool (labels namespaced by item)."""
    rows = conn.execute("SELECT item_id, data FROM item_projects").fetchall()
    pool: list[dict[str, Any]] = []
    updated: list[tuple[str, str]] = []
    for r in rows:
        item_id, raw = r["item_id"], r["data"]
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        chars = data.pop("characters", None)
        if isinstance(chars, list) and chars:
            for c in chars:
                if not isinstance(c, dict) or not c.get("id"):
                    continue
                c = dict(c)
                c["speakerLabels"] = [f"{item_id}:{lb}" for lb in (c.get("speakerLabels") or [])]
                pool.append(c)
            updated.append((item_id, json.dumps(data, ensure_ascii=False, indent=1)))
    if updated:
        for item_id, data in updated:
            conn.execute(
                "INSERT INTO item_projects (item_id, data) VALUES (?, ?) "
                "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data",
                (item_id, data))
    if pool:
        pid = ensure_default_project(conn)
        rec = fetch_project_record(conn, pid) or {"extra": "{}"}
        try:
            extra = json.loads(rec["extra"] or "{}")
        except Exception:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        extra["characters"] = pool
        conn.execute(
            "UPDATE projects SET extra=?, updated=? WHERE id=?",
            (json.dumps(extra, ensure_ascii=False), time.time(), pid))
    conn.commit()


# ---- projects ---------------------------------------------------

def ensure_default_project(conn: sqlite3.Connection) -> str:
    with _db_lock:
        row = conn.execute("SELECT id FROM projects ORDER BY created LIMIT 1").fetchone()
        if row:
            return row["id"]
        pid = f"p-{uuid.uuid4().hex[:10]}"
        now = time.time()
        conn.execute(
            "INSERT INTO projects (id, name, created, updated, extra) VALUES (?,?,?,?,?)",
            (pid, DEFAULT_PROJECT_NAME, now, now, "{}"))
        conn.execute("UPDATE items SET project_id=? WHERE project_id IS NULL", (pid,))
        conn.commit()
        return pid


def fetch_project_records(conn: sqlite3.Connection) -> list[dict]:
    with _db_lock:
        return [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY created")]


def fetch_project_record(conn: sqlite3.Connection, project_id: str) -> dict | None:
    with _db_lock:
        row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return dict(row) if row else None


def insert_project(conn: sqlite3.Connection, project_id: str, name: str,
                   created: float, updated: float, extra: dict) -> None:
    with _db_lock:
        conn.execute(
            "INSERT INTO projects (id, name, created, updated, extra) VALUES (?,?,?,?,?)",
            (project_id, name, created, updated, json.dumps(extra or {}, ensure_ascii=False)))
        conn.commit()


def rename_project_record(conn: sqlite3.Connection, project_id: str, name: str) -> None:
    with _db_lock:
        conn.execute("UPDATE projects SET name=?, updated=? WHERE id=?", (name, time.time(), project_id))
        conn.commit()


def delete_project_record(conn: sqlite3.Connection, project_id: str) -> None:
    with _db_lock:
        conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
        conn.commit()


def update_project_extra(conn: sqlite3.Connection, project_id: str, extra: dict) -> None:
    with _db_lock:
        conn.execute(
            "UPDATE projects SET extra=?, updated=? WHERE id=?",
            (json.dumps(extra or {}, ensure_ascii=False), time.time(), project_id))
        conn.commit()


def count_items_in_project(conn: sqlite3.Connection, project_id: str) -> int:
    with _db_lock:
        return int(conn.execute(
            "SELECT COUNT(*) FROM items WHERE project_id=?", (project_id,)).fetchone()[0])

# ---- items ------------------------------------------------------

def count_items(conn: sqlite3.Connection) -> int:
    with _db_lock:
        return int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])


def fetch_item(conn: sqlite3.Connection, item_id: str) -> dict | None:
    with _db_lock:
        row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return dict(row) if row else None


def fetch_all_items(conn: sqlite3.Connection) -> list[dict]:
    with _db_lock:
        return [dict(r) for r in conn.execute("SELECT * FROM items ORDER BY created")]


def fetch_items_by_project(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    with _db_lock:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM items WHERE project_id=? ORDER BY created", (project_id,))]


def insert_item(conn: sqlite3.Connection, row: dict) -> None:
    with _db_lock:
        conn.execute(
            "INSERT OR REPLACE INTO items (%s) VALUES (%s)"
            % (",".join(_ITEM_COLS), ",".join(":" + c for c in _ITEM_COLS)), row)
        conn.commit()


def update_item_project(conn: sqlite3.Connection, item_id: str, project_id: str) -> None:
    with _db_lock:
        conn.execute("UPDATE items SET project_id=? WHERE id=?", (project_id, item_id))
        conn.commit()


def delete_item_row(conn: sqlite3.Connection, item_id: str) -> None:
    with _db_lock:
        conn.execute("DELETE FROM items WHERE id=?", (item_id,))
        conn.execute("DELETE FROM item_projects WHERE item_id=?", (item_id,))
        conn.execute("DELETE FROM seg_embeddings WHERE item_id=?", (item_id,))
        conn.execute("DELETE FROM asr_cache WHERE item_id=?", (item_id,))
        conn.commit()


# ---- 回收站（可撤销删除）----------------------------------------
# 删除 = 快照进 deleted_items + 文件移到 workdir/trash/<item_id>/；
# 撤销 = 文件移回 + 快照重插；超期（默认 14 天）启动时清理。崩溃窗口的
# 失败模式与旧行为同级（孤儿文件/缺行），由孤儿清扫兜底。

def trash_item(conn: sqlite3.Connection, item_row: dict, files: list[dict],
               deleted_at: float) -> None:
    """把素材快照进回收站并删除主行（同一事务）。

    ``item_row`` 为 items 表整行（含 extra JSON），``files`` 为
    ``[{"from": 原路径, "to": 回收站路径}]``；item_projects 行在事务内读取
    一并快照，声纹/转写缓存不快照（可再生，restore 后首次重算）。
    """
    with _db_lock:
        proj = conn.execute(
            "SELECT data, segments, speaker_segments FROM item_projects"
            " WHERE item_id=?", (item_row["id"],)).fetchone()
        conn.execute(
            "INSERT OR REPLACE INTO deleted_items"
            " (item_id, payload, project_snapshot, files, deleted_at)"
            " VALUES (?,?,?,?,?)",
            (item_row["id"], json.dumps(item_row, ensure_ascii=False),
             json.dumps(dict(proj), ensure_ascii=False) if proj else None,
             json.dumps(files, ensure_ascii=False), deleted_at))
        conn.execute("DELETE FROM items WHERE id=?", (item_row["id"],))
        conn.execute("DELETE FROM item_projects WHERE item_id=?",
                     (item_row["id"],))
        conn.execute("DELETE FROM seg_embeddings WHERE item_id=?",
                     (item_row["id"],))
        conn.execute("DELETE FROM asr_cache WHERE item_id=?", (item_row["id"],))
        conn.commit()


def trash_files(conn: sqlite3.Connection, item_id: str) -> dict | None:
    """只读：取回收站里该素材的文件映射（不改变任何状态）。

    restore 端点先用它移回文件，再调 ``restore_item``（真正重插主行）——
    ``restore_item`` 会删回收站行，不能调两次。
    """
    with _db_lock:
        row = conn.execute(
            "SELECT files FROM deleted_items WHERE item_id=?",
            (item_id,)).fetchone()
        return json.loads(row["files"]) if row else None


def restore_item(conn: sqlite3.Connection, item_id: str) -> dict | None:
    """从回收站取快照并重插主行；返回 files 映射（调用方先移回文件）。

    返回 None 表示回收站中没有该素材。恢复后声纹/转写缓存为空，属首次重算。
    """
    with _db_lock:
        row = conn.execute(
            "SELECT payload, project_snapshot, files FROM deleted_items"
            " WHERE item_id=?", (item_id,)).fetchone()
        if row is None:
            return None
        item_row = json.loads(row["payload"])
        conn.execute(
            "INSERT OR REPLACE INTO items (%s) VALUES (%s)"
            % (",".join(_ITEM_COLS), ",".join(":" + c for c in _ITEM_COLS)),
            {c: item_row.get(c) for c in _ITEM_COLS})
        if row["project_snapshot"]:
            proj = json.loads(row["project_snapshot"])
            conn.execute(
                "INSERT OR REPLACE INTO item_projects"
                " (item_id, data, segments, speaker_segments) VALUES (?,?,?,?)",
                (item_id, proj.get("data") or "{}", proj.get("segments") or "[]",
                 proj.get("speaker_segments") or "[]"))
        conn.execute("DELETE FROM deleted_items WHERE item_id=?", (item_id,))
        conn.commit()
        return json.loads(row["files"])


def purge_trash(conn: sqlite3.Connection, older_than: float) -> list[str]:
    """删除超期回收站行，返回对应 item_id 列表（调用方负责删文件目录）。"""
    with _db_lock:
        rows = conn.execute(
            "SELECT item_id FROM deleted_items WHERE deleted_at < ?",
            (older_than,)).fetchall()
        for r in rows:
            conn.execute("DELETE FROM deleted_items WHERE item_id=?",
                         (r["item_id"],))
        conn.commit()
    return [r["item_id"] for r in rows]


def insert_training_run(conn: sqlite3.Connection, exp: str, samples: int,
                        cer: float | None, sim: float | None,
                        detail: str | None, meta: str | None = None) -> None:
    """记录一次训练后评估（train_eval.run_eval 的结果）。

    ``meta``：实验血缘 JSON（数据指纹/超参快照/权重路径/git rev/训练时长）。
    """
    with _db_lock:
        conn.execute(
            "INSERT INTO training_runs (exp, time, samples, cer, sim, detail, meta)"
            " VALUES (?,?,?,?,?,?,?)",
            (exp, time.time(), samples, cer, sim, detail, meta))
        conn.commit()


def register_weight(conn: sqlite3.Connection, path: str, exp: str, kind: str,
                    epoch: int | None = None, cer_med: float | None = None,
                    sim: float | None = None, mos: float | None = None,
                    is_best: bool = False) -> None:
    """登记一个权重文件（weight_registry）：评估指标与 best 标记挂在文件上。

    同 path 重复登记 = 更新评估指标/标记（幂等）；标记新 best 前清除同 exp
    旧 best（同一 exp 只有一个推荐版）。
    """
    with _db_lock:
        if is_best:
            conn.execute("UPDATE weight_registry SET is_best=0 WHERE exp=? AND kind=?",
                         (exp, kind))
        conn.execute(
            "INSERT INTO weight_registry (path, exp, kind, epoch, cer_med, sim,"
            " mos, is_best, registered) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(path) DO UPDATE SET cer_med=excluded.cer_med,"
            " sim=excluded.sim, mos=excluded.mos, is_best=excluded.is_best",
            (path, exp, kind, epoch, cer_med, sim, mos,
             1 if is_best else 0, time.time()))
        conn.commit()


def get_best_weight(conn: sqlite3.Connection, exp: str,
                    kind: str | None = None) -> dict | None:
    """推荐版权重（is_best=1）；无则 None。"""
    q = "SELECT * FROM weight_registry WHERE exp=? AND is_best=1"
    args: list = [exp]
    if kind:
        q += " AND kind=?"
        args.append(kind)
    row = conn.execute(q + " ORDER BY registered DESC LIMIT 1", args).fetchone()
    return dict(row) if row else None


def backup_db(workdir: str | Path, keep: int = 5) -> Path | None:
    """滚动备份 voicecut.db 到 workdir/backups/（sqlite backup API，一致性快照）。

    进程首次 get_conn 时调用（= 每次服务启动备份一次）；pytest 环境跳过
    （见 get_conn）。保留最近 ``keep`` 份。
    """
    src = _conns.get(str(Path(workdir).resolve()))
    if src is None:
        return None
    bdir = Path(workdir) / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    dest = bdir / f"voicecut-{time.strftime('%Y%m%d-%H%M%S')}.db"
    try:
        dst = sqlite3.connect(str(dest))
        with _db_lock:
            src.backup(dst)
        dst.close()
    except sqlite3.Error:
        return None
    backups = sorted(bdir.glob("voicecut-*.db"))
    for old in backups[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def cleanup_orphan_files(workdir: str | Path, min_age: float = 3600.0) -> list[Path]:
    """清扫 workdir/items 下不被任何素材行引用的孤儿 wav（mtime 超过 min_age）。

    针对「register 前写盘后异常」等历史残留；min_age 避免误删正在导入、
    尚未登记的新文件。返回已删除的文件列表。
    """
    conn = get_conn(workdir)
    known: set[str] = set()
    for r in exec_query(conn, "SELECT wav_path, preview_mp4, source FROM items"):
        for v in (r["wav_path"], r["preview_mp4"], r["source"]):
            if v:
                known.add(str(Path(v).resolve()).lower())
    removed: list[Path] = []
    items_dir = Path(workdir) / "items"
    if not items_dir.exists():
        return removed
    now = time.time()
    for p in items_dir.glob("*.wav"):
        if str(p.resolve()).lower() in known:
            continue
        try:
            if now - p.stat().st_mtime < min_age:
                continue
            p.unlink()
            removed.append(p)
        except OSError:
            continue
    return removed


# ---- item_projects (per-item snapshots) -------------------------

def fetch_project(conn: sqlite3.Connection, item_id: str) -> str | None:
    """返回 data 列 JSON（向后兼容，供旧调用/测试使用）。"""
    with _db_lock:
        row = conn.execute(
            "SELECT data FROM item_projects WHERE item_id=?", (item_id,)).fetchone()
        return row["data"] if row else None


def fetch_project_columns(conn: sqlite3.Connection, item_id: str) -> tuple[str, str, str] | None:
    """返回 (data, segments, speaker_segments) 三列原始 JSON；无记录返回 None。"""
    with _db_lock:
        row = conn.execute(
            "SELECT data, segments, speaker_segments FROM item_projects WHERE item_id=?",
            (item_id,)).fetchone()
        return (row["data"], row["segments"], row["speaker_segments"]) if row else None


def upsert_project(conn: sqlite3.Connection, item_id: str, data: str, *,
                   segments: str | None = None,
                   speaker_segments: str | None = None) -> None:
    """写入 per-item 项目数据；segments/speaker_segments 独立列（不传则保留原值）。"""
    if segments is None and speaker_segments is None:
        sql = ("INSERT INTO item_projects (item_id, data) VALUES (?, ?) "
               "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data")
        params = (item_id, data)
    elif segments is None:
        sql = ("INSERT INTO item_projects (item_id, data, speaker_segments) VALUES (?, ?, ?) "
               "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data, speaker_segments=excluded.speaker_segments")
        params = (item_id, data, speaker_segments)
    elif speaker_segments is None:
        sql = ("INSERT INTO item_projects (item_id, data, segments) VALUES (?, ?, ?) "
               "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data, segments=excluded.segments")
        params = (item_id, data, segments)
    else:
        sql = ("INSERT INTO item_projects (item_id, data, segments, speaker_segments) VALUES (?, ?, ?, ?) "
               "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data, segments=excluded.segments, "
               "speaker_segments=excluded.speaker_segments")
        params = (item_id, data, segments, speaker_segments)
    with _db_lock:
        conn.execute(sql, params)
        conn.commit()


def delete_project_row(conn: sqlite3.Connection, item_id: str) -> None:
    with _db_lock:
        conn.execute("DELETE FROM item_projects WHERE item_id=?", (item_id,))
        conn.commit()


# ---- legacy migration (pre-SQLite JSON layout) -------------------

def _legacy_num(stem: str) -> int | None:
    if not (stem.startswith("m") and stem[1:].isdigit()):
        return None
    try:
        return int(stem[1:])
    except ValueError:
        return None


def migrate_legacy(workdir: Path, conn: sqlite3.Connection) -> None:
    """One-time best-effort import of the legacy JSON layout (empty DB only)."""
    with _db_lock:
        if count_items(conn) > 0:
            return
        items_dir = workdir / "items"
        if not items_dir.is_dir():
            return
        wavs = sorted(items_dir.glob("*.wav"))
        if not wavs:
            return
        from app.ffmpeg_util import media_duration  # lazy: needs ffmpeg
        rows: list[dict[str, Any]] = []
        projs: list[tuple[str, str]] = []
        pool: list[dict[str, Any]] = []
        pid = ensure_default_project(conn)
        for wav in wavs:
            num = _legacy_num(wav.stem)
            if num is None:
                continue
            new_id = f"m-{uuid.uuid4().hex[:10]}"
            duration = 0.0
            try:
                duration = float(media_duration(wav) or 0)
            except Exception:
                pass
            extra: dict[str, Any] = {}
            preview = items_dir / f"{wav.stem}.preview.mp4"
            if not preview.exists():
                preview = None
            srt = items_dir / f"{wav.stem}.srt"
            if srt.exists():
                extra["subs_file"] = str(srt)
            rows.append({
                "id": new_id, "project_id": pid, "name": wav.stem, "kind": "audio",
                "wav_path": str(wav), "preview_mp4": str(preview) if preview else None,
                "source": "", "derived_from": None, "duration": duration,
                "sample_rate": 48000, "created": wav.stat().st_mtime,
                "extra": json.dumps(extra, ensure_ascii=False),
            })
            legacy_item = f"m{num + 1:04d}"
            proj_file = workdir / "projects" / f"{legacy_item}.json"
            if proj_file.exists():
                try:
                    data = json.loads(proj_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        chars = data.get("characters") or []
                        if isinstance(chars, list):
                            for c in chars:
                                if isinstance(c, dict) and c.get("id"):
                                    c = dict(c)
                                    c["speakerLabels"] = [
                                        f"{new_id}:{lb}" for lb in (c.get("speakerLabels") or [])]
                                    pool.append(c)
                        data.pop("characters", None)
                        data.setdefault("segments", [])
                        data.setdefault("speaker_segments", [])
                        projs.append((new_id, json.dumps(data, ensure_ascii=False)))
                except Exception:
                    pass
        if not rows:
            return
        try:
            conn.execute("BEGIN")
            conn.executemany(
                "INSERT INTO items (%s) VALUES (%s)"
                % (",".join(_ITEM_COLS), ",".join(":" + c for c in _ITEM_COLS)), rows)
            conn.executemany("INSERT INTO item_projects (item_id, data) VALUES (?, ?)", projs)
            if pool:
                rec = fetch_project_record(conn, pid) or {"extra": "{}"}
                try:
                    extra = json.loads(rec["extra"] or "{}")
                except Exception:
                    extra = {}
                if not isinstance(extra, dict):
                    extra = {}
                extra["characters"] = pool
                conn.execute(
                    "UPDATE projects SET extra=?, updated=? WHERE id=?",
                    (json.dumps(extra, ensure_ascii=False), time.time(), pid))
            conn.commit()
        except Exception:
            conn.rollback()
