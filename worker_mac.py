"""Mac 离线 worker：separate / speakers 纯计算 HTTP 服务。

docs/HANDOVER-MAC-WORKER.md §4.3。只应在 Mac 上运行（仓库根 scp 到
``~/vc-deploy/voicecut/`` 与 ``app/`` 同目录）：

    ~/vc-deploy/venv/bin/python worker_mac.py     # 绑 0.0.0.0:8766

红线：
- 纯计算：无 DB、无角色池、无写回——持久化永远留在 Windows 主机。
- 启动即强制 ``HF_HUB_OFFLINE=1``（离线下 demucs 会重试 HF HEAD，每轮 8s×5），
  模型只能来自已迁移的 HF/torch 缓存。
- ffmpeg 走 /opt/homebrew/bin（``FFMPEG_PATH``，ssh 非交互 PATH 不含 homebrew）。
- 入站依赖 socketfilterfw 放行 venv python；出站由 pf anchor「voicecut」默认拒绝。

接口：
- GET    /health                 → {ok, idle, lanes, embedder, gptsovits, busy_count, pending}
- HEAD   /files/<sha256>         → 200/404（上传去重探测）
- PUT    /files/<sha256>         → 请求体即文件字节，按内容哈希落盘去重
- POST   /jobs                   → {kind, params} → {job_id}
     kind="separate": params={model, stems}，输入 wav 由 inputs[0] 给出
     kind="speakers": params={sources: [{file: <sha>, subs: [...]}]}
     kind="preprocess": params={exp, version, steps, list_sha, text_sha,
                                wav_names: {sha: 原名}}；输入 = list.txt +
                                2-name2text.txt + 全部 wav（均按 sha 上传）；
                                产物为单个 out/products.zip（4-cnhubert/5-wav32k/
                                6-name2semantic.tsv）。GPT-SoVITS 本体部署在
                                ``VC_WORKER_GSV_ROOT``（默认 ~/vc-deploy/GPT-SoVITS）。
- GET    /jobs/<id>              → {state, progress, message, error, result, files}
- DELETE /jobs/<id>              → 取消（排队即取消；执行中协作取消）
- GET    /jobs/<id>/files/<name> → 下载产物（separate: vocals/no_vocals wav；
                                   preprocess: products.zip）
- GET    /monitor               → 副屏监视页（app/static/monitor.html；数据全走
                                   本机 /monitor/data，Windows 侧由
                                   app/monitor_push.py 周期 POST /stats/win 推送）
- GET    /monitor/data          → 聚合快照（Mac 自身资源 + health + jobs +
                                   events + worker.log 尾 + win 推送块）
- POST   /stats/win             → Windows 监视快照接收（只保留最新一份）

任务状态只存内存（重启丢队列，产物文件保留在 jobs/<id>/），调用方对任何
失败都要全量本地兜底——这是契约（§4.3「不降级半成品」）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ── 环境强制项：在 main() 里、任何 torch / huggingface / app 导入之前设置。
# 刻意不放模块级——tests/test_remote.py 会 import 本模块，模块级写 os.environ
# 会泄漏进测试进程（pytest 收集期 import 全部测试模块）。
_HOMEBREW_BIN = "/opt/homebrew/bin"


def _setup_env() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"          # 强制离线（覆盖调用方环境）
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ.setdefault("VC_SPEAKER_MODEL", "speechbrain/spkrec-ecapa-voxceleb")
    if os.path.isdir(_HOMEBREW_BIN) and _HOMEBREW_BIN not in os.environ.get("PATH", ""):
        os.environ["PATH"] = _HOMEBREW_BIN + os.pathsep + os.environ.get("PATH", "")
    os.environ.setdefault("FFMPEG_PATH", os.path.join(_HOMEBREW_BIN, "ffmpeg"))

_REPO = Path(__file__).resolve().parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from flask import Flask, jsonify, request, send_from_directory  # noqa: E402

PORT = int(os.environ.get("VC_WORKER_PORT", "8766"))
DATA = Path(os.environ.get("VC_WORKER_DATA",
                           str(Path.home() / "vc-deploy" / "worker_data")))
FILES_DIR = DATA / "files"
JOBS_DIR = DATA / "jobs"
JOB_TTL = float(os.environ.get("VC_WORKER_JOB_TTL", 24 * 3600))
LANE_MAX = {
    "separate": max(1, int(os.environ.get("VC_WORKER_SEPARATE_MAX", "1"))),
    "speakers": max(1, int(os.environ.get("VC_WORKER_SPEAKERS_MAX", "1"))),
    "preprocess": max(1, int(os.environ.get("VC_WORKER_PREPROCESS_MAX", "1"))),
    "ocr": max(1, int(os.environ.get("VC_WORKER_OCR_MAX", "2"))),
}

app = Flask("vc_mac_worker")
_LOCK = threading.RLock()
_JOBS: dict[str, dict] = {}
_LANES = {name: ThreadPoolExecutor(max_workers=m, thread_name_prefix=f"vcw-{name}")
          for name, m in LANE_MAX.items()}
# 运行器注册表（kind → fn(job, input_paths, params)），测试可替换
_RUNNERS: dict[str, object] = {}


def _job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def _input_dir(job_id: str) -> Path:
    d = _job_dir(job_id) / "in"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sha_ok(sha: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", sha or ""))


def _file_path(sha: str) -> Path:
    return FILES_DIR / sha[:2] / sha


def _jsonable(v):
    """numpy → JSON 可序列化（ndarray→list，标量→python 原生）。"""
    import numpy as np
    if isinstance(v, np.ndarray):
        return v.tolist()
    if isinstance(v, np.generic):
        return v.item()
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def _set_job(job_id: str, **fields) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(fields)


# ── 副屏监视页（docs/HANDOVER-MAC-WORKER.md §10）────────────
# /monitor 页只从本机取数（浏览器在哪打开都没有跨机/CORS 问题）：Mac 自身
# 资源现场采样；Windows 侧数据由 Windows 的 monitor_push 线程周期
# POST /stats/win 推上来——Mac 的 pf 出站默认拒绝、Windows→Mac 单向可达，
# 这个单向性正好构成数据通路。

_EVENT_MAX = 250
_EVENTS: deque = deque(maxlen=_EVENT_MAX)
_WIN_STATS: dict | None = None
_WIN_LOCK = threading.Lock()
_SELF_TTL = 2.0
_self_cache: dict = {"ts": 0.0, "data": {}}


def _event(msg: str) -> None:
    """进程内事件流（任务生命周期 + 启动）；监视页直接读，不依赖日志文件。"""
    with _LOCK:
        _EVENTS.append({"ts": round(time.time(), 3), "msg": str(msg)[:200]})


def _run_cmd(cmd: list, timeout: float = 6.0) -> str:
    import subprocess

    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout or ""
    except Exception:  # noqa: BLE001  采样失败显示为空，绝不拖垮接口
        return ""


def _parse_iostat_cpu(text: str) -> float | None:
    """iostat -c 2 输出 → 第二帧 CPU 占用%（us+sy）。

    macOS 首帧是开机以来均值没有参考价值，必须取第二帧；数据行行尾三列
    固定为 us/sy/id。有效样本不足两帧返回 None。
    """
    rows: list[float] = []
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) < 3:
            continue
        try:
            us, sy, idle = float(parts[-3]), float(parts[-2]), float(parts[-1])
        except ValueError:
            continue
        if 0 <= us <= 100 and 0 <= sy <= 100 and 0 <= idle <= 100 \
                and us + sy + idle <= 100.5:
            rows.append(us + sy)
    return rows[-1] if len(rows) >= 2 else None


def _parse_vm_stat(text: str) -> int | None:
    """vm_stat 输出 → 已用内存字节（active+wired+compressor 占用）。"""
    if not text:
        return None
    m = re.search(r"page size of (\d+) bytes", text)
    ps = int(m.group(1)) if m else 16384

    def pg(name: str) -> int:
        mm = re.search(re.escape(name) + r":\s+(\d+)", text)
        return int(mm.group(1)) if mm else 0

    used = (pg("Pages active") + pg("Pages wired down")
            + pg("Pages occupied by compressor")) * ps
    return used or None


def _uptime_s() -> float | None:
    m = re.search(r"sec = (\d+)", _run_cmd(["sysctl", "-n", "kern.boottime"]))
    return time.time() - int(m.group(1)) if m else None


def _self_stats() -> dict:
    """Mac 自身资源快照（2s 缓存）：psutil 优先（venv 已装），缺了 shell 兜底。"""
    now = time.time()
    if _self_cache["data"] and now - _self_cache["ts"] < _SELF_TTL:
        return _self_cache["data"]
    try:
        loadavg = [round(x, 2) for x in os.getloadavg()]  # POSIX
    except (AttributeError, OSError):
        loadavg = []
    d: dict = {"cpu": None, "cpu_cores": os.cpu_count(),
               "mem_used": None, "mem_total": None, "mem_percent": None,
               "loadavg": loadavg,
               "uptime_s": _uptime_s(), "pid": os.getpid(),
               "platform": sys.platform}
    try:
        import psutil

        d["cpu"] = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        d["mem_used"], d["mem_total"] = int(vm.used), int(vm.total)
        d["mem_percent"] = vm.percent
        d["source"] = "psutil"
    except Exception:  # noqa: BLE001  无 psutil → shell 采样兜底
        cpu = _parse_iostat_cpu(_run_cmd(["iostat", "-c", "2", "-w", "1"]))
        if cpu is not None:
            d["cpu"] = cpu
        used = _parse_vm_stat(_run_cmd(["vm_stat"]))
        total_s = _run_cmd(["sysctl", "-n", "hw.memsize"]).strip()
        if used and total_s.isdigit():
            d["mem_used"], d["mem_total"] = used, int(total_s)
            d["mem_percent"] = round(used * 100.0 / int(total_s), 1)
        d["source"] = "shell"
    _self_cache["ts"], _self_cache["data"] = now, d
    return d


def _worker_log_path() -> Path:
    p = os.environ.get("VC_WORKER_LOG", "")
    return Path(p) if p else Path.home() / "vc-deploy" / "worker.log"


def _tail_lines(path: Path, n: int, max_bytes: int = 128 * 1024) -> list:
    """文件尾部 n 行（只读末尾 max_bytes，防大日志全量载入）；缺失返回 []。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - max_bytes))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


# ── 任务运行器 ─────────────────────────────────────────────

class _ProgressShim:
    """把 run_separation 的 TaskManager 接口适配到 job 字段（含协作取消）。"""

    def __init__(self, job_id: str) -> None:
        self._id = job_id

    def update(self, _task_id, *, progress=None, message=None) -> None:
        fields = {}
        if progress is not None:
            fields["progress"] = max(0.0, min(1.0, float(progress)))
        if message is not None:
            fields["message"] = str(message)[:160]
        _set_job(self._id, **fields)

    def cancelled(self, _task_id) -> bool:
        with _LOCK:
            job = _JOBS.get(self._id)
            return bool(job and job.get("_cancel"))


def _run_separate(job_id: str, wavs: list[Path], params: dict) -> dict:
    from app import separate as separate_mod

    out_dir = _job_dir(job_id) / "out"
    res = separate_mod.run_separation(
        wavs[0], out_dir,
        model=params.get("model") or "htdemucs",
        stems=params.get("stems") or "vocals",
        device="auto",                       # resolve_device → Mac 上解析为 mps
        task_id="worker", tasks=_ProgressShim(job_id))
    # demucs 产物在 out/<model>/<stem>/ 下，拷平到 out/ 根供 /files/<name> 下载
    for src in (res["vocals"], res["no_vocals"]):
        dst = out_dir / Path(src).name
        if Path(src) != dst:
            shutil.copyfile(src, dst)
    return {"device": res["device"],
            "files": [Path(res["vocals"]).name, Path(res["no_vocals"]).name]}


def _run_speakers(job_id: str, wavs: list[Path], params: dict) -> dict:
    from app import speakers as speakers_mod

    by_sha = {p.stem: p for p in wavs}
    sources = []
    for s in params.get("sources") or []:
        wav = by_sha.get(str(s.get("file") or ""))
        if wav is None:
            raise RuntimeError(f"输入缺失: {s.get('file')}")
        sources.append({"wav_path": str(wav), "subs": s.get("subs") or []})
    if not sources:
        raise RuntimeError("speakers 任务没有有效 sources")

    def _cb(p: float) -> None:
        _set_job(job_id, progress=max(0.02, min(0.98, float(p))),
                 message="说话人分析中")

    res = speakers_mod.generate_speakers_project(sources, progress_cb=_cb)
    return {**_jsonable(res), "files": []}


_RUNNERS["separate"] = _run_separate
_RUNNERS["speakers"] = _run_speakers


def _run_preprocess(job_id: str, wavs: list[Path], params: dict) -> dict:
    """GPT-SoVITS 预处理步骤子集（v1 只承诺 "2"/"3"）。

    输入（均以 <sha>.wav 形态硬链在 in/，params 带原名映射）：list.txt、
    本机已生成的 2-name2text.txt（步骤 1 留在 Windows——text 前端依赖
    pyopenjtalk 不随迁）、全部 wav。在 ``VC_WORKER_GSV_ROOT`` 下物化全新
    exp 目录 → 复用 app.gptsovits 的步骤机制跑脚本（is_half=False，MPS 不
    支持半精度）→ 产物 zip 成单个 products.zip（协议只支持单文件下载）。
    成功后删除物化目录（产物活在 zip 里，JOB_TTL 回收）；失败保留供排查。
    """
    from app import gptsovits as gsv_mod

    exp = str(params.get("exp") or "").strip()
    if not exp or "/" in exp or "\\" in exp or exp.startswith("."):
        raise RuntimeError(f"非法 exp 名: {exp!r}")
    by_sha = {p.stem: p for p in wavs}
    list_sha = str(params.get("list_sha") or "")
    text_sha = str(params.get("text_sha") or "")
    wav_names = {str(k): str(v) for k, v in (params.get("wav_names") or {}).items()}
    for key, sha in (("list.txt", list_sha), ("2-name2text.txt", text_sha)):
        if not by_sha.get(sha):
            raise RuntimeError(f"输入缺失: {key}")
    if not wav_names:
        raise RuntimeError("wav_names 为空")

    root = _gsv_root()
    if not root.is_dir():
        raise RuntimeError(f"Mac 侧 GPT-SoVITS 不存在: {root}")
    version = str(params.get("version") or "v2")
    steps = [str(s) for s in (params.get("steps") or ["2", "3"])]

    expd = root / "logs" / exp
    shutil.rmtree(expd, ignore_errors=True)     # 每次全新物化，杜绝残留污染
    expd.mkdir(parents=True)
    try:
        for sha, name in wav_names.items():
            src = by_sha.get(sha)
            if src is None:
                raise RuntimeError(f"输入缺失: {sha} → {name}")
            dst = expd / Path(name).name
            try:
                os.link(src, dst)               # 硬链接零拷贝；跨 FS 再复制
            except OSError:
                shutil.copyfile(src, dst)
        shutil.copyfile(by_sha[list_sha], expd / "list.txt")
        shutil.copyfile(by_sha[text_sha], expd / "2-name2text.txt")

        settings = {"root": str(root), "python": sys.executable,
                    "exp_root": "logs", "version": version}
        # prepare 脚本的裸导入（feature_extractor / tools / module）依赖仓库根
        # 进 sys.path：Windows 侧靠 GPT-SoVITS venv 的 .pth，Mac venv 没有，
        # 用 PYTHONPATH 补上（Mac 无 junction，同盘 relpath 无碍）。
        os.environ["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(root), str(root / "GPT_SoVITS"),
                        os.environ.get("PYTHONPATH") or "") if p)
        t0 = time.time()
        shim = _ProgressShim(job_id)
        gsv_mod.run_preprocess(
            settings, exp, version=version, steps=steps, is_half="False",
            cancelled_cb=lambda: shim.cancelled("worker"),
            progress_cb=lambda p: shim.update(
                "worker", progress=float(p),
                message=f"预处理 {'/'.join(steps)} {int(float(p) * 100)}%"))
        expect = (["4-cnhubert", "5-wav32k"] if "2" in steps else []) \
            + (["6-name2semantic.tsv"] if "3" in steps else [])
        missing = [e for e in expect if not (expd / e).exists()]
        if missing:
            raise RuntimeError(f"产物缺失: {missing}")
        out_dir = _job_dir(job_id) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        import zipfile
        with zipfile.ZipFile(out_dir / "products.zip", "w",
                             zipfile.ZIP_STORED) as zf:
            for e in expect:
                p = expd / e
                if p.is_dir():
                    for f in sorted(p.rglob("*")):
                        if f.is_file():
                            zf.write(f, f"{e}/{f.relative_to(p)}")
                else:
                    zf.write(p, e)
        res = {"files": ["products.zip"], "steps": steps,
               "n_wavs": len(wav_names),
               "device": "mps" if _device_info().get("mps") else "cpu",
               "elapsed": round(time.time() - t0, 1)}
        shutil.rmtree(expd, ignore_errors=True)  # 成功即清理，产物活在 zip 里
        return res
    except Exception:
        raise   # 失败保留物化目录：JOB_TTL 会随 job 一起回收


_RUNNERS["preprocess"] = _run_preprocess


def _run_ocr(job_id: str, wavs: list[Path], params: dict) -> dict:
    """OCR 分流道：Windows 抽好的帧图（<sha>.png）→ Mac RapidOCR 推理 → 行文本回传。

    输入 params：{"frames": [{"file": "<sha>", "t": 秒}]}；
    产物 out/ocr_result.json：{"frames": [{"file","t","lines":[...]}]}——
    行文本按帧原样返回，时间归行合并由 Windows 侧做（与本地 ocr_window 语义对齐）。
    RapidOCR(onnxruntime CPU)：OCR 推理是这条链里唯一吃 CPU 的环节，抽帧留 Windows。
    """
    from rapidocr_onnxruntime import RapidOCR  # 延迟导入：未部署时 job 报错即回落

    by_sha = {p.stem: p for p in wavs}
    engine = RapidOCR()
    out_dir = _job_dir(job_id) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = params.get("frames") or []
    frames_out = []
    for i, fr in enumerate(frames):
        png = by_sha.get(str(fr.get("file") or ""))
        if png is None:
            frames_out.append({"file": fr.get("file"), "t": fr.get("t"),
                               "lines": [], "error": "missing input"})
            continue
        result, _elapse = engine(str(png))
        lines = [str(r[1]) for r in (result or []) if len(r) > 1 and r[1]]
        frames_out.append({"file": fr.get("file"), "t": fr.get("t"), "lines": lines})
        if i % 25 == 0:
            _set_job(job_id, progress=0.02 + 0.96 * i / max(1, len(frames)),
                     message=f"OCR {i}/{len(frames)}")
    (out_dir / "ocr_result.json").write_text(
        json.dumps({"frames": frames_out}, ensure_ascii=False), encoding="utf-8")
    return {"files": ["ocr_result.json"], "n_frames": len(frames_out)}


_RUNNERS["ocr"] = _run_ocr


def _execute(job_id: str, kind: str, wavs: list[Path], params: dict) -> None:
    _set_job(job_id, state="running", progress=0.01, message="执行中",
             started=time.time())
    _event(f"▶ {kind} 开始 {job_id}")
    try:
        out = _RUNNERS[kind](job_id, wavs, params)
        with _LOCK:
            job = _JOBS.get(job_id)
            if job is not None:
                if job.get("_cancel"):
                    job.update(state="cancelled", message="已取消",
                               finished=time.time())
                    _event(f"⏹ {kind} 取消 {job_id}")
                else:
                    job.update(state="done", progress=1.0, message="done",
                               result=out, finished=time.time())
                    _event("✔ {} 完成 {}（{:.0f}s）".format(
                        kind, job_id,
                        time.time() - (job.get("started") or time.time())))
        _prune_jobs()
    except Exception as exc:  # noqa: BLE001
        with _LOCK:
            job = _JOBS.get(job_id)
            cancelled = bool(job and job.get("_cancel"))
            if job is not None:
                job.update(state="cancelled" if cancelled else "error",
                           message="已取消" if cancelled else str(exc)[:300],
                           error=None if cancelled else repr(exc)[:500],
                           finished=time.time())
        _event(f"{'⏹ 取消' if cancelled else '✖ 失败'} {kind} {job_id}: "
               f"{str(exc)[:120]}")


def _prune_jobs() -> None:
    now = time.time()
    with _LOCK:
        dead = [jid for jid, j in _JOBS.items()
                if j.get("state") in ("done", "error", "cancelled")
                and now - (j.get("finished") or now) > JOB_TTL]
    for jid in dead:
        shutil.rmtree(_job_dir(jid), ignore_errors=True)
        with _LOCK:
            _JOBS.pop(jid, None)


# ── embedder 指纹（/health 用，懒加载并缓存） ───────────────

_EMBED_INFO: dict | None = None


def _embedder_info() -> dict:
    global _EMBED_INFO
    if _EMBED_INFO is not None:
        return _EMBED_INFO
    tag = os.environ.get("VC_SPEAKER_MODEL", "speechbrain/spkrec-ecapa-voxceleb")
    info: dict = {"tag": tag, "name": tag.split("/")[-1], "model_hash": ""}
    try:
        hub = Path.home() / ".cache" / "huggingface" / "hub"
        repo = hub / ("models--" + tag.replace("/", "--")) / "snapshots"
        cands = [p for p in repo.glob("*/*") if p.is_file()
                 and p.suffix in (".ckpt", ".pt", ".bin", ".th", ".params")]
        if cands:
            biggest = max(cands, key=lambda p: p.stat().st_size)
            h = hashlib.sha256()
            with open(biggest, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            info["model_hash"] = h.hexdigest()[:16]
    except Exception:  # noqa: BLE001  指纹失败不拖垮 /health
        pass
    _EMBED_INFO = info
    return info


def _device_info() -> dict:
    try:
        import torch
        mps = bool(getattr(torch.backends, "mps", None)
                   and torch.backends.mps.is_available())
    except Exception:  # noqa: BLE001
        mps = False
    return {"mps": mps}


# ── GPT-SoVITS 部署能力指纹（/health 用；预处理分流的路由依据） ──

_GSV_ROOT_DEFAULT = Path.home() / "vc-deploy" / "GPT-SoVITS"
_GSV_INFO: dict | None = None


def _gsv_root() -> Path:
    return Path(os.environ.get("VC_WORKER_GSV_ROOT", str(_GSV_ROOT_DEFAULT)))


def _gsv_info() -> dict:
    """本机 GPT-SoVITS 能力：tag = 步骤 2/3 脚本内容指纹（与 Windows 侧
    ``remote._gsv_local_tag`` 同一算法，跨版本特征红线靠它把关）；models =
    预训练模型在场检查；steps = 脚本在场的步骤号（依赖是否可用由部署保证）。
    进程内缓存——重新部署后由部署脚本重启 worker 刷新。"""
    global _GSV_INFO
    if _GSV_INFO is not None:
        return _GSV_INFO
    root = _gsv_root()
    info: dict = {"tag": "", "steps": [], "models": {},
                  "root": str(root) if root.is_dir() else ""}
    try:
        pd = root / "GPT_SoVITS" / "prepare_datasets"

        def _h(name: str) -> str:
            f = pd / name
            return (hashlib.sha256(f.read_bytes()).hexdigest()[:12]
                    if f.is_file() else "")

        h2, h3 = _h("2-get-hubert-wav32k.py"), _h("3-get-semantic.py")
        if h2 and h3:
            info["tag"] = f"{h2}:{h3}"
            info["steps"] = (["1", "2", "3"]
                             if (pd / "1-get-text.py").is_file() else ["2", "3"])
        pm = root / "GPT_SoVITS" / "pretrained_models"
        info["models"] = {
            "bert": (pm / "chinese-roberta-wwm-ext-large").is_dir(),
            "hubert": (pm / "chinese-hubert-base").is_dir(),
            "s2g": (pm / "gsv-v2final-pretrained").is_dir(),
            "s2g_v2proplus": (pm / "v2Pro" / "s2Gv2ProPlus.pth").is_file(),
        }
    except Exception:  # noqa: BLE001  指纹失败不拖垮 /health
        pass
    _GSV_INFO = info
    return info


# ── HTTP 接口 ──────────────────────────────────────────────

def _health_payload() -> dict:
    with _LOCK:
        busy = sum(1 for j in _JOBS.values() if j.get("state") == "running")
        pending = sum(1 for j in _JOBS.values() if j.get("state") == "queued")
        lanes = {}
        for name, ex in _LANES.items():
            work = [j for j in _JOBS.values()
                    if j.get("kind") == name
                    and j.get("state") in ("queued", "running")]
            lanes[name] = {"busy": sum(1 for j in work if j["state"] == "running"),
                           "pending": sum(1 for j in work if j["state"] == "queued"),
                           "max": LANE_MAX[name]}
    return {"ok": True, "idle": busy == 0 and pending == 0,
            "busy_count": busy, "pending": pending, "lanes": lanes,
            "embedder": _embedder_info(), "device": _device_info(),
            "gptsovits": _gsv_info()}


@app.get("/health")
def api_health() -> object:
    return jsonify(_health_payload())


@app.route("/files/<sha>", methods=["HEAD"])
def api_file_head(sha: str) -> object:
    if not _sha_ok(sha) or not _file_path(sha).is_file():
        return "", 404
    return "", 200


@app.put("/files/<sha>")
def api_file_put(sha: str) -> object:
    if not _sha_ok(sha):
        return jsonify({"error": "bad sha256"}), 400
    dst = _file_path(sha)
    if dst.is_file():
        return jsonify({"ok": True, "dedup": True})
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".part")
    h = hashlib.sha256()
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = request.stream.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest() != sha:
            tmp.unlink(missing_ok=True)
            return jsonify({"error": "sha256 mismatch"}), 400
        os.replace(tmp, dst)  # 同目录原子落盘
    finally:
        tmp.unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.post("/jobs")
def api_job_post() -> object:
    body = request.get_json(force=True, silent=True) or {}
    kind = str(body.get("kind") or "")
    if kind not in _RUNNERS:
        return jsonify({"error": f"unknown kind: {kind}"}), 400
    shas = [str(s) for s in body.get("inputs") or []]
    if not shas or any(not _sha_ok(s) or not _file_path(s).is_file() for s in shas):
        return jsonify({"error": "inputs 里存在不存在/非法的 sha256"}), 400
    _prune_jobs()
    job_id = uuid.uuid4().hex[:12]
    wavs: list[Path] = []
    indir = _input_dir(job_id)
    for s in shas:
        link = indir / f"{s}.wav"
        if not link.exists():
            try:
                os.link(_file_path(s), link)  # 硬链接零拷贝；跨 FS 再复制
            except OSError:
                shutil.copyfile(_file_path(s), link)
        wavs.append(link)
    with _LOCK:
        _JOBS[job_id] = {"id": job_id, "kind": kind, "state": "queued",
                         "progress": 0.0, "message": "排队中", "error": None,
                         "result": None, "files": [], "created": time.time()}
    _LANES[kind].submit(_execute, job_id, kind, wavs,
                        dict(body.get("params") or {}))
    _event(f"→ {kind} 提交 {job_id}")
    return jsonify({"job_id": job_id})


@app.get("/jobs/<job_id>")
def api_job_get(job_id: str) -> object:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return jsonify({"error": "job not found"}), 404
        return jsonify({k: v for k, v in job.items() if not k.startswith("_")})


@app.delete("/jobs/<job_id>")
def api_job_delete(job_id: str) -> object:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return jsonify({"error": "job not found"}), 404
        if job["state"] == "queued":
            job.update(state="cancelled", message="已取消", finished=time.time())
        elif job["state"] == "running":
            job["_cancel"] = True   # separate 经 _ProgressShim 协作取消
    return jsonify({"ok": True})


@app.get("/jobs/<job_id>/files/<path:name>")
def api_job_file(job_id: str, name: str) -> object:
    out = _job_dir(job_id) / "out"
    if not out.is_dir():
        return jsonify({"error": "job not found"}), 404
    return send_from_directory(out, os.path.basename(name))


# ── 副屏监视页路由 ─────────────────────────────────────────

@app.get("/monitor")
def api_monitor_page() -> object:
    f = _REPO / "app" / "static" / "monitor.html"
    if not f.is_file():
        return jsonify({"error": "monitor.html 缺失（部署漏了 app/static）"}), 404
    return send_from_directory(f.parent, f.name, max_age=0)


@app.post("/stats/win")
def api_stats_win() -> object:
    """Windows 推送的本机监视快照（app/monitor_push.py 周期推送）；只留最新。"""
    global _WIN_STATS
    body = request.get_json(force=True, silent=True)
    if not isinstance(body, dict) or "ts" not in body:
        return jsonify({"error": "bad payload"}), 400
    with _WIN_LOCK:
        _WIN_STATS = body
    return jsonify({"ok": True})


@app.get("/monitor/data")
def api_monitor_data() -> object:
    """监视页聚合快照：Mac 自身 + 健康 + 任务 + 事件/日志尾 + Windows 推送块。"""
    with _WIN_LOCK:
        win = _WIN_STATS
    now = time.time()
    with _LOCK:
        jobs = sorted(_JOBS.values(), key=lambda j: -(j.get("created") or 0))[:12]
        jobs = [{k: v for k, v in j.items() if not k.startswith("_")}
                for j in jobs]
        events = list(_EVENTS)
    out_win = None
    if win:
        try:
            out_win = {**win, "age": round(now - float(win.get("ts") or now), 1)}
        except (TypeError, ValueError):
            out_win = win
    return jsonify({"now": now, "mac": _self_stats(),
                    "health": _health_payload(), "jobs": jobs,
                    "events": events[-100:],
                    "worker_log": _tail_lines(_worker_log_path(), 120),
                    "win": out_win})


def _warmup() -> None:
    """进程内预热：torch 首载 + ECAPA(MPS) 加载 + embedder 指纹。

    避免首个请求吃冷导入（torch import 在 M 系列上可达数十秒，期间线程持
    模块锁会堵住并发的 /health）。失败不致命——job 时再按原路径尝试，
    speakers 失败由调用方本地兜底。
    """
    try:
        _device_info()
        _embedder_info()
        from app import speakers as speakers_mod

        speakers_mod._load_embedder()
        print("[worker] warmup done (torch + ecapa)", flush=True)
    except Exception as exc:  # noqa: BLE001  预热失败不阻塞服务
        print(f"[worker] warmup failed: {exc!r}", flush=True)


def main() -> None:
    _setup_env()
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    _warmup()
    _self_stats()          # psutil cpu_percent 基线（首帧恒 0，先打底）
    _event("worker 启动")
    app.run(host="0.0.0.0", port=PORT, threaded=True, debug=False,
            use_reloader=False)


if __name__ == "__main__":
    main()
