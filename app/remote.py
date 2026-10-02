"""远程 Mac worker 客户端 + 智能路由（docs/HANDOVER-MAC-WORKER.md §4.3-4.4）。

架构：Mac 起 worker HTTP 服务（worker_mac.py，:8766），Windows 主动推任务
（音频上传 → 提交 → 轮询 → 拉回产物）。本模块是 Windows 侧唯一接入点：

- 不 import flask、不碰 DB / 角色池——纯 urllib + 文件搬运（§2.1 契约）；
- 智能路由（route_*）：
  * speakers 远程优先——但 embedder 空间必须一致（本地 resolve_embedder_tag
    == Mac /health 的 tag），不一致拒走远程，等同 _voiceprint_gate 红线；
  * separate **双机均衡**（2026-09-27 起两台机器算力同等对待）：数两侧在途
    单元（Mac 三道位之和 vs 本机 gpu 道真实积压+GPU 高占用），谁闲发谁、
    平局倾向 Mac；Mac separate 道满不排队走本地。VC_REMOTE_SEPARATE_MODE
    可切 always（Mac 优先）/ pressure（旧行为：仅本机积压或高占用才分流）；
  * preprocess 远程优先——脚本指纹一致红线 + 仅 v2（2026-09-27 新增）；
  * 任何远程失败（超时/5xx/传输失败）→ 返回 None，调用方**全量本地兜底
    重跑**，绝不降级半成品。
- 所有开关走环境变量（默认关闭直到 e2e 通过后放开）：
    VC_REMOTE                  1/0 总开关
    VC_REMOTE_URL              worker 地址（默认 http://192.168.137.243:8766）
    VC_REMOTE_SEPARATE_MODE    separate 调度策略：balance（默认，双机均衡）/
                               always（Mac 优先）/ pressure（仅本机积压或
                               GPU 高占用才分流）
    VC_REMOTE_SEPARATE_BACKLOG （仅 pressure 模式）本机 gpu 道真实积压阈值
                               （默认 1，即「只要存在积压」；真实积压 =
                               pending+running 且扣除本任务自身占的那一票，
                               见 run_separation 钩子）
    VC_REMOTE_PREPROCESS       preprocess 分流总开关（默认 1；v2 版本限定）
    VC_REMOTE_GPU_BUSY         separate 分流的 GPU 利用率阈值（百分比，默认 80；
                               最近 ~5s 滑动窗口均值）
    VC_REMOTE_GPU_VRAM         separate 分流的显存占比阈值（默认 0.9；防本地
                               OOM——显存挤满时哪怕利用率不高也分流）
    VC_REMOTE_HEALTH_TTL       健康缓存秒数（默认 30，失败负缓存 60）
    VC_REMOTE_JOB_TIMEOUT      单个远程 job 总超时秒（默认 3600）
    VC_REMOTE_NO_KEEPALIVE     1 = 控制路径退回逐请求连接（默认 0：持久连接
                               复用，轮询/推送/提交省掉每次 TCP 握手）
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from app.log import get_logger
from app.tasks import TaskCancelled

DEFAULT_URL = "http://192.168.137.243:8766"

_client_lock = threading.Lock()
_CLIENT: "RemoteClient | None" = None
_log = get_logger()


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def enabled() -> bool:
    """总开关：VC_REMOTE ∈ {1,true,on,yes}。e2e 全过后默认开启（2026-09-27）；
    Mac 不在线时 health 探测失败有负缓存，代价为每次失败探测 ≤2s、每 60s 一次。"""
    return os.environ.get("VC_REMOTE", "1").strip().lower() in ("1", "true", "on", "yes")


def _client() -> "RemoteClient":
    global _CLIENT
    with _client_lock:
        if _CLIENT is None:
            _CLIENT = RemoteClient(
                os.environ.get("VC_REMOTE_URL", "").strip() or DEFAULT_URL,
                connect_timeout=_env_float("VC_REMOTE_TIMEOUT", 2.0))
        return _CLIENT


class RemoteHTTPError(RuntimeError):
    """worker 返回非 2xx（携带状态码与截断响应体；has_file 用它识别 404）。"""

    def __init__(self, status: int, payload: bytes = b"") -> None:
        super().__init__(
            f"HTTP {status}: {payload[:200].decode('utf-8', 'replace')}")
        self.status = status


class RemoteClient:
    """worker_mac.py 的 HTTP 客户端：健康缓存 + 上传/提交/轮询/取产物。"""

    def __init__(self, base_url: str, connect_timeout: float = 2.0,
                 io_timeout: float = 600.0) -> None:
        self.base = base_url.rstrip("/")
        self.connect_timeout = connect_timeout
        self.io_timeout = io_timeout
        self._hlock = threading.Lock()
        self._health: dict | None = None
        self._health_t = 0.0
        self._fail_t = 0.0
        self._no_keepalive = os.environ.get(
            "VC_REMOTE_NO_KEEPALIVE", "").strip().lower() in (
            "1", "true", "on", "yes")
        self._clock = threading.Lock()      # 控制连接串行锁
        self._conn: "http.client.HTTPConnection | None" = None

    # ── 基础请求 ───────────────────────────────────────────
    def _dial(self) -> http.client.HTTPConnection:
        u = urlsplit(self.base)
        return http.client.HTTPConnection(
            u.hostname or "127.0.0.1", u.port or 80,
            timeout=max(self.connect_timeout, 5.0))

    def _drop(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _control(self, method: str, path: str, body: dict | None = None):
        """控制路径请求（小 JSON：health/submit/poll/stats/HEAD）。

        持久连接复用——轮询/监视推送/提交每天成百上千个小请求，省掉每次的
        TCP 握手（Wi-Fi 上 2~8ms/次）。连接层失败（Mac 重启/超时/半截响应）
        丢连接自动重试一次；4xx/5xx 是 worker 的明确答复，不重试。
        大文件上传/下载不走这里：流式 urlopen 独占连接数秒很正常，复用收益
        低还跟 poll 抢连接。VC_REMOTE_NO_KEEPALIVE=1 退回逐请求连接。
        """
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        if self._no_keepalive:
            return self._one_shot(method, path, data, headers,
                                  timeout=max(self.connect_timeout, 5.0))
        last: Exception | None = None
        for attempt in (0, 1):
            try:
                with self._clock:
                    if self._conn is None:
                        self._conn = self._dial()
                    self._conn.request(method, path, body=data,
                                       headers=headers)
                    resp = self._conn.getresponse()
                    payload = resp.read()
                    if resp.will_close:
                        self._conn.close()
                        self._conn = None
                if resp.status >= 400:
                    raise RemoteHTTPError(resp.status, payload)
                return json.loads(payload.decode("utf-8")) if payload else {}
            except RemoteHTTPError:
                with self._clock:
                    self._drop()     # 明确答复不重试；换新连接保状态机最简
                raise
            except (OSError, http.client.HTTPException, json.JSONDecodeError,
                    UnicodeDecodeError) as exc:
                last = exc           # 连接层失败：换新连接重试一次
                with self._clock:
                    self._drop()
        raise last  # type: ignore[misc]

    def _one_shot(self, method: str, path: str, data: bytes | None,
                  headers: dict, timeout: float):
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001
                body = b""
            raise RemoteHTTPError(exc.code, body) from None
        return json.loads(payload.decode("utf-8")) if payload else {}

    def _json(self, method: str, path: str, body: dict | None = None,
              timeout: float | None = None):
        # timeout 形参保留（旧签名兼容）；持久连接统一用拨号超时
        return self._control(method, path, body)

    def health(self, force: bool = False) -> dict | None:
        """健康状态（TTL 缓存；失败负缓存，避免每任务都白等超时）。"""
        with self._hlock:
            now = time.time()
            if not force:
                if self._health is not None:
                    if now - self._health_t < _env_float("VC_REMOTE_HEALTH_TTL", 30.0):
                        return self._health
                elif self._fail_t and now - self._fail_t < _env_float("VC_REMOTE_NEG_TTL", 60.0):
                    return None
        try:
            data = self._json("GET", "/health", timeout=max(self.connect_timeout, 3.0))
        except Exception:  # noqa: BLE001  连不上 = 不可用，静默走本地
            with self._hlock:
                self._health, self._fail_t = None, time.time()
            return None
        if not isinstance(data, dict) or not data.get("ok"):
            with self._hlock:
                self._health, self._fail_t = None, time.time()
            return None
        with self._hlock:
            self._health, self._health_t, self._fail_t = data, time.time(), 0.0
        return data

    def has_file(self, sha: str) -> bool:
        try:
            self._control("HEAD", f"/files/{sha}")
            return True
        except RemoteHTTPError as exc:
            if exc.status == 404:
                return False
            raise

    def push_file(self, path: str | Path, progress=None) -> str:
        """按内容 sha256 上传文件（去重），返回 sha。流式读，不整载内存。"""
        p = Path(path)
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        sha = h.hexdigest()
        if self.has_file(sha):
            if progress:
                progress(1.0)
            return sha
        size = p.stat().st_size
        with open(p, "rb") as f:
            req = urllib.request.Request(
                self.base + f"/files/{sha}", data=f, method="PUT",
                headers={"Content-Length": str(size)})
            with urllib.request.urlopen(req, timeout=self.io_timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"上传失败: HTTP {resp.status}")
        if progress:
            progress(1.0)
        return sha

    def submit(self, kind: str, params: dict, inputs: list[str]) -> str:
        data = self._json("POST", "/jobs",
                          {"kind": kind, "params": params, "inputs": inputs},
                          timeout=max(self.connect_timeout, 5.0))
        job = data.get("job_id")
        if not job:
            raise RuntimeError(f"提交失败: {data}")
        return str(job)

    def poll(self, job_id: str) -> dict:
        return self._json("GET", f"/jobs/{job_id}",
                          timeout=max(self.connect_timeout, 5.0))

    def cancel(self, job_id: str) -> None:
        try:
            self._json("DELETE", f"/jobs/{job_id}",
                       timeout=max(self.connect_timeout, 5.0))
        except Exception:  # noqa: BLE001  取消失败无所谓，worker 会自己超时/完成
            pass

    def fetch_file(self, job_id: str, name: str, dest: Path) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with urllib.request.urlopen(
                    self.base + f"/jobs/{job_id}/files/{name}",
                    timeout=self.io_timeout) as resp, open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    def push_stats(self, payload: dict) -> bool:
        """推送监视快照到 worker（/stats/win）；失败 False（观测链路绝不抛错）。"""
        try:
            self._json("POST", "/stats/win", payload,
                       timeout=max(self.connect_timeout, 3.0))
            return True
        except Exception:  # noqa: BLE001
            return False


# ── 主机 GPU 占用监测（separate 分流的第二触发信号） ────────
# 任务道计数看不到的 GPU 消耗（GPT-SoVITS 试听、外部程序等）靠真实利用率补上。
# 1Hz NVML 轮询成本 ~0.1ms，不碰 CUDA、不抢前台核；NVML 不可用（Mac/无驱动）
# 时静默不采样，gpu_busy() 恒 False——路由退化回纯积压判定。

_GPU_SAMPLE_INTERVAL = 1.0  # 秒
_GPU_WINDOW = 5             # 滑动窗口样本数（≈5s）

_gpu_lock = threading.Lock()
_gpu_hist: "deque[int]" = deque(maxlen=_GPU_WINDOW)
_gpu_vram: float | None = None      # 最近一次显存占比；None = 不可测
_gpu_sampler_on = False


def _ensure_gpu_sampler() -> None:
    """惰性启动 1Hz 采样线程（进程内一次）；NVML 缺失则保持未启动。"""
    global _gpu_sampler_on
    with _gpu_lock:
        if _gpu_sampler_on:
            return
        _gpu_sampler_on = True
    try:
        import pynvml

        pynvml.nvmlInit()
    except Exception:  # noqa: BLE001  无 NVML（Mac/无 NVIDIA 驱动）→ 不采样
        return
    threading.Thread(target=_gpu_sampler_loop, name="vc-gpu-watch",
                     daemon=True).start()


def _gpu_sampler_loop() -> None:
    global _gpu_vram
    while True:
        util = vram = None
        try:
            import pynvml

            h = pynvml.nvmlDeviceGetHandleByIndex(0)  # 单 NVIDIA 卡（5060 Ti）
            util = int(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)
            m = pynvml.nvmlDeviceGetMemoryInfo(h)
            vram = (m.used / m.total) if m.total else None
        except Exception:  # noqa: BLE001  驱动抖动 → 本轮作废，下轮重试
            pass
        with _gpu_lock:
            if util is None:
                _gpu_hist.clear()
            else:
                _gpu_hist.append(util)
            _gpu_vram = vram
        time.sleep(_GPU_SAMPLE_INTERVAL)


def gpu_busy() -> bool:
    """主机 GPU 是否高占用：最近 ~5s 利用率均值 ≥ 阈值，或显存占比 ≥ 阈值。

    无样本（采样线程未跑/NVML 不可用）时返回 False——宁走本地，不改判。
    """
    _ensure_gpu_sampler()
    with _gpu_lock:
        util_ok = bool(_gpu_hist) and (
            sum(_gpu_hist) / len(_gpu_hist)) >= _env_float(
                "VC_REMOTE_GPU_BUSY", 80.0)
        vram = _gpu_vram
    vram_ok = vram is not None and vram >= _env_float("VC_REMOTE_GPU_VRAM", 0.9)
    return util_ok or vram_ok


# ── 智能路由 ───────────────────────────────────────────────

def route_speakers() -> RemoteClient | None:
    """speakers 远程优先：Mac 健康 + embedder 空间一致 + speakers 道有空位。

    embedder 门控是声纹红线（§4.4）：Mac 只部署了 ECAPA；本机若在
    ERES2Net（闲置进化后）空间，两边嵌入不可比 → 拒走远程。
    """
    if not enabled():
        return None
    c = _client()
    h = c.health()
    if not h:
        return None
    from app import speakers as speakers_mod

    local_tag = speakers_mod.resolve_embedder_tag()
    remote_tag = (h.get("embedder") or {}).get("tag") or ""
    if not remote_tag or remote_tag != local_tag:
        _log.debug("speakers 不走远程：embedder 空间不一致 (%s != %s)",
                   local_tag, remote_tag)
        return None
    lane = (h.get("lanes") or {}).get("speakers") or {}
    if lane.get("busy", 0) + lane.get("pending", 0) >= lane.get("max", 1):
        return None
    return c


def _mac_units(h: dict) -> int:
    """Mac 当前在途单元总数（三道位 busy+pending 之和，负载均衡的 Mac 侧读数）。"""
    return sum((ln.get("busy") or 0) + (ln.get("pending") or 0)
               for ln in (h.get("lanes") or {}).values())


def route_separate(backlog: int | None = None) -> RemoteClient | None:
    """separate **双机均衡调度**（两台机器算力同等对待）。

    ``balance``（默认）：数两侧在途单元——Mac 取全部道位 busy+pending 之和，
    Windows 取 gpu 道真实积压（调用方须扣除自身占票）+ GPU 高占用（试听/
    外部程序这类任务道看不到的消耗）；谁闲发谁，**平局倾向 Mac**——本机
    5060Ti 是前台交互/训练/Whisper 的稀缺资源。Mac separate 道满 → 不排队，
    走本地拿即时算力；Mac 不健康 → 本地。

    ``VC_REMOTE_SEPARATE_MODE`` 切换：``balance``（默认）/ ``always``（只要
    Mac 道空闲就分流）/ ``pressure``（旧行为：仅本机积压 ≥ 阈值或 GPU 高占用
    才分流，``backlog``/``gpu_busy`` 仅在此模式参与判定）。

    ``backlog`` 语义不变：调用方的**真实积压**——gpu 道执行中须扣除本任务
    自身那一票（见 run_separation 钩子）；传 None（如 Mac worker 自跑）按 0。
    """
    if not enabled():
        return None
    mode = os.environ.get("VC_REMOTE_SEPARATE_MODE", "balance").strip().lower()
    c = _client()
    h = c.health()
    if not h:
        return None
    lane = (h.get("lanes") or {}).get("separate") or {}
    if lane.get("busy", 0) + lane.get("pending", 0) >= lane.get("max", 1):
        return None              # Mac separate 道满：不排队，本机即时算力
    if mode == "pressure":
        backlog_ok = backlog is not None and backlog >= _env_int(
            "VC_REMOTE_SEPARATE_BACKLOG", 1)
        if not backlog_ok and not gpu_busy():
            return None
    elif mode == "balance":
        win = (backlog or 0) + (1 if gpu_busy() else 0)
        if _mac_units(h) > win:
            return None          # Mac 在途更多：本机补位（平均分配）
    # mode == "always"，或 balance 判定 Mac 不更忙 → 分流
    return c


def status() -> dict:
    """Mac worker 路由状态快照（顶栏展示 / 运维自省用，**不参与路由决策**）。

    health 自带缓存（正 30s / 负 60s），秒级轮询不会造成探测风暴——离线态
    负缓存窗口内最多一次 ≤3s 的真实探测。online 时附带 embedder 空间两侧
    tag 比对（speakers 路由红线）与 separate/speakers 道占用。
    """
    if not enabled():
        return {"enabled": False, "online": False}
    c = _client()
    h = c.health()
    out: dict = {"enabled": True, "url": c.base, "online": bool(h)}
    if h:
        out["embedder_tag"] = (h.get("embedder") or {}).get("tag") or ""
        out["lanes"] = h.get("lanes") or {}
        gsv = h.get("gptsovits") or {}
        out["gptsovits"] = {"tag": gsv.get("tag") or "",
                            "models": gsv.get("models") or {},
                            "local_tag": _gsv_local_tag({})}
        try:
            from app import speakers as speakers_mod

            out["local_embedder_tag"] = speakers_mod.resolve_embedder_tag()
        except Exception:  # noqa: BLE001
            out["local_embedder_tag"] = ""
    return out


# ── 副屏监视页数据通道（app/monitor_push.py 消费）─────────

def push_monitor_stats(payload: dict) -> bool:
    """把本机监视快照推给 Mac worker（/stats/win，docs §10）。

    与 route_* 不同：这是纯观测通道，任何失败都静默 False——监视绝不能
    反过来打扰业务任务。
    """
    if not enabled():
        return False
    return _client().push_stats(payload)


# ── 远程执行（失败 → None，调用方全量本地兜底） ────────────

def try_separate(wav_path, out_dir, *, model: str = "htdemucs",
                 stems: str = "vocals", progress=None, cancelled=None,
                 backlog: int | None = None) -> dict | None:
    """经 Mac 跑人声分离，返回与 run_separation 同形状的结果。

    progress(frac, message) / cancelled() 由调用方注入（映射回本地任务进度
    与取消语义）；取消 → 删远程 job 并抛 TaskCancelled。任何失败先清理
    半成品再返回 None（本地全量重跑，绝不降级）。
    """
    c = route_separate(backlog)
    if c is None:
        return None
    stem = Path(wav_path).stem
    model_name = model or "htdemucs"
    stems = stems or "vocals"
    model_dir = Path(out_dir) / model_name / stem
    t0 = time.time()
    try:
        _log.info("separate → Mac worker（backlog=%s）", backlog)
        sha = c.push_file(wav_path)
        if progress:
            progress(0.08, "音频已上传")
        if cancelled and cancelled():
            raise TaskCancelled()
        job = c.submit("separate", {"model": model_name, "stems": stems}, [sha])
        state = _wait_job(c, job, progress, cancelled,
                          base=0.1, span=0.82, what="Mac 分离")
        files = (state.get("result") or {}).get("files") or []
        vocals_name, no_name = f"{stems}.wav", f"no_{stems}.wav"
        if not files:
            files = [vocals_name, no_name]
        model_dir.mkdir(parents=True, exist_ok=True)
        c.fetch_file(job, files[0], model_dir / vocals_name)
        if progress:
            progress(0.95, "下载伴奏")
        c.fetch_file(job, files[1], model_dir / no_name)
        device = (state.get("result") or {}).get("device") or "mps"
        _log.info("separate ← Mac 完成（%.1fs, device=%s）", time.time() - t0, device)
        return {"model_dir": str(model_dir),
                "vocals": str(model_dir / vocals_name),
                "no_vocals": str(model_dir / no_name),
                "device": f"remote:{device}"}
    except TaskCancelled:
        raise
    except Exception as exc:  # noqa: BLE001  全量本地兜底
        _log.warning("separate 远程失败，回落本地: %s", exc)
        if model_dir.exists():
            shutil.rmtree(model_dir, ignore_errors=True)
        return None


def try_speakers(sources, progress_cb=None):
    """经 Mac 跑说话人分析，返回与 generate_speakers_project 同形状的结果。

    embedder 门控在 route_speakers 里；任何失败返回 None → 本地全量重跑。
    """
    if not sources:
        return None
    c = route_speakers()
    if c is None:
        return None
    t0 = time.time()
    try:
        _log.info("speakers → Mac worker（%d 素材）", len(sources))
        payloads, inputs = [], []
        for i, s in enumerate(sources):
            sha = c.push_file(s["wav_path"])
            payloads.append({"file": sha, "subs": s.get("subs") or []})
            inputs.append(sha)
            if progress_cb:
                progress_cb(0.3 * (i + 1) / len(sources))  # 上传阶段 0~0.3
        job = c.submit("speakers", {"sources": payloads}, inputs)
        state = _wait_job(c, job, None, None,
                          base=0.3, span=0.65, what="Mac 说话人分析")
        res = state.get("result") or {}
        import numpy as np

        le = {str(k): np.asarray(v, dtype=np.float64)
              for k, v in (res.get("label_embeddings") or {}).items()}
        _log.info("speakers ← Mac 完成（%.1fs, %s 说话人）",
                  time.time() - t0, res.get("n_speakers"))
        return {"quality": str(res.get("quality") or ""),
                "n_speakers": int(res.get("n_speakers") or 0),
                "label_embeddings": le,
                "items": res.get("items") or []}
    except Exception as exc:  # noqa: BLE001  全量本地兜底
        _log.warning("speakers 远程失败，回落本地: %s", exc)
        return None


# ── preprocess 分流（GPT-SoVITS 预处理步骤 2/3） ───────────

def _gsv_local_tag(settings: dict) -> str:
    """本机 GPT-SoVITS 步骤 2/3 脚本内容指纹（12hex ×2）。

    与 Mac /health ``gptsovits.tag`` 同一算法。跨版本特征红线（镜像 embedder
    tag 门）：两侧脚本不一致宁可本地跑，杜绝不同版本 prepare 脚本产出的
    特征混进同一次训练。根目录不可用返回 ""（永远对不上 → 本地）。
    """
    try:
        import hashlib

        from app import gptsovits as gsv

        pd = gsv.require_root(settings) / "GPT_SoVITS" / "prepare_datasets"
        h2 = hashlib.sha256((pd / "2-get-hubert-wav32k.py").read_bytes()).hexdigest()[:12]
        h3 = hashlib.sha256((pd / "3-get-semantic.py").read_bytes()).hexdigest()[:12]
        return f"{h2}:{h3}"
    except Exception:  # noqa: BLE001
        return ""


def route_preprocess(settings: dict) -> "RemoteClient | None":
    """preprocess 远程优先：开关 + 健康 + 脚本指纹一致 + 版本白名单 + 道空闲。

    版本白名单：Mac 部署了哪些版本的 s2G 底模就放行哪些（v2 的
    gsv-v2final-pretrained、v2ProPlus 的 v2Pro/s2Gv2ProPlus.pth）。步骤 1
    （BERT 文本，依赖 pyopenjtalk）不在分流范围，由调用方在本机先行完成；
    v2Pro 系的步骤 4（说话人嵌入）同样留本机——产物协议不盖 7-sv_cn。
    """
    if not enabled() or _env_int("VC_REMOTE_PREPROCESS", 1) != 1:
        return None
    version = settings.get("version") or "v2"
    if version not in ("v2", "v2ProPlus"):
        return None
    c = _client()
    h = c.health()
    if not h:
        return None
    gsv = h.get("gptsovits") or {}
    if not gsv.get("tag") or gsv.get("tag") != _gsv_local_tag(settings):
        return None
    # 步骤 2/3 消费的模型：chinese-hubert-base（共用）+ 各版本 s2G。
    # 步骤 1 的 roberta 与 v2Pro 系步骤 4 的 sv ckpt 不在 Mac 部署
    # （models.bert/sv 仅信息展示，对应步骤留本机）。
    models = gsv.get("models") or {}
    if not models.get("hubert"):
        return None
    if version == "v2" and not models.get("s2g"):
        return None
    if version == "v2ProPlus" and not models.get("s2g_v2proplus"):
        return None
    lane = (h.get("lanes") or {}).get("preprocess") or {}
    if lane.get("busy", 0) + lane.get("pending", 0) >= lane.get("max", 1):
        return None
    return c


def try_preprocess(settings: dict, exp: str, *, steps=("2", "3"),
                   progress=None, cancelled=None, log=None) -> dict | None:
    """经 Mac 跑 GPT-SoVITS 预处理步骤子集（v1: 2-get-hubert-wav32k + 3-get-semantic）。

    前置：本机已完成步骤 1（exp 目录里已有 2-name2text.txt）。
    上传走 sha 去重——同一数据集重复训练近乎零上传。产物 zip 解包到
    exp 目录下的临时目录、全部就位后才搬入正式路径；任何失败（含校验
    不过）返回 None → 调用方 run_preprocess 全量本地重跑，不留半成品。
    取消语义与 try_separate 相同：上抛 TaskCancelled，远程 job 一并取消。
    """
    progress = progress or (lambda p, m="": None)
    c = route_preprocess(settings)
    if c is None:
        return None
    t0 = time.time()
    tmp_dir: Path | None = None
    try:
        from app import gptsovits as gsv

        expd = Path(gsv.exp_dir(settings, exp))
        list_path = expd / "list.txt"
        text_path = expd / "2-name2text.txt"
        if not list_path.is_file() or not text_path.is_file():
            return None
        wavs: list[str] = []
        for ln in list_path.read_text(encoding="utf-8").splitlines():
            name = Path(ln.split("|", 1)[0].strip()).name if ln.strip() else ""
            if name and name not in wavs:
                wavs.append(name)
        if not wavs:
            return None
        missing = [w for w in wavs if not (expd / w).is_file()]
        if missing:
            _log.warning("preprocess 远程跳过：缺 wav（%s…）", missing[:3])
            return None
        _log.info("preprocess → Mac worker（%d wav, steps=%s）",
                  len(wavs), ",".join(steps))
        list_sha = c.push_file(list_path)
        text_sha = c.push_file(text_path)
        inputs = [list_sha, text_sha]
        wav_names: dict[str, str] = {}
        for i, name in enumerate(wavs):
            sha = c.push_file(expd / name)
            inputs.append(sha)
            wav_names[sha] = name
            progress(0.35 * (i + 1) / len(wavs),
                     f"上传数据集 {i + 1}/{len(wavs)}")
        if cancelled and cancelled():
            raise TaskCancelled()
        job = c.submit("preprocess", {
            "exp": exp, "version": settings.get("version") or "v2",
            "steps": list(steps), "list_sha": list_sha, "text_sha": text_sha,
            "wav_names": wav_names}, inputs)
        state = _wait_job(c, job, progress, cancelled,
                          base=0.35, span=0.5, what="Mac 预处理")
        res = state.get("result") or {}
        import tempfile
        import zipfile
        fd, zip_tmp = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        zip_path = Path(zip_tmp)
        try:
            progress(0.9, "下载预处理产物…")
            c.fetch_file(job, "products.zip", zip_path)
            tmp_dir = expd / ".vc_remote_unpack"
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir.mkdir(parents=True)
            with zipfile.ZipFile(zip_path) as zf:
                root_real = str(tmp_dir.resolve())
                for info in zf.infolist():
                    target = tmp_dir / info.filename
                    if not str(target.resolve()).startswith(root_real):
                        raise RuntimeError(f"zip 内非法路径: {info.filename}")
                zf.extractall(tmp_dir)
            for item in list(tmp_dir.iterdir()):
                dst = expd / item.name
                if dst.is_dir():
                    shutil.rmtree(dst)
                elif dst.exists():
                    dst.unlink()
                shutil.move(str(item), str(dst))
        finally:
            zip_path.unlink(missing_ok=True)
        products = list(gsv._PREPROCESS_PRODUCTS)
        if (settings.get("version") or "v2") in ("v2Pro", "v2ProPlus"):
            products.append("7-sv_cn")
        absent = [p for p in products
                  if not (expd / p).exists()]
        if absent:
            raise RuntimeError(f"远程产物缺失: {absent}")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir = None
        elapsed = time.time() - t0
        _log.info("preprocess ← Mac 完成（%.1fs, %d wav, device=%s）",
                  elapsed, len(wavs), res.get("device"))
        progress(1.0, "预处理完成（Mac 分流）")
        return {"ok": True, "device": f"remote:{res.get('device') or 'mps'}",
                "n_wavs": len(wavs), "steps": list(steps),
                "elapsed": round(elapsed, 1)}
    except TaskCancelled:
        raise
    except Exception as exc:  # noqa: BLE001  全量本地兜底
        _log.warning("preprocess 远程失败，回落本地: %s", exc)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return None


def route_ocr(n_frames: int) -> "RemoteClient | None":
    """ocr 远程优先：开关 + 健康 + 道空闲。OCR 无模型版本耦合（RapidOCR 自带模型），
    不设指纹门；帧图走 sha 去重，重跑同素材近乎零上传。"""
    if not enabled() or _env_int("VC_REMOTE_OCR", 1) != 1:
        return None
    c = _client()
    h = c.health()
    if not h:
        return None
    lane = (h.get("lanes") or {}).get("ocr")
    if not lane:
        return None  # worker 未升级到带 ocr 道
    if lane.get("busy", 0) + lane.get("pending", 0) >= lane.get("max", 2):
        return None
    return c


def try_ocr(frames: list[dict], workdir: Path, *, progress=None,
            cancelled=None, log=None) -> dict | None:
    """经 Mac 跑批量帧 OCR。frames: [{"png": 路径, "t": 秒}]。

    产物 ocr_result.json 落 workdir/llm_fix/tmp/；返回 {"frames": [...]} 或
    None（任何失败 → 调用方本地 RapidOCR 兜底）。分批提交（每批 200 帧），
    单批失败回落本地全部重跑——与 try_separate 的「不留半成品」语义一致。
    """
    progress = progress or (lambda p, m="": None)
    c = route_ocr(len(frames))
    if c is None:
        return None
    import tempfile
    t0 = time.time()
    BATCH = 200
    try:
        import json as _json
        all_frames: list[dict] = []
        for b0 in range(0, len(frames), BATCH):
            batch = frames[b0:b0 + BATCH]
            inputs: list[str] = []
            fr_params: list[dict] = []
            for i, fr in enumerate(batch):
                sha = c.push_file(fr["png"])
                inputs.append(sha)
                fr_params.append({"file": sha, "t": fr.get("t")})
                progress(0.4 * (b0 + i + 1) / len(frames),
                         f"上传帧 {b0 + i + 1}/{len(frames)}")
            if cancelled and cancelled():
                raise TaskCancelled()
            job = c.submit("ocr", {"frames": fr_params}, inputs)
            state = _wait_job(c, job, progress, cancelled,
                              base=0.4, span=0.55, what="Mac OCR")
            fd, tmp = tempfile.mkstemp(suffix=".json", dir=str(workdir))
            os.close(fd)
            try:
                c.fetch_file(job, "ocr_result.json", Path(tmp))
                part = _json.loads(Path(tmp).read_text(encoding="utf-8"))
                all_frames.extend(part.get("frames") or [])
            finally:
                Path(tmp).unlink(missing_ok=True)
        elapsed = time.time() - t0
        _log.info("ocr ← Mac 完成（%.1fs, %d 帧）", elapsed, len(all_frames))
        progress(1.0, "OCR 完成（Mac 分流）")
        return {"frames": all_frames, "device": "remote:mac",
                "elapsed": round(elapsed, 1)}
    except TaskCancelled:
        raise
    except Exception as exc:  # noqa: BLE001  本地兜底
        _log.warning("ocr 远程失败，回落本地: %s", exc)
        return None


def _wait_job(c: RemoteClient, job_id: str, progress, cancelled,
              *, base: float, span: float, what: str) -> dict:
    """轮询到终态；进度映射进 [base, base+span]；取消 → DELETE + TaskCancelled。"""
    deadline = time.time() + _env_float("VC_REMOTE_JOB_TIMEOUT", 3600.0)
    interval = _env_float("VC_REMOTE_POLL_INTERVAL", 1.0)
    while True:
        if cancelled and cancelled():
            c.cancel(job_id)
            raise TaskCancelled()
        state = c.poll(job_id)
        s = state.get("state")
        if s == "running" and progress:
            p = float(state.get("progress") or 0.0)
            progress(base + span * p, state.get("message") or what)
        if s == "done":
            return state
        if s in ("error", "cancelled"):
            raise RuntimeError(f"{what}任务 {s}: {state.get('message')}")
        if time.time() > deadline:
            c.cancel(job_id)
            raise RuntimeError(
                f"{what}任务超时（>{_env_float('VC_REMOTE_JOB_TIMEOUT', 3600.0):.0f}s）")
        time.sleep(interval)
