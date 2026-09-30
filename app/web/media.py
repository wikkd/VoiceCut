"""素材 / 导入 / 流式 / 清洗 / 转写 / 训练集导出 路由（Blueprint）。"""
from __future__ import annotations

import concurrent.futures
import shutil
import time
import uuid
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from app import dataset as dataset_mod
from app import db as db_mod
from app import denoise as denoise_mod
from app import project as project_mod
from app import remote as remote_mod
from app import separate as separate_mod
from app import subtitles as subtitles_mod
from app import transcribe as transcribe_mod
from app import voice_quality as vq_mod
from app.asr_cache import AsrCache
from app.audio_ops import compute_peaks, read_wav
from app.ffmpeg_util import export_segment, extract_audio, remux_preview, trim_silence
from app.media_store import MediaItem
from app.streaming import stream_file
from app.tasks import TaskCancelled

bp = Blueprint("media", __name__)

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".webm", ".ts", ".m4v"}
AUDIO_EXTS = {".wav", ".mp3", ".flac", ".aac", ".ogg", ".m4a", ".opus"}


def ctx():
    return current_app.extensions["vc_ctx"]


@bp.get("/api/items")
def list_items() -> object:
    c = ctx()
    project_id = request.args.get("project_id") or None
    items = c.store.by_project(project_id) if project_id else c.store.all()
    return jsonify([c.item_json(i) for i in items])


@bp.delete("/api/items/<item_id>")
def delete_item(item_id: str) -> object:
    """删除素材 = 移入回收站（可撤销）。

    快照进 deleted_items 表 + 文件移到 workdir/trash/<item_id>/（而不是直接
    unlink），demucs 中间目录直接删除（可由重新分离再生，不值得占回收站）。
    撤销走 POST /api/items/<item_id>/restore；超期回收站启动时清理。
    """
    c = ctx()
    item = c.store.get(item_id)
    if item is None:
        return jsonify({"error": "素材不存在"}), 404
    files = _move_item_files_to_trash(c, item)
    c.store.remove_to_trash(item_id, files)
    shutil.rmtree(c.cfg.workdir / "demucs" / item_id, ignore_errors=True)
    return jsonify({"ok": True, "restorable": True,
                    "files": len(files)})


@bp.post("/api/items/<item_id>/restore")
def restore_item(item_id: str) -> object:
    """从回收站恢复素材：文件移回原位 + 快照重插（声纹/转写缓存重新计算）。"""
    c = ctx()
    conn = db_mod.get_conn(c.cfg.workdir)
    files = db_mod.trash_files(conn, item_id)
    if files is None:
        return jsonify({"error": "回收站中不存在（可能已超期清理）"}), 404
    missing = []
    for f in files:
        src, dst = Path(f["to"]), Path(f["from"])
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        elif not dst.exists():
            missing.append(dst.name)
    c.store.restore_from_db(item_id)
    return jsonify({"ok": True, "missing_files": missing})


_TRASH_TTL = 14 * 86400.0


def _move_item_files_to_trash(c, item: MediaItem) -> list[dict]:
    """把素材工作文件移进 workdir/trash/<item_id>/，返回移动映射。

    尽力而为：单个文件移动失败不阻断删除（退化为旧行为的孤儿文件，
    由启动孤儿清扫兜底）。wav/预览/字幕/来源副本（限 workdir 内）都进回收站。
    """
    paths: list[Path] = []
    for p in (item.wav_path, item.preview_mp4):
        if p:
            paths.append(Path(p))
    f = item.extra.get("subs_file")
    if f:
        paths.append(Path(f))
    src = Path(item.source) if item.source else None
    wd = Path(c.cfg.workdir).resolve()
    if src and src.exists() and src.resolve().is_relative_to(wd) \
            and src not in paths:
        paths.append(src)
    tdir = wd / "trash" / item.id
    moved: list[dict] = []
    for p in paths:
        try:
            if not p.exists() or not p.resolve().is_relative_to(wd):
                continue
            tdir.mkdir(parents=True, exist_ok=True)
            dest = tdir / p.name
            if dest.exists():
                continue
            p.rename(dest)
            moved.append({"from": str(p), "to": str(dest)})
        except OSError:
            continue
    return moved


@bp.post("/api/items/<item_id>/rename")
def api_item_rename(item_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "名称为空"}), 400
    item = c.store.require(item_id)
    item.name = name
    c.store.persist(item)
    return jsonify(c.item_json(item))


# ── 导入 ─────────────────────────────────────────────────

@bp.post("/api/import")
def api_import() -> object:
    c = ctx()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "缺少文件"}), 400
    filename = Path(f.filename).name
    ext = Path(filename).suffix.lower()
    upload_dir = c.cfg.workdir / "imports"
    upload_dir.mkdir(parents=True, exist_ok=True)
    raw_path = upload_dir / (uuid.uuid4().hex + ext)
    f.save(str(raw_path))
    project_id = request.form.get("project_id") or ""
    tid = c.tasks.submit(_import_worker, c, raw_path, filename, project_id, kind="import")
    return jsonify({"task_id": tid, "name": filename})


def _import_worker(c, raw_path: Path, filename: str, project_id: str = "") -> dict:
    raw_path = Path(raw_path)
    stem = Path(filename).stem or "voicecut"
    ext = raw_path.suffix.lower()
    kind = "video" if ext in VIDEO_EXTS else "audio"
    items_dir = c.cfg.workdir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)

    item_id = c.store.new_id()
    wav = items_dir / f"{item_id}.wav"
    # 视频导入时 抽音频 / 转预览 / 提内嵌字幕 三路并行（只读同一源文件，互不干扰）
    preview = None
    subs_file = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f_extract = ex.submit(extract_audio, raw_path, wav,
                              sample_rate=48000, channels=1)
        f_preview = f_subs = None
        if kind == "video":
            f_preview = ex.submit(remux_preview, raw_path,
                                  items_dir / f"{item_id}.preview.mp4")
            f_subs = ex.submit(subtitles_mod.extract_embedded_subtitles,
                               raw_path, items_dir / f"{item_id}.srt")
        f_extract.result()  # 抽音频失败则整体失败（保持原行为）
        if f_preview is not None:
            try:
                preview = f_preview.result()
            except Exception:  # noqa: BLE001
                preview = None
        if f_subs is not None:
            try:
                subs_file = f_subs.result()
            except Exception:  # noqa: BLE001
                subs_file = None
    item = c.register_item(item_id=item_id, wav=wav, preview=preview, name=stem,
                           kind=kind, source=str(raw_path),
                           project_id=project_id or None)
    c.log.info("imported %s -> %s (%s, project=%s)", filename, item.id, kind,
               item.project_id or "-")
    if subs_file:
        item.extra["subs_file"] = str(subs_file)
        c.store.persist(item)
    result = {"item_id": item.id, "item": c.item_json(item)}
    auto_tid = _auto_analyze_after_import(c, item.project_id or "")
    if auto_tid:
        result["auto_task_id"] = auto_tid
    return result


def _auto_analyze_after_import(c, project_id: str) -> str | None:
    """导入完成后自动触发项目级分析（缺字幕先 Whisper 生成，再做说话人识别）。"""
    from app.web.projects import submit_project_analyze  # 延迟导入避免 Blueprint 循环依赖
    return submit_project_analyze(c, project_id)


# ── 流式 / 波形 ───────────────────────────────────────────

@bp.get("/api/audio/<item_id>")
def api_audio(item_id: str) -> object:
    item = ctx().store.require(item_id)
    if not item.wav_path.exists():
        return jsonify({"error": "missing"}), 404
    return stream_file(item.wav_path)


@bp.get("/api/video/<item_id>")
def api_video(item_id: str) -> object:
    item = ctx().store.require(item_id)
    if not item.preview_mp4 or not item.preview_mp4.exists():
        return jsonify({"error": "no video"}), 404
    return stream_file(item.preview_mp4)


@bp.get("/api/peaks/<item_id>")
def api_peaks(item_id: str) -> object:
    c = ctx()
    item = c.store.require(item_id)
    peaks = item.extra.get("peaks")
    if not peaks:
        peaks = compute_peaks(item.wav_path)
        # 回写缓存：否则每次请求都重算（百 ms 级）
        item.extra["peaks"] = peaks
        c.store.persist(item)
    return jsonify({"id": item.id, "duration": item.duration,
                    "sample_rate": item.sample_rate, "peaks": peaks})


# ── 导出 ─────────────────────────────────────────────────

@bp.post("/api/export")
def api_export() -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    item_id = body.get("item_id")
    if not item_id:
        return jsonify({"error": "缺少 item_id"}), 400
    item = c.store.require(item_id)
    start = float(body.get("start", 0))
    end = float(body.get("end", item.duration))
    fmt = (body.get("format") or "wav").lower()
    sr = int(body.get("sample_rate", 32000))
    if fmt not in ("wav", "mp3"):
        return jsonify({"error": "仅支持 wav/mp3"}), 400
    ext = "wav" if fmt == "wav" else "mp3"
    codec = "pcm_s16le" if ext == "wav" else "libmp3lame"
    if end - start <= 0:
        return jsonify({"error": "无效选区"}), 400

    # 输出目录: 本地素材→源文件目录; B站/派生→workdir/exports
    src = Path(item.source) if item.source else None
    if src and src.exists():
        out_dir = src.parent
    else:
        out_dir = c.cfg.workdir / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)

    base = Path(item.name).stem or "voicecut"
    fname = f"{base}_{c.fmt_ts(start)}-{c.fmt_ts(end)}.{ext}"
    path = c.unique_path(out_dir / fname)
    export_segment(item.wav_path, path, start, end, sample_rate=sr, codec=codec)

    dl_key = c.register_download(path)
    return jsonify({"name": path.name, "path": str(path),
                    "download_url": f"/api/files/{dl_key}"})


@bp.get("/api/files/<name>")
def api_files(name: str) -> object:
    c = ctx()
    c.prune_downloadable()
    with c.dl_lock:
        rec = c.downloadable.get(name)
    path = rec["path"] if rec else None
    if not path or not path.exists():
        return jsonify({"error": "not found"}), 404
    resp = stream_file(path)
    resp.headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    return resp


# ── 清洗 ─────────────────────────────────────────────────

@bp.post("/api/denoise")
def api_denoise() -> object:
    c = ctx()
    item = c.store.require(request.get_json(force=True).get("item_id"))
    tid = c.tasks.submit(_denoise_worker, c, item)
    return jsonify({"task_id": tid})


def _denoise_worker(c, src_item: MediaItem) -> dict:
    items_dir = c.cfg.workdir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    item_id = c.store.new_id()
    out = items_dir / f"{item_id}.wav"
    denoise_mod.denoise_wav(src_item.wav_path, out, stationary=True, prop_decrease=0.75)
    item = c.register_item(item_id=item_id, wav=out, name=f"{src_item.name}_降噪",
                           kind="denoised", source=str(out), derived_from=src_item.id,
                           project_id=src_item.project_id or None)
    return {"item_id": item.id, "item": c.item_json(item)}


@bp.post("/api/separate")
def api_separate() -> object:
    c = ctx()
    item = c.store.require(request.get_json(force=True).get("item_id"))
    # 提交期预路由（docs/HANDOVER-MAC-WORKER.md §4.3）：gpu 道已存在真实积压
    # 或主机 GPU 高占用（route_separate 内双触发）且 Mac 可用 → 任务放 cpu 道
    # （不排本机 GPU 队），起飞后即飞 Mac；执行期钩子会再做一次健康复核，
    # Mac 中途失联仍全量回落本地。健康探测 ≤3s 且带 TTL 缓存、GPU 占用走后台
    # 采样快照，都不会拖住 HTTP 线程。
    _pre = remote_mod.route_separate(c.tasks.backlog("gpu")) is not None
    tid = c.tasks.submit(_separate_worker, c, item, gpu=not _pre)
    return jsonify({"task_id": tid})


def _separate_worker(c, src_item: MediaItem) -> dict:
    out_dir = c.cfg.workdir / "demucs" / src_item.id
    tid = c.tasks.current_task_id()
    res = separate_mod.run_separation(
        src_item.wav_path, out_dir, device="auto",
        task_id=tid, tasks=c.tasks,
    )
    items_dir = c.cfg.workdir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)

    def _reg(path: Path, label: str, kind: str) -> MediaItem:
        item_id = c.store.new_id()
        wav = items_dir / f"{item_id}.wav"
        extract_audio(path, wav, sample_rate=48000, channels=1)  # 统一工作格式
        return c.register_item(item_id=item_id, wav=wav, name=f"{src_item.name}_{label}",
                               kind=kind, source=str(wav), derived_from=src_item.id,
                               project_id=src_item.project_id or None)

    vocal = _reg(Path(res["vocals"]), "人声", "vocal")
    inst = _reg(Path(res["no_vocals"]), "伴奏", "instrumental")
    return {"item_ids": [vocal.id, inst.id],
            "items": [c.item_json(vocal), c.item_json(inst)]}


@bp.post("/api/trim")
def api_trim() -> object:
    c = ctx()
    item = c.store.require(request.get_json(force=True).get("item_id"))
    tid = c.tasks.submit(_trim_worker, c, item)
    return jsonify({"task_id": tid})


def _trim_worker(c, src_item: MediaItem) -> dict:
    items_dir = c.cfg.workdir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    item_id = c.store.new_id()
    out = items_dir / f"{item_id}.wav"
    trim_silence(src_item.wav_path, out, sample_rate=48000)
    item = c.register_item(item_id=item_id, wav=out, name=f"{src_item.name}_去静音",
                           kind="trimmed", source=str(out), derived_from=src_item.id,
                           project_id=src_item.project_id or None)
    return {"item_id": item.id, "item": c.item_json(item)}


# ── 转写 / 训练集 ─────────────────────────────────────────

@bp.post("/api/transcribe")
def api_transcribe() -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    item = c.store.require(body.get("item_id"))
    segs = body.get("segments") or []
    model = body.get("model") or "medium"
    if model not in ("medium", "large-v3"):
        return jsonify({"error": "仅支持 medium / large-v3"}), 400
    if not segs:
        return jsonify({"error": "无片段"}), 400
    tid = c.tasks.submit(_transcribe_worker, c, item, segs, model, gpu=True,
                         kind="transcribe",
                         resume={"item_id": item.id, "segs": segs,
                                 "model": model})
    return jsonify({"task_id": tid})


def _transcribe_worker(c, item: MediaItem, segs: list, model: str) -> dict:
    tid = c.tasks.current_task_id()
    clips = [(float(s["start"]), float(s["end"])) for s in segs]
    texts = transcribe_mod.transcribe_clips_full(
        item.wav_path, clips, language="ja", model=model,
        progress_cb=lambda p: c.tasks.update(tid, progress=p, message=f"转写 {p*100:.0f}%"),
        cancelled_cb=lambda: c.tasks.cancelled(tid),
        cache=AsrCache(c.cfg.workdir), item_id=item.id)
    return {"texts": texts}


@bp.post("/api/dataset/export")
def api_dataset_export() -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    speaker = body.get("speaker") or "speaker"
    language = body.get("language") or "JP"
    out_dir = body.get("out_dir")

    if body.get("project_id"):
        clips = body.get("clips") or []
        if not clips:
            return jsonify({"error": "无片段"}), 400
        sources: dict[str, str | Path] = {
            i.id: i.wav_path for i in c.store.by_project(body["project_id"])
        }
        ds_segs = [
            dataset_mod.DatasetSegment(
                item_id=(s.get("item_id") or ""),
                start=float(s["start"]), end=float(s["end"]),
                text=(s.get("text") or "").strip(),
                language=(s.get("language") or language),
                speaker=(s.get("speaker") or speaker),
                score=(float(s["q"]) if s.get("q") is not None else None),
                locked=bool(s.get("locked")),
            )
            for s in clips
        ]
        out_dir = out_dir or str(c.cfg.workdir / "datasets" / f"{body['project_id']}_{int(time.time())}")
        layout = body.get("layout") or "flat"
        val_ratio = float(body.get("val_ratio") or 0.0)
        min_score = float(body.get("min_score") or 0.0)
        tid = c.tasks.submit(_dataset_worker, c, sources, ds_segs, Path(out_dir),
                             layout, val_ratio, min_score)
        return jsonify({"task_id": tid})

    item = c.store.require(body.get("item_id"))
    segs = body.get("segments") or []
    if not segs:
        return jsonify({"error": "无片段"}), 400
    out_dir = out_dir or str(c.cfg.workdir / "datasets" / f"{item.id}_{int(time.time())}")
    ds_segs = [
        dataset_mod.DatasetSegment(
            start=float(s["start"]), end=float(s["end"]),
            text=(s.get("text") or "").strip(),
            language=(s.get("language") or language),
            speaker=(s.get("speaker") or speaker),
        )
        for s in segs
    ]
    tid = c.tasks.submit(_dataset_worker, c, item.wav_path, ds_segs, Path(out_dir))
    return jsonify({"task_id": tid})


def _dataset_worker(c, sources, ds_segs: list, out_dir: Path,
                    layout: str = "flat", val_ratio: float = 0.0,
                    min_score: float = 0.0) -> dict:
    tid = c.tasks.current_task_id()
    return dataset_mod.export_dataset(sources, ds_segs, out_dir,
                                      tasks=c.tasks, task_id=tid,
                                      layout=layout, val_ratio=val_ratio,
                                      min_score=min_score)


# ── 清晰度打分 ───────────────────────────────────────────

@bp.post("/api/quality/scan")
def api_quality_scan() -> object:
    """项目内全部片段做人声清晰度打分，结果写回 seg["q"]（0~100）。

    打分只读音频、不改文本/角色，对 locked 片段同样适用。
    """
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id")
    if not project_id or db_mod.fetch_project_record(
            db_mod.get_conn(c.cfg.workdir), project_id) is None:
        return jsonify({"error": "project not found"}), 404
    tid = c.tasks.submit(_quality_scan_worker, c, project_id)
    return jsonify({"task_id": tid})


def _quality_scan_worker(c, project_id: str) -> dict:
    tid = c.tasks.current_task_id()
    items = [it for it in c.store.by_project(project_id)
             if it.wav_path and Path(it.wav_path).exists()]
    total = 0
    for it in items:
        total += len(project_mod.load_project(c.cfg.workdir, it.id)["segments"])
    if not total:
        return {"scored": 0, "items": [], "avg": None}
    done = 0
    scored = 0
    q_sum = 0.0
    items_out = []
    for it in items:
        if c.tasks.cancelled(tid):
            raise TaskCancelled()
        pj = project_mod.load_project(c.cfg.workdir, it.id)
        if not pj["segments"]:
            continue
        try:
            data, sr = read_wav(it.wav_path)
        except Exception:
            continue
        n = data.shape[0]
        changed = False
        for seg in pj["segments"]:
            s = max(0, int(float(seg.get("start", 0)) * sr))
            e = min(int(float(seg.get("end", 0)) * sr), n)
            res = (vq_mod.score_clip_data(data[s:e], sr) if e > s
                   else {"q": 0.0})
            seg["q"] = res["q"]
            q_sum += res["q"]
            scored += 1
            changed = True
        done += len(pj["segments"])
        if changed:
            project_mod.save_project(c.cfg.workdir, it.id, pj)
        items_out.append({"id": it.id, "count": len(pj["segments"])})
        c.tasks.update(tid, progress=done / total,
                       message=f"清晰度打分 {done}/{total}")
    return {"scored": scored, "items": items_out,
            "avg": round(q_sum / scored, 1) if scored else None}
