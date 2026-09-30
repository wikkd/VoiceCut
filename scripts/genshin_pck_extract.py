"""原神日语音频 PCK 批量解包：AKPK 容器无缝切 WEM（RIFF 扫描，不依赖头部表猜测）。

用法：
  python scripts/genshin_pck_extract.py --list                 # 只统计
  python scripts/genshin_pck_extract.py --out F:/gs_wem        # 全量切 wem 到目标盘
  python scripts/genshin_pck_extract.py --out F:/gs_wav --wav  # 切完直接 vgmstream 转 wav

说明：PCK 内音频区是 346×N 个连续 RIFF wem（头 0x20ac 起，零间隙），用
RIFF 头自带 size 顺序扫描切分即可；不猜 AKPK 条目表布局。
WEM 解码用 workdir/exedra/vgmstream/vgmstream-cli.exe（r2117，支持 Custom Vorbis）。
"""
from __future__ import annotations

import argparse
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PCK_DIR = Path(r"F:\Genshin Impact Game\YuanShen_Data\StreamingAssets\AudioAssets\Japanese")
VGM = Path("workdir/exedra/vgmstream/vgmstream-cli.exe")


def split_pck(pck: Path, out_dir: Path) -> list[Path]:
    """切一个 pck 的全部 wem，落盘 {pck_stem}_{index}.wem，返回路径列表。"""
    data = pck.read_bytes()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = pck.stem
    paths = []
    pos = 0
    idx = 0
    while True:
        i = data.find(b"RIFF", pos)
        if i < 0:
            break
        sz = struct.unpack_from("<I", data, i + 4)[0] + 8
        dst = out_dir / f"{stem}_{idx:04d}.wem"
        if not dst.exists():
            dst.write_bytes(data[i:i + sz])
        paths.append(dst)
        pos = i + sz
        idx += 1
    return paths


def wem_to_wav(wem: Path, wav_dir: Path) -> tuple[Path, bool]:
    dst = wav_dir / (wem.stem + ".wav")
    if dst.exists():
        return dst, True
    r = subprocess.run([str(VGM), "-o", str(dst), str(wem)],
                       capture_output=True, timeout=120)
    return dst, r.returncode == 0 and dst.exists()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="只统计各 pck 的 wem 数")
    ap.add_argument("--out", default="F:/gs_wem", help="wem/wav 输出目录（默认 F 盘，C 盘空间不足）")
    ap.add_argument("--wav", action="store_true", help="切出 wem 后立即转 wav 并删 wem")
    ap.add_argument("--pck", help="只处理指定 pck 文件名（如 1001.pck）")
    args = ap.parse_args()

    files = sorted(PCK_DIR.glob("*.pck"))
    if args.pck:
        files = [p for p in files if p.name == args.pck]
    if not files:
        print("找不到 pck：", PCK_DIR)
        sys.exit(1)

    out = Path(args.out)
    t0 = time.time()
    total_wem = 0
    total_bad = 0
    for pck in files:
        paths = split_pck(pck, out / "wem" if args.wav else out)
        total_wem += len(paths)
        if args.list:
            print(f"{pck.name}: {len(paths)} wem")
            continue
        print(f"{pck.name}: 切出 {len(paths)} wem（{time.time()-t0:.0f}s）", flush=True)
        if args.wav:
            wav_dir = out / "wav"
            bad = 0
            with ThreadPoolExecutor(max_workers=8) as pool:
                for dst, ok in pool.map(lambda w: wem_to_wav(w, wav_dir), paths):
                    if not ok:
                        bad += 1
                        dst.unlink(missing_ok=True)
            total_bad += bad
            print(f"  → wav 完成，失败 {bad}", flush=True)
    print(f"总计 {total_wem} wem，失败 {total_bad}，用时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
