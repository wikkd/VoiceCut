"""Minimal logging: console + rotating workdir/voicecut.log + 最近错误环形缓冲.

能力（2026-09-27 增强）：
- **轮转**：RotatingFileHandler，默认 10MB × 5 份（VC_LOG_MAX_BYTES 环境变量
  可覆盖大小，测试用它配小值验证轮转；份数固定 5）。
- **级别可配**：``VC_LOG_LEVEL=debug|info|warning|error``（默认 info）。2xx
  访问日志打在 DEBUG——默认级别下文件不被轮询刷屏，调 debug 才开启轨迹。
- **优雅报错自省**：WARNING 及以上进内存环形缓冲（RecentErrorsHandler，
  最近 100 条，含截断后的 traceback），GET /api/logs/recent 可直接取，不必
  登机器翻文件；HTTP 层（app.web）的 500 会带 request_id 落日志，两边可对账。

Configured once at startup; other modules use get_logger().
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from collections import deque
from pathlib import Path

_logger: logging.Logger | None = None

# Background worker threads can outlive pytest's captured stderr; do not let a
# handler failure (e.g. writing to a closed stream) surface as a traceback.
logging.raiseExceptions = False

#: 最近错误环形缓冲容量（WARNING+）
RECENT_CAPACITY = 100
#: 轮转默认单文件大小（VC_LOG_MAX_BYTES 可覆盖）
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
#: 轮转保留份数
ROTATE_BACKUPS = 5

_FMT = "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"


class RecentErrorsHandler(logging.Handler):
    """把 WARNING+ 记录存进内存环形缓冲，供 /api/logs/recent 自省。

    环形缓冲随进程重启清空是接受的——历史错误本就持久在 voicecut.log 里，
    这里的价值是「现在/刚才出了什么错」的零成本查询。
    """

    def __init__(self, capacity: int = RECENT_CAPACITY) -> None:
        super().__init__(level=logging.WARNING)
        self._buf: deque = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry: dict = {
                "ts": record.created,
                "level": record.levelname,
                "thread": record.threadName,
                "message": record.getMessage(),
            }
            rid = getattr(record, "request_id", None)
            if rid:
                entry["request_id"] = rid
            if record.exc_info:
                # 尾部 2000 字符：根因链在 traceback 末尾，头部堆栈噪音裁掉
                entry["exc"] = self.format(record)[-2000:]
            self._buf.append(entry)
        except Exception:  # noqa: BLE001  自省通道绝不能反过来炸日志系统
            pass

    def snapshot(self) -> list[dict]:
        return list(self._buf)


_recent = RecentErrorsHandler()


def recent_errors() -> list[dict]:
    """最近错误快照（WARNING+，时间序）。"""
    return _recent.snapshot()


def parse_level(name: str | None, default: int = logging.INFO) -> int:
    """级别名 → 值；无法识别回落 default（宁可用默认也不让日志配置出错）。"""
    if not name:
        return default
    v = getattr(logging, str(name).strip().upper(), None)
    return v if isinstance(v, int) else default


def env_level() -> int:
    """VC_LOG_LEVEL → 级别值（缺省 INFO）。"""
    return parse_level(os.environ.get("VC_LOG_LEVEL"))


def env_max_bytes(default: int = DEFAULT_MAX_BYTES) -> int:
    """VC_LOG_MAX_BYTES → 轮转单文件大小；非法值回落 default（下限 1024）。"""
    try:
        return max(1024, int(os.environ.get("VC_LOG_MAX_BYTES", "") or default))
    except ValueError:
        return default


def _build_logger(name: str, *, workdir: str | Path | None, level: int,
                  max_bytes: int, backups: int) -> logging.Logger:
    """装配一个带控制台+轮转文件+错误环形缓冲的 logger（测试用独立名调用）。"""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False
    if not logger.handlers:
        fmt = logging.Formatter(_FMT)
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
        if workdir:
            p = Path(workdir)
            p.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                p / "voicecut.log", maxBytes=max_bytes, backupCount=backups,
                encoding="utf-8")
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        logger.addHandler(_recent)
    return logger


def setup_logging(
    workdir: str | Path | None = None,
    level: int | None = None,
) -> logging.Logger:
    """Configure the 'voicecut' logger (idempotent).

    ``level`` 缺省读环境变量 ``VC_LOG_LEVEL``（debug/info/warning/error），
    都没有则 INFO。
    """
    global _logger
    if _logger is not None:
        return _logger
    lvl = level if level is not None else env_level()
    _logger = _build_logger("voicecut", workdir=workdir, level=lvl,
                            max_bytes=env_max_bytes(), backups=ROTATE_BACKUPS)
    return _logger


def get_logger() -> logging.Logger:
    global _logger
    if _logger is None:
        _logger = setup_logging()
    return _logger
