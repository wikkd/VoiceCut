"""vc.py — VoiceCut 命令行工具（纯标准库，零第三方依赖）。

只做「调 REST API + 渲染结果」，不含任何业务逻辑：所有判断都在服务端。
网页端「终端」页（app/web/terminal.py）执行的也是同一份 vc.py——
命令行与网页终端行为完全一致。

用法:
    .venv/Scripts/python.exe vc.py [--base URL] [--json] <动词> ...
（或把仓库根加进 PATH 后直接敲 vc / vc.cmd）

动词:
    status                          总览：健康 + 性能 + 活动任务 + 训练状态
    projects                        项目列表
    create-project NAME             新建项目
    project ID                      项目详情（设置 / 角色 / 素材数）
    items [-p PROJECT]              素材列表（可按项目过滤）
    item ID                         素材详情
    segs ITEM                       片段列表（起止/文本/评分/说话人）
    import FILE|URL ...             导入媒体（本地文件流式上传 / B站等 URL）
    transcribe ITEM [--model M]     批量转写空文本片段（--force 全部重转）
    subs ITEM [FILE]                查看字幕 / 上传绑定；subs-gen 生成整轨字幕
    denoise|separate|trim ITEM      清洗（生成派生素材）
    autosplit|align ITEM            自动切分 / 对齐发音区间
    identify PROJECT [--reset]      项目级说话人识别（跨素材联合聚类）
    scan PROJECT                    清晰度打分（0~100）
    tasks [--active]                任务列表      task ID   任务详情
    cancel ID...                    取消任务       wait ID   等到终态
    roles                           训练角色总览   weights   已产出权重
    train ROLE [pipeline|preprocess|s2|s1] [--wait] [--epochs-s2 N] ...
    tlog ROLE [-n N]                训练日志尾部   infer ROLE TEXT...  TTS 试听
    webui launch|stop               GPT-SoVITS WebUI
    config [set KEY=VALUE...]       训练全局配置（settings 是项目分析开关）
    errors [-n N]                   后端近期 WARNING+ 日志
    api METHOD PATH [--data JSON]   逃生门：直调任意 API
    open                            浏览器打开网页 UI

退出码:
    0 成功（任务 done）  1 CLI/HTTP 错误（连接失败 / 404 / 参数错）
    2 任务 error   3 任务 cancelled   4 任务 interrupted   5 wait 超时

约定:
    --base 默认 http://127.0.0.1:8765（或环境变量 VC_BASE / VC_URL）。
    角色/项目/素材均支持「id 或名称（唯一前缀也算）」双寻址。
    只读动词可以直接打运行中的用户实例；**写动词在测试场景必须指向一次性
    实例**（临时 workdir + 随机端口，见 scripts/vc_smoke.py）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.client import HTTPConnection, HTTPException  # 名字让位给下面的 http() 函数，故直接导入

TERMINAL = ("done", "error", "cancelled", "interrupted")
EXIT_OF_STATUS = {"done": 0, "error": 2, "cancelled": 3, "interrupted": 4}
EXIT_HTTP_ERROR = 1
EXIT_TIMEOUT = 5
EXIT_CANCELED_BY_USER = 130  # Ctrl+C
SETTING_KEYS = ("auto_analyze", "auto_training", "auto_gapscan")
POLL_INTERVAL = 0.5
ST_MARK = {"done": "✓", "error": "✗", "cancelled": "×", "interrupted": "!",
           "running": "▶", "pending": "…"}


class CliError(RuntimeError):
    """可预期的失败（连接/HTTP/参数），message 直接面向用户。"""


# ── HTTP 底座 ─────────────────────────────────────────────

def http(method: str, url: str, body: bytes | None = None,
         headers: dict | None = None, timeout: float = 60.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:  # 4xx/5xx 也返回，由调用方定夺
        return e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise CliError(f"连接失败 {url}: {e}") from None


def _err_message(status: int, raw: bytes) -> str:
    try:
        body = json.loads(raw.decode("utf-8"))
        if isinstance(body, dict) and body.get("error"):
            return f"HTTP {status}: {body['error']}"
    except Exception:  # noqa: BLE001
        pass
    text = raw.decode("utf-8", "replace").strip()
    return f"HTTP {status}: {text[:200] or '(空响应)'}"


def api(method: str, url: str, body: bytes | None = None,
        headers: dict | None = None, timeout: float = 60.0):
    """请求并要求 2xx；返回解析后的 JSON（非 JSON 响应原样返回文本）。"""
    status, raw = http(method, url, body, headers, timeout)
    if not 200 <= status < 300:
        raise CliError(_err_message(status, raw))
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return raw.decode("utf-8", "replace")


def jreq(method: str, url: str, data=None, *, timeout: float = 60.0):
    """JSON 便捷层：data 为可 JSON 化对象（None=不带 body）。"""
    body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
    return api(method, url, body, {"Content-Type": "application/json"}, timeout)


def multipart(fields: dict | None = None,
              files: dict | None = None) -> tuple[bytes, str]:
    """手工构造 multipart/form-data：fields 为普通表单，files 为 {字段: (文件名, 字节)}。"""
    boundary = "----vcb" + uuid.uuid4().hex
    out = bytearray()

    def head(name: str, filename: str | None = None) -> None:
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disp += f'; filename="{filename}"'
        out.extend(f"--{boundary}\r\n{disp}\r\n".encode("utf-8"))
        if filename:
            out.extend(b"Content-Type: application/octet-stream\r\n")
        out.extend(b"\r\n")

    for k, v in (fields or {}).items():
        head(k)
        out.extend(str(v).encode("utf-8"))
        out.extend(b"\r\n")
    for k, (fn, data) in (files or {}).items():
        head(k, fn)
        out.extend(data)
        out.extend(b"\r\n")
    out.extend(f"--{boundary}--\r\n".encode("utf-8"))
    return bytes(out), boundary


def upload_file_stream(base: str, path: str, fields: dict, file_field: str,
                       filepath: str, timeout: float = 600.0) -> dict:
    """流式 multipart 上传（文件不整体进内存——整集素材是 GB 级）。"""
    fname = os.path.basename(filepath)
    boundary = "----vcb" + uuid.uuid4().hex
    head = b""
    for k, v in (fields or {}).items():
        head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\""
                 f"\r\n\r\n{v}\r\n").encode("utf-8")
    head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
             f"filename=\"{fname}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
             ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    total = len(head) + os.path.getsize(filepath) + len(tail)

    u = urllib.parse.urlsplit(base)
    conn = HTTPConnection(u.hostname or "127.0.0.1", u.port or 80, timeout=timeout)
    try:
        conn.putrequest("POST", (u.path.rstrip("/") or "") + path)
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total))
        conn.endheaders()
        conn.send(head)
        with open(filepath, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                conn.send(chunk)
        conn.send(tail)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status >= 400:
            raise CliError(_err_message(resp.status, raw))
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return raw.decode("utf-8", "replace")
    except CliError:
        raise
    except (OSError, HTTPException) as e:
        raise CliError(f"连接失败 {base}: {e}") from None
    finally:
        conn.close()


def download_to(base: str, path: str, out_path: str, timeout: float = 600.0) -> str:
    """下载二进制（试听 wav 等）到本地文件。"""
    status, raw = http("GET", base.rstrip("/") + path, timeout=timeout)
    if status >= 400:
        raise CliError(_err_message(status, raw))
    with open(out_path, "wb") as f:
        f.write(raw)
    return out_path


# ── 渲染 ─────────────────────────────────────────────────

def out_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _width(s: str) -> int:
    """终端显示宽度（CJK/全角按 2 列计）。"""
    return sum(2 if ("\u1100" <= c <= "\u115f" or "\u2e80" <= c <= "\ua4cf"
                     or "\uac00" <= c <= "\ud7a3" or "\uf900" <= c <= "\ufaff"
                     or "\ufe30" <= c <= "\ufe4f" or "\uff00" <= c <= "\uff60"
                     or "\uffe0" <= c <= "\uffe6" or ord(c) >= 0x20000) else 1
               for c in s)


def _pad(s: str, w: int) -> str:
    return s + " " * max(0, w - _width(s))


def _trunc(s: str, w: int) -> str:
    s = str(s)
    if _width(s) <= w:
        return s
    out = ""
    for c in s:
        if _width(out) + _width(c) > w - 1:
            return out + "…"
        out += c
    return out


def print_table(rows: list[dict], cols: list[tuple]) -> None:
    """cols: (key, title, max_width)。CJK 感知对齐，超宽截断。"""
    if not rows:
        print("（空）")
        return
    widths = [_width(t) for _, t, _ in cols]
    for r in rows:
        for i, (k, _t, mw) in enumerate(cols):
            v = "" if r.get(k) is None else str(r.get(k))
            widths[i] = min(max(widths[i], _width(v)), mw)
    print("  ".join(_pad(_trunc(t, w), w) for (_k, t, mw), w in zip(cols, widths)))
    for r in rows:
        cells = (_pad(_trunc("" if r.get(k) is None else str(r.get(k)), w), w)
                 for (k, _t, _mw), w in zip(cols, widths))
        print("  ".join(cells).rstrip())


def fmt_dur(sec) -> str:
    try:
        sec = float(sec or 0)
    except (TypeError, ValueError):
        return "?"
    if sec >= 3600:
        return f"{int(sec // 3600)}h{int(sec % 3600 // 60):02d}m"
    return f"{int(sec // 60)}:{sec % 60:04.1f}"


def fmt_ts(epoch) -> str:
    if not epoch:
        return "—"
    return time.strftime("%m-%d %H:%M", time.localtime(float(epoch)))


def fmt_gb(n) -> str:
    try:
        return f"{int(n) / 1073741824:.1f}"
    except (TypeError, ValueError):
        return "?"


def truthy(v: str) -> bool:
    v = (v or "").strip().lower()
    if v in ("1", "true", "on", "yes", "y", "开"):
        return True
    if v in ("0", "false", "off", "no", "n", "关"):
        return False
    raise CliError(f"布尔值无法识别: {v!r}（可用 on/off/true/false/1/0）")


def st_name(st) -> str:
    return {"pending": "排队", "running": "运行", "done": "完成", "error": "失败",
            "cancelled": "取消", "interrupted": "中断"}.get(st, str(st))


# ── 寻址（id / 名称 / 唯一前缀） ──────────────────────────

def _pick(cands: list, q: str, key_id: str = "id", key_name: str = "name") -> dict:
    for r in cands:
        if str(r.get(key_id)) == q:
            return r
    for r in cands:
        if str(r.get(key_name) or "") == q:
            return r
    pre = [r for r in cands if str(r.get(key_name) or "").startswith(q)]
    if len(pre) == 1:
        return pre[0]
    names = "  ".join(f"{r.get(key_id)}({r.get(key_name)})" for r in cands[:12])
    raise CliError(f"找不到「{q}」——候选: {names or '（无）'}")


def resolve_project(a, q: str | None) -> dict:
    projs = api("GET", f"{a.base}/api/projects", timeout=a.http_timeout)
    if not q:
        if not projs:
            raise CliError("还没有任何项目（先 vc create-project 或在网页创建）")
        return projs[0]
    return _pick(projs, q)


def resolve_item(a, q: str) -> dict:
    return _pick(api("GET", f"{a.base}/api/items", timeout=a.http_timeout), q)


def resolve_role(a, q: str, project_q: str | None = None) -> dict:
    pid = resolve_project(a, project_q)["id"] if project_q else None
    url = f"{a.base}/api/training/status" + (f"?project_id={urllib.parse.quote(pid)}" if pid else "")
    st = api("GET", url, timeout=max(a.http_timeout, 60))
    return _pick(st.get("roles") or [], q)


# ── 任务等待（退出码契约的实现处） ────────────────────────

def wait_task(base: str, tid: str, timeout: float, http_timeout: float = 60.0,
              json_mode: bool = False) -> int:
    """轮询任务到终态，返回契约退出码（0/2/3/4/5）。

    json_mode：终态时把**任务 JSON** 打到 stdout（且仅此一份）——`--json --wait`
    的输出契约（test_vc_cli 依赖）；进度/终态行照旧走 stderr。
    """
    deadline = time.time() + timeout
    fails = 0
    last_sig = None
    while True:
        try:
            status, raw = http("GET", f"{base}/api/tasks/{tid}", timeout=http_timeout)
            fails = 0
        except CliError:
            fails += 1
            if fails > 40:
                raise
            if time.time() > deadline:
                print(f"wait 超时（{timeout}s，服务不可达）", file=sys.stderr)
                return EXIT_TIMEOUT
            time.sleep(POLL_INTERVAL)
            continue
        if status == 404:
            raise CliError(f"任务不存在: {tid}")
        if status >= 500:
            fails += 1
            if time.time() > deadline:
                print(f"wait 超时（{timeout}s，服务持续 5xx）", file=sys.stderr)
                return EXIT_TIMEOUT
            time.sleep(POLL_INTERVAL)
            continue
        t = json.loads(raw.decode("utf-8"))
        st = t.get("status")
        if st in TERMINAL:
            if json_mode:
                out_json(t)
            else:
                print_task_final(t)
            return EXIT_OF_STATUS.get(st, EXIT_HTTP_ERROR)
        prog = float(t.get("progress") or 0)
        sig = (st, round(prog, 2), t.get("message"))
        if sig != last_sig:
            line = (f"[{t['id']}] {st_name(st):<4} {prog * 100:5.1f}%  "
                    f"{t.get('message') or ''}")
            print(line, file=sys.stderr)
            last_sig = sig
        if time.time() > deadline:
            print(f"wait 超时（{timeout}s，任务仍在 {st}）", file=sys.stderr)
            return EXIT_TIMEOUT
        time.sleep(POLL_INTERVAL)


def print_task_final(t: dict, prefix: str = "final  ") -> None:
    prog = float(t.get("progress") or 0)
    line = (f"{prefix}[{t['id']}] {t['status']:<11} {prog * 100:5.1f}%  "
            f"{t.get('message') or ''}")
    if t.get("error"):
        line += f"  error={t['error']}"
    print(line, file=sys.stderr)
    if t.get("status") == "done" and isinstance(t.get("result"), dict):
        keep = {k: v for k, v in t["result"].items()
                if k in ("item_id", "item_ids", "count", "path", "out_dir", "exp",
                         "weights", "dataset", "eval", "scored", "changed",
                         "total", "avg", "video_url", "auto_task_id")}
        if keep:
            print(json.dumps(keep, ensure_ascii=False, default=str))


def cmd_wait(a) -> int:
    """轮询任务到终态。网络抖动容忍重试，404 视为任务不存在直接失败。"""
    worst = 0
    for tid in a.task_id:
        code = wait_task(a.base, tid, a.timeout, a.http_timeout, a.json_mode)
        if code == 0 and not a.json_mode:
            t = api("GET", f"{a.base}/api/tasks/{tid}", timeout=a.http_timeout)
            print_task_final(t, prefix="result ")
        worst = worst or code
    return worst


def task_result(a, tid: str):
    try:
        t = api("GET", f"{a.base}/api/tasks/{tid}", timeout=a.http_timeout)
    except CliError:
        return None
    return t.get("result")


# ── 动词实现 ─────────────────────────────────────────────

def _render_task_row(t: dict) -> dict:
    return {"id": t.get("id"), "kind": t.get("kind"),
            "st": f"{ST_MARK.get(t.get('status'), '')}{st_name(t.get('status'))}",
            "prog": f"{float(t.get('progress') or 0) * 100:.0f}%",
            "message": t.get("message") or "", "created": fmt_ts(t.get("created"))}


TASK_COLS = [("id", "ID", 12), ("kind", "类型", 10), ("st", "状态", 6),
             ("prog", "进度", 5), ("message", "消息", 46), ("created", "创建", 11)]


def cmd_status(a) -> int:
    h = api("GET", f"{a.base}/api/health", timeout=a.http_timeout)
    active = api("GET", f"{a.base}/api/tasks/active", timeout=a.http_timeout)
    if a.json_mode:
        r = {"health": h, "active_tasks": len(active)}
        try:
            r["sysperf"] = api("GET", f"{a.base}/api/sysperf", timeout=a.http_timeout)
        except CliError:
            pass
        try:
            r["training"] = api("GET", f"{a.base}/api/training/status",
                                timeout=max(a.http_timeout, 60))
        except CliError:
            pass
        out_json(r)
        return 0
    print(f"ok version={h.get('version')} stage={h.get('stage')}")
    try:
        sp = api("GET", f"{a.base}/api/sysperf", timeout=a.http_timeout)
        gpu = sp.get("gpu")
        gpu_s = (f"GPU {gpu['name']}: {gpu['util']}% "
                 f"({fmt_gb(gpu['vram_used'])}/{fmt_gb(gpu['vram_total'])} GB)"
                 if gpu else "GPU 不可用")
        print(f"CPU {sp['cpu']:.0f}% · 内存 {sp['mem']:.0f}% "
              f"({fmt_gb(sp['mem_used'])}/{fmt_gb(sp['mem_total'])} GB) · {gpu_s}")
    except CliError:
        pass
    print(f"活动任务: {len(active)}")
    print_table([_render_task_row(t) for t in active[:10]], TASK_COLS)
    return 0


def cmd_projects(a) -> int:
    r = api("GET", f"{a.base}/api/projects", timeout=a.http_timeout)
    if a.json_mode:
        out_json(r)
        return 0
    for p in r:
        p["updated"] = fmt_ts(p.get("updated"))
    print_table(r, [("id", "ID", 14), ("name", "名称", 28), ("item_count", "素材", 6),
                    ("character_count", "角色", 6), ("updated", "更新", 11)])
    return 0


def cmd_project(a) -> int:
    r = api("GET", f"{a.base}/api/projects/{a.project_id}", timeout=a.http_timeout)
    if a.json_mode:
        out_json(r)
        return 0
    print(f"{r['id']}  {r['name']}  items={len(r.get('items') or [])} "
          f"characters={len(r.get('characters') or [])}")
    print(f"  auto_analyze={r.get('auto_analyze')}  "
          f"auto_training={r.get('auto_training')}  "
          f"auto_gapscan={r.get('auto_gapscan')}")
    return 0


def cmd_items(a) -> int:
    url = f"{a.base}/api/items" + (f"?project_id={urllib.parse.quote(a.project)}" if a.project else "")
    r = api("GET", url, timeout=a.http_timeout)
    if a.json_mode:
        out_json(r)
        return 0
    rows = [{"id": i.get("id"), "name": i.get("name"), "kind": i.get("kind"),
             "dur": fmt_dur(i.get("duration")), "project_id": i.get("project_id") or "-"}
            for i in r]
    print_table(rows, [("id", "ID", 14), ("name", "名称", 40), ("kind", "类型", 10),
                       ("dur", "时长", 8), ("project_id", "项目", 14)])
    return 0


def cmd_segs(a) -> int:
    it = resolve_item(a, a.item)
    pj = api("GET", f"{a.base}/api/items/{it['id']}/project", timeout=a.http_timeout)
    chars = {c.get("id"): c for c in (pj.get("characters") or [])}
    rows = []
    for i, s in enumerate(pj.get("segments") or []):
        ch = chars.get(s.get("characterId")) or {}
        rows.append({
            "n": i,
            "span": f"{float(s.get('start') or 0):.1f}-{float(s.get('end') or 0):.1f}",
            "dur": fmt_dur((s.get("end") or 0) - (s.get("start") or 0)),
            "q": "-" if s.get("q") is None else round(float(s["q"])),
            "lang": s.get("language") or "", "lock": "🔒" if s.get("locked") else "",
            "spk": ch.get("name") or s.get("speakerLabel") or "",
            "text": (s.get("text") or "").strip()})
    if a.json_mode:
        out_json(rows)
        return 0
    print(f"{it['name']} · {len(rows)} 片段")
    print_table(rows, [("n", "#", 5), ("span", "起止", 13), ("dur", "时长", 7),
                       ("q", "分", 4), ("lang", "语", 4), ("lock", "锁", 3),
                       ("spk", "说话人", 12), ("text", "文本", 60)])
    return 0


def cmd_import(a) -> int:
    tids = []
    for x in a.files:
        if x.lower().startswith(("http://", "https://")):
            r = jreq("POST", f"{a.base}/api/url/open",
                     {"urls": [x], "project_id": a.project or ""},
                     timeout=a.http_timeout)
            res = (r.get("results") or [{}])[0]
            if not a.wait:
                out_json(r) if a.json_mode else print(
                    f"URL 已入队: {res.get('title') or x}  task_id: {res.get('task_id')}")
            if res.get("task_id"):
                tids.append(res["task_id"])
            continue
        if not os.path.isfile(x):
            raise CliError(f"文件不存在: {x}")
        r = upload_file_stream(a.base, "/api/import", {"project_id": a.project or ""},
                               "file", x, timeout=max(a.http_timeout, 600))
        if not a.wait:
            out_json(r) if a.json_mode else print(
                f"已上传: {r.get('name')}  task_id: {r.get('task_id')}")
        if r.get("task_id"):
            tids.append(r["task_id"])
    if not a.wait:
        if not tids:
            raise CliError("没有可导入的内容")
        return 0
    # --wait：stdout 契约 = 每个任务恰好一份终态 JSON（--json 时）或 item_id 行
    worst = 0
    for tid in tids:
        code = wait_task(a.base, tid, a.timeout, a.http_timeout, a.json_mode)
        if code == 0:
            result = task_result(a, tid) or {}
            if not a.json_mode:
                print(f"item_id: {result.get('item_id')}")
            if result.get("auto_task_id"):
                print(f"注意: 导入触发了项目自动分析任务 {result['auto_task_id']}",
                      file=sys.stderr)
        worst = worst or code
    return worst


def cmd_transcribe(a) -> int:
    it = resolve_item(a, a.item)
    pj = api("GET", f"{a.base}/api/items/{it['id']}/project", timeout=a.http_timeout)
    segs = pj.get("segments") or []
    pool = segs if a.force else [s for s in segs if not (s.get("text") or "").strip()]
    if not pool:
        raise CliError("没有待转写的片段（全部已有文本；--force 可全部重转）")
    body = {"item_id": it["id"], "model": a.model,
            "segments": [{"start": float(s["start"]), "end": float(s["end"])}
                         for s in pool]}
    r = jreq("POST", f"{a.base}/api/transcribe", body, timeout=a.http_timeout)
    _print_submit(a, r, f"转写 {len(pool)}/{len(segs)} 片段（{it['name']}）")
    if a.wait:
        return wait_task(a.base, r.get("task_id"), a.timeout, a.http_timeout, a.json_mode)
    return 0


def _print_submit(a, r, label: str = "") -> None:
    """提交响应打印；--json --wait 时 stdout 只留终态 JSON，提交响应不上 stdout。"""
    if a.json_mode:
        if not a.wait:
            out_json(r)
        return
    print(f"task_id: {r.get('task_id') or r}  {label}".rstrip())


def _simple_task_verb(a, method: str, url: str, data=None, label: str = "") -> int:
    r = jreq(method, url, data, timeout=a.http_timeout)
    _print_submit(a, r, label)
    if a.wait and r.get("task_id"):
        return wait_task(a.base, r.get("task_id"), a.timeout, a.http_timeout, a.json_mode)
    return 0


def cmd_subs(a) -> int:
    if a.file is None:
        r = api("GET", f"{a.base}/api/subtitles/{a.item_id}",
                timeout=a.http_timeout)
        subs = r.get("subs") or []
        if a.json_mode:
            out_json(r)
        else:
            print(f"{a.item_id}: {len(subs)} 条字幕")
            for s in subs[:3]:
                print(f"  {fmt_dur(s.get('start'))} {s.get('text')}")
            if len(subs) > 3:
                print(f"  ... 共 {len(subs)} 条")
        return 0
    if not os.path.isfile(a.file):
        raise CliError(f"字幕文件不存在: {a.file}")
    with open(a.file, "rb") as f:
        data = f.read()
    body, boundary = multipart({}, {"file": (os.path.basename(a.file), data)})
    r = api("POST", f"{a.base}/api/subtitles/{a.item_id}", body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}"},
            timeout=a.http_timeout)
    if a.json_mode:
        out_json(r)
    else:
        print(f"{a.item_id}: 已绑定 {r.get('count')} 条字幕")
    return 0


def cmd_subs_gen(a) -> int:
    it = resolve_item(a, a.item)
    return _simple_task_verb(
        a, "POST", f"{a.base}/api/subtitles/{it['id']}/generate",
        {"model": a.model}, label=f"生成整轨字幕（{it['name']}）")


def cmd_item(a) -> int:
    if a.item_id:
        items = api("GET", f"{a.base}/api/items", timeout=a.http_timeout)
        hit = next((i for i in items if i.get("id") == a.item_id), None)
        if hit is None:
            raise CliError(f"素材不存在: {a.item_id}")
    else:
        hit = resolve_item(a, a.q)
    if a.json_mode:
        out_json(hit)
    else:
        print(f"{hit['id']}  {hit['name']}  kind={hit.get('kind')}  "
              f"project={hit.get('project_id') or '-'}  "
              f"duration={fmt_dur(hit.get('duration'))}")
    return 0


def cmd_settings(a) -> int:
    body = {}
    for kv in a.pairs:
        if "=" not in kv:
            raise CliError(f"参数应为 KEY=VALUE，收到: {kv}")
        k, v = kv.split("=", 1)
        k = k.strip().lower().replace("-", "_")
        if k not in SETTING_KEYS:
            raise CliError(f"未知设置项 {k}（可选: {', '.join(SETTING_KEYS)}）")
        body[k] = truthy(v)
    if not body:
        raise CliError("未提供任何 KEY=VALUE")
    api("POST", f"{a.base}/api/projects/{a.project}/settings",
        json.dumps(body).encode("utf-8"), {"Content-Type": "application/json"})
    if a.json_mode:
        out_json({"ok": True, **body})
    else:
        for k, v in body.items():
            print(f"{a.project} {k} = {v}")
    return 0


def cmd_tasks(a) -> int:
    r = api("GET", f"{a.base}/api/tasks{'/active' if a.active else ''}",
            timeout=a.http_timeout)
    r = sorted(r, key=lambda t: t.get("created") or 0, reverse=True)
    if a.json_mode:
        out_json(r)
        return 0
    print_table([_render_task_row(t) for t in r], TASK_COLS)
    return 0


def cmd_task(a) -> int:
    t = api("GET", f"{a.base}/api/tasks/{a.task_id}", timeout=a.http_timeout)
    if a.json_mode:
        out_json(t)
        return 0
    print(f"任务 {t['id']}  [{st_name(t.get('status'))}]  {t.get('kind')}")
    print(f"  进度 {float(t.get('progress') or 0) * 100:.1f}%  {t.get('message') or ''}")
    print(f"  创建 {fmt_ts(t.get('created'))}  开始 {fmt_ts(t.get('started'))}"
          f"  结束 {fmt_ts(t.get('finished'))}")
    if t.get("error"):
        print(f"  错误: {t['error']}")
    if t.get("result"):
        print("  结果: " + json.dumps(t["result"], ensure_ascii=False, default=str)[:600])
    return 0


def cmd_cancel(a) -> int:
    worst = 0
    for tid in a.task_ids:
        try:
            r = api("POST", f"{a.base}/api/tasks/{tid}/cancel", timeout=a.http_timeout)
            if a.json_mode:
                out_json(r)
            else:
                print(f"{tid}: {'已请求取消' if r.get('ok') else '取消失败'}")
        except CliError as e:
            print(f"{tid}: {e}", file=sys.stderr)
            worst = worst or EXIT_HTTP_ERROR
    return worst


def cmd_errors(a) -> int:
    rows = api("GET", f"{a.base}/api/logs/recent", timeout=a.http_timeout).get("errors") or []
    if a.json_mode:
        out_json(rows)
        return 0
    if not rows:
        print("（近期无 WARNING 以上日志）")
        return 0
    for e in rows[-(a.n or 20):]:
        print(f"{fmt_ts(e.get('ts'))} [{e.get('level')}] {_trunc(str(e.get('message')), 100)}")
    return 0


def cmd_identify(a) -> int:
    p = resolve_project(a, a.project)
    return _simple_task_verb(
        a, "POST", f"{a.base}/api/projects/{p['id']}/speakers/generate",
        {"reset": bool(a.reset)}, label=f"项目级说话人识别（{p['name']}）")


def cmd_scan(a) -> int:
    p = resolve_project(a, a.project)
    return _simple_task_verb(
        a, "POST", f"{a.base}/api/quality/scan", {"project_id": p["id"]},
        label=f"清晰度打分（{p['name']}）")


def cmd_roles(a) -> int:
    pid = resolve_project(a, a.project)["id"] if a.project else None
    url = f"{a.base}/api/training/status" + (f"?project_id={urllib.parse.quote(pid)}" if pid else "")
    st = api("GET", url, timeout=max(a.http_timeout, 60))
    if a.json_mode:
        for r in st.get("roles") or []:
            (r.get("dataset") or {}).pop("clips", None)  # 一批最多 200 条，太重
        out_json(st)
        return 0
    webui = st.get("webui") or {}
    rows = []
    for r in st.get("roles") or []:
        ds = r.get("dataset") or {}
        w = r.get("weights") or {}
        rows.append({"name": r.get("name"), "exp": r.get("exp"),
                     "clips": r.get("clips"), "dur": fmt_dur(r.get("duration")),
                     "lang": r.get("language"),
                     "ds": ("✓" if ds.get("preprocessed") else "○") if ds.get("exists") else "—",
                     "sovits": "✓" if w.get("sovits") else "—",
                     "gpt": "✓" if w.get("gpt") else "—",
                     "run": "▶" if (r.get("pipeline") or {}).get("running") else "",
                     "id": r.get("id")})
    print(f"项目 {st.get('project_id')} · WebUI {'运行中' if webui.get('running') else '未启动'}"
          f" · 推理 API {'运行中' if (st.get('api') or {}).get('running') else '未启动'}")
    print_table(rows, [("name", "角色", 16), ("exp", "exp", 18), ("clips", "片段", 6),
                       ("dur", "时长", 8), ("lang", "语", 4), ("ds", "预处理", 6),
                       ("sovits", "S2", 3), ("gpt", "S1", 3), ("run", "运行", 4),
                       ("id", "ID", 13)])
    return 0


def cmd_train(a) -> int:
    role = resolve_role(a, a.role, a.project)
    body = {"exp_name": a.exp or "", "language": a.language or ""}
    if a.project:
        body["project_id"] = resolve_project(a, a.project)["id"]
    if a.epochs_s2:
        body["epochs_s2"] = a.epochs_s2
    if a.epochs_s1:
        body["epochs_s1"] = a.epochs_s1
    if a.batch_s2:
        body["batch_s2"] = a.batch_s2
    stage = a.stage
    if stage == "pipeline":
        body.update({"quality": not a.no_quality, "export": not a.no_export,
                     "preprocess": not a.no_preprocess, "train_s2": not a.no_s2,
                     "train_s1": not a.no_s1})
        path = f"/api/training/roles/{role['id']}/pipeline"
    elif stage == "preprocess":
        body["export"] = not a.no_export
        path = f"/api/training/roles/{role['id']}/preprocess"
    elif stage == "s2":
        path = f"/api/training/roles/{role['id']}/train-s2"
    else:
        path = f"/api/training/roles/{role['id']}/train-s1"
    r = jreq("POST", f"{a.base}{path}", body, timeout=a.http_timeout)
    _print_submit(a, r, f"exp: {r.get('exp')}  角色: {role.get('name')}（{stage}）")
    if not a.json_mode and not a.wait:
        print("提示: --wait 阻塞等待；vc tlog 看训练日志；vc cancel 可取消")
    if a.wait:
        return wait_task(a.base, r.get("task_id"), a.timeout, a.http_timeout, a.json_mode)
    return 0


def cmd_weights(a) -> int:
    pid = resolve_project(a, a.project)["id"] if a.project else None
    url = f"{a.base}/api/training/weights" + (f"?project_id={urllib.parse.quote(pid)}" if pid else "")
    rows = api("GET", url, timeout=a.http_timeout)
    if a.json_mode:
        out_json(rows)
        return 0
    for r in rows:
        w = r.get("weights") or {}
        r["sovits"] = os.path.basename(str(w["sovits"])) if w.get("sovits") else "—"
        r["gpt"] = os.path.basename(str(w["gpt"])) if w.get("gpt") else "—"
    print_table(rows, [("name", "角色", 16), ("exp", "exp", 20),
                       ("sovits", "SoVITS 权重", 44), ("gpt", "GPT 权重", 44)])
    return 0


def cmd_tlog(a) -> int:
    role = resolve_role(a, a.role, a.project)
    q = f"?exp={urllib.parse.quote(role.get('exp') or '')}"
    r = api("GET", f"{a.base}/api/training/roles/{role['id']}/logs{q}",
            timeout=a.http_timeout)
    lines = (r.get("logs") or "").splitlines()
    if a.json_mode:
        out_json(r)
        return 0
    if not lines:
        print(f"（{role.get('name')} 暂无训练日志）")
        return 0
    for ln in lines[-(a.n or 40):]:
        print(ln)
    print(f"—— {r.get('path') or ''}（末 {min(len(lines), a.n or 40)} 行）", file=sys.stderr)
    return 0


def cmd_infer(a) -> int:
    role = resolve_role(a, a.role, a.project)
    body = {"text": " ".join(a.text), "language": a.language or ""}
    if a.ref:
        body["ref_name"] = a.ref
    if a.exp:
        body["exp_name"] = a.exp
    r = jreq("POST", f"{a.base}/api/training/roles/{role['id']}/infer", body,
             timeout=max(a.http_timeout, 600))
    if a.json_mode:
        out_json(r)
        return 0
    if a.out:
        download_to(a.base, r.get("audio_url") or "", a.out, timeout=300)
        where = a.out
    else:
        where = r.get("path") or "(未知)"
    print(f"已合成 → {where}（参考音频 {os.path.basename(str(r.get('ref') or ''))}）")
    return 0


def cmd_webui(a) -> int:
    if a.action == "launch":
        r = jreq("POST", f"{a.base}/api/training/gpt-webui/launch", {},
                 timeout=max(a.http_timeout, 120))
        if a.json_mode:
            out_json(r)
            return 0
        state = "已在运行" if r.get("already") else ("就绪" if r.get("ready") else "启动中")
        print(f"GPT-SoVITS WebUI {state}: {r.get('url')}")
        return 0
    r = jreq("POST", f"{a.base}/api/training/gpt-webui/stop", {},
             timeout=a.http_timeout)
    if a.json_mode:
        out_json(r)
        return 0
    if r.get("stopped"):
        print("已停止")
    elif r.get("still_running"):
        print("未停止（不是本会话启动的进程，仍运行中）")
    else:
        print("本就没在运行")
    return 0


def cmd_config(a) -> int:
    cur = api("GET", f"{a.base}/api/training/config", timeout=a.http_timeout).get("settings") or {}
    if not a.set:
        out_json(cur) if a.json_mode else print(
            json.dumps(cur, ensure_ascii=False, indent=2, default=str))
        return 0
    updates = {}
    for kv in a.set:
        k, _, v = kv.partition("=")
        if not k:
            raise CliError(f"参数格式应为 key=value：{kv}")
        try:
            updates[k] = json.loads(v)
        except json.JSONDecodeError:
            updates[k] = v
    r = jreq("POST", f"{a.base}/api/training/config",
             {"settings": {**cur, **updates}}, timeout=a.http_timeout)
    changed = {k: (r.get("settings") or {}).get(k) for k in updates}
    if a.json_mode:
        out_json(changed)
    else:
        print("已保存：" + json.dumps(changed, ensure_ascii=False, default=str))
    return 0


def cmd_api(a) -> int:
    data = json.loads(a.data) if a.data else None
    body = None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8")
    r = api(a.method.upper(), f"{a.base}{a.path}", body,
            {"Content-Type": "application/json"} if body else None,
            timeout=max(a.http_timeout, 60))
    out_json(r)
    return 0


def cmd_open(a) -> int:
    webbrowser.open(a.base)
    print(f"已在浏览器打开 {a.base}")
    return 0


def cmd_help(a) -> int:
    build_parser().print_help()
    return 0


# ── 参数解析 ─────────────────────────────────────────────

def default_base() -> str:
    return (os.environ.get("VC_BASE") or os.environ.get("VC_URL")
            or "http://127.0.0.1:8765").rstrip("/")


def _wait_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--wait", action="store_true", help="等任务完成再退出")
    sp.add_argument("--timeout", type=float, default=3600.0,
                    help="--wait 时的总超时秒数（默认 3600）")


def _item_op(sub, name: str, help_: str, fn, wait_timeout: float = 3600.0):
    sp = sub.add_parser(name, help=help_)
    sp.add_argument("item", help="素材 id/名称")
    _wait_args(sp)
    sp.set_defaults(fn=fn, timeout=wait_timeout)
    return sp


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vc.py", description="VoiceCut 命令行工具（只调 REST API，无业务逻辑）",
        epilog="退出码: 0 成功 / 1 HTTP或参数错误 / 2 error / 3 cancelled / "
               "4 interrupted / 5 wait超时。全动词表见 vc.py 顶部文档。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base", "--url", dest="base", default=default_base(),
                   help=f"服务地址（默认 {default_base()}，或环境变量 VC_BASE/VC_URL）")
    p.add_argument("--json", action="store_true", help="输出原始 JSON（机器可读）")
    p.add_argument("--http-timeout", type=float, default=60.0,
                   help="单次 HTTP 超时秒数（默认 60）")
    sub = p.add_subparsers(dest="verb", required=True, metavar="动词")

    sub.add_parser("status", help="健康 + 性能 + 活动任务总览").set_defaults(fn=cmd_status)

    sub.add_parser("projects", help="项目列表").set_defaults(fn=cmd_projects)

    sp = sub.add_parser("create-project", help="新建项目")
    sp.add_argument("name")
    sp.set_defaults(fn=lambda a: _simple_out(
        a, jreq("POST", f"{a.base}/api/projects", {"name": a.name},
                timeout=a.http_timeout), "{id}  {name}"))

    sp = sub.add_parser("project", help="项目详情")
    sp.add_argument("project_id")
    sp.set_defaults(fn=cmd_project)

    sp = sub.add_parser("items", help="素材列表")
    sp.add_argument("-p", "--project", default=None, help="按项目过滤")
    sp.set_defaults(fn=cmd_items)

    sp = sub.add_parser("item", help="素材详情（id 或 名称）")
    sp.add_argument("q", nargs="?", default=None)
    sp.add_argument("item_id", nargs="?", default=None, help=argparse.SUPPRESS)
    sp.set_defaults(fn=cmd_item)

    sp = sub.add_parser("segs", help="片段列表（素材内）")
    sp.add_argument("item")
    sp.set_defaults(fn=cmd_segs)

    sp = sub.add_parser("import", help="导入本地文件 / URL（可多个）")
    sp.add_argument("files", nargs="+")
    sp.add_argument("-p", "--project", default=None, help="目标项目 id")
    _wait_args(sp)
    sp.set_defaults(fn=cmd_import)

    sp = sub.add_parser("transcribe", help="批量转写（默认只转空文本片段）")
    sp.add_argument("item")
    sp.add_argument("--model", default="medium", choices=["medium", "large-v3"])
    sp.add_argument("--force", action="store_true", help="全部片段重转")
    _wait_args(sp)
    sp.set_defaults(fn=cmd_transcribe)

    sp = sub.add_parser("subs", help="查看/上传字幕")
    sp.add_argument("item_id")
    sp.add_argument("file", nargs="?", default=None,
                    help="省略=查看；给 .srt 文件=上传绑定")
    sp.set_defaults(fn=cmd_subs)

    sp = sub.add_parser("subs-gen", help="Whisper 生成整轨字幕")
    sp.add_argument("item")
    sp.add_argument("--model", default="medium",
                    choices=["tiny", "base", "small", "medium", "large-v3"])
    _wait_args(sp)
    sp.set_defaults(fn=cmd_subs_gen)

    _item_op(sub, "denoise", "降噪（生成派生素材）",
             lambda a: _item_op_run(a, "/api/denoise", {"item_id": a.item}))
    _item_op(sub, "separate", "人声分离 demucs",
             lambda a: _item_op_run(a, "/api/separate", {"item_id": a.item}))
    _item_op(sub, "trim", "去头尾静音",
             lambda a: _item_op_run(a, "/api/trim", {"item_id": a.item}))

    sp = sub.add_parser("autosplit", help="按静音自动切分（替换片段列表）")
    sp.add_argument("item")
    sp.add_argument("--threshold-db", type=float, default=-35.0)
    sp.add_argument("--min-silence", type=float, default=0.5)
    sp.add_argument("--min-len", type=float, default=0.8)
    sp.add_argument("--max-len", type=float, default=15.0)
    sp.add_argument("--language", default="JP")
    _wait_args(sp)
    sp.set_defaults(fn=lambda a: _item_op_run(a, "/api/items/{id}/autosplit", {
        "threshold_db": a.threshold_db, "min_silence": a.min_silence,
        "min_len": a.min_len, "max_len": a.max_len, "language": a.language}))

    _item_op(sub, "align", "片段对齐实际发音区间",
             lambda a: _item_op_run(a, "/api/items/{id}/align-speech", {}))

    sp = sub.add_parser("identify", help="项目级说话人识别（跨素材联合聚类）")
    sp.add_argument("project", nargs="?")
    sp.add_argument("--reset", action="store_true",
                    help="清空角色池从零重聚（文本/锁定保留）")
    _wait_args(sp)
    sp.set_defaults(fn=cmd_identify)

    sp = sub.add_parser("scan", help="清晰度打分（全项目片段 0~100）")
    sp.add_argument("project", nargs="?")
    _wait_args(sp)
    sp.set_defaults(fn=cmd_scan)

    sp = sub.add_parser("tasks", help="任务列表")
    sp.add_argument("--active", action="store_true", help="只看 pending/running")
    sp.set_defaults(fn=cmd_tasks)

    sp = sub.add_parser("task", help="任务详情")
    sp.add_argument("task_id")
    sp.set_defaults(fn=cmd_task)

    sp = sub.add_parser("cancel", help="取消任务（可多个）")
    sp.add_argument("task_ids", nargs="+")
    sp.set_defaults(fn=cmd_cancel)

    sp = sub.add_parser("wait", help="轮询任务到终态（退出码=任务状态）")
    sp.add_argument("task_id", nargs="+")
    sp.add_argument("--timeout", type=float, default=900.0,
                    help="总超时秒数（默认 900）")
    sp.set_defaults(fn=cmd_wait)

    sp = sub.add_parser("errors", help="后端近期 WARNING+ 日志")
    sp.add_argument("-n", type=int, default=20)
    sp.set_defaults(fn=cmd_errors)

    sp = sub.add_parser("roles", help="训练角色总览（数据集/权重/运行态）")
    sp.add_argument("--project")
    sp.set_defaults(fn=cmd_roles)

    sp = sub.add_parser("train", help="提交训练（stage: pipeline|preprocess|s2|s1）")
    sp.add_argument("role")
    sp.add_argument("stage", nargs="?", default="pipeline",
                    choices=["pipeline", "preprocess", "s2", "s1"])
    sp.add_argument("--project")
    sp.add_argument("--no-quality", action="store_true", help="pipeline 跳过质检")
    sp.add_argument("--no-export", action="store_true")
    sp.add_argument("--no-preprocess", action="store_true")
    sp.add_argument("--no-s2", action="store_true")
    sp.add_argument("--no-s1", action="store_true")
    sp.add_argument("--epochs-s2", type=int)
    sp.add_argument("--epochs-s1", type=int)
    sp.add_argument("--batch-s2", type=int)
    sp.add_argument("--language")
    sp.add_argument("--exp")
    _wait_args(sp)
    sp.set_defaults(fn=cmd_train, timeout=43200.0)

    sp = sub.add_parser("weights", help="已产出的训练权重")
    sp.add_argument("--project")
    sp.set_defaults(fn=cmd_weights)

    sp = sub.add_parser("tlog", help="训练日志尾部")
    sp.add_argument("role")
    sp.add_argument("--project")
    sp.add_argument("-n", type=int, default=40)
    sp.set_defaults(fn=cmd_tlog)

    sp = sub.add_parser("infer", help="TTS 合成试听")
    sp.add_argument("role")
    sp.add_argument("text", nargs="+")
    sp.add_argument("--project")
    sp.add_argument("--ref", help="参考音频文件名（exp 目录内，默认自动挑选）")
    sp.add_argument("--exp")
    sp.add_argument("--language")
    sp.add_argument("--out", help="结果保存路径（默认留在 workdir/training）")
    sp.set_defaults(fn=cmd_infer)

    sp = sub.add_parser("webui", help="GPT-SoVITS WebUI launch|stop")
    sp.add_argument("action", choices=["launch", "stop"])
    sp.set_defaults(fn=cmd_webui)

    sp = sub.add_parser("config", help="训练全局配置（config set key=value …）")
    sp.add_argument("set", nargs="*", metavar="KEY=VALUE")
    sp.set_defaults(fn=cmd_config)

    sp = sub.add_parser("api", help="逃生门：直调任意 API")
    sp.add_argument("method", choices=["GET", "POST", "PUT", "DELETE"])
    sp.add_argument("path")
    sp.add_argument("--data", help="JSON 请求体")
    sp.set_defaults(fn=cmd_api)

    sub.add_parser("open", help="浏览器打开网页 UI").set_defaults(fn=cmd_open)

    sub.add_parser("help", help="显示本帮助").set_defaults(fn=cmd_help)

    sp = sub.add_parser("settings", help="项目分析开关 KEY=VALUE（auto_analyze 等）")
    sp.add_argument("project")
    sp.add_argument("pairs", nargs="+", metavar="KEY=VAL")
    sp.set_defaults(fn=cmd_settings)

    sp = sub.add_parser("delete-item", help="删除素材（进回收站，可恢复）")
    sp.add_argument("item_id")
    sp.set_defaults(fn=lambda a: _simple_out(
        a, jreq("DELETE", f"{a.base}/api/items/{a.item_id}", timeout=a.http_timeout),
        "{item_id}: 已入回收站（{files} 个文件，可恢复）"))

    sp = sub.add_parser("restore-item", help="从回收站恢复素材")
    sp.add_argument("item_id")
    sp.set_defaults(fn=lambda a: _simple_out(
        a, jreq("POST", f"{a.base}/api/items/{a.item_id}/restore", timeout=a.http_timeout),
        "{item_id}: 已恢复"))
    return p


def _simple_out(a, r: dict, template: str) -> int:
    if a.json_mode:
        out_json(r)
        return 0
    try:
        print(template.format(**{**(r if isinstance(r, dict) else {}),
                                **{"item_id": getattr(a, "item_id", "")}}))
    except (KeyError, IndexError):
        print(json.dumps(r, ensure_ascii=False, default=str))
    return 0


def _item_op_run(a, template: str, data: dict) -> int:
    it = resolve_item(a, a.item)
    r = jreq("POST", f"{a.base}{template.format(id=it['id'])}", data,
             timeout=a.http_timeout)
    _print_submit(a, r, f"素材: {it['name']}")
    if a.wait and r.get("task_id"):
        return wait_task(a.base, r.get("task_id"), a.timeout, a.http_timeout, a.json_mode)
    return 0


def _split_global_args(argv: list[str]) -> tuple[dict, list[str]]:
    """全局开关允许出现在**任意位置**（含动词之后）——网页终端天然是
    「动词在前」的打法（``status --json`` / ``train 鹿目圆 s2 --wait``），
    而 argparse 的子解析器不认动词后的全局开关。这里先摘出来：
    返回 ({base/json/http_timeout: 值}, 其余 argv)。"""
    valued = {"--base": "base", "--url": "base", "--http-timeout": "http_timeout"}
    found: dict = {}
    rest: list[str] = []
    i = 0
    while i < len(argv):
        t = argv[i]
        if t in valued and i + 1 < len(argv):
            found[valued[t]] = argv[i + 1]
            i += 2
        elif t == "--json":
            found["json"] = True
            i += 1
        else:
            rest.append(t)
            i += 1
    return found, rest


def main(argv: list | None = None) -> int:
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    p = build_parser()
    raw = list(sys.argv[1:]) if argv is None else list(argv)
    overrides, rest = _split_global_args(raw)
    a = p.parse_args(rest)
    a.json_mode = a.json or bool(overrides.get("json"))
    if overrides.get("base"):
        a.base = overrides["base"].rstrip("/")
    if overrides.get("http_timeout"):
        a.http_timeout = float(overrides["http_timeout"])
    try:
        return int(a.fn(a))
    except CliError as e:
        print(f"错误: {e}", file=sys.stderr)
        return EXIT_HTTP_ERROR
    except KeyboardInterrupt:
        print("\n已中断（后台任务仍在运行：vc tasks / vc cancel 可管理）", file=sys.stderr)
        return EXIT_CANCELED_BY_USER


if __name__ == "__main__":
    sys.exit(main())
