"""全量 OCR 复核：对有 preview.mp4 的素材逐段抽帧 OCR，比对段文本与画面字幕。

针对「文本与音频错位」的脏数据（2026-10-01 TV5/6/8/10 实测 5 处）做全库扫描。
每段取 [start+10%, end-10%] 窗口抽帧 OCR（避开段边界帧噪声），得到中文行后
与段文本做**无关性判定**——OCR 是中文、段文本是日文，不逐字比对，而是检测
三类结构化问题：

  A. empty_lock   锁定但无文本
  B. asr_garbage  文本疑似 ASR 幻觉/碎段（单假名、拉丁乱入、长度<2 且非喊声）
  C. ocr_conflict OCR 有实质行（≥2 汉字）且与段文本的**语义关键词**零交集
                  （用文本分片+翻译对照不可靠，改为把两者一起交给 LLM 审查判定）

产出 workdir/llm_fix/ocr_audit/<item>.json（逐段证据）+ audit_summary.json，
不写库。问题段清单交给 scripts/llm_ocr_review.py 走 LLM 裁决。

用法:
  .venv/Scripts/python.exe scripts/ocr_audit_all.py            # 全量
  ... ocr_audit_all.py --items m-cd3e563261,m-1b64f9e245      # 指定素材
  ... ocr_audit_all.py --check                                 # 只列范围不跑
限速：每素材 OCR 完 sleep 0.3s；帧 PNG 读后即删。断点续跑：audit_summary 里
已审的 item 自动跳过（--force 重审）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db as db_mod  # noqa: E402
from app.video_ocr import ocr_window  # noqa: E402

OUT_DIR = ROOT / "workdir" / "llm_fix" / "ocr_audit"
TMP_DIR = ROOT / "workdir" / "llm_fix" / "tmp"

# 单假名/短语喊声白名单：文本虽短但本来就是完整喊声（战斗语音常见）
SHORT_OK = {"や", "はっ", "うっ", "いやっ", "えっ", "あっ", "ん", "それっ", "はい", "うん"}
HIRA_KATA = re.compile(r'^[\u3040-\u30ff、。！？…ー]+$')


def is_garbage(text: str) -> bool:
    """B 类判定：ASR 幻觉/碎段特征。"""
    t = (text or "").strip()
    if not t:
        return False  # 空文本归 A 类
    core = t.strip("、。！？…ー ")
    if core in SHORT_OK:
        return False
    if len(core) <= 2 and HIRA_KATA.match(core):
        return True  # 单假名/双假名且非白名单喊声
    if re.search(r"[A-Za-z]{3,}", core) and "TBA" not in core:
        return True  # 拉丁乱入（英文幻觉）
    if "視聴ありがとうござい" in core or "チャンネル" in core:
        return True  # Whisper 幻觉套话
    return False


def ocr_key_lines(lines: list[dict]) -> list[str]:
    """窗口 OCR 行合并去重，过滤 1 字行与纯数字/拉丁噪声。"""
    seen: list[str] = []
    for blk in lines:
        for ln in blk.get("lines") or []:
            s = re.sub(r"\s+", "", str(ln))
            if not s or s in seen:
                continue
            # 至少 2 个 CJK 字符才算实质行
            if sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff") >= 2:
                seen.append(s)
    return seen


def _extract_frames(preview: str, w0: float, w1: float, tag: str) -> list[dict]:
    """窗口抽帧（ffmpeg 纯 IO，Windows 侧保留）。返回 [{"png": 路径, "t": 秒}]。"""
    from app.video_ocr import extract_frame
    pngs = []
    n = max(2, min(12, int((w1 - w0) / 0.5) + 1))
    step = (w1 - w0) / n
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    for i in range(n + 1):
        t = min(w1, w0 + i * step)
        png = TMP_DIR / f"{tag}_{i:02d}.png"
        extract_frame(preview, t, png)
        pngs.append({"png": str(png), "t": round(t, 2)})
    return pngs


def _ocr_window_mac_first(preview: str, w0: float, w1: float, tag: str) -> list[dict]:
    """抽帧 → 优先 Mac 分流 OCR → 失败回落本地 ocr_window。返回 ocr_window 同构块。"""
    from app import remote as remote_mod
    frames = _extract_frames(preview, w0, w1, tag)
    if frames and remote_mod.enabled():
        res = remote_mod.try_ocr(frames, ROOT / "workdir" / "llm_fix" / "tmp")
        if res is not None:
            blocks = []
            by_file = {Path(f["file"]).stem: f for f in res["frames"]}
            for fr in frames:
                got = by_file.get(Path(fr["png"]).stem) or {}
                blocks.append({"t0": fr["t"], "t1": fr["t"],
                               "lines": got.get("lines") or []})
            for fr in frames:  # 帧图用后即删
                Path(fr["png"]).unlink(missing_ok=True)
            return blocks
    # 本地兜底（ RapidOCR 本机跑）
    pngs = [{"t0": fr["t"], "t1": fr["t"], "png": fr["png"]} for fr in frames]
    try:
        from app.video_ocr import ocr_frame_lines
        blocks = []
        for fr in pngs:
            blocks.append({"t0": fr["t0"], "t1": fr["t1"],
                           "lines": ocr_frame_lines(fr["png"])})
        return blocks
    finally:
        for fr in pngs:
            Path(fr["png"]).unlink(missing_ok=True)


def audit_item(conn, item_id: str, name: str, dur: float, preview: str,
               segments: list[dict], *, use_remote: bool = True) -> dict:
    """单素材审计：返回 {item_id, n_segs, issues:[{seg_id,kind,text,ocr}]}."""
    issues = []
    n = len(segments)
    for i, seg in enumerate(segments):
        if not seg.get("locked"):
            continue  # 未锁定段归用户管辖，不动
        text = (seg.get("text") or "").strip()
        s0, s1 = float(seg["start"]), float(seg["end"])
        if not text:
            issues.append({"seg_id": seg["id"], "kind": "empty_lock",
                           "start": s0, "end": s1, "text": "", "ocr": []})
            continue
        if is_garbage(text):
            issues.append({"seg_id": seg["id"], "kind": "asr_garbage",
                           "start": s0, "end": s1, "text": text, "ocr": []})
            continue
        # C 类：抽帧 OCR。长段 (>12s) 只取中段窗口（字幕翻页不影响关键词），短段取 85% 窗口
        if s1 - s0 > 12:
            w0, w1 = s0 + (s1 - s0) * 0.25, s0 + (s1 - s0) * 0.75
        else:
            w0, w1 = s0 + (s1 - s0) * 0.08, s1 - (s1 - s0) * 0.08
        if w1 - w0 < 0.4:
            continue
        try:
            if use_remote:
                frames = _ocr_window_mac_first(preview, w0, w1, f"au{i:03d}")
            else:
                frames = ocr_window(preview, w0, w1, tmp_dir=TMP_DIR,
                                    prefix=f"au{i:03d}")
        except Exception as exc:  # noqa: BLE001
            issues.append({"seg_id": seg["id"], "kind": "ocr_error",
                           "start": s0, "end": s1, "text": text,
                           "ocr": [f"ERROR {exc}"[:120]]})
            continue
        key = ocr_key_lines(frames)
        if key:
            issues.append({"seg_id": seg["id"], "kind": "ocr_pair",
                           "start": s0, "end": s1, "text": text, "ocr": key})
    return {"item_id": item_id, "name": name, "duration": dur,
            "n_locked": sum(1 for s in segments if s.get("locked")),
            "issues": issues}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", default="", help="逗号分隔 item_id，空=全部有 preview 的")
    ap.add_argument("--check", action="store_true", help="只列范围不跑")
    ap.add_argument("--force", action="store_true", help="忽略断点重审")
    ap.add_argument("--no-remote", action="store_true",
                    help="禁用 Mac 分流，全部本机 RapidOCR")
    args = ap.parse_args()
    use_remote = not args.no_remote

    conn = db_mod.get_conn(ROOT / "workdir")
    conn.row_factory = __import__("sqlite3").Row
    rows = conn.execute(
        "select i.id, i.name, i.duration, i.preview_mp4, ip.segments "
        "from items i join item_projects ip on ip.item_id = i.id "
        "where ip.segments is not null and ip.segments != '[]' and i.preview_mp4 != ''"
    ).fetchall()
    want = [x for x in args.items.split(",") if x] if args.items else None
    todo = []
    for r in rows:
        if want and r["id"] not in want:
            continue
        todo.append(r)
    total_segs = sum(sum(1 for s in json.loads(r["segments"]) if s.get("locked"))
                     for r in todo)
    print(f"OCR 复核范围: {len(todo)} 个素材 / {total_segs} 个锁定段")
    if args.check:
        for r in todo:
            print(f"  {r['id']} {r['name']}")
        return

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary_path = OUT_DIR / "audit_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) \
        if summary_path.exists() and not args.force else {}
    t0 = time.time()
    for r in todo:
        iid = r["id"]
        if iid in summary and not args.force:
            print(f"[skip] {r['name']}（已有结果，--force 重审）")
            continue
        segments = json.loads(r["segments"])
        print(f"[ocr] {r['name']}（{len(segments)} 段）...", flush=True)
        res = audit_item(conn, iid, r["name"], r["duration"], r["preview_mp4"],
                         segments, use_remote=use_remote)
        (OUT_DIR / f"{iid}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        # 落 summary：ocr_pair 只记条数（内容在 item 文件里），其余类全记
        summary[iid] = {
            "name": r["name"], "n_locked": res["n_locked"],
            "empty_lock": [x["seg_id"] for x in res["issues"] if x["kind"] == "empty_lock"],
            "asr_garbage": [x["seg_id"] for x in res["issues"] if x["kind"] == "asr_garbage"],
            "ocr_error": [x["seg_id"] for x in res["issues"] if x["kind"] == "ocr_error"],
            "ocr_pair": [x["seg_id"] for x in res["issues"] if x["kind"] == "ocr_pair"],
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                encoding="utf-8")
        print(f"       空文本 {len(summary[iid]['empty_lock'])} / "
              f"碎段幻觉 {len(summary[iid]['asr_garbage'])} / "
              f"OCR配对 {len(summary[iid]['ocr_pair'])}", flush=True)
        time.sleep(0.3)
    print(f"完成 {time.time()-t0:.0f}s → {summary_path}")


if __name__ == "__main__":
    main()
