"""VoiceCut 启动入口.

用法:
    .venv\\Scripts\\python.exe voicecut.py [--port 8765] [--no-browser] [--no-reload]

启动 Flask 后端并自动打开浏览器访问 http://127.0.0.1:<port>

默认开启「文件更改自动重启」：app/ 下已导入的 .py 或入口脚本变更后自动重启
服务（--no-reload 关闭）。前端静态资源**不在监听之列**——静态文件由 Flask
每次请求时从磁盘读取，改完浏览器刷新即生效，重启进程只会白白中断正在跑的
任务。Werkzeug reloader 会把首发进程变成监视进程、另派子进程承载服务（子
进程环境变量 WERKZEUG_RUN_MAIN=true）——浏览器只开一次、有副作用的后台守护
（闲置进化）只在承载服务的进程里启动。
"""
from __future__ import annotations

import argparse
import os
import threading
import webbrowser
from pathlib import Path

from app.config import AppConfig
from app.log import setup_logging


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="VoiceCut — GPT-SoVITS 训练集制作工具")
    parser.add_argument("--port", type=int, default=8765, help="后端端口 (默认 8765)")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument(
        "--no-reload", action="store_true",
        help="关闭「文件更改自动重启」（默认开启：改 .py 自动重启服务；"
             "前端文件浏览器刷新即生效，无需重启）")
    parser.add_argument(
        "--workdir", type=str, default=None,
        help="运行时工作目录 (默认 <项目根>/workdir；测试用临时目录传入此参数隔离)")
    return parser.parse_args()


def _watch_extra_files() -> list[str]:
    """reloader 额外监视的文件：仅入口脚本本身。

    Werkzeug 默认只监视已导入的 .py（sys.modules），入口脚本不在其列。
    刻意**不含 app/static**——静态资源不参与 Python 进程状态，改了 JS/CSS
    浏览器刷新即生效，重启只会中断正在跑的任务（恢复重跑是真实开销）；
    也刻意**不含 workdir**——数据库写入绝不能触发重启循环。
    """
    return [str(Path(__file__).resolve())]


def main() -> None:
    args = parse_args()
    cfg = AppConfig(workdir=Path(args.workdir)) if args.workdir else AppConfig()
    setup_logging(cfg.workdir)
    print(f"[VoiceCut] 工作目录: {cfg.workdir}")
    print(f"[VoiceCut] ffmpeg   : {cfg.ffmpeg_path}")

    from app.server import create_app

    reload_enabled = not args.no_reload
    is_child = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    # reloader 的监视进程不承载服务，有副作用的守护只在真正服务的进程里启动；
    # 子进程每次重启都会重跑 main()，浏览器/横幅因此只在首发进程做一次。
    app = create_app(cfg, background=is_child or not reload_enabled)

    if not is_child and not args.no_browser:
        url = f"http://127.0.0.1:{args.port}"
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    if not is_child:
        tip = "文件更改自动重启中" if reload_enabled else "自动重启已关闭 (--no-reload)"
        print(f"[VoiceCut] 服务已启动: http://127.0.0.1:{args.port}  ({tip}；Ctrl+C 退出)")
    kwargs: dict = {"host": "127.0.0.1", "port": args.port,
                    "debug": False, "threaded": True}
    if reload_enabled:
        kwargs["use_reloader"] = True
        kwargs["extra_files"] = _watch_extra_files()
    app.run(**kwargs)


if __name__ == "__main__":
    main()
