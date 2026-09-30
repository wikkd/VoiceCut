"""用 VoiceCut 的 large-v3 管线转写 general_voice 330 条 → 日文台词。

输出: workdir/exedra/general_voice/transcripts.json
      [{card, cue, dur, jp, wav}]
"""
import json
import pathlib
import sys
import time

sys.path.insert(0, ".")
from app import transcribe as tr

ROOT = pathlib.Path("workdir/exedra/general_voice")
cues = json.load(open(ROOT / "cues.json", encoding="utf-8"))
out_f = ROOT / "transcripts.json"
done = {}
if out_f.exists():
    done = {x["cue"]: x for x in json.load(open(out_f, encoding="utf-8"))}

todo = [c for c in cues if c["cue"] not in done]
print(f"总 {len(cues)}, 已转 {len(done)}, 待转 {len(todo)}")

log_every = 20
t0 = time.time()
for i, c in enumerate(todo, 1):
    key = f"{c['card']}_{c['cue']}"
    wav = ROOT / "wav" / f"{key}.wav"
    if not wav.exists():
        done[c["cue"]] = {**c, "jp": "", "err": "wav missing"}
        continue
    try:
        jp = tr.transcribe_file(str(wav), language="ja", model="large-v3")
        done[c["cue"]] = {**c, "jp": jp}
    except Exception as e:  # noqa: BLE001
        done[c["cue"]] = {**c, "jp": "", "err": str(e)[:80]}
    if i % log_every == 0 or i == len(todo):
        el = time.time() - t0
        print(f"[{i}/{len(todo)}] {el:.0f}s ({el/i:.1f}s/条)", flush=True)
        json.dump(list(done.values()), open(out_f, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)

json.dump(list(done.values()), open(out_f, "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
n_ok = sum(1 for x in done.values() if x.get("jp"))
print(f"完成: {n_ok}/{len(done)} 有文本")
for x in list(done.values())[:5]:
    print(" ", x["cue"], "|", x.get("jp", "")[:40])
