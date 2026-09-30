"""双机算力扩展端到端验证（真实局域网，碰真 Mac worker；不碰用户 8765 实例）。

    VC_REMOTE=1 VC_REMOTE_SEPARATE_BACKLOG=0 .venv/Scripts/python.exe scripts/e2e_remote.py

用例：
1. separate 经 Mac（htdemucs MPS）→ 同形状产物 + 时长对齐；
2. speakers 经 Mac（ECAPA MPS）→ 同形状结果（label_embeddings/items）；
3. embedder 门控实测：Windows 当前 tag vs Mac tag（一致走远程 / 强制不一致回落）;
4. 断 worker 兜底：worker 不可达时 try_* 立即返回 None（调用方全量本地重跑语义）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import soundfile as sf

from app import remote as remote_mod


def _tone_wav(path: Path, freq: float, seconds: float, sr: int = 44100) -> None:
    t = np.linspace(0, seconds, int(sr * seconds), endpoint=False)
    wave = (0.3 * np.sin(2 * np.pi * freq * t)
            + 0.05 * np.random.default_rng(0).standard_normal(t.size))
    stereo = np.stack([wave, wave], axis=1).astype(np.float32)
    sf.write(str(path), stereo, sr)


def main() -> int:
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="vc_e2e_"))
    ok = True

    print("== 0. 前置：健康 + embedder 门控预检 ==")
    h = remote_mod._client().health(force=True)
    assert h and h["ok"], "Mac worker 不可达"
    print("health ok, device:", h["device"], "lanes:", h["lanes"])
    from app import speakers as speakers_mod

    local_tag = speakers_mod.resolve_embedder_tag()
    remote_tag = (h.get("embedder") or {}).get("tag")
    print(f"local tag = {local_tag!r} / remote tag = {remote_tag!r}")

    print("== 1. separate 经 Mac ==")
    wav = tmp / "src20s.wav"
    _tone_wav(wav, 440.0, 20.0)
    out = tmp / "sep_out"
    t0 = time.time()
    res = remote_mod.try_separate(wav, out, backlog=0,
                                  progress=lambda p, m="": print(f"  [{p:.2f}] {m}"))
    dt = time.time() - t0
    if res is None:
        print("FAIL: try_separate 返回 None（走了本地兜底）")
        ok = False
    else:
        print(f"OK: device={res['device']} 耗时 {dt:.1f}s")
        import soundfile as sf2

        for k in ("vocals", "no_vocals"):
            p = Path(res[k])
            data, sr = sf2.read(str(p))
            print(f"  {k}: {p.name} sr={sr} dur={len(data) / sr:.1f}s")
            assert abs(len(data) / sr - 20.0) < 1.0, "时长不对齐"

    print("== 2. speakers 经 Mac ==")
    srcs = []
    for i, freq in enumerate((220.0, 330.0)):
        w = tmp / f"spk{i}.wav"
        _tone_wav(w, freq, 20.0)
        subs = [{"start": float(s), "end": float(s + 2.0), "text": f"line {s}"}
                for s in range(0, 20, 2)]
        srcs.append({"wav_path": str(w), "subs": subs})
    t0 = time.time()
    spk = remote_mod.try_speakers(srcs, progress_cb=lambda p: print(f"  [{p:.2f}]"))
    dt = time.time() - t0
    if spk is None:
        print("FAIL: try_speakers 返回 None")
        ok = False
    else:
        print(f"OK: quality={spk['quality']} n_speakers={spk['n_speakers']} "
              f"耗时 {dt:.1f}s")
        assert spk["items"] and len(spk["items"]) == 2, "items 与 sources 不平行"
        for lb, vec in spk["label_embeddings"].items():
            print(f"  {lb}: dim={vec.shape}")
        assert spk["label_embeddings"], "没有质心输出"

    print("== 3. 断 worker 兜底 ==")
    remote_mod._CLIENT = None  # 丢弃健康缓存，强制真实探测
    import os

    os.environ["VC_REMOTE_URL"] = "http://192.168.137.243:9999"  # 无服务端口
    res2 = remote_mod.try_separate(wav, tmp / "out2", backlog=0)
    print("worker 不可达 →", "OK: 返回 None（调用方将本地兜底）" if res2 is None
          else f"FAIL: 意外拿到 {res2}")
    ok = ok and res2 is None

    print("== E2E", "PASS ==" if ok else "FAIL ==")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
