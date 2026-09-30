"""Flask web 层：create_app 组装 + Blueprint 注册 + 静态页/健康检查。

原 app/server.py 的单一闭包被拆为 WebContext（app.web.context）与多个
Blueprint（media/projects/subtitles/training/tasks/bilibili），路由路径与
行为保持一致。
"""
from __future__ import annotations

import time
import uuid
from pathlib import Path

from flask import Flask, g, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from app.config import AppConfig
from app.log import get_logger
from app.media_store import MediaStore
from app.tasks import TaskManager
from app.web import bilibili as bilibili_bp
from app.web import media as media_bp
from app.web import projects as projects_bp
from app.web import subtitles as subtitles_bp
from app.web import sysinfo as sysinfo_bp
from app.web import tasks as tasks_bp
from app.web import terminal as terminal_bp
from app.web import training as training_bp
from app.web.context import WebContext

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def create_app(cfg: AppConfig | None = None, background: bool = True) -> Flask:
    """组装 Flask 应用。

    ``background=False``：不启动有副作用的后台守护（闲置进化）。供重载器的
    **监视进程**使用——它不承载服务，若也跑守护逻辑会与子进程双份干活
    （双份 GPU/双份 DB 写）。承载服务的进程（普通启动 / reloader 子进程）恒为 True。
    """
    cfg = cfg or AppConfig()
    app = Flask(__name__, static_folder=None)
    app.config["VC_CFG"] = cfg
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024  # 4GB 上传上限
    # 静态资源禁用浏览器缓存（默认 12h）：本应用是本地开发工具，前端 JS 迭代频繁，
    # 缓存会让用户在浏览器里一直跑旧代码（选区颜色功能三轮修复都"看不到效果"即此因）。
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

    log = get_logger()
    store = MediaStore(cfg.workdir)
    # 任务管理器持久化到 workdir/voicecut.db 的 tasks 表（重启恢复 interrupted）
    from app import db as db_mod
    tasks = TaskManager(conn=db_mod.get_conn(cfg.workdir))
    ctx = WebContext(cfg, store, tasks, log)
    app.extensions["vc_store"] = store
    app.extensions["vc_tasks"] = tasks
    app.extensions["vc_ctx"] = ctx

    # ── 静态页面 / 基础配置 ──────────────────────────────────

    @app.get("/")
    def index() -> object:
        return send_from_directory(STATIC_DIR, "index.html")

    @app.get("/static/<path:filename>")
    def static_files(filename: str) -> object:
        return send_from_directory(STATIC_DIR, filename)

    @app.get("/api/health")
    def health() -> object:
        return jsonify({"ok": True, "version": "0.1.0", "stage": "06-complete"})

    @app.get("/api/config")
    def api_config() -> object:
        from app.bilibili import downloader_status  # 延迟导入避免循环依赖
        return jsonify({
            "ffmpeg": cfg.ffmpeg_path,
            "sample_rates": list(cfg.sample_rates),
            "dataset_sample_rate": cfg.dataset_sample_rate,
            "workdir": str(cfg.workdir),
            "models": {"whisper": ["medium", "large-v3"], "demucs": "htdemucs"},
            "downloader": downloader_status(),
        })

    # ── Blueprint 注册 ───────────────────────────────────────
    app.register_blueprint(media_bp.bp)
    app.register_blueprint(projects_bp.bp)
    app.register_blueprint(subtitles_bp.bp)
    app.register_blueprint(training_bp.bp)
    app.register_blueprint(tasks_bp.bp)
    app.register_blueprint(bilibili_bp.bp)
    app.register_blueprint(sysinfo_bp.bp)
    app.register_blueprint(terminal_bp.bp)
    _install_error_reporting(app)

    # 闲置进化守护线程：电脑长时间无人使用时逐项目升级声纹模型
    # （VC_IDLE_EVOLVE_MIN=0 关闭；pytest 环境不自动启动，见 app.idle_evolve）
    if background:
        from app import idle_evolve
        idle_evolve.start(ctx)
        # 副屏监视页数据源：Windows 状态周期推送到 Mac worker
        # （app/monitor_push.py；VC_MONITOR_PUSH=0 关，VC_REMOTE=0 不启动）
        from app import monitor_push
        monitor_push.start(ctx)
        # 数据集预热上传：空闲时段把已导出角色数据集预先推到 Mac
        # （app/prewarm.py；VC_PREWARM=0 关，VC_REMOTE=0 不启动）
        from app import prewarm
        prewarm.start(ctx)
        # 任务自动恢复：上次异常退出时未完成的任务重新提交（app/web/resume.py）
        from app.web import resume as resume_mod
        resumed = resume_mod.resume_interrupted(ctx)
        if resumed:
            log.info("已自动恢复 %d 个中断任务: %s", len(resumed), ", ".join(resumed))
        _startup_maintenance(cfg, log)
    return app


def _install_error_reporting(app: Flask) -> None:
    """优雅报错：request_id 贯穿 + /api 全 JSON 错误 + 访问日志分级。

    - 500：完整 traceback 进日志（req=<id> 可 grep），客户端拿干净 JSON
      （前端 api() 的 toast 与 CLI 的错误行都直接受益）。
    - HTTPException（404/405/413…）：/api/* 转 JSON，页面路由保持默认。
    - 访问日志：非 2xx 一律 WARNING（进文件），2xx 打 DEBUG（默认级别不
      落盘，VC_LOG_LEVEL=debug 才开启轨迹——轮询接口不刷屏）。
    """
    log = get_logger()

    @app.before_request
    def _req_begin() -> None:
        g.request_id = uuid.uuid4().hex[:8]
        g.t0 = time.perf_counter()

    @app.after_request
    def _req_log(resp):
        try:
            p = request.path
            if not (p.startswith("/static") or p == "/"
                    or p == "/favicon.ico"):
                ms = (time.perf_counter() - g.get("t0", time.perf_counter())) * 1000
                line = f"{request.method} {p} -> {resp.status_code} ({ms:.0f}ms)"
                if resp.status_code >= 400:
                    log.warning(line, extra={"request_id": g.get("request_id")})
                else:
                    log.debug(line, extra={"request_id": g.get("request_id")})
        except Exception:  # noqa: BLE001  日志失败不影响响应
            pass
        return resp

    @app.errorhandler(HTTPException)
    def _http_err(e: HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"error": e.description, "status": e.code,
                            "request_id": g.get("request_id", "-")}), e.code
        return e

    @app.errorhandler(Exception)
    def _unhandled(e: Exception):
        # propagate/testing/debug 下维持 Flask 原语义：异常上抛给测试与调试器
        if app.testing or app.debug or app.config.get("PROPAGATE_EXCEPTIONS"):
            raise e
        rid = g.get("request_id", "-")
        log.exception("%s %s 请求异常 req=%s", request.method, request.path, rid,
                      extra={"request_id": rid})
        msg = (str(e) or e.__class__.__name__).strip()
        if len(msg) > 200:
            msg = msg[:200] + "…"
        return jsonify({"error": f"服务器内部错误（req={rid}）: {msg}",
                        "request_id": rid}), 500


def _startup_maintenance(cfg: AppConfig, log) -> None:
    """启动期一次性维护：超期回收站清理 + items 孤儿 wav 清扫。

    失败只记日志——维护绝不能阻塞服务启动。
    """
    import shutil
    import time as _time

    from app import db as db_mod
    try:
        expired = db_mod.purge_trash(
            db_mod.get_conn(cfg.workdir), _time.time() - 14 * 86400.0)
        for item_id in expired:
            shutil.rmtree(cfg.workdir / "trash" / item_id, ignore_errors=True)
        if expired:
            log.info("回收站清理：%d 个超期素材（保留 14 天）", len(expired))
        orphans = db_mod.cleanup_orphan_files(cfg.workdir)
        if orphans:
            log.info("孤儿文件清扫：%d 个残留 wav 已删除",
                     len(orphans))
    except Exception as exc:  # noqa: BLE001
        log.warning("启动维护失败（忽略）: %s", exc)
