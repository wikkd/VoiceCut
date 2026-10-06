"""IndexTTS-2.5 客户端：常驻服务管理 + 合成调用（混合策略的中文引擎）。

服务本体 scripts/indextts_server.py 用 index-tts 专属 venv（py3.11 +
torch 2.8 cu128）跑，与主 venv 隔离；本模块负责拉起/健康检查/HTTP 调用，
模式完全镜像 app.gptsovits.start_api（单例 + 签名防重启 + 端口遗留清理）。

混合策略语义（web 层分派）：text_lang=zh → 本引擎（母语级中文韵律）；
ja/en → GPT-SoVITS 微调模型（本尊音色）。"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

_repo = Path(__file__).resolve().parents[1]

DEFAULT_PORT = 9881
DEFAULT_ROOT = str(_repo / "index-tts")

_proc: subprocess.Popen | None = None
_sig: str | None = None


def detect_python(root: str | Path) -> str:
    root = Path(root)
    for cand in (root / ".venv" / "Scripts" / "python.exe",
                 root / ".venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return "python"


def settings_ready(settings: dict | None = None) -> bool:
    """IndexTTS 部署完整性（仓库+服务脚本存在）。settings 缺省用默认根。"""
    root = Path((settings or {}).get("indextts_root") or DEFAULT_ROOT)
    return (root / "indextts" / "infer_v2_5.py").exists() and \
        Path(_server_script()).exists()


def _server_script() -> Path:
    return _repo / "scripts" / "indextts_server.py"


def _kill_port_owner(port: int) -> None:
    """杀掉占用 indextts 端口的外部遗留进程（场景同 gptsovits._kill_port_owner）。

    本进程 _proc 自己占着时不杀（由 stop_server 管）。"""
    if _proc is not None and _proc.poll() is None:
        return
    import os

    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             text=True, encoding="gbk", errors="replace",
                             timeout=15).stdout
    except Exception:  # noqa: BLE001
        return
    pids = set()
    for ln in out.splitlines():
        if f":{port} " in ln and "LISTENING" in ln.upper():
            parts = ln.split()
            if parts and parts[-1].isdigit() and int(parts[-1]) != os.getpid():
                pids.add(int(parts[-1]))
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            pass


def start_server(settings: dict, *, log_cb=None) -> bool:
    """确保 IndexTTS 服务就绪（单例 + 签名防重启）。失败抛 RuntimeError 带日志尾。"""
    global _proc, _sig
    root = Path(settings.get("indextts_root") or DEFAULT_ROOT)
    python = settings.get("indextts_python") or detect_python(root)
    port = int(settings.get("indextts_port") or DEFAULT_PORT)
    sig = f"{root}|{python}|{port}"
    if _proc is not None and _proc.poll() is None and _sig == sig:
        return True
    stop_server()
    _kill_port_owner(port)
    log_cb = log_cb or (lambda s: None)
    script = _server_script()
    if not script.exists() or not (root / "indextts" / "infer_v2_5.py").exists():
        raise RuntimeError(f"IndexTTS 未部署（缺 {script} 或 {root}/indextts）")
    log_cb("启动 IndexTTS-2.5 服务（首次加载模型约 20~40s）…")
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    _proc = subprocess.Popen(
        [python, str(script), "--model_dir", str(root / "checkpoints"),
         "--port", str(port)],
        cwd=str(root), env=dict(__import__("os").environ),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", creationflags=flags)
    _sig = sig

    import threading as _th
    from collections import deque as _dq

    tail: "deque[str]" = _dq(maxlen=30)
    _th.Thread(target=_drain, args=(_proc, tail), daemon=True).start()
    url = f"http://127.0.0.1:{port}/health"
    waited = 0.0
    while waited < 240:
        if _proc.poll() is not None:
            _proc = None
            _sig = None
            raise RuntimeError("IndexTTS 服务启动失败:\n" + "\n".join(tail)[-1500:])
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    log_cb("IndexTTS 服务就绪")
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(2)
            waited += 2
    raise RuntimeError("IndexTTS 服务启动超时（240s）:\n" + "\n".join(tail)[-1500:])


def _drain(proc: subprocess.Popen, tail: "deque") -> None:
    try:
        for ln in proc.stdout:
            tail.append(ln.rstrip())
    except Exception:  # noqa: BLE001
        pass


def stop_server() -> None:
    """停掉本进程拉起的 IndexTTS 服务（训练起跑前释放 ~6-7GB 显存）。幂等。"""
    global _proc, _sig
    if _proc is not None:
        try:
            _proc.terminate()
            try:
                _proc.wait(timeout=10)
            except Exception:  # noqa: BLE001
                _proc.kill()
        except Exception:  # noqa: BLE001
            pass
    _proc = None
    _sig = None


def infer(settings: dict, *, text: str, ref_wav: str, lang: str = "ZH",
          log_cb=None) -> bytes:
    """合成一段：服务就绪 → POST /tts → wav bytes。失败抛 RuntimeError。"""
    start_server(settings, log_cb=log_cb)
    port = int(settings.get("indextts_port") or DEFAULT_PORT)
    body = json.dumps({"text": text, "ref_wav": str(ref_wav),
                       "lang": (lang or "ZH").upper()}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/tts", data=body,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"IndexTTS 合成失败（HTTP {exc.code}）: {detail}") from exc
