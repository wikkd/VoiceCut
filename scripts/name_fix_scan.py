"""规则级人名变体修复：扫描全库鹿目圆片段，把 ASR 常见人名误写替换为官方写法。

只做「零争议」的正则级替换（片假名/汉字变体 → 官方假名写法），产出
workdir/llm_fix/name_fixes.json 供人工复核后写回；不碰 LLM 通道，
不直接改库。

用法: python scripts/name_fix_scan.py [--item <item_id>] [--apply <name_fixes.json>]
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db as db_mod  # noqa: E402
from app.config import AppConfig  # noqa: E402

CHAR_ID = "char_f4180f57d6"

# (模式, 官方写法, 说明)；全部是同音/近音变体，替换不影响读音
RULES = [
    (r"アケミホムラ", "暁美ほむら", "暁美ほむら：姓氏用官方汉字"),
    (r"(?<!アケミ)ホムラ", "ほむら", "暁美ほむら：片假名误写"),
    (r"クーベー|クゥベー|丘比|キュウべえ|キュうべえ", "キュゥべえ", "キュゥべえ：变体写法"),
    (r"まど華", "まどか", "鹿目まどか：混写"),
    (r"サヤか", "さやか", "美樹さやか：混写"),
    (r"さや香", "さやか", "美樹さやか：混写"),
    (r"達也", "タツヤ", "鹿目達也：达也的汉字在原作未定着，官方用片假名"),
]


def scan(item_id: str | None = None) -> list[dict]:
    cfg = AppConfig(workdir=ROOT / "workdir")
    conn = db_mod.get_conn(cfg.workdir)
    conn.row_factory = __import__("sqlite3").Row
    sql = ("select item_id, name, segments from item_projects ip "
           "join items i on i.id = ip.item_id")
    args: tuple = ()
    if item_id:
        sql += " where ip.item_id = ?"
        args = (item_id,)
    rows = conn.execute(sql, args).fetchall()
    fixes = []
    for r in rows:
        segs = json.loads(r["segments"])
        for s in segs:
            if s.get("characterId") != CHAR_ID:
                continue
            t = s.get("text") or ""
            new = t
            hits = []
            for pat, correct, note in RULES:
                if re.search(pat, new):
                    new = re.sub(pat, correct, new)
                    hits.append(note)
            if new != t:
                fixes.append({"item_id": r["item_id"], "item_name": r["name"],
                              "seg_id": s["id"], "start": s["start"], "end": s["end"],
                              "old_text": t, "new_text": new, "rules": hits})
    return fixes


def main() -> None:
    argv = sys.argv[1:]
    item_id = None
    if "--item" in argv:
        i = argv.index("--item")
        item_id = argv[i + 1]
        del argv[i:i + 2]
    cfg = AppConfig(workdir=ROOT / "workdir")
    fixes = scan(item_id)
    print(f"人名变体修复点: {len(fixes)} 段")
    from collections import Counter
    cnt = Counter(f["item_name"] for f in fixes)
    for n, c in cnt.most_common():
        print(f"  {n[:36]:<38} ×{c}")
    out = cfg.workdir / "llm_fix" / "name_fixes.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fixes, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已写入 {out}（pending 待复核；apply 尚未开放，写回与 llm_fix 一起走）")


if __name__ == "__main__":
    main()
