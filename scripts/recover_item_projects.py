"""从冻结备份恢复被误删的 item_projects 行（v3：帧索引 + 溢出链拼装）。

把主库页 + WAL 每帧页镜像都收进「页仓库」（同一页号保留全部历史版本），
对每个含目标 item_id 的页版本尝试解析表叶子记录：向前定位记录头 →
本地负载 + 溢出链（页仓库里逐版本尝试）→ 拼出完整记录 → 按 4 列切分 →
JSON 校验。目标行含大 segments JSON，必然溢出，此法不受页边界截断影响。
"""
from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

BACKUP = Path(__file__).resolve().parent.parent / "db_backup_20260926"
OUT = BACKUP / "recovered"
TARGETS = ["m-b8a747fba3", "m-f258e538ca"]


def read_varint(buf: bytes, pos: int):
    n = 0
    for i in range(9):
        b = buf[pos + i]
        if i == 8:
            return (n << 8) | b, i + 1
        n = (n << 7) | (b & 0x7F)
        if not b & 0x80:
            return n, i + 1
    raise ValueError("bad varint")


class PageStore:
    """主库 + WAL 全帧页仓库：page_no -> [内容按帧序]。"""

    def __init__(self, main: Path, wal: Path):
        m = main.read_bytes()
        self.page_size = struct.unpack(">H", m[16:18])[0]
        self.usable = self.page_size - m[20]
        self.pages: dict[int, list[bytes]] = {}
        n_main = len(m) // self.page_size
        for no in range(1, n_main + 1):
            self.pages.setdefault(no, []).append(
                m[(no - 1) * self.page_size: no * self.page_size])
        w = wal.read_bytes()
        off = 32
        while off + 24 + self.page_size <= len(w):
            no = struct.unpack(">I", w[off:off + 4])[0]
            content = w[off + 24: off + 24 + self.page_size]
            self.pages.setdefault(no, []).append(content)
            off += 24 + self.page_size
        self.frames = sum(len(v) for v in self.pages.values()) - n_main

    def local_size(self, payload: int) -> int:
        x = self.usable - 35
        if payload <= x:
            return payload
        m = ((self.usable - 12) * 32) // 255 - 23
        k = m + (payload - m) % (self.usable - 4)
        return k if k <= x else m

    def assemble(self, versions: list[bytes], hs: int, total: int) -> bytes | None:
        """记录体在页内 hs 起、总长 total；本地段 + 溢出链拼装（多版本尝试）。"""
        local = self.local_size(total)
        for pg in versions:
            if len(pg) < hs + local or local < 4:
                continue
            first = struct.unpack(">I", pg[hs + local - 4: hs + local])[0]
            body = bytearray(pg[hs: hs + local - 4])
            need = total - len(body)
            no = first
            seen = set()
            while no and len(body) < total and no not in seen:
                seen.add(no)
                done = False
                for op in self.pages.get(no, []):
                    body += op[4:4 + min(need, self.usable - 4)]
                    no = struct.unpack(">I", op[:4])[0]
                    done = True
                    break
                if not done:
                    break
                need = total - len(body)
            if len(body) >= total:
                return bytes(body[:total])
        return None


def try_record(store: PageStore, page: bytes, hit: int, item_id: str):
    """页内 hit = 记录体 item_id 起始。定位记录头 → 组装 → 按列切。"""
    for back in range(1, 10):
        hs = hit - back
        if hs < 0:
            break
        try:
            header_size, n1 = read_varint(page, hs)
            types, pos = [], hs + n1
            for _ in range(12):  # 最多容忍 12 列（items 表），取到体起点为止
                t, n = read_varint(page, pos)
                types.append(t)
                pos += n
                if pos - hs == header_size:
                    break
            if pos - hs != header_size or types[0] != 13 + 2 * len(item_id):
                continue
            if page[hit:hit + len(item_id)].decode("ascii") != item_id:
                continue
            lens = [(t - 13) // 2 if t >= 13 and t % 2 == 1 else None
                    for t in types]
            if any(x is None for x in lens):
                continue
            # 页号：该页在仓库里的版本号未知，直接用全部版本尝试
            return types, lens, hs, header_size
        except Exception:  # noqa: BLE001
            continue
    return None


def main() -> None:
    OUT.mkdir(exist_ok=True)
    store = PageStore(BACKUP / "voicecut.db", BACKUP / "voicecut.db-wal")
    print(f"页大小 {store.page_size}，页版本 {len(store.pages)} 个页号，"
          f"WAL 帧 {store.frames}")
    for target in TARGETS:
        needle = target.encode("ascii")
        candidates: dict[str, dict] = {}
        for no, versions in store.pages.items():
            for vi, page in enumerate(versions):
                start = 0
                while True:
                    i = page.find(needle, start)
                    if i < 0:
                        break
                    start = i + 1
                    head = try_record(store, page, i, target)
                    if not head:
                        continue
                    types, lens, hs, header_size = head
                    total = header_size + sum(lens)
                    # 用同一页版本拼装
                    saved = store.pages[no][vi]
                    local = store.local_size(total)
                    if len(saved) < hs + local:
                        continue
                    if local >= total:
                        body = saved[hs:hs + total]
                    else:
                        first = struct.unpack(">I", saved[hs + local - 4:hs + local])[0]
                        body = bytearray(saved[hs:hs + local - 4])
                        need = total - len(body)
                        n2 = first
                        seen = set()
                        while n2 and len(body) < total and n2 not in seen:
                            seen.add(n2)
                            ops = store.pages.get(n2, [])
                            if not ops:
                                break
                            body += ops[-1][4:4 + min(need, store.usable - 4)]
                            n2 = struct.unpack(">I", ops[-1][:4])[0]
                            need = total - len(body)
                        if len(body) < total:
                            continue
                        body = bytes(body[:total])
                    cols, off = [], 0
                    ok = True
                    for ln2 in lens:
                        cols.append(body[off:off + ln2])
                        off += ln2
                    if off != total:
                        ok = False
                    if not ok:
                        continue
                    h = hashlib.md5(b"|".join(cols)).hexdigest()[:10]
                    if h in candidates:
                        continue
                    try:
                        rec = {"col0": cols[0].decode("utf-8", "replace"),
                               "col1": cols[1].decode("utf-8", "replace"),
                               "col2": cols[2].decode("utf-8", "replace"),
                               "col3": cols[3].decode("utf-8", "replace"),
                               "types": types}
                    except Exception:  # noqa: BLE001
                        continue
                    candidates[h] = rec
        print(f"== {target}: {len(candidates)} 个唯一候选 ==")
        for h, rec in candidates.items():
            sizes = [len(rec["col0"]), len(rec["col1"]),
                     len(rec["col2"]), len(rec["col3"])]
            seg_preview = ""
            try:
                segs = json.loads(rec["col2"])
                seg_preview = f"segments={len(segs)} 段"
                if segs and isinstance(segs[0], dict):
                    mk = sum(1 for s in segs
                             if s.get("characterId") == "char_f4180f57d6")
                    seg_preview += f" (鹿目圆 {mk})"
            except Exception:  # noqa: BLE001
                seg_preview = "segments 非JSON"
            print(f"  [{h}] 列长 {sizes} {seg_preview}")
            (OUT / f"{target}_{h}.txt").write_text(
                json.dumps(rec, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
