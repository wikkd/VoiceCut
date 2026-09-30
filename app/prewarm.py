"""数据集预热上传：exp 素材在空闲时段预先推到 Mac（sha 去重），任务提交零上传。

背景（docs/HANDOVER-MAC-WORKER.md §11.4 通信优化）：preprocess 分流的上传
（exp 数据集 wav + list.txt，可几百 MB）发生在用户点按钮时——实测 25MB/s 的
SoftAP Wi-Fi 上要等几十秒。本模块在服务空闲的碎片时间里，把「已导出的角色
数据集」悄悄推过去，等真要跑预处理时零上传直接开跑：

- 候选：各项目各角色 exp 目录的 list.txt + 其引用且真实存在的 wav
  （2-name2text.txt 是步骤 1 产物，训练时才生成，不预热）；
- 门控：VC_REMOTE 开 + route_preprocess 全部红线（脚本指纹/版本/健康/
  preprocess 道空闲），且 Mac **全部**道位空闲——预热绝不与在途任务抢带宽，
  任一不满足整周期跳过、中途满足不了立刻收手；
- 节流：单文件顺序推、文件间 sleep 1s；(路径,size,mtime) 缓存避免对已确认
  在 Mac 的文件反复哈希（100MB 的 sha256 约 0.4s，不能每轮白算）；
- 红线：纯后台尽力而为，任何异常静默（60s 限频日志），绝不影响业务任务。

开关：VC_PREWARM=0 关；VC_PREWARM_INTERVAL 秒（默认 60，下限 15）。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from app.log import get_logger

_started = False
_start_lock = threading.Lock()

_known_lock = threading.Lock()
_known: "set[tuple]" = set()    # (normcase路径, size, mtime_ns)：已确认在 Mac


def enabled() -> bool:
    """VC_PREWARM ∈ 非 off 值即开（默认开）。"""
    return os.environ.get("VC_PREWARM", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _project_ids(ctx) -> list[str]:
    from app import db as db_mod

    conn = db_mod.get_conn(ctx.cfg.workdir)
    return [r["id"] for r in
            db_mod.exec_query(conn, "SELECT id FROM projects ORDER BY id")]


def _candidates(ctx) -> list[Path]:
    """全部项目的角色 exp 数据集文件（list.txt + 其引用且存在的 wav）。"""
    from app import gptsovits as gsv

    settings = gsv.load_settings(ctx.cfg.workdir)
    out: list[Path] = []
    for pid in _project_ids(ctx):
        for role in ctx.project_pool(pid):
            exp = (role.get("exp") or "").strip()
            if not exp:
                continue
            try:
                expd = gsv.exp_dir(settings, exp)
            except Exception:  # noqa: BLE001  GPT-SoVITS 根目录缺失等
                continue
            list_path = expd / "list.txt"
            if not list_path.is_file():
                continue
            out.append(list_path)
            for ln in list_path.read_text(encoding="utf-8").splitlines():
                name = Path(ln.split("|", 1)[0].strip()).name if ln.strip() else ""
                p = expd / name
                if name and p.is_file():
                    out.append(p)
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        k = os.path.normcase(str(p))
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def _cycle(ctx) -> int:
    """跑一轮预热，返回实际新上传的文件数。任何门不过 → 0。"""
    from app import gptsovits as gsv
    from app import remote as remote_mod

    if not remote_mod.enabled():
        return 0
    c = remote_mod._client()
    settings = gsv.load_settings(ctx.cfg.workdir)
    if not c.health() or remote_mod.route_preprocess(settings) is None:
        return 0
    pushed = 0
    for path in _candidates(ctx):
        # 逐文件复查门（健康有 30s 缓存，最坏多让路一个文件的带宽，可接受）
        if not c.health() or remote_mod.route_preprocess(settings) is None:
            break                    # 中途起任务/掉线 → 让路，本轮到此为止
        st = path.stat()
        key = (os.path.normcase(str(path)), st.st_size, st.st_mtime_ns)
        with _known_lock:
            if key in _known:
                continue
        c.push_file(path)            # 内部 HEAD 去重；失败 → 外层静默
        with _known_lock:
            _known.add(key)
        pushed += 1
        time.sleep(1.0)              # 文件间让路（Wi-Fi 是共享介质）
    return pushed


def _loop(ctx, interval: float) -> None:
    from app.tasks import _tune_background_thread

    _tune_background_thread()        # 限核 + 降优先级（Windows）
    log = get_logger()
    _fail_n = 0
    while True:
        time.sleep(interval)
        try:
            n = _cycle(ctx)
            if n:
                log.info("预热上传：%d 个数据集文件已推到 Mac", n)
            if _fail_n:
                log.info("预热上传恢复（此前连续失败 %d 次）", _fail_n)
                _fail_n = 0
        except Exception as exc:  # noqa: BLE001  预热绝不影响业务
            _fail_n += 1
            if _fail_n == 1:
                log.info("预热上传异常（忽略，连续失败将静默）: %s", exc)
            elif _fail_n % 20 == 0:
                log.debug("预热上传仍异常（连续 %d 次）: %s", _fail_n, exc)


def start(ctx) -> None:
    """启动预热线程（幂等）。VC_PREWARM=0 或 VC_REMOTE=0 不启动。"""
    global _started
    if not enabled():
        return
    from app import remote as remote_mod

    if not remote_mod.enabled():
        return
    with _start_lock:
        if _started:
            return
        _started = True
    try:
        interval = max(15.0, float(
            os.environ.get("VC_PREWARM_INTERVAL", "") or 60.0))
    except ValueError:
        interval = 60.0
    threading.Thread(target=_loop, args=(ctx, interval),
                     name="vc-prewarm", daemon=True).start()
