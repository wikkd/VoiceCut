"""LLM 审查 OCR 复核结果：对 ocr_audit 发现的问题段逐条裁决，可直接写回。

输入  workdir/llm_fix/ocr_audit/（audit_summary.json + <item>.json）：
  - empty_lock / asr_garbage：直接进审查（OCR 该段窗口拿画面字幕做旁证）；
  - ocr_pair：段日文 + OCR 中文的**配对**交给 LLM 判定「这对文本说的是同一句吗」
    ——不是翻译比对（中文官方字幕与日文 ASR 措辞本来就不同），而是判定
    「语义是否相容」。不相容 = 文本与音频错位 = 脏段。

裁决三类：
  keep   文本没问题（OCR 相容/告警误报），不动；
  fix    LLM 给出修正文本（依据 OCR 语义 + 上下文 + 官方人名表），写回；
  reasr  文本与音频确定错位但 LLM 无法从 OCR 推出日文 → 记录待 large-v3 按窗口重识别
        （本脚本直接顺带做：调 faster-whisper large-v3 对段区间识别，给 LLM 二次裁决）。

所有写回走「段原位保留（locked/q 不动）+ 现文本校验」语义，审计日志
workdir/llm_fix/ocr_review_applied.json。

用法:
  .venv/Scripts/python.exe scripts/llm_ocr_review.py            # 全量裁决+写回
  ... llm_ocr_review.py --check                                 # 只裁决不写库
  ... llm_ocr_review.py --items m-xxx                           # 指定素材
限费：DeepSeek flash + thinking disabled + max_tokens 兜底（复用 llm_sweep.chat）。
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
from app.llm_sweep import chat  # noqa: E402
from app.llm_fix import CAST_LIST  # noqa: E402
from app.video_ocr import ocr_window  # noqa: E402

AUDIT_DIR = ROOT / "workdir" / "llm_fix" / "ocr_audit"
TMP_DIR = ROOT / "workdir" / "llm_fix" / "tmp"
APPLIED_PATH = ROOT / "workdir" / "llm_fix" / "ocr_review_applied.json"

SYSTEM = (
    "你是日语语音数据集的质检裁决员。每个案件给出：\n"
    "- seg_text：数据库里该段的日文文本（来自 Whisper ASR）\n"
    "- ocr：该段时间窗口内画面烧录字幕的中文行（官方字幕，独立证据）\n"
    "- reasr（可选）：large-v3 对该段音频重新识别的日文\n"
    "判定 seg_text 与 ocr/reasr 描述的是否为**同一句话**（中文与日文措辞天然不同，"
    "只判语义相容性；时间轴错位时 ocr 会讲完全无关的内容）。\n"
    "── 官方人名表 ──\n" + CAST_LIST + "\n"
    "输出 JSON：{\"verdicts\":[{\"id\":\"案件编号\",\"verdict\":\"keep|fix|reasr\","
    "\"text\":\"fix 时的修正日文\",\"why\":\"≤20字理由\"}]}。\n"
    "规则：语义相容 → keep；能从 ocr+reasr 语境确定正确日文 → fix（最小修正、"
    "不虚构没证据的内容）；确定错位但推不出正确日文 → reasr。"
    "战斗喊声（はっ！/うっ…等）虽短但完整，判 keep。"
)


def _load_settings() -> dict:
    return json.loads((ROOT / "workdir" / "settings.json").read_text(encoding="utf-8"))


def _ocr_for(item_preview: str, s0: float, s1: float, tag: str) -> list[str]:
    if not item_preview:
        return []
    try:
        frames = ocr_window(item_preview, max(0.0, s0), s1, tmp_dir=TMP_DIR, prefix=tag)
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for blk in frames:
        for ln in blk.get("lines") or []:
            s = re.sub(r"\s+", "", str(ln))
            if s and s not in out and sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff") >= 2:
                out.append(s)
    return out


def _reasr(wav: str, s0: float, s1: float) -> str:
    try:
        import faster_whisper
        model = faster_whisper.WhisperModel("large-v3", device="cuda", compute_type="float16")
        segs, _ = model.transcribe(wav, language="ja", beam_size=5, vad_filter=False,
                                   condition_on_previous_text=False,
                                   clip_timestamps=f"{max(0.0, s0-0.2)},{s1+0.2}")
        return "".join(x.text for x in segs).strip()
    except Exception as exc:  # noqa: BLE001
        return f"<reasr 失败 {exc}>"[:120]


def collect_cases(conn) -> list[dict]:
    """从 audit 汇总收案件：每案带 item 上下文（wav/preview/现文本）。"""
    summary = json.loads((AUDIT_DIR / "audit_summary.json").read_text(encoding="utf-8"))
    cases = []
    for iid, info in summary.items():
        row = conn.execute(
            "select i.name, i.wav_path, i.preview_mp4, ip.segments from items i "
            "join item_projects ip on ip.item_id = i.id where i.id = ?", (iid,)).fetchone()
        if not row:
            continue
        segs = {s["id"]: s for s in json.loads(row["segments"])}
        detail = json.loads((AUDIT_DIR / f"{iid}.json").read_text(encoding="utf-8"))
        by_id = {x["seg_id"]: x for x in detail["issues"]}
        sids = (info.get("empty_lock", []) + info.get("asr_garbage", [])
                + info.get("ocr_pair", []))
        for sid in sids:
            seg = segs.get(sid)
            if not seg:
                continue  # 段已被重剪删除
            rec = by_id.get(sid, {})
            cases.append({
                "case_id": f"{iid[:6]}:{sid}", "item_id": iid, "seg_id": sid,
                "name": row["name"], "wav_path": row["wav_path"],
                "preview": row["preview_mp4"],
                "start": float(seg["start"]), "end": float(seg["end"]),
                "old_text": (seg.get("text") or "").strip(),
                "kind": rec.get("kind") or ("empty_lock" if not seg.get("text") else "ocr_pair"),
                "audit_ocr": rec.get("ocr") or [],
            })
    return cases


def review(cases: list[dict], settings: dict, *, do_write: bool) -> None:
    conn = db_mod.get_conn(ROOT / "workdir")
    conn.row_factory = __import__("sqlite3").Row
    applied = json.loads(APPLIED_PATH.read_text(encoding="utf-8")) \
        if APPLIED_PATH.exists() else []
    n_keep = n_fix = n_reasr = 0
    for i, c in enumerate(cases):
        # 组证据
        ocr = c["audit_ocr"] or _ocr_for(c["preview"], c["start"], c["end"],
                                         f"rv{i:03d}")
        reasr = ""
        if c["kind"] in ("empty_lock", "asr_garbage") or not ocr:
            reasr = _reasr(c["wav_path"], c["start"], c["end"])
        prompt = json.dumps({
            "id": c["case_id"], "seg_text": c["old_text"] or "(无文本)",
            "ocr": ocr, "reasr": reasr}, ensure_ascii=False)
        try:
            content, _usage = chat(settings, [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": prompt}])
            raw = json.loads(content)
            v = (raw.get("verdicts") or [{}])[0]
            verdict, text, why = v.get("verdict"), (v.get("text") or "").strip(), v.get("why", "")
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ {c['case_id']} LLM 失败: {str(exc)[:80]}")
            continue

        tag = {"keep": "○", "fix": "✓", "reasr": "?"}.get(verdict, "?")
        print(f"  {tag} {c['case_id']} [{c['kind']}] {why}")
        if verdict == "keep" or (verdict == "fix" and not text):
            n_keep += 1
            continue

        # fix / reasr→写回（reasr 时 LLM 若给了 text 也写，没给就跳过）
        if verdict in ("fix", "reasr") and text:
            r = conn.execute("select segments from item_projects where item_id=?",
                             (c["item_id"],)).fetchone()
            segs = json.loads(r[0])
            seg = next((s for s in segs if s["id"] == c["seg_id"]), None)
            if seg is None or (seg.get("text") or "").strip() != c["old_text"]:
                print(f"     ✗ 写回跳过（段不存在或文本已变）")
                continue
            seg["text"] = text
            if not seg.get("language"):
                seg["language"] = "JP"
            conn.execute("update item_projects set segments=? where item_id=?",
                         (json.dumps(segs, ensure_ascii=False), c["item_id"]))
            applied.append({"item_id": c["item_id"], "seg_id": c["seg_id"],
                            "old_text": c["old_text"], "new_text": text,
                            "kind": c["kind"], "ocr": ocr, "reasr": reasr, "why": why,
                            "applied_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            n_fix += 1
        else:
            n_reasr += 1
    if do_write and (n_fix or applied):
        conn.commit()
        APPLIED_PATH.write_text(json.dumps(applied, ensure_ascii=False, indent=1),
                                encoding="utf-8")
    print(f"\n裁决 {len(cases)}：keep {n_keep} / fix 写回 {n_fix} / reasr 待定 {n_reasr}"
          f"{'（已写库）' if do_write else '（--check 未写库）'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", default="")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    conn = db_mod.get_conn(ROOT / "workdir")
    conn.row_factory = __import__("sqlite3").Row
    cases = collect_cases(conn)
    if args.items:
        want = set(args.items.split(","))
        cases = [c for c in cases if c["item_id"] in want]
    print(f"LLM 审查案件: {len(cases)}")
    review(cases, _load_settings(), do_write=not args.check)


if __name__ == "__main__":
    main()
