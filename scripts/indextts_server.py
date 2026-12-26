"""IndexTTS-2.5 常驻推理服务（stdlib http.server，无第三方 web 依赖）。

由 VoiceCut 主实例经 app/indextts.start_server 用 index-tts 专属 venv
（py3.11 + torch 2.8 cu128）拉起，端口默认 9881（9880 是 GPT-SoVITS api）。

端点：
- GET  /health → {"ok": true, "model": "IndexTTS-2.5", "device": ...}
- POST /tts    → body {"text", "ref_wav", "lang"}（lang 大小写不敏感，如 ZH/JA）
                 返回 wav bytes；失败 500 {"error"}

模型在启动即加载（17~32s，health 就绪即模型可用）；推理全局串行（单卡单并发）。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_LOCK = threading.Lock()
_TTS = None
_ARGS = None


def _peak_normalize(wav_bytes: bytes) -> bytes:
    """峰值归一化到 -1 dBFS。

    背景：本机（RTX 5060 Ti / torch 2.8 cu128）上 bigvgan 输出幅度只有
    ~0.003（正常应 ~0.5），wav 内容正确但电平低 ~44dB。引擎层根因未明，
    在集成层做峰值归一兜底：静音（峰值近零）保持原样不放大噪声地板。
    """
    import io
    import wave as _wave

    with _wave.open(io.BytesIO(wav_bytes), "rb") as w:
        params = w.getparams()
        frames = w.readframes(params.nframes)
    n = params.nframes * params.nchannels
    samples = memoryview(frames).cast("h")
    peak = max((abs(v) for v in samples), default=0)
    if peak < 1 or peak > 32000:          # 全静音或已接近满幅：不动
        return wav_bytes
    gain = 32000 / peak
    fixed = b"".join(
        int(max(-32767, min(32767, v * gain))).to_bytes(2, "little", signed=True)
        for v in samples
    )
    buf = io.BytesIO()
    with _wave.open(buf, "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(fixed)
    return buf.getvalue()


def _load_model():
    global _TTS
    if _TTS is not None:
        return _TTS
    # index-tts 仓库在其自身 cwd 下运行，indextts 包直接可导入
    from indextts.infer_v2_5 import IndexTTS2  # noqa: E402

    t0 = time.time()
    print(f">> loading IndexTTS-2.5 from {_ARGS.model_dir} …", flush=True)
    _TTS = IndexTTS2(cfg_path=str(Path(_ARGS.model_dir) / "config.yaml"),
                     model_dir=_ARGS.model_dir, use_bf16=True)
    print(f">> model loaded in {time.time() - t0:.0f}s", flush=True)
    return _TTS


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 静默默认访问日志
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            self._json(200, {"ok": True, "model": "IndexTTS-2.5",
                             "loaded": _TTS is not None})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/tts":
            self._json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            text = (req.get("text") or "").strip()
            ref = req.get("ref_wav") or ""
            lang = (req.get("lang") or "ZH").upper()
            if not text or not ref:
                self._json(400, {"error": "text/ref_wav 为空"})
                return
            if not Path(ref).exists():
                self._json(400, {"error": f"ref_wav 不存在: {ref}"})
                return
            tts = _load_model()
            with _LOCK:
                with tempfile.TemporaryDirectory() as td:
                    out = Path(td) / "out.wav"
                    t0 = time.time()
                    tts.infer(spk_audio_prompt=ref, text=text, lang=lang,
                              output_path=str(out))
                    data = _peak_normalize(out.read_bytes())
            print(f">> tts ok lang={lang} {time.time() - t0:.1f}s "
                  f"{len(data) / 1e6:.1f}MB", flush=True)
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:  # noqa: BLE001
            print(">> tts FAIL:", repr(exc), flush=True)
            try:
                self._json(500, {"error": str(exc)[:500]})
            except Exception:  # noqa: BLE001
                pass


def main() -> None:
    global _ARGS
    p = argparse.ArgumentParser()
    p.add_argument("--model_dir", default="./checkpoints")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9881)
    _ARGS = p.parse_args()
    try:
        _load_model()
    except Exception as exc:  # noqa: BLE001
        print(f">> model load FAILED: {exc!r}", file=sys.stderr, flush=True)
        sys.exit(1)
    srv = ThreadingHTTPServer((_ARGS.host, _ARGS.port), Handler)
    print(f">> IndexTTS-2.5 server ready on {_ARGS.host}:{_ARGS.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
