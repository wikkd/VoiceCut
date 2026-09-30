# -*- coding: utf-8 -*-
"""重建 gptsovits.py 丢失批次 3：指纹族/webui/vram/kill_tree/archive。"""
p = "app/gptsovits.py"
s = open(p, encoding="utf-8").read()

addition = '''

# ── 导出/预处理指纹（断点防护：文本/源/list/版本任一变化 → 重导出） ──
_EXPORT_MARKER = ".vc_export_done.json"


def export_signature(settings: dict, exp: str, segs: list, sources: dict, *,
                     speaker: str = "", language: str = "ja",
                     val_ratio: float = 0.0, min_score: float = 0.0) -> str:
    """导出输入的确定性指纹：片段集合 + 源音频内容指纹 + 导出参数。

    文本/边界/评分/锁定/语言任一变化、或源 wav 被重新生成都改变指纹 → 重导出；
    全链重跑而数据未动 → 指纹命中。
    """
    h = hashlib.sha256()
    for seg in sorted(segs, key=lambda x: (x.item_id, x.start, x.end)):
        h.update(f"|{seg.item_id}|{seg.start:.3f}|{seg.end:.3f}|{seg.text}"
                 f"|{seg.language}|{seg.score}|{seg.locked}".encode("utf-8"))
    for item_id in sorted(sources):
        p = sources[item_id]
        if p and Path(p).exists():
            hh = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    hh.update(chunk)
            h.update(f"|src:{item_id}:{hh.hexdigest()}".encode("utf-8"))
        else:
            h.update(f"|src:{item_id}:<missing>".encode("utf-8"))
    h.update(f"|v={settings.get('version')}|spk={speaker}|lang={language}"
             f"|val={val_ratio}|min_score={min_score}".encode("utf-8"))
    return h.hexdigest()[:16]


def export_up_to_date(settings: dict, exp: str, sig: str) -> bool:
    """指纹命中且 list.txt 引用的 wav 全部还在 → 跳过重导出。"""
    expd = exp_dir(settings, exp)
    m = expd / _EXPORT_MARKER
    if not m.exists() or not (expd / "list.txt").exists():
        return False
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
    except Exception:
        return False
    if data.get("sig") != sig:
        return False
    try:
        for ln in (expd / "list.txt").read_text(encoding="utf-8").splitlines():
            wav = ln.split("|", 1)[0]
            if wav and not Path(wav).exists():
                return False
    except Exception:
        return False
    return True


def mark_export_done(settings: dict, exp: str, sig: str, count: int) -> None:
    expd = exp_dir(settings, exp)
    (expd / _EXPORT_MARKER).write_text(json.dumps(
        {"sig": sig, "count": count, "time": time.time()}), encoding="utf-8")


def preprocess_signature(settings: dict, exp: str) -> str:
    """预处理输入指纹：list.txt 内容 + 版本/预训练模型路径。"""
    h = hashlib.sha256()
    expd = exp_dir(settings, exp)
    lf = expd / "list.txt"
    h.update(lf.read_bytes() if lf.exists() else b"<no-list>")
    version = settings.get("version") or "v2"
    h.update(f"|v={version}".encode("utf-8"))
    try:
        h.update(f"|s2g={_s2_pretrained_s2g(settings, version)}".encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()[:16]


def preprocess_up_to_date(settings: dict, exp: str) -> bool:
    """list 未变（指纹命中）+ 产物齐全（2/6 与 v2Pro 系 7-sv_cn）→ 跳过。"""
    expd = exp_dir(settings, exp)
    m = expd / ".vc_preprocess_done.json"
    if not m.exists():
        return False
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
    except Exception:
        return False
    if data.get("sig") != preprocess_signature(settings, exp):
        return False
    need = [expd / "2-name2text.txt", expd / "6-name2semantic.tsv"]
    if (settings.get("version") or "v2") in ("v2Pro", "v2ProPlus"):
        need.append(expd / "7-sv_cn")
    for p in need:
        if not p.exists():
            return False
    return True


def mark_preprocess_done(settings: dict, exp: str) -> None:
    expd = exp_dir(settings, exp)
    (expd / ".vc_preprocess_done.json").write_text(json.dumps(
        {"sig": preprocess_signature(settings, exp),
         "time": time.time()}), encoding="utf-8")


# ── S1 断点防护：数据指纹变化 → 归档旧断点（防新数据被旧 epoch 续训跳过） ──
def _archive_stale_checkpoints(settings: dict, exp: str, log_cb=None) -> None:
    """export_signature 与断点目录里记录的不一致时，把旧断点目录改名归档。

    实测事故：CD01 定稿重训，S2 从 epoch16 立即 done——新数据被旧断点
    「续训」到旧 epoch 数后直接结束，新数据一口没吃。
    """
    import shutil as _sh
    root = require_root(settings)
    version = settings.get("version") or "v2"
    expd = exp_dir(settings, exp)
    fp_file = expd / f".vc_train_fp_{version}"
    sig_src = expd / _EXPORT_MARKER
    cur = ""
    if sig_src.exists():
        try:
            cur = json.loads(sig_src.read_text(encoding="utf-8")).get("sig") or ""
        except Exception:
            cur = ""
    if not cur:
        return
    prev = fp_file.read_text(encoding="utf-8").strip() if fp_file.exists() else ""
    if prev == cur:
        return
    if prev:
        for d in (expd / f"logs_s2_{version}",
                  expd / ("logs_s1" if version == "v1" else f"logs_s1_{version}")):
            if Path(d).exists():
                dst = Path(str(d) + "_stale_" + time.strftime("%Y%m%d%H%M%S"))
                _sh.move(str(d), str(dst))
                if log_cb:
                    log_cb(f"数据指纹变化：旧断点归档 → {dst.name}")
    fp_file.write_text(cur, encoding="utf-8")


# ── GPT-SoVITS WebUI 快捷启动 ─────────────────────────────
WEBUI_PORT = 9874
_webui_proc = None


def webui_port(settings: dict) -> int:
    return int(settings.get("webui_port") or WEBUI_PORT)


def webui_running(settings: dict) -> bool:
    """句柄活着 或 端口有响应 → 运行中。"""
    global _webui_proc
    if _webui_proc is not None and _webui_proc.poll() is None:
        return True
    import socket as _socket
    with _socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", webui_port(settings))) == 0


def start_webui(settings: dict, *, log_cb=None) -> dict:
    """起 GPT-SoVITS 自带 webui（训练页快捷入口）；已在运行直接返回地址。"""
    global _webui_proc
    port = webui_port(settings)
    url = f"http://127.0.0.1:{port}/"
    if webui_running(settings):
        return {"url": url, "already": True, "ready": True}
    root = require_root(settings)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    log_cb = log_cb or (lambda s: None)
    log_cb("启动 GPT-SoVITS WebUI…")
    env = dict(os.environ)
    if settings.get("python"):
        py_dir = str(Path(settings["python"]).resolve().parent)
        env["PATH"] = py_dir + os.pathsep + env.get("PATH", "")
    _webui_proc = subprocess.Popen(
        [settings["python"], "webui.py", "--port", str(port)],
        cwd=str(root), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags)
    return {"url": url, "already": False, "ready": False}


def stop_webui() -> bool:
    global _webui_proc
    if _webui_proc is None:
        return False
    try:
        _webui_proc.terminate()
        _webui_proc.wait(timeout=8)
    except Exception:
        try:
            _webui_proc.kill()
        except Exception:
            pass
    _webui_proc = None
    return True


# ── 训练子进程守护：显存预检 + 杀进程树 ────────────────────
def _vram_free_mib():
    """本机（GPU 0）空闲显存 MiB；pynvml 不可用/无 GPU 时返回 None（跳过预检）。"""
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            m = pynvml.nvmlDeviceGetMemoryInfo(pynvml.nvmlDeviceGetHandleByIndex(0))
            return int(m.free / (1024 * 1024))
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        return None


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _check_vram_for_training(label: str, *, min_free_mib=None, retries: int = 3) -> None:
    """起跑前显存预检：桌面侧消耗把空闲显存挤到阈值以下时，训练大概率在
    若干 epoch 后硬死——宁可现在明确报错。阈值默认 8GB（VC_TRAIN_VRAM_MIN_MIB
    可调）；低于阈值时重试（驱动回收/瞬时占用误判），N 次仍低才拒绝。"""
    import time as _t

    thr = min_free_mib if min_free_mib is not None else _int_env("VC_TRAIN_VRAM_MIN_MIB", 8192)
    free = None
    for attempt in range(1, retries + 1):
        free = _vram_free_mib()
        if free is None:
            return  # 无 GPU/pynvml 不可用：跳过（CPU 环境测试友好）
        if free >= thr:
            return
        if attempt < retries:
            _t.sleep(2.0)
    raise RuntimeError(
        f"{label} 显存预检失败：空闲 {free} MiB < 阈值 {thr} MiB。"
        "请关闭占显存的程序（游戏/壁纸引擎/残留训练进程）后重试。")


def _kill_tree(proc) -> None:
    """杀掉整个进程树。训练壳脚本内部 mp.spawn 出真正的训练子进程——
    proc.kill() 只杀壳，持 15GB 显存的孙进程会变孤儿继续跑。Windows 用 taskkill /T。"""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        proc.kill()
'''
s = s.rstrip() + addition
if "\nimport hashlib\n" not in s:
    s = s.replace("\nimport json\n", "\nimport hashlib\nimport json\n", 1)
open(p, "w", encoding="utf-8").write(s)
print("batch3 written, lines:", s.count("\n"))
