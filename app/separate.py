"""人声分离：demucs htdemucs（--two-stems=vocals）。

产物: 人声轨 vocals.wav + 伴奏轨 no_vocals.wav，两条都进素材列表。
首次运行会自动下载 htdemucs 模型 (~300MB)。
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from app.tasks import TaskCancelled, TaskManager


def demucs_path() -> str:
    return str(Path(sys.executable).parent / "python.exe")


def resolve_device(device: str) -> str:
    """demucs CLI 只认 cpu/cuda 等具体设备；``auto`` 在这里解析（统一入口，
    手动分离与训练质检链共用）。有 CUDA 用 cuda，Apple silicon 用 mps
    （Mac worker 实测可用，见 docs/HANDOVER-MAC-WORKER.md §3.4）；torch
    缺失/损坏时退 CPU。"""
    if device != "auto":
        return device
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        return "cpu"
    except Exception:  # noqa: BLE001
        return "cpu"


def run_separation(
    wav_path: str | Path,
    out_dir: str | Path,
    *,
    model: str = "htdemucs",
    stems: str = "vocals",
    device: str = "auto",          # auto | cuda | cpu
    task_id: str | None = None,
    tasks: TaskManager | None = None,
) -> dict:
    """运行 demucs 分离，返回 {model_dir, vocals, no_vocals, device}。

    通过解析 stdout 更新任务进度（demucs 输出 "track_i/ total | ..."）。
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = Path(wav_path)

    # 远程路由（docs/HANDOVER-MAC-WORKER.md §4.3/§9）：双机均衡——数两侧
    # 在途单元（本机 = gpu 道真实积压+GPU 高占用，Mac = 全部道位之和），谁闲
    # 发谁、平局倾向 Mac；远程失败全量回落本地（不留半成品）。
    # enabled() 为假（含 Mac worker 自身执行本函数时）零开销跳过——参数里
    # 的 tasks.backlog 调用只允许在 Windows 主机侧求值。
    from app import remote as remote_mod

    if remote_mod.enabled():
        _backlog = 0
        if tasks is not None and hasattr(tasks, "backlog"):
            # 真实积压 = pending+running 扣除本任务自身：gpu 道执行时
            # TaskManager.backlog 会把正在跑的自己数进去；cpu 道（提交期
            # 预路由）则不占 gpu 道名额，无需扣除。
            _backlog = tasks.backlog("gpu")
            if task_id and hasattr(tasks, "get"):
                _t = tasks.get(task_id)
                if _t is not None and _t.get("lane") == "gpu":
                    _backlog -= 1
        _remote_res = remote_mod.try_separate(
            wav_path, out_dir, model=model, stems=stems,
            progress=(lambda p, m="": tasks.update(task_id, progress=p, message=m))
                     if (tasks is not None and task_id) else None,
            cancelled=(lambda: tasks.cancelled(task_id))
                     if (tasks is not None and task_id) else None,
            backlog=max(0, _backlog))
        if _remote_res is not None:
            return _remote_res

    device = resolve_device(device)

    cmd = [
        sys.executable, "-m", "demucs.separate",
        "--two-stems", stems,
        "-n", model,
        "-o", str(out_dir),
        "-d", device,
        str(wav_path),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace")
    pattern = re.compile(r"(\d+)\s*/\s*(\d+)\s*\|")
    assert proc.stdout is not None
    for line in proc.stdout:
        if tasks and task_id and tasks.cancelled(task_id):
            proc.kill()
            proc.wait()
            raise TaskCancelled()
        if tasks and task_id:
            m = pattern.search(line)
            if m:
                try:
                    tasks.update(task_id, progress=float(m.group(1)) / float(m.group(2)),
                                 message=f"分离中 ({m.group(1)}/{m.group(2)})")
                except ZeroDivisionError:
                    pass
        print(f"[demucs] {line.rstrip()}")
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"demucs 分离失败 (rc={rc})，请查看日志")

    model_dir = out_dir / model / wav_path.stem
    vocals = model_dir / f"{stems}.wav"
    no_vocals = model_dir / f"no_{stems}.wav"
    if not vocals.exists() or not no_vocals.exists():
        raise RuntimeError(f"分离产物缺失: {model_dir}")
    return {"model_dir": str(model_dir), "vocals": str(vocals), "no_vocals": str(no_vocals), "device": device}
