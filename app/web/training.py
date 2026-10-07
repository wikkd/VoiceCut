"""GPT-SoVITS 训练交付路由（Blueprint）。"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request, send_from_directory

from app import db as db_mod
from app import denoise as denoise_mod
from app import gptsovits as gptsovits_mod
from app import indextts as indextts_mod
from app import project as project_mod
from app import remote as remote_mod
from app import separate as separate_mod
from app import speakers as speakers_mod
from app import train_eval, trainprep
from app import transcribe as transcribe_mod
from app import voice_quality as vq_mod
from app.asr_cache import AsrCache
from app.ffmpeg_util import extract_audio
from app.tasks import TaskCancelled
from app.web.context import TRAINING_STATUS_TTL
from app.web.media import _move_item_files_to_trash

bp = Blueprint("training", __name__)

# 日志尾部读取上限：训练日志在 S2/S1 阶段能涨到几十 MB（tqdm/lightning 的进度条
# 行占 95%），而页面每 2.5s 轮询一次——全量 read_text + splitlines 每次约 0.2s
# CPU 且拿不到一点新信息（实测 32MB/41.7 万行）。只 seek 到文件尾读固定字节。
LOG_TAIL_BYTES = 1 << 19      # 512 KiB
LOG_TAIL_LINES = 2000


def log_tail(path: Path, max_lines: int = LOG_TAIL_LINES,
             max_bytes: int = LOG_TAIL_BYTES) -> tuple[str, bool]:
    """读日志文件尾部若干行；返回 (文本, 是否被截断)。"""
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        raw = f.read()
    truncated = size > max_bytes
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        text = text.split("\n", 1)[-1]     # 首行可能被切在半截，丢掉
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    return "\n".join(lines), truncated


def ctx():
    return current_app.extensions["vc_ctx"]


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _auto_line_lang(text: str, fallback: str) -> str:
    """混合批量逐句语言判定：无假名有汉字→zh；有假名→ja；其余（拉丁等）
    回落 batch 级 text_lang。与 train_eval.chars_per_sec 同判别特征。"""
    import re as _re

    t = text or ""
    has_kana = bool(_re.search(r"[\u3040-\u30ff\u31f0-\u31ff]", t))
    has_han = bool(_re.search(r"[\u3400-\u9fff\uf900-\ufaff]", t))
    if has_han and not has_kana:
        return "zh"
    if has_kana:
        return "ja"
    return fallback


def _resolve_engine(engine, text_lang: str) -> str:
    """引擎分派：auto 按合成文本语言（中文→IndexTTS 母语韵律，日/英→GPT-SoVITS
    本尊音色）；显式 gptsovits/indextts 直接用。indextts 未部署时报错而非静默回落。"""
    engine = (engine or "auto").lower()
    if engine == "auto":
        engine = "indextts" if text_lang == "zh" else "gptsovits"
    if engine == "indextts" and not indextts_mod.settings_ready({}):
        raise RuntimeError("IndexTTS 未部署（index-tts/ 缺失），请选「仅 GPT-SoVITS」或完成部署")
    return engine


def _infer_weights(c, exp: str) -> "dict | None":
    try:
        from app.db import get_best_weight, get_conn

        conn = get_conn(c.cfg.workdir)
        picks = {}
        for kind in ("gpt", "sovits"):
            row = get_best_weight(conn, exp, kind)
            if not row:
                return None
            p = Path(row["path"])
            if not p.is_absolute():
                p = _REPO_ROOT / p
            if not p.exists():
                return None
            picks[kind] = str(p)
        return picks
    except Exception:  # noqa: BLE001
        return None


@bp.get("/api/training/config")
def api_training_config_get() -> object:
    return jsonify({"settings": gptsovits_mod.load_settings(ctx().cfg.workdir)})


@bp.post("/api/training/config")
def api_training_config_save() -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    data = body.get("settings") or body
    try:
        merged = gptsovits_mod.save_settings(c.cfg.workdir, data)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400
    return jsonify({"settings": merged})


def _git_rev() -> str:
    """当前代码 git 短 rev（实验血缘用）；非 git 环境/失败返回 ''。"""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                           capture_output=True, timeout=8, cwd=Path(__file__).parent)
        if r.returncode == 0:
            return r.stdout.decode().strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _role_names(c, role_id: str) -> list[str]:
    """角色及其别名（供评估分层识别「含人名句」）。拿不到就 []（分层退化为三层）。"""
    try:
        project_id = c.default_project_id()
        for ch in c.project_pool(project_id):
            if ch.get("id") == role_id:
                names = [ch.get("name") or ""]
                for v in (ch.get("aliases") or []):
                    names.append(v)
                return [n for n in names if n]
    except Exception:  # noqa: BLE001
        pass
    return []


def _auto_pick_best(settings, c, role_id: str, exp: str,
                    current: dict, log) -> None:
    """③ 训后自动选版：对每档 (GPT eN, SoVITS eN) 权重配对跑同一评估，CER
    中位最低的档标记为推荐版（best_epoch 写 training_runs 备注）。

    S1 每 epoch 存 ckpt、S2 每 5 epoch 存 pth，天然成档。档数多时评估耗时
    线性放大（每档 30 条合成 ~6-10 分钟 GPU），所以：只评「当前档 ± 每 5 轮
    间隔」的候选集，上限 6 档；超过时均匀抽样。CER 中位并列时取 MOS 高者。
    失败只记日志——选版是增值服务，绝不拖垮训练交付。
    """
    try:
        pairs = train_eval.list_weight_pairs(settings, exp)
        if len(pairs) <= 1:
            return  # 单档无可比性，当前评估即结论
        cur_g = current.get("weights") or {}
        cur_key = (cur_g.get("gpt"), cur_g.get("sovits"))
        cands = [p for p in pairs if (p["gpt"], p["sovits"]) != cur_key]
        if len(cands) > 6:
            step = max(1, len(cands) // 6)
            cands = cands[::step][:6]
        log(f"自动选版：另有 {len(cands)} 档权重候选，逐档评估（每档 ~{len(current.get('lines') or [])} 条）")
        results = [{"epoch": current.get("weights", {}).get("epoch"),
                    "cer_med": current.get("cer_med"),
                    "mos": current.get("mos"),
                    "summary": current}]
        for p in cands:
            try:
                r = train_eval.run_eval(settings, exp, workdir=c.cfg.workdir,
                                        log=log, limit=30,
                                        weights={"epoch": p["epoch"],
                                                 "gpt": p["gpt"],
                                                 "sovits": p["sovits"]},
                                        names=_role_names(c, role_id))
                if r:
                    results.append({"epoch": p["epoch"], "cer_med": r.get("cer_med"),
                                    "mos": r.get("mos"), "summary": r})
                    log(f"档 e{p['epoch']}：CER 中位 {(r.get('cer_med') or 0) * 100:.1f}% · "
                        f"MOS {r.get('mos') or 0:.2f}")
            except Exception as exc:  # noqa: BLE001
                log(f"档 e{p['epoch']} 评估失败跳过：{exc}")
        scored = [r for r in results if r.get("cer_med") is not None]
        if len(scored) < 2:
            log("自动选版：可用档不足，维持当前权重")
            return
        scored.sort(key=lambda r: (r["cer_med"], -(r.get("mos") or 0)))
        best = scored[0]
        log("自动选版结论：推荐 e%s（CER 中位 %.1f%%）；%s"
            % (best["epoch"], best["cer_med"] * 100,
               " · ".join(f"e{r['epoch']}={r['cer_med'] * 100:.1f}%"
                          for r in scored[1:4])))
        try:
            conn = db_mod.get_conn(c.cfg.workdir)
            db_mod.insert_training_run(
                conn, f"{exp}-best", best["summary"].get("samples") or 0,
                best["summary"].get("cer"), best["summary"].get("sim"),
                json.dumps({"best_epoch": best["epoch"],
                            "candidates": [{k: r[k] for k in ("epoch", "cer_med", "mos")}
                                           for r in scored],
                            "lines": best["summary"].get("lines") or []},
                           ensure_ascii=False),
                meta=json.dumps({"kind": "auto_best_pick",
                                 "best_epoch": best["epoch"],
                                 "exp": exp,
                                 "git_rev": _git_rev()},
                                ensure_ascii=False))
            # 权重登记：best 档的 gpt/sovits 路径 ↔ 评估指标挂链
            pairs = train_eval.list_weight_pairs(settings, exp)
            by_epoch = {p["epoch"]: p for p in pairs}
            sel = by_epoch.get(best["epoch"])
            if sel:
                db_mod.register_weight(conn, sel["gpt"], exp, "gpt",
                                       epoch=best["epoch"],
                                       cer_med=best["cer_med"],
                                       mos=best.get("mos"), is_best=True)
                db_mod.register_weight(conn, sel["sovits"], exp, "sovits",
                                       epoch=best["epoch"],
                                       cer_med=best["cer_med"],
                                       mos=best.get("mos"), is_best=True)
                log(f"推荐版权重已登记：e{best['epoch']}")
            # 未选中的候选档也登记（is_best=0），评估指标不丢
            for r in scored:
                if r["epoch"] == best["epoch"] or r["epoch"] is None:
                    continue
                p = by_epoch.get(r["epoch"])
                if p and r.get("summary", {}).get("weights"):
                    db_mod.register_weight(conn, p["gpt"], exp, "gpt",
                                           epoch=r["epoch"], cer_med=r["cer_med"],
                                           mos=r.get("mos"))
                    db_mod.register_weight(conn, p["sovits"], exp, "sovits",
                                           epoch=r["epoch"], cer_med=r["cer_med"],
                                           mos=r.get("mos"))
        except Exception as exc:  # noqa: BLE001
            log(f"选版结论入库失败：{exc}")
    except Exception as exc:  # noqa: BLE001
        log(f"自动选版失败（不影响训练产物）：{exc}")


def _heal_training_locks(c) -> None:
    """清掉 training_tasks 里的死锁（原位自愈）。

    排队中的训练被取消（worker 没开跑，finally 清锁没机会执行）、恢复路径的
    pending 占位未替换等，都会让角色锁残留——「开始训练」按钮从此显示训练中
    不可点。任务查无或已终态即视为死锁；``pending`` 占位是提交线程的毫秒级
    中间态，保留（提交失败由 except 分支清）。
    """
    live: dict[str, str] = {}
    for rid, tid in list(c.training_tasks.items()):
        if tid == "pending":
            live[rid] = tid  # 提交线程的毫秒级占位，原样保留（提交失败由 except 清）
            continue
        t = c.tasks.get(tid)
        if t is not None and t.get("status") in ("pending", "running"):
            live[rid] = tid
    if len(live) != len(c.training_tasks):
        with c.training_lock:
            c.training_tasks.clear()
            c.training_tasks.update(live)


@bp.get("/api/training/status")
def api_training_status() -> object:
    c = ctx()
    project_id = request.args.get("project_id") or c.default_project_id()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    pool_chars = c.project_pool(project_id)
    _heal_training_locks(c)
    # 角色池进签名：素材筛选（train_exclude）/exp 改动立即失效缓存，
    # 否则勾选后 4s TTL 内读到旧统计
    _sig = json.dumps({
        "pid": project_id,
        "settings": settings,
        "pool": pool_chars,
        "training": dict(c.training_tasks),
        "running": [(t["id"], t["status"]) for t in c.tasks.all()],
    }, sort_keys=True, default=str)
    now = time.time()
    if (c.training_status_cache["key"] == _sig
            and now - c.training_status_cache["ts"] < TRAINING_STATUS_TTL
            and c.training_status_cache["data"] is not None):
        return jsonify(c.training_status_cache["data"])
    roles = []
    for ch in pool_chars:
        try:
            excluded = set(ch.get("train_exclude") or [])
            segs, _sources, majority_lang = c.role_clips(
                project_id, ch["id"], exclude_items=excluded)
            total_dur = sum(float(s.end) - float(s.start) for s in segs)
            exp = c.role_exp(settings, ch)
            edir = gptsovits_mod.exp_dir(settings, exp)
            list_lines = 0
            wavs = 0
            clips: list[dict] = []
            if (edir / "list.txt").exists():
                lines = [ln for ln in (edir / "list.txt").read_text(encoding="utf-8").splitlines() if ln.strip()]
                list_lines = len(lines)
                for ln in lines[:200]:
                    parts = ln.split("|")
                    if len(parts) >= 4:
                        clips.append({"wav": Path(parts[0]).name, "text": parts[3].strip()})
            if edir.exists():
                wavs = len(list(edir.glob("*.wav")))
            preprocessed = (edir / "2-name2text.txt").exists() and (edir / "6-name2semantic.tsv").exists()
            weights = {"gpt": None, "sovits": None}
            if edir.exists():
                weights = gptsovits_mod.discover_weights(settings, exp)
            it_stats = c.role_item_stats(project_id, ch["id"])
            for d in it_stats:
                d["excluded"] = d["id"] in excluded
            roles.append({
                "id": ch["id"], "name": ch.get("name") or "未命名",
                "color": ch.get("color") or "#888888",
                "clips": len(segs), "duration": round(total_dur, 1),
                "language": majority_lang, "exp": exp,
                "items": it_stats,
                "excluded": sorted(excluded),
                "dataset": {"exists": edir.exists(), "wavs": wavs,
                            "list_lines": list_lines,
                            "preprocessed": bool(preprocessed),
                            "dir": str(edir) if edir.exists() else None,
                            "clips": clips},
                "weights": weights,
                "pipeline": {"running": ch["id"] in c.training_tasks,
                             "task_id": c.training_tasks.get(ch["id"]) or None},
            })
        except Exception as exc:  # noqa: BLE001
            c.log.warning("training status role %s failed: %s", ch.get("id"), exc)
    data = {
        "ok": True, "project_id": project_id, "settings": settings,
        "api": {"running": gptsovits_mod.api_running(settings),
                "port": int(settings.get("api_port") or 9880)},
        "webui": {"running": gptsovits_mod.webui_running(settings),
                  "port": gptsovits_mod.webui_port(settings),
                  "url": f"http://127.0.0.1:{gptsovits_mod.webui_port(settings)}/"},
        "gpu_busy": any(t["status"] == "running" for t in c.tasks.all()),
        "roles": roles,
    }
    c.training_status_cache["key"] = _sig
    c.training_status_cache["ts"] = now
    c.training_status_cache["data"] = data
    return jsonify(data)


# ── GPT-SoVITS WebUI 快捷启动 ─────────────────────────────


@bp.post("/api/training/gpt-webui/launch")
def api_gpt_webui_launch() -> object:
    """启动 GPT-SoVITS 完整 WebUI（等价 go-webui.bat）；已在运行则直接给地址。"""
    c = ctx()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    try:
        gptsovits_mod.require_root(settings)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"GPT-SoVITS 根目录不可用: {exc}"}), 400
    try:
        r = gptsovits_mod.start_webui(
            settings, log_path=c.cfg.workdir / "gptsovits_webui.log")
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"启动失败: {exc}"}), 500
    return jsonify({"ok": True, "url": r["url"], "already": r["already"],
                    "ready": r["ready"],
                    "port": gptsovits_mod.webui_port(settings)})


@bp.post("/api/training/gpt-webui/stop")
def api_gpt_webui_stop() -> object:
    """停止 WebUI。只能停本会话启动的进程；此前手动/旧会话起的返回 still_running。"""
    c = ctx()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    stopped = gptsovits_mod.stop_webui()
    return jsonify({"ok": True, "stopped": stopped,
                    "still_running": gptsovits_mod.webui_running(settings)})


@bp.get("/api/training/weights")
def api_training_weights() -> object:
    c = ctx()
    project_id = request.args.get("project_id") or c.default_project_id()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    out = []
    for ch in c.project_pool(project_id):
        exp = c.role_exp(settings, ch)
        w = {"gpt": None, "sovits": None}
        if gptsovits_mod.exp_dir(settings, exp).exists():
            w = gptsovits_mod.discover_weights(settings, exp)
        out.append({"role_id": ch["id"], "name": ch.get("name"), "exp": exp, "weights": w})
    return jsonify(out)


@bp.post("/api/training/roles/<role_id>/items")
def api_training_role_items(role_id: str) -> object:
    """训练素材筛选（按角色）：``train_exclude`` = 不参与该角色训练的素材 id。

    三种请求形态：
    - ``{"item_id": id, "excluded": bool}`` —— 单素材增量（勾选/取消勾选），
      与服务端已存清单**合并**。多个页面/旧渲染并发勾选不再互相整单覆盖
      （旧的全量替换语义曾让勾选几秒后自动弹回）。
    - ``{"add": [ids]} / {"remove": [ids]}`` —— 批量增量（按评分预筛等）。
    - ``{"excluded": [ids]}`` —— 全量替换（兼容旧客户端）。

    存进角色池记录 ``ch["train_exclude"]``。**排除清单**语义：新导入的素材
    默认参与训练，用户只挑不要的。质检/导出/试听参考都按此过滤；剪辑页展示
    不受影响。
    """
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    role = next((ch for ch in c.project_pool(project_id) if ch["id"] == role_id), None)
    if not role:
        return jsonify({"error": "角色不存在"}), 404
    add = [str(x) for x in (body.get("add") or [])]
    remove = [str(x) for x in (body.get("remove") or [])]
    item_id = body.get("item_id")
    if isinstance(item_id, str) and item_id:
        (add if body.get("excluded") is True else remove).append(item_id)
    full = body.get("excluded") if isinstance(body.get("excluded"), list) else None
    pool = project_mod.load_pool(c.cfg.workdir, project_id)
    final: list[str] = []
    for ch in pool["characters"]:
        if ch["id"] != role_id:
            continue
        if full is not None and not (add or remove):
            final = [str(x) for x in full]          # 旧客户端全量语义
        else:
            cur = [str(x) for x in (ch.get("train_exclude") or [])]
            for x in add:
                if x not in cur:
                    cur.append(x)
            cur = [x for x in cur if x not in remove]
            final = cur
        ch["train_exclude"] = final
    project_mod.save_pool(c.cfg.workdir, project_id, pool["characters"])
    return jsonify({"ok": True, "excluded": final})


@bp.post("/api/training/cleanup-derivatives")
def api_training_cleanup_derivatives() -> object:
    """清理项目内全部提纯派生素材（人声/降噪），走回收站可撤销 14 天。

    用于回收 48k 派生 wav 的磁盘占用（≈2× 源体积/素材）。代价：派生项
    id 变了，asr_cache 键随 id 失效——下次训练会重新提纯 + 重新识别。
    """
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    count = _cleanup_project_derivatives(c, project_id)
    return jsonify({"ok": True, "count": count})


def _cleanup_project_derivatives(c, project_id: str) -> int:
    targets = [it for it in c.store.by_project(project_id)
               if it.kind in ("vocal", "denoised")]
    for it in targets:
        files = _move_item_files_to_trash(c, it)
        c.store.remove_to_trash(it.id, files)
        shutil.rmtree(c.cfg.workdir / "demucs" / it.id, ignore_errors=True)
    return len(targets)


@bp.post("/api/training/roles/<role_id>/pipeline")
def api_training_pipeline(role_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    # quality（训练前质检链：提纯→降噪→高质量识别→评分）默认开启——「开始训练」
    # 必须先过质检；单阶段入口（preprocess/train-s2/train-s1）显式关闭。
    stages = {
        "quality": bool(body.get("quality", True)),
        "export": bool(body.get("export", True)),
        "preprocess": bool(body.get("preprocess", True)),
        "train_s2": bool(body.get("train_s2", True)),
        "train_s1": bool(body.get("train_s1", True)),
    }
    return _submit_training(c, project_id, role_id, stages, body)


@bp.post("/api/training/roles/<role_id>/preprocess")
def api_training_preprocess(role_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    stages = {"quality": False, "export": bool(body.get("export", True)), "preprocess": True,
              "train_s2": False, "train_s1": False}
    return _submit_training(c, project_id, role_id, stages, body)


@bp.post("/api/training/roles/<role_id>/train-s2")
def api_training_s2(role_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    stages = {"quality": False, "export": False, "preprocess": False, "train_s2": True, "train_s1": False}
    return _submit_training(c, project_id, role_id, stages, body)


@bp.post("/api/training/roles/<role_id>/train-s1")
def api_training_s1(role_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    stages = {"quality": False, "export": False, "preprocess": False, "train_s2": False, "train_s1": True}
    return _submit_training(c, project_id, role_id, stages, body)


@bp.get("/api/training/roles/<role_id>/logs")
def api_training_logs(role_id: str) -> object:
    c = ctx()
    exp = request.args.get("exp") or ""
    task_id = request.args.get("task") or ""
    path = None
    cands = []
    if exp:
        cands.append(c.cfg.workdir / "training" / f"{gptsovits_mod.sanitize(exp)}.log")
    if task_id:
        cands.append(c.cfg.workdir / "training" / f"task_{task_id}.log")
    for cand in cands:
        if cand.exists():
            path = cand
            break
    if path is None:
        g = sorted((c.cfg.workdir / "training").glob("*.log"),
                   key=lambda p: p.stat().st_mtime, reverse=True) \
            if (c.cfg.workdir / "training").exists() else []
        path = g[0] if g else None
    tail = ""
    truncated = False
    size = 0
    if path:
        try:
            size = path.stat().st_size
            tail, truncated = log_tail(path)
        except Exception:  # noqa: BLE001
            tail = ""
    return jsonify({"logs": tail, "path": str(path) if path else None,
                    "truncated": truncated, "size": size})


def _pick_ref_clip(segs: list, sources: dict, text: str = "") -> tuple:
    """参考音频选择。``text``（要合成的文本）非空时走智能选择：按合成文本
    tier 挑同层 ref（感叹配感叹、长句配长句），抬声纹相似度与情绪传达；
    空 text 退回旧的「时长贴近 4s + 高分」逻辑（角色样音等调用方）。"""
    if not segs:
        raise RuntimeError("该角色没有可用片段可作参考")
    if text:
        from app.train_eval import pick_ref_for_text
        return pick_ref_for_text(segs, sources, text)
    candidates = [s for s in segs if "♪" not in (s.text or "")] or segs
    best = candidates[0]
    best_score = float("inf")
    for s in candidates:
        d = float(s.end) - float(s.start)
        if not (1.0 <= d <= 12.0):
            continue
        score = abs(d - 4.0)
        # 有机器评分时低分顺位降级（不一票否决，锁定/无分片段仍可选）
        if s.score is not None:
            score += max(0.0, (85.0 - float(s.score))) * 0.1
        if score < best_score:
            best_score = score
            best = s
    return sources[best.item_id], best.text


def _ref_sources(c, project_id: str, role_id: str, excluded: set[str] | None = None):
    """试听参考候选：role_clips + 训练筛选 + 提纯源替换。

    训练集用提纯音频，参考音频也取提纯源——ref 与训练数据同域，合成
    相似度更好（resolve_purified 无链时回落原始 wav，时间轴对齐不受影响）。
    """
    segs, sources, _mj = c.role_clips(project_id, role_id, exclude_items=excluded)
    items_all = c.store.by_project(project_id)
    sources = {k: (trainprep.resolve_purified(items_all, k) or v)
               for k, v in sources.items()}
    return segs, sources


def _archive_stale_checkpoints(settings: dict, exp: str, log) -> None:
    """数据变了就归档旧训练断点，防止「续训跳过新数据」静默空跑。

    S2/S1 的续训依据是 logs_* 目录里的 checkpoint（从上次 epoch+1 继续）。
    数据指纹（.vc_export.json 的 sig）在导出阶段刚被重写为本次数据——与
    断点目录旁记录的上次训练指纹不一致，说明数据变了，续训只会从旧 epoch
    继续、新片段根本不参与（实测事故）。此时把两个断点目录挪进时间戳归档，
    训练自然从头开始。
    """
    import shutil
    expd = gptsovits_mod.exp_dir(settings, exp)
    marker = expd / gptsovits_mod._EXPORT_MARKER
    try:
        cur_sig = json.loads(marker.read_text(encoding="utf-8")).get("sig") if marker.exists() else None
    except Exception:  # noqa: BLE001
        cur_sig = None
    if not cur_sig:
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for d in sorted(expd.glob("logs_s*_v2ProPlus*")):
        # .pre/.prev 是历次归档，不参与指纹跟踪
        if not d.is_dir() or ".pre" in d.name:
            continue
        sig_file = d / ".vc_train_sig"
        try:
            last_sig = sig_file.read_text(encoding="utf-8").strip() if sig_file.exists() else None
        except Exception:  # noqa: BLE001
            last_sig = None
        if last_sig == cur_sig:
            continue
        if last_sig is not None:
            dst = expd / f"{d.name}.pre{stamp}"
            shutil.move(str(d), str(dst))
            log(f"数据已变化（指纹不同），旧断点归档 → {dst.name}（本次从头训练）")
        # 归档把整个目录（含 write_training_configs 预建的空目录）搬走了，
        # 必须原地重建再写指纹——否则 write_text FileNotFoundError，
        # 任务即死（实测 2026-10-01 连杀两次提交）
        d.mkdir(parents=True, exist_ok=True)
        sig_file.write_text(cur_sig, encoding="utf-8")


class _SubTasks:
    """把 ``run_separation`` 内部的 0~1 进度重映射进质检总进度（取消语义透传）。

    ``backlog``/``get`` 代理给真实 TaskManager（外层质检任务 id），使远程路由
    钩子能拿到真实积压与本任务 lane——质检链里的人声提纯同样参与 Mac 分流。
    """

    def __init__(self, tasks, tid: str | None, cb):
        self._tasks, self._tid, self._cb = tasks, tid, cb

    def update(self, _task_id, progress=None, message=None) -> None:
        if message:
            self._tasks.update(self._tid, message=str(message)[:160])
        if progress is not None:
            self._cb(max(0.0, min(1.0, float(progress))))

    def cancelled(self, _task_id) -> bool:
        return bool(self._tasks.cancelled(self._tid))

    def backlog(self, lane: str) -> int:
        return self._tasks.backlog(lane)

    def get(self, task_id: str) -> dict | None:
        return self._tasks.get(self._tid)


def _register_derived(c, src, wav: Path, label: str, kind: str, item_id: str):
    """与 media 清洗 worker 同一路径：把提纯产物登记为派生素材（进项目）。

    ``item_id`` 由调用方生成并用作 wav 文件名——文件名与素材 id 保持一致。
    """
    return c.register_item(item_id=item_id, wav=wav,
                           name=f"{src.name}_{label}", kind=kind, source=str(wav),
                           derived_from=src.id, project_id=src.project_id or None)


_VALID_HQ_MODELS = ("tiny", "base", "small", "medium", "large-v3")

#: 自适应降噪的最小收益（平均 q 提升低于该值 → 不采用降噪，用提纯原声）。
#: demucs 人声通常已干净，固定强度降噪有损音色风险（denoise.py 自注）。
_DENOISE_MIN_GAIN = 1.5


def _mean_q(scores: list[float]) -> float:
    return sum(scores) / len(scores) if scores else 0.0


def _windows_key(windows: list[tuple[float, float]]) -> str:
    """窗口序列的稳定短键（kind 槽放不下长串）。"""
    return hashlib.sha1(json.dumps(
        [[round(a, 2), round(b, 2)] for a, b in windows]).encode()).hexdigest()[:12]


def _score_windows_cached(vq_mod, cache: AsrCache, item_id: str, wav_path, windows):
    """窗口评分带缓存：键 = 素材 + wav 指纹 + 窗口形状。

    asr_cache 只覆盖了识别，评分（流式解码，大素材 1-2 分钟）此前每轮重算；
    提纯产物 id/wav 不变时整段命中，重复质检从分钟级降到秒级。
    """
    key = _windows_key(windows)
    got = cache.load(item_id, wav_path, "qscore", "", "win", key)
    if got is not None:
        return [float(t[2]) for t in got]
    scores = vq_mod.score_wav_windows(wav_path, windows)
    cache.store(item_id, wav_path, "qscore", "", "win", key,
                [(i, 0.0, repr(float(s))) for i, s in enumerate(scores)])
    return scores


def _denoise_decision_cached(cache: AsrCache, item_id: str, wav_path) -> bool:
    """降噪决策缓存：True = 已记录「降噪无收益」，本轮直接跳过 A/B。

    收益不足时不登记 denoised 派生项 → find_latest 永远 miss → 每轮白跑
    降噪 + 两次 A/B 评分。决策按 wav 指纹失效（素材变了自动重试）。
    """
    return cache.load(item_id, wav_path, "denoise", "", "decision", "v1") is not None


def _store_denoise_decision(cache: AsrCache, item_id: str, wav_path, gain: float) -> None:
    cache.store(item_id, wav_path, "denoise", "", "decision", "v1",
                [(0, 0.0, json.dumps({"gain": round(float(gain), 2)}))])


_EPOCH_RE = re.compile(r"====> Epoch: (\d+)")


def _epoch_log_cb(base_log, tid, c, label: str, total: int | None,
                  lo: float, hi: float):
    """把训练子进程日志里的「====> Epoch: N」映射进任务进度条。

    训练期任务此前十几个小时停在一句「训练…」；子进程输出已实时回流
    （PYTHONUNBUFFERED），借同一管道把 epoch 写进进度。update 自带节流落库，
    读线程调用安全。
    """

    def cb(line) -> None:
        base_log(line)
        if not (tid and total):
            return
        m = _EPOCH_RE.search(str(line))
        if m:
            e = min(int(m.group(1)), total)
            c.tasks.update(tid, progress=lo + (hi - lo) * e / total,
                           message=f"{label} {e}/{total} 轮")

    return cb


def _quality_gate(c, tid, project_id: str, role_id: str, settings: dict,
                  log, prog, cancel, excluded=None) -> dict:
    """训练前质检门：人声提纯 → 降噪 → 高质量识别 → 评分。

    逐个处理「该角色有可质检片段」的素材（``excluded`` 里的素材 id 整个跳过，
    训练素材筛选）；提纯链（vocal→denoised 派生项）能
    复用就复用（find_latest 取最新，与手工清洗同一登记路径）。返回
    ``{源素材id: 提纯后wav路径}``，导出阶段改用提纯音频切分——demucs/降噪都
    保持时间轴逐秒对齐，片段 start/end 无需迁移。

    高质量识别跑在**提纯后**的音频上（走 asr_cache，重跑免费）；文本只回填
    未 locked 的片段（locked=人工成果，任何自动流程不得覆盖，同全库契约）。
    评分打在提纯音频上写回 seg["q"]（与项目清晰度打分同口径）。

    返回 ``(purified, finals)``：前者是 ``{源素材id: 提纯后wav路径}``（导出
    换源用），后者是 ``{源素材id: {"item_id": 末端派生项id, "lang": 识别语言}}``
    （worker 长片段切分按它定位 asr_cache 词流）。
    """
    hq_model = settings.get("hq_model") or "large-v3"
    if hq_model not in _VALID_HQ_MODELS:
        log(f"质检识别模型 {hq_model} 无效，回退 large-v3")
        hq_model = "large-v3"
    retext = bool(settings.get("hq_retext", True))
    qc_cache = AsrCache(c.cfg.workdir)  # 识别/评分/降噪决策共用一个缓存句柄
    items = c.store.by_project(project_id)
    jobs: list[tuple] = []
    for it in items:
        if excluded and it.id in excluded:
            continue  # 训练素材筛选：该角色排除的素材不质检/不导出
        if not it.wav_path or not Path(it.wav_path).exists():
            continue
        segs = trainprep.quality_windows([
            s for s in project_mod.load_project(c.cfg.workdir, it.id)["segments"]
            if s.get("characterId") == role_id])
        if segs:
            jobs.append((it, segs))
    if not jobs:
        return {}, {}
    log(f"质检：{len(jobs)} 个素材 · 识别模型 {hq_model}"
        + ("" if retext else "（不更新自动文本）"))
    purified: dict[str, str] = {}
    finals: dict[str, dict] = {}
    n = len(jobs)
    for idx, (it, segs) in enumerate(jobs):
        if not Path(it.wav_path).exists():
            continue  # 任务排队期间素材被删
        if cancel():
            raise TaskCancelled()

        def at(f: float, _idx: int = idx) -> float:
            return prog((_idx + f) / n)

        windows = [(float(s["start"]), float(s["end"])) for s in segs]

        # ① 人声提纯 ② 自适应降噪 —— 有 derived_from 的（人声/降噪/去静音等派
        # 生项）本身即提纯产物；原始素材（audio / url / video…）都必须过提纯链。
        # 判据不能用 kind：B 站导入是 "url"，文件导入是 "audio"，派生却一律带父级。
        if it.derived_from:
            final = it
        else:
            c.tasks.update(tid, progress=at(0.0),
                           message=f"质检 [{idx + 1}/{n}] {it.name}：人声提纯…")
            voc = trainprep.find_latest(items, it.id, "vocal")
            if voc is None:
                res = separate_mod.run_separation(
                    it.wav_path, c.cfg.workdir / "demucs" / it.id, device="auto",
                    task_id=tid, tasks=_SubTasks(c.tasks, tid, lambda p: at(0.4 * p)))
                voc_id = c.store.new_id()
                wav = c.cfg.workdir / "items" / f"{voc_id}.wav"
                wav.parent.mkdir(parents=True, exist_ok=True)
                extract_audio(Path(res["vocals"]), wav, sample_rate=48000, channels=1)
                voc = _register_derived(c, it, wav, "人声", "vocal", voc_id)
                # 人声已提走，demucs/<id> 里的伴奏 stem 无人使用——即弃回收
                # （≈1 份源大小/素材；重跑提纯时 demucs 会重新生成）
                shutil.rmtree(c.cfg.workdir / "demucs" / it.id, ignore_errors=True)
                log(f"  [{it.name}] 人声提纯完成 → {voc.name}")
            c.tasks.update(tid, progress=at(0.4),
                           message=f"质检 [{idx + 1}/{n}] {it.name}：降噪…")
            # 降噪决策缓存：收益不足的素材不登记 denoised 派生项 → find_latest
            # 每轮 miss → 白跑降噪 + 两次 A/B 评分。记录过「无收益」就整段跳过。
            den = None
            if not _denoise_decision_cached(qc_cache, voc.id, voc.wav_path):
                den = trainprep.find_latest(items, voc.id, "denoised")
                if den is None:
                    den_id = c.store.new_id()
                    out = c.cfg.workdir / "items" / f"{den_id}.wav"
                    out.parent.mkdir(parents=True, exist_ok=True)
                    tmp = out.parent / f"{out.stem}.denoise_tmp.wav"
                    denoise_mod.denoise_wav(voc.wav_path, tmp)
                    # A/B 评分决策：降噪前后各评分一次（流式窗口，成本可忽略），
                    # 收益不足阈值说明提纯原声已够干净——丢掉降噪结果，避免损伤音色
                    q_voc = _mean_q(_score_windows_cached(
                        vq_mod, qc_cache, voc.id, voc.wav_path, windows))
                    q_den = _mean_q(vq_mod.score_wav_windows(tmp, windows))
                    if q_den - q_voc >= _DENOISE_MIN_GAIN:
                        tmp.replace(out)
                        den = _register_derived(c, voc, out, "降噪", "denoised", den_id)
                        log(f"  [{it.name}] 降噪收益 {q_den - q_voc:.1f} 分 → 降噪完成 → {den.name}")
                    else:
                        tmp.unlink(missing_ok=True)
                        log(f"  [{it.name}] 降噪收益 {q_den - q_voc:.1f} 分不足 {_DENOISE_MIN_GAIN}，采用提纯原声")
                        _store_denoise_decision(qc_cache, voc.id, voc.wav_path, q_den - q_voc)
                        den = None
            final = den or voc
        purified[it.id] = str(final.wav_path)

        # ③ 高质量识别（提纯音频上跑，asr_cache 按 final.id + 模型键缓存；
        #    语言按该素材内片段多数走，不再硬编码 ja——中日混项目各归各）
        item_lang = trainprep.majority_language(
            segs, default=settings.get("language") or "ja")
        try:
            texts = transcribe_mod.transcribe_clips_full(
                final.wav_path, windows, language=item_lang, model=hq_model,
                progress_cb=lambda p: at(0.4 + 0.4 * p), cancelled_cb=cancel,
                cache=qc_cache, item_id=final.id)
        except FileNotFoundError:
            continue  # 素材在识别中途被删除

        # ④ 评分 + 文本合并（重读磁盘按 id 对齐，经 guarded 落盘防覆盖人工成果）。
        # 评分走流式逐窗口解码——整素材 wav 不再整份进内存（1h 素材 ≈700MB
        # float32 → 峰值只剩窗口大小），口径与旧全量切片路径逐值一致。
        c.tasks.update(tid, progress=at(0.85),
                       message=f"质检 [{idx + 1}/{n}] {it.name}：评分…")
        pj = project_mod.load_project(c.cfg.workdir, it.id)
        by_id = {s.get("id"): s for s in pj["segments"]}
        pairs = [(by_id[seg["id"]], text) for seg, text in zip(segs, texts)
                 if seg["id"] in by_id]  # 任务期间片段被删的跳过
        wins = [(float(t.get("start", 0)), float(t.get("end", 0)))
                for t, _ in pairs]
        scores = _score_windows_cached(vq_mod, qc_cache, final.id, final.wav_path, wins)
        q_sum, n_text = 0.0, 0
        for (tgt, text), q in zip(pairs, scores):
            tgt["q"] = q
            q_sum += float(q)
            if retext and trainprep.adopt_hq_text(tgt, text):
                n_text += 1
        project_mod.save_project_guarding_locked(c.cfg.workdir, it.id, pj)
        avg = q_sum / len(pairs) if pairs else 0.0
        finals[it.id] = {"item_id": final.id, "lang": item_lang}
        log(f"  [{it.name}] 识别/评分完成（{item_lang}）：平均 {avg:.0f} 分"
            + (f"，更新 {n_text} 条自动文本" if n_text else ""))
    return purified, finals


def _submit_training(c, project_id: str, role_id: str, stages: dict, body: dict) -> object:
    role = next((ch for ch in c.project_pool(project_id) if ch["id"] == role_id), None)
    if not role:
        return jsonify({"error": "角色不存在"}), 404
    with c.training_lock:
        if role_id in c.training_tasks:
            return jsonify({"error": "该角色已有训练任务在运行"}), 409
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    exp = c.role_exp(settings, role, body.get("exp_name") or "")
    # 记录 exp 到角色池，便于重训复用
    pool = project_mod.load_pool(c.cfg.workdir, project_id)
    for ch in pool["characters"]:
        if ch["id"] == role_id:
            ch["exp"] = exp
    project_mod.save_pool(c.cfg.workdir, project_id, pool["characters"])
    if not any(stages.values()):
        return jsonify({"error": "至少需要一个阶段"}), 400
    with c.training_lock:
        c.training_tasks[role_id] = "pending"
    try:
        tid = c.tasks.submit(_training_worker, c, project_id, role, stages,
                             {**body, "exp_name": exp}, gpu=True,
                             kind="train",
                             resume={"project_id": project_id, "role": role,
                                     "stages": stages,
                                     "opts": {**body, "exp_name": exp}})
    except Exception:
        with c.training_lock:
            c.training_tasks.pop(role_id, None)
        raise
    with c.training_lock:
        c.training_tasks[role_id] = tid
    return jsonify({"task_id": tid, "exp": exp, "role_id": role_id})


def _training_worker(c, project_id: str, role: dict, stages: dict, opts: dict) -> dict:
    tid = c.tasks.current_task_id()
    role_id = role["id"]
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    _t0 = time.time()   # 实验血缘：训练总时长
    # 训练素材筛选：从角色池读当次排除清单（重跑/恢复任务按最新设置走）
    _pool = project_mod.load_pool(c.cfg.workdir, project_id)
    _ch = next((x for x in _pool["characters"] if x["id"] == role_id), None)
    excluded = set((_ch or {}).get("train_exclude") or [])
    gptsovits_mod.stop_api()  # 释放显存给训练
    indextts_mod.stop_server()  # IndexTTS 常驻 ~6-7GB，同样必须让位
    exp = opts.get("exp_name") or c.role_exp(settings, role)
    lang = gptsovits_mod.lang_map(opts.get("language") or settings.get("language") or "ja")
    log_dir = c.cfg.workdir / "training"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{exp}.log"
    log_file = open(log_path, "a", encoding="utf-8")
    try:
        def _log(line: str) -> None:
            try:
                log_file.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
                log_file.flush()
            except Exception:  # noqa: BLE001
                pass
            if tid:
                c.tasks.update(tid, message=(line or "")[:200])

        def _cancel() -> bool:
            return bool(tid and c.tasks.cancelled(tid))

        def _prog(start: float, span: float):
            def _cb(p: float) -> None:
                if tid:
                    c.tasks.update(tid, progress=start + span * max(0.0, min(1.0, p)))
            return _cb

        _log(f"开始训练管线：角色={role.get('name')} exp={exp} lang={lang}"
             + (f"（筛选：排除 {len(excluded)} 个素材）" if excluded else ""))
        # ⓪ 训练前质检链：不跑完不允许训练。返回提纯后音频映射与末端派生项映射，
        # 导出改用提纯源、长片段切分按 finals 定位词流缓存。
        purified: dict[str, str] = {}
        finals: dict[str, dict] = {}
        q_on = bool(stages.get("quality", True))
        if q_on:
            if tid:
                c.tasks.update(tid, progress=0.02,
                               message="训练前质检：人声提纯 → 降噪 → 高质量识别 → 评分")
            _log("⓪ 训练前质检：人声提纯 → 降噪 → 高质量识别 → 评分")
            purified, finals = _quality_gate(c, tid, project_id, role_id, settings,
                                             _log, _prog(0.02, 0.28), _cancel,
                                             excluded)
        segs, sources, majority_lang = c.role_clips(project_id, role_id,
                                                    exclude_items=excluded)
        if purified:
            # 导出源替换为提纯音频（时间轴逐秒对齐；质检阶段没有触碰的素材保持原样）
            sources = {k: purified.get(k) or v for k, v in sources.items()}
        elif not q_on:
            # 单跑导出（质检关）也吃上已有提纯链：纯 DB 查找，能换就换，
            # 保证「先点 ⓪ 质检、再单点 ① 导出」与全链产出一致
            items_all = c.store.by_project(project_id)
            resolved: dict[str, str] = {}
            for sid in sources:
                p = trainprep.resolve_purified(items_all, sid)
                if p:
                    resolved[sid] = p
            if resolved:
                _log(f"导出源：{len(resolved)}/{len(sources)} 个素材改用已有提纯音频")
                sources = {k: resolved.get(k) or v for k, v in sources.items()}
        lang = gptsovits_mod.lang_map(opts.get("language") or majority_lang)
        if not segs:
            raise RuntimeError("该角色没有可用的有效片段（需有文本且时长≥0.5s）")
        total_dur = sum(float(s.end) - float(s.start) for s in segs)
        # 超长片段（>15s 会被导出校验拒绝）按句子均衡切分：纯内存，不动项目
        # 文件；音频切点优先取质检词流缓存里的词间隙（≈停顿），人工文本只被
        # 切分、从不被替换。
        split_words: dict[str, list] = {}
        for sid, fin in finals.items():
            if any(s.item_id == sid and float(s.end) - float(s.start) > 15.0
                   for s in segs):
                try:
                    w = AsrCache(c.cfg.workdir).load(
                        fin["item_id"], sources.get(sid),
                        settings.get("hq_model") or "large-v3",
                        fin["lang"], "transcribe", "words")
                except Exception:  # noqa: BLE001
                    w = None
                if w:
                    split_words[sid] = w
        n_before = len(segs)
        segs = trainprep.split_long_segments(segs, split_words)
        if len(segs) != n_before:
            _log(f"长片段切分：{n_before} → {len(segs)} 片段（>15s 按句子均衡拆分）")
        # 质检开启时后续阶段整体后移（preprocess 固定 0.20 跨度）
        p_export, p_pre = (0.32, 0.36) if q_on else (0.03, 0.10)
        p_s2, p_s2d, p_s1 = (0.58, 0.72, 0.76) if q_on else (0.35, 0.62, 0.66)
        # ⓪½ 数据体检（导出前）：声纹离群段点名 + q 分五档分布。
        # 只报告不剔除——离群段给用户听后自行删/锁，min_score 怎么设有依据。
        # 失败只记日志，绝不挡训练。嵌入走声纹缓存：重复训练几乎零 GPU。
        try:
            from app import data_screen

            _log("数据体检：声纹离群检测（%d 段）…" % len(segs))
            screen = data_screen.screen_segments(
                segs, sources, embed_fn=speakers_mod._ecapa_embedding, log=_log)
            if screen.get("error"):
                _log(f"数据体检跳过：{screen['error']}")
            else:
                rpt = data_screen.save_report(c.cfg.workdir, exp, screen)
                _log(f"数据体检报告 → {rpt}")
                if screen.get("outliers"):
                    _log("提醒：离群段未自动剔除，建议人工听一遍再训（见报告）")
        except Exception as exc:  # noqa: BLE001
            _log(f"数据体检失败（不影响训练）：{exc}")
        if stages.get("export", True):
            # 验证集默认 5%：训练后评估（CER/相似度试金石）需要 val_list.txt，
            # 缺它整个 ⑥ 阶段静默跳过。UI 显式选「不分」（0）时尊重不抽。
            _vr = opts.get("val_ratio", settings.get("val_ratio"))
            val_ratio = float(_vr) if _vr not in (None, "") else 0.05
            min_score = float(settings.get("min_score") or 0)
            esig = gptsovits_mod.export_signature(
                settings, exp, segs, sources,
                speaker=role.get("name") or exp, language=lang,
                val_ratio=val_ratio, min_score=min_score)
            if gptsovits_mod.export_up_to_date(settings, exp, esig):
                _log("① 导出数据集：指纹命中（片段/音频未变），复用现有 wav 与 list")
                if tid:
                    c.tasks.update(tid, message="导出：指纹命中，跳过重切")
            else:
                if tid:
                    c.tasks.update(tid, progress=p_export, message="导出数据集…")
                _log(f"① 导出数据集：{len(segs)} 片段 / {total_dur:.1f}s"
                     + ("（提纯后音频）" if purified else ""))
                ds = gptsovits_mod.build_dataset(
                    settings, exp, segs, sources,
                    speaker=role.get("name") or exp, language=lang,
                    val_ratio=val_ratio, min_score=min_score,
                    tasks=c.tasks, task_id=tid)
                _skipped = ds.get("skipped")
                _n_skip = len(_skipped) if isinstance(_skipped, list) else (_skipped or 0)
                _log("导出完成：%d 条写入 %s（跳过 %d 条：空文本/过短/低于最低分）"
                     % (ds.get("count"), ds.get("out_dir"), _n_skip))
                if ds.get("val_holdout"):
                    _log("预留验证集 %d 条" % ds.get("val_holdout"))
                gptsovits_mod.mark_export_done(settings, exp, esig,
                                               int(ds.get("count") or 0))
                # ③ 数据集快照（实验血缘）：list/val 归档到 workdir，
                # exp 目录被下次导出覆盖后仍可回溯「这版吃了什么」。
                # ⑥ 冻结 val：首个快照产生时冻结评估集——之后所有版本用同一
                # 把尺子（跨数据版本的 CER 才可比）。快照几 KB～几百 KB。
                try:
                    _snap_dir = (c.cfg.workdir / "dataset_snapshots" / exp /
                                 esig[:12])
                    if not _snap_dir.exists():
                        _snap_dir.mkdir(parents=True, exist_ok=True)
                        _expd = gptsovits_mod.exp_dir(settings, exp)
                        for _f in ("list.txt", "val_list.txt"):
                            if (_expd / _f).exists():
                                shutil.copy2(_expd / _f, _snap_dir / _f)
                        _frozen = c.cfg.workdir / "training" / f"frozen_val_{exp}.txt"
                        if (_snap_dir / "val_list.txt").exists() and not _frozen.exists():
                            shutil.copy2(_snap_dir / "val_list.txt", _frozen)
                            _log(f"评估集已冻结 → {_frozen.name}（跨版本同一把尺）")
                        _log(f"数据集快照 → {_snap_dir}")
                except Exception as exc:  # noqa: BLE001
                    _log(f"数据集快照失败（不影响训练）：{exc}")
        if stages.get("preprocess", True):
            if gptsovits_mod.preprocess_up_to_date(settings, exp):
                _log("② 预处理：指纹命中（list 未变且产物齐全），跳过")
                if tid:
                    c.tasks.update(tid, progress=p_pre + 0.20,
                                   message="预处理：指纹命中，跳过")
            else:
                if tid:
                    c.tasks.update(tid, progress=p_pre, message="预处理（文本/SSL/语义）…")
                version = settings.get("version") or "v2"
                # 步骤 1（BERT 文本）本机先跑：只读 list.txt、不占多少 GPU，而其
                # text 前端依赖（pyopenjtalk 等）在 Mac 部署风险高；步骤 2/3 才是
                # 分流目标。远程任何失败 → 下面的 run_preprocess 全量本地重跑。
                # v2Pro 系多一个「4-说话人嵌入」（依赖本机 GSV 的 kaldi 垫片与 sv
                # 模型），归入本机步骤——Mac worker 未部署 sv 产物链。
                # v2Pro 系顺序坑：步骤4（2-get-sv）读的是步骤2产物 5-wav32k/，
                # 所以它必须在远程 2+3 完成之后本机补跑（不能与步骤1同行先行）。
                local_steps = ("1",) if version not in ("v2Pro", "v2ProPlus") \
                    else ("1",)
                local_after = ("4",) if version in ("v2Pro", "v2ProPlus") else ()
                remote_done = False
                if remote_mod.route_preprocess(settings) is not None:
                    _log("预处理 步骤1（文本/格式化，本机）…")
                    gptsovits_mod.run_preprocess(
                        settings, exp, version=version, steps=local_steps,
                        log_cb=_log, cancelled_cb=_cancel,
                        start_progress=p_pre, span=0.04,
                        progress_cb=(lambda p: c.tasks.update(tid, progress=p))
                        if tid else None)
                    res = remote_mod.try_preprocess(
                        settings, exp, steps=("2", "3"),
                        progress=(lambda p, m="": c.tasks.update(
                            tid, progress=p_pre + 0.20 * min(1.0, max(0.0, p)),
                            message=m or "预处理（Mac 分流）…"))
                        if tid else None,
                        cancelled=_cancel, log=_log)
                    if res is not None:
                        remote_done = True
                        _log("预处理 2+3 由 Mac 完成（%s，%.0fs，%d wav）"
                             % (res.get("device"), res.get("elapsed") or 0,
                                res.get("n_wavs") or 0))
                        if local_after:
                            _log(f"预处理 步骤{'/'.join(local_after)}（说话人嵌入，本机补跑，消费 5-wav32k）…")
                            gptsovits_mod.run_preprocess(
                                settings, exp, version=version, steps=local_after,
                                log_cb=_log, cancelled_cb=_cancel,
                                start_progress=p_pre + 0.16, span=0.04,
                                progress_cb=(lambda p: c.tasks.update(tid, progress=p))
                                if tid else None)
                        if tid:
                            c.tasks.update(tid, progress=p_pre + 0.20,
                                           message="预处理完成（Mac 分流）")
                if not remote_done:
                    # run_preprocess 内部已按 start_progress+span 算好绝对进度，回调只透传
                    # （此前再叠一层 _prog(p_pre, 0.20) 导致预处理进度只爬到 ~0.47）
                    gptsovits_mod.run_preprocess(
                        settings, exp, version=version,
                        log_cb=_log, cancelled_cb=_cancel,
                        start_progress=p_pre, span=0.20,
                        progress_cb=(lambda p: c.tasks.update(tid, progress=p))
                        if tid else None)
                gptsovits_mod.mark_preprocess_done(settings, exp)
        # 只在真的要训练时才写训练配置：单跑质检/导出/预处理的任务不需要
        # S1/S2 配置模板（缺模板不该拖垮质检链）
        n_s2 = n_s1 = None  # 供 epoch→进度映射
        if stages.get("train_s2", True) or stages.get("train_s1", True):
            s1_cfg, s2_cfg = gptsovits_mod.write_training_configs(
                settings, exp,
                epochs_s1=int(opts["epochs_s1"]) if opts.get("epochs_s1") else None,
                epochs_s2=int(opts["epochs_s2"]) if opts.get("epochs_s2") else None,
                batch_s2=int(opts["batch_s2"]) if opts.get("batch_s2") else None)
            # 断点防护：数据指纹与上次训练不同 → 旧断点续训会「从 epoch N+1 继续」
            # 静默跳过新数据（实测事故：CD01 定稿后重训，S2 从 epoch16 立即 done）。
            # 导出刚在本任务里重写过 → 此刻的指纹即本次数据；与断点目录里记录的
            # 指纹不一致时自动归档旧断点，保证从头训练。
            _archive_stale_checkpoints(settings, exp, _log)
            if stages.get("train_s2", True):
                n_s2 = int(json.loads(Path(s2_cfg).read_text(encoding="utf-8"))
                           .get("train", {}).get("epochs")) or None
            if stages.get("train_s1", True):
                m = re.search(r"^  epochs: (\d+)",
                              Path(s1_cfg).read_text(encoding="utf-8"), re.M)
                n_s1 = int(m.group(1)) if m else None
        if stages.get("train_s2", True):
            if tid:
                c.tasks.update(tid, progress=p_s2, message="SoVITS(S2) 训练…")
            _log("④ SoVITS(S2) 训练开始")
            gptsovits_mod.run_training(
                settings, "s2",
                log_cb=_epoch_log_cb(_log, tid, c, "SoVITS(S2)", n_s2, p_s2, p_s2d),
                cancelled_cb=_cancel)
            if tid:
                c.tasks.update(tid, progress=p_s2d, message="SoVITS(S2) 完成")
        if stages.get("train_s1", True):
            if tid:
                c.tasks.update(tid, progress=p_s1, message="GPT(S1) 训练…")
            _log("⑤ GPT(S1) 训练开始")
            gptsovits_mod.run_training(
                settings, "s1",
                log_cb=_epoch_log_cb(_log, tid, c, "GPT(S1)", n_s1, p_s1, 0.95),
                cancelled_cb=_cancel)
            if tid:
                c.tasks.update(tid, progress=0.95, message="GPT(S1) 完成")
        weights = gptsovits_mod.discover_weights(settings, exp)
        _log("训练完成 exp=%s；权重 GPT=%s SoVITS=%s" % (exp, weights.get("gpt"), weights.get("sovits")))
        # 当前档 epoch：从 GPT ckpt 文件名抽 e{N}（自动选版用它标识基准档）
        cur_epoch = None
        m = re.search(r"e(\d+)", Path(weights.get("gpt") or "").name)
        if m:
            cur_epoch = int(m.group(1))
        # ⑥ 训练后自动评估（试金石）：val 集重建 → CER + 声纹相似度 + DNSMOS。
        # 失败只记日志，不影响训练产物；评估顺便把推理服务拉起来可直接试听。
        # 分层抽样 30 条（感叹短句/常规/长/含人名四层覆盖）——5 条均值置信区间
        # 太宽，两版模型差 1~2 点分不清噪声；感叹层单独看截断率。
        eval_summary = None
        if stages.get("train_s2") or stages.get("train_s1"):
            if (gptsovits_mod.exp_dir(settings, exp) / "val_list.txt").exists():
                try:
                    eval_summary = train_eval.run_eval(
                        settings, exp, workdir=c.cfg.workdir, log=_log,
                        limit=30, names=_role_names(c, role_id),
                        weights={"epoch": cur_epoch, "gpt": weights.get("gpt"),
                                 "sovits": weights.get("sovits")} if cur_epoch else None)
                except Exception as exc:  # noqa: BLE001
                    _log(f"训练后评估失败（不影响训练产物）：{exc}")
                if eval_summary:
                    try:
                        # 实验血缘 meta：这版模型吃了什么数据、怎么训的
                        _meta = {
                            "git_rev": _git_rev(),
                            "elapsed_s": round(time.time() - _t0, 1),
                            "data_fingerprint": esig if stages.get("export") else None,
                            "n_clips": len(segs),
                            "excluded_items": sorted(excluded) or None,
                            "epochs_s1": opts.get("epochs_s1"),
                            "epochs_s2": opts.get("epochs_s2"),
                            "batch_s2": opts.get("batch_s2"),
                            "val_ratio": val_ratio,
                            "min_score": min_score,
                            "weights": weights,
                            "weight_epoch": cur_epoch,
                            "tiers": eval_summary.get("tiers"),
                            "mos": eval_summary.get("mos"),
                        }
                        db_mod.insert_training_run(
                            db_mod.get_conn(c.cfg.workdir), exp,
                            eval_summary.get("samples") or 0,
                            eval_summary.get("cer"), eval_summary.get("sim"),
                            json.dumps(eval_summary.get("lines") or [],
                                       ensure_ascii=False),
                            meta=json.dumps(_meta, ensure_ascii=False))
                    except Exception as exc:  # noqa: BLE001
                        _log(f"评估结果入库失败：{exc}")
                    tiers = eval_summary.get("tiers") or {}
                    tier_desc = " · ".join(
                        f"{t}={v['cer_med'] * 100:.1f}%/n{v['n']}"
                        + (f"/截断{v['truncated']}" if v.get("truncated") else "")
                        for t, v in tiers.items())
                    _log("评估汇总：CER %.1f%%（中位 %.1f%%）· 声纹相似度 %.3f · MOS %.2f（%d 条 val 重建，合成音频在 %s）"
                         % ((eval_summary.get("cer") or 0) * 100,
                            (eval_summary.get("cer_med") or 0) * 100,
                            eval_summary.get("sim") or 0,
                            eval_summary.get("mos") or 0,
                            eval_summary.get("samples") or 0,
                            eval_summary.get("dir") or ""))
                    if tier_desc:
                        _log(f"分层：{tier_desc}")
                    _auto_pick_best(settings, c, role_id, exp, eval_summary, _log)
            else:
                _log("提示：配置 val_ratio>0 可启用训练后自动评估（val 集重建回验）")
        return {
            "ok": True, "role_id": role_id, "exp": exp,
            "dataset": str(gptsovits_mod.exp_dir(settings, exp)),
            "weights": weights, "log_file": str(log_path),
            "count": len(segs), "eval": eval_summary,
        }
    finally:
        with c.training_lock:
            if c.training_tasks.get(role_id) == tid:
                c.training_tasks.pop(role_id, None)
        log_file.close()


@bp.post("/api/training/roles/<role_id>/infer")
def api_training_infer(role_id: str) -> object:
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or request.args.get("project_id") or c.default_project_id()
    role = next((ch for ch in c.project_pool(project_id) if ch["id"] == role_id), None)
    if not role:
        return jsonify({"error": "角色不存在"}), 404
    with c.training_lock:
        if role_id in c.training_tasks:
            return jsonify({"error": "训练进行中，请结束后再试听（显存冲突）"}), 409
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    exp = body.get("exp_name") or c.role_exp(settings, role)
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "合成文本为空"}), 400
    lang = gptsovits_mod.lang_map(body.get("language") or settings.get("language") or "ja")
    # 跨语解缠：素材（ref 音频与其提示文本）全部为日语 → prompt_lang 恒 ja；
    # text_lang 是合成文本语言（zh 时模型跨语输出）。未传 text_lang 时与
    # 历史行为完全一致（两者同值）。若未来引入非日语 ref 素材，这里需改为
    # 按所选片段的 language 传。
    text_lang = gptsovits_mod.lang_map(str(body["text_lang"])) if body.get("text_lang") else lang
    prompt_lang = "ja" if body.get("text_lang") else lang
    ref_wav = None
    prompt_text = ""
    ref_name = body.get("ref_name")
    if ref_name:
        edir = gptsovits_mod.exp_dir(settings, exp)
        list_file = edir / "list.txt"
        if list_file.exists():
            for ln in list_file.read_text(encoding="utf-8").splitlines():
                parts = ln.split("|")
                if len(parts) >= 4 and Path(parts[0]).name == ref_name:
                    cand = Path(parts[0])
                    ref_wav = cand if cand.exists() else (edir / ref_name)
                    prompt_text = parts[3].strip()
                    break
    if ref_wav is None:
        segs, sources = _ref_sources(c, project_id, role_id,
                                     set(role.get("train_exclude") or []))
        ref_wav, prompt_text = _pick_ref_clip(segs, sources, text=text)
    out_dir = c.cfg.workdir / "training"
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"{exp}.infer.log"

    def _log(line: str) -> None:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%H:%M:%S')}] {line}\n")
        except Exception:  # noqa: BLE001
            pass

    try:
        n = int(body.get("best_of_n") or 0)
        engine = _resolve_engine(body.get("engine"), text_lang)
        _log(f"引擎：{engine}（text_lang={text_lang}）")
        if engine == "indextts":
            # 混合策略中文引擎：母语级韵律；无 seed/BoN 机制，ref 不需要提示文本
            wav = indextts_mod.infer(settings, text=text, ref_wav=str(ref_wav),
                                     lang=text_lang, log_cb=_log)
        else:
            weights = _infer_weights(c, exp)
            if weights:
                _log(f"推理权重：登记 best（{Path(weights['gpt']).name} / "
                     f"{Path(weights['sovits']).name}）")
            else:
                _log("推理权重：未登记 best，回落最新轮（discover_weights）")
            if n > 1:
                # Best-of-N 择优：多 seed 候选 + CER/DNSMOS 打分（对短句塌缩/近音崩坏）
                wav = gptsovits_mod.infer_best_of_n(
                    settings, exp, text=text, ref_wav=str(ref_wav),
                    prompt_text=prompt_text, text_lang=text_lang, prompt_lang=prompt_lang,
                    log_cb=_log, n=n, weights=weights)
            else:
                wav = gptsovits_mod.infer(
                    settings, exp, text=text, ref_wav=str(ref_wav),
                    prompt_text=prompt_text, text_lang=text_lang, prompt_lang=prompt_lang,
                    log_cb=_log, weights=weights)
        if body.get("loudnorm", True):
            wav = gptsovits_mod.loudnorm_wav(wav)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500
    result_path = out_dir / f"infer_{exp}.wav"
    result_path.write_bytes(wav)
    return jsonify({"audio_url": f"/api/training/infer-audio/{gptsovits_mod.sanitize(exp)}",
                    "path": str(result_path), "ref": str(ref_wav)})


@bp.get("/api/training/infer-audio/<exp>")
def api_training_infer_audio(exp: str) -> object:
    c = ctx()
    safe = gptsovits_mod.sanitize(exp)
    p = c.cfg.workdir / "training" / f"infer_{safe}.wav"
    if not p.exists():
        return jsonify({"error": "未找到合成音频"}), 404
    return send_from_directory(p.parent, p.name, mimetype="audio/wav")


# ── 批量合成（配音导出）：台词列表 → 逐句择优 → zip 打包 ──────────


@bp.post("/api/training/roles/<role_id>/batch-infer")
def api_training_batch_infer(role_id: str) -> object:
    """批量合成：body.texts=[台词,...]，逐句 Best-of-N 择优 + loudnorm，
    zip 打包落盘，返回任务 id（任务 result 里有 zip 下载地址与逐句清单）。"""
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or c.default_project_id()
    role = next((ch for ch in c.project_pool(project_id) if ch["id"] == role_id), None)
    if not role:
        return jsonify({"error": "角色不存在"}), 404
    texts = [t.strip() for t in (body.get("texts") or []) if t and t.strip()]
    if not texts:
        return jsonify({"error": "台词列表为空"}), 400
    if len(texts) > 200:
        return jsonify({"error": "单批最多 200 句"}), 400
    with c.training_lock:
        if role_id in c.training_tasks:
            return jsonify({"error": "训练/合成进行中，请稍后再试"}), 409
    exp = body.get("exp_name") or c.role_exp(
        gptsovits_mod.load_settings(c.cfg.workdir), role)
    tid = c.tasks.submit(_batch_infer_worker, c, project_id, role_id, role,
                         exp, texts,
                         {"best_of_n": int(body.get("best_of_n") or 3),
                          "loudnorm": bool(body.get("loudnorm", True)),
                          "text_lang": body.get("text_lang"),
                          "engine": body.get("engine")},
                         gpu=True, kind="tts")
    return jsonify({"task_id": tid, "count": len(texts), "exp": exp})


def _batch_infer_worker(c, project_id: str, role_id: str, role: dict,
                        exp: str, texts: list, opts: dict) -> dict:
    tid = c.tasks.current_task_id()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    lang = gptsovits_mod.lang_map(settings.get("language") or "ja")
    # 跨语解缠（与 api_training_infer 同规则）：素材全日语 → prompt_lang 恒 ja；
    # opts.text_lang 为合成文本语言，未传时保持历史行为（与 lang 同值）。
    text_lang = gptsovits_mod.lang_map(str(opts["text_lang"])) if opts.get("text_lang") else lang
    prompt_lang = "ja" if opts.get("text_lang") else lang
    excluded = set(role.get("train_exclude") or [])
    segs, sources = _ref_sources(c, project_id, role_id, excluded)
    out_dir = c.cfg.workdir / "training" / f"batch_{gptsovits_mod.sanitize(exp)}_{int(time.time())}"
    out_dir.mkdir(parents=True, exist_ok=True)
    n_bon = max(1, int(opts.get("best_of_n") or 3))
    weights = _infer_weights(c, exp)
    lines = []
    for i, text in enumerate(texts, 1):
        if tid:
            c.tasks.update(tid, message=f"合成 {i}/{len(texts)}：{text[:24]}",
                           progress=i / (len(texts) + 1))
        try:
            ref_wav, prompt_text = _pick_ref_clip(segs, sources, text=text)
            # 混合批量逐句分派：auto 按每句文本语言判引擎（batch 级 text_lang
            # 只能表达一种语言，混排台词必须逐句判）；显式 engine 整批统一。
            engine_opt = (opts.get("engine") or "auto").lower()
            if engine_opt == "auto":
                line_lang = _auto_line_lang(text, text_lang)
            else:
                line_lang = text_lang
            engine = _resolve_engine(engine_opt, line_lang)
            if engine == "indextts":
                # 混合策略：中文句走 IndexTTS（母语韵律）；BoN 不适用（无 seed）
                wav = indextts_mod.infer(settings, text=text, ref_wav=str(ref_wav),
                                         lang=line_lang)
            else:
                common = dict(text=text, ref_wav=str(ref_wav),
                              prompt_text=prompt_text, text_lang=line_lang,
                              prompt_lang=prompt_lang, weights=weights)
                if n_bon > 1:
                    wav = gptsovits_mod.infer_best_of_n(settings, exp, n=n_bon, **common)
                else:
                    wav = gptsovits_mod.infer(settings, exp, **common)
            if opts.get("loudnorm", True):
                wav = gptsovits_mod.loudnorm_wav(wav)
            name = f"{i:03d}.wav"
            (out_dir / name).write_bytes(wav)
            lines.append({"index": i, "text": text, "file": name, "ok": True,
                          "engine": engine})
        except Exception as exc:  # noqa: BLE001
            lines.append({"index": i, "text": text, "ok": False,
                          "error": str(exc)[:160]})
    # manifest + zip
    ok = [l for l in lines if l["ok"]]
    engines = {}
    for l in ok:
        engines[l.get("engine", "gptsovits")] = engines.get(l.get("engine", "gptsovits"), 0) + 1
    (out_dir / "manifest.json").write_text(
        json.dumps({"exp": exp, "role": role.get("name"), "lines": lines,
                    "engines": engines,
                    "weights": ({"gpt": Path(weights["gpt"]).name,
                                 "sovits": Path(weights["sovits"]).name,
                                 "source": "registry_best"} if weights
                                else {"source": "latest_discover"})},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    zip_path = out_dir / "batch.zip"
    import zipfile
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for l in ok:
            zf.write(out_dir / l["file"], l["file"])
        zf.write(out_dir / "manifest.json", "manifest.json")
    if tid:
        c.tasks.update(tid, progress=1.0, message=f"完成 {len(ok)}/{len(texts)} 句")
    return {"zip": f"/api/training/batch-audio/{zip_path.name}",
            "dir": str(out_dir), "ok": len(ok), "total": len(texts),
            "lines": lines}


@bp.get("/api/training/batch-audio/<name>")
def api_training_batch_audio(name: str) -> object:
    """批量合成产物下载（zip；name 由 _batch_infer_worker 返回，不含路径）。"""
    c = ctx()
    safe = Path(name).name
    if not safe.endswith(".zip") or "/" in safe or "\\" in safe:
        return jsonify({"error": "bad name"}), 400
    hits = sorted((c.cfg.workdir / "training").glob(f"batch_*/{safe}"))
    if not hits:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(hits[0].parent, safe, mimetype="application/zip",
                               as_attachment=True)


# ── 快速响应式合成（流式）：长文本 2~3 句一段逐段合成，分段即播 ──────────

_SPLIT_RE = None  # 惰性编译（见 _split_text_balanced）


def _split_text_balanced(text: str, *, min_chars: int = 30, max_chars: int = 80,
                         max_sents: int = 3) -> list[str]:
    """长文本均衡切分：按标点断句，累积 2~3 句且 30~80 字一段。

    段太短则首段延迟收益小，太长则单段合成时间回到整段水平；2~3 句/30~80 字
    是首段响应与韵律连贯的折中（用户定案）。无标点超长文本按 max_chars 硬切，
    不在词中间断（IndexTTS 官方 split_text_by_punctuation 同策略）。"""
    global _SPLIT_RE
    import re as _re

    if _SPLIT_RE is None:
        _SPLIT_RE = _re.compile(r"(?<=[，。！？、；：,.!?;:\n])")
    text = (text or "").strip()
    if not text:
        return []
    parts = [p for p in _SPLIT_RE.split(text) if p.strip()]
    # 无标点（切不出多句）或单句超长 → 硬切
    if len(parts) <= 1:
        return [text[i:i + max_chars] for i in range(0, len(text), max_chars)] or [text]
    segments, cur, n_sents = [], "", 0
    for part in parts:
        # 单句自身超长 → 先硬切成 ≤max_chars 的块
        while len(part) > max_chars:
            if cur:
                segments.append(cur)
                cur, n_sents = "", 0
            segments.append(part[:max_chars])
            part = part[max_chars:]
        if not part:
            continue
        if cur and (n_sents >= max_sents or len(cur) + len(part) > max_chars
                    or (len(cur) >= min_chars and n_sents >= 2)):
            segments.append(cur)
            cur, n_sents = "", 0
        cur += part
        n_sents += 1
    if cur:
        segments.append(cur)
    return segments


@bp.post("/api/training/roles/<role_id>/stream-infer")
def api_training_stream_infer(role_id: str) -> object:
    """快速响应式合成：长文本切 2~3 句一段逐段合成，任务化，分段即就绪即播。

    请求体与单句 infer 同构（text 为长段对话）；响应 {"task_id", "segments",
    "exp"}，分段就绪清单轮询 stream-segments 端点。"""
    c = ctx()
    body = request.get_json(force=True) or {}
    project_id = body.get("project_id") or c.default_project_id()
    role = next((ch for ch in c.project_pool(project_id) if ch["id"] == role_id), None)
    if not role:
        return jsonify({"error": "角色不存在"}), 404
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "合成文本为空"}), 400
    with c.training_lock:
        if role_id in c.training_tasks:
            return jsonify({"error": "训练进行中，请结束后再试（显存冲突）"}), 409
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    exp = body.get("exp_name") or c.role_exp(settings, role)
    segments = _split_text_balanced(text)
    if not segments:
        return jsonify({"error": "切分后无有效内容"}), 400
    tid = c.tasks.submit(_stream_infer_worker, c, project_id, role_id, role,
                         exp, segments,
                         {"best_of_n": int(body.get("best_of_n") or 0),
                          "loudnorm": bool(body.get("loudnorm", True)),
                          "text_lang": body.get("text_lang"),
                          "engine": body.get("engine")},
                         gpu=True, kind="tts")
    return jsonify({"task_id": tid, "segments": len(segments), "exp": exp})


def _stream_infer_worker(c, project_id: str, role_id: str, role: dict,
                         exp: str, segments: list, opts: dict) -> dict:
    """逐段合成：每段落盘 stream_{tid}/{i:03d}.wav 并立即上报就绪，
    前端轮询 stream-segments 拿到新段即播，不等整段完成。"""
    tid = c.tasks.current_task_id()
    settings = gptsovits_mod.load_settings(c.cfg.workdir)
    lang = gptsovits_mod.lang_map(settings.get("language") or "ja")
    text_lang = gptsovits_mod.lang_map(str(opts["text_lang"])) if opts.get("text_lang") else lang
    prompt_lang = "ja" if opts.get("text_lang") else lang
    excluded = set(role.get("train_exclude") or [])
    segs, sources = _ref_sources(c, project_id, role_id, excluded)
    weights = _infer_weights(c, exp)
    n_bon = max(1, int(opts.get("best_of_n") or 0))
    out_dir = c.cfg.workdir / "training" / f"stream_{tid or 'manual'}"
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, seg_text in enumerate(segments, 1):
        if tid:
            c.tasks.update(tid, message=f"合成第 {i}/{len(segments)} 段：{seg_text[:20]}…",
                           progress=(i - 1) / len(segments))
        try:
            ref_wav, prompt_text = _pick_ref_clip(segs, sources, text=seg_text)
            engine_opt = (opts.get("engine") or "auto").lower()
            if engine_opt == "auto":
                line_lang = _auto_line_lang(seg_text, text_lang)
            else:
                line_lang = text_lang
            engine = _resolve_engine(engine_opt, line_lang)
            if engine == "indextts":
                wav = indextts_mod.infer(settings, text=seg_text,
                                         ref_wav=str(ref_wav), lang=line_lang)
            else:
                common = dict(text=seg_text, ref_wav=str(ref_wav),
                              prompt_text=prompt_text, text_lang=line_lang,
                              prompt_lang=prompt_lang, weights=weights)
                if n_bon > 1:
                    wav = gptsovits_mod.infer_best_of_n(settings, exp, n=n_bon, **common)
                else:
                    wav = gptsovits_mod.infer(settings, exp, **common)
            if opts.get("loudnorm", True):
                wav = gptsovits_mod.loudnorm_wav(wav)
            name = f"{i:03d}.wav"
            (out_dir / name).write_bytes(wav)
            import soundfile as _sf
            import io as _io
            dur = 0.0
            try:
                dur = _sf.info(_io.BytesIO(wav)).duration
            except Exception:  # noqa: BLE001
                pass
            lines.append({"index": i, "text": seg_text, "file": name, "ok": True,
                          "duration": round(dur, 2), "engine": engine})
            if tid:
                c.tasks.update(tid, progress=i / len(segments),
                               message=f"第 {i}/{len(segments)} 段就绪（{dur:.1f}s）")
                # 运行中发布就绪清单（前端 stream-segments 端点实时可读）
                c.tasks.update_partial(tid, {"total": len(segments),
                                             "segments": list(lines)})
        except Exception as exc:  # noqa: BLE001
            lines.append({"index": i, "text": seg_text, "ok": False,
                          "error": str(exc)[:160]})
    ok = [l for l in lines if l["ok"]]
    full_name = None
    if ok:
        # 拼接整段（200ms 静音过渡）供下载；流式播放不受此影响
        import soundfile as _sf
        import numpy as _np
        import io as _io
        chunks, sr = [], None
        for l in ok:
            d, s = _sf.read(str(out_dir / l["file"]), dtype="float32")
            if d.ndim > 1:
                d = d.mean(axis=1)
            chunks.append(d)
            sr = sr or s
        gap = _np.zeros(int(0.2 * sr), dtype="float32")
        joined = []
        for j, d in enumerate(chunks):
            joined.append(d)
            if j < len(chunks) - 1:
                joined.append(gap)
        full_path = out_dir / "full.wav"
        _sf.write(str(full_path), _np.concatenate(joined), sr, subtype="PCM_16")
        full_name = full_path.name
    if tid:
        c.tasks.update(tid, progress=1.0,
                       message=f"完成 {len(ok)}/{len(segments)} 段")
    return {"dir": str(out_dir), "ok": len(ok), "total": len(segments),
            "segments": lines, "full": full_name}


@bp.get("/api/training/roles/<role_id>/stream-segments/<task_id>")
def api_training_stream_segments(role_id: str, task_id: str) -> object:
    """分段就绪清单：前端轮询此端点拿新就绪段的播放 url（按 index 顺序播）。"""
    c = ctx()
    t = c.tasks.get(task_id)
    if t is None:
        return jsonify({"error": "not found"}), 404
    # 运行中读 partial（worker 逐段发布的就绪清单）；结束后读 result（全量）
    lines = (t.get("partial") or {}).get("segments") or (t.get("result") or {}).get("segments") or []
    total = (t.get("partial") or {}).get("total") or (t.get("result") or {}).get("total") or len(lines)
    full = (t.get("result") or {}).get("full")
    ready = [l for l in lines if l.get("ok")]
    return jsonify({
        "task_id": task_id, "status": t.get("status"),
        "ready": len(ready), "total": total,
        "ok": (t.get("result") or {}).get("ok"),
        "full": full,
        "segments": [{"index": l["index"],
                      "url": f"/api/training/stream-audio/{task_id}_{l['file']}",
                      "text": l["text"], "duration": l.get("duration", 0),
                      "engine": l.get("engine")} for l in ready],
    })


@bp.get("/api/training/stream-audio/<name>")
def api_training_stream_audio(name: str) -> object:
    """流式分段音频服务：URL 名形如 {task_id}_001.wav，磁盘名是 001.wav
    （URL 加 task_id 前缀防跨任务串名；name 校验防路径穿越）。"""
    c = ctx()
    safe = Path(name).name
    if not safe.endswith(".wav") or "/" in safe or "\\" in safe:
        return jsonify({"error": "bad name"}), 400
    stem = safe[:-len(".wav")]
    tid, _, seq = stem.rpartition("_")
    # URL 名 {task_id}_001.wav → 磁盘名 001.wav（序号部分必须是纯数字）
    if not tid or not seq or not all(ch in "0123456789abcdef" for ch in tid) \
            or not seq.isdigit():
        return jsonify({"error": "bad name"}), 400
    disk_name = f"{seq}.wav"
    hits = sorted((c.cfg.workdir / "training").glob(f"stream_{tid}/{disk_name}"))
    if not hits:
        return jsonify({"error": "not found"}), 404
    return send_from_directory(hits[0].parent, hits[0].name, mimetype="audio/wav")
