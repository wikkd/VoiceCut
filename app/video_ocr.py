"""视频硬字幕 OCR：ffmpeg 抽帧 + RapidOCR 识别底部字幕带（CPU，不占 GPU）。

用途：LLM 检测 agent 的取证工具。素材对应的 B 站视频带烧录字幕——
中日双语视频的日文行可直接对照写法，纯中文视频的译文行可作语义旁证。
时间轴与素材音频一致（wav 从同一视频抽出）；注意上传者字幕显示可能有
±1s 迟滞，OCR 是逐帧快照，相邻帧合并相同行即得「该行显示的时间段」。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from app.config import find_ffmpeg

_engine = None

# 字幕带：底部 35%（双语布局的日文行也在这个带里，实测 CD01/CD03）
BAND_CROP = "crop=iw:ih*0.35:0:ih*0.65"
# 放大 2 倍利于小字号日文行的检测
BAND_SCALE = "scale=iw*2:ih*2:flags=lanczos"


def _get_engine():
    global _engine
    if _engine is None:
        from rapidocr_onnxruntime import RapidOCR
        _engine = RapidOCR()
    return _engine


def extract_frame(video: str | Path, t: float, out: str | Path,
                  *, scale: bool = True) -> None:
    """抽出视频 t 秒处的字幕带帧存为 PNG。"""
    vf = BAND_CROP + ("," + BAND_SCALE if scale else "")
    subprocess.run(
        [find_ffmpeg(), "-y", "-ss", f"{t:.3f}", "-i", str(video),
         "-frames:v", "1", "-vf", vf, str(out)],
        check=True, capture_output=True)


def ocr_frame_lines(png: str | Path) -> list[str]:
    """识别单帧字幕带，返回文本行（RapidOCR 自带自上而下排序）。"""
    result, _ = _get_engine()(str(png))
    return [text for _, text, _ in (result or [])]


def ocr_window(video: str | Path, t0: float, t1: float, *,
               max_frames: int = 12, tmp_dir: str | Path,
               prefix: str = "hs") -> list[dict]:
    """在 [t0,t1] 窗口内均匀抽帧 OCR，合并相邻相同行。

    返回 [{"t0","t1","lines"}]，lines 为该时间段显示的字幕行
    （可能为空 = 该时段无字幕）。PNG 快照落在 tmp_dir、读后即删。
    """
    tmp = Path(tmp_dir)
    tmp.mkdir(parents=True, exist_ok=True)
    n = max(2, min(max_frames, int((t1 - t0) / 0.5) + 1))
    step = (t1 - t0) / n
    frames: list[dict] = []
    pngs: list[Path] = []
    try:
        for i in range(n + 1):
            t = min(t1, t0 + i * step)
            png = tmp / f"{prefix}_{i:02d}.png"
            pngs.append(png)
            extract_frame(video, t, png)
            frames.append({"t": round(t, 2), "lines": ocr_frame_lines(png)})
    finally:
        for p in pngs:
            p.unlink(missing_ok=True)
    out: list[dict] = []
    for fr in frames:
        if out and out[-1]["lines"] == fr["lines"]:
            out[-1]["t1"] = fr["t"]
        else:
            out.append({"t0": fr["t"], "t1": fr["t"], "lines": fr["lines"]})
    return out
