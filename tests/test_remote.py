"""远程路由 / Mac worker 协议的离线测试。

真实 HTTP 栈（werkzeug 临时端口）+ 假任务 runner，不依赖 Mac、不下载模型：
- 上传去重 / 提交 / 轮询 / 取产物全链路
- sha 不匹配拒绝、取消语义
- 智能路由门控：总开关 / health 失败 / embedder 空间不一致 / 积压阈值
- 远程失败 → None（调用方全量本地兜底语义）
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import worker_mac
from app import remote as remote_mod
from app.remote import RemoteClient


@pytest.fixture()
def worker_server(tmp_path, monkeypatch):
    """起一个真 HTTP 的假 worker：runner 写死产物，数据目录全部换到临时区。"""
    monkeypatch.setattr(worker_mac, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(worker_mac, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(worker_mac, "JOB_TTL", 60.0)
    monkeypatch.setattr(worker_mac, "_JOBS", {})
    worker_mac.FILES_DIR.mkdir(parents=True, exist_ok=True)

    def _fake_separate(job_id, wavs, params):
        out = worker_mac._job_dir(job_id) / "out"
        out.mkdir(parents=True, exist_ok=True)
        (out / "vocals.wav").write_bytes(b"VOCALS-" + wavs[0].read_bytes())
        (out / "no_vocals.wav").write_bytes(b"NO-VOCALS")
        return {"device": "mps", "files": ["vocals.wav", "no_vocals.wav"]}

    def _fake_speakers(job_id, wavs, params):
        return {"quality": "spkrec-ecapa-voxceleb", "n_speakers": 2,
                "label_embeddings": {"说话人1": [0.1] * 4,
                                     "说话人2": [0.9] * 4},
                "items": [{"speaker_segments": [], "sub_labels": [],
                           "total": 1, "labeled": 1, "mixed": 0}],
                "files": []}

    def _fake_preprocess(job_id, wavs, params):
        import zipfile

        out = worker_mac._job_dir(job_id) / "out"
        out.mkdir(parents=True, exist_ok=True)
        names = sorted(params.get("wav_names").values())
        with zipfile.ZipFile(out / "products.zip", "w") as zf:
            for n in names:
                zf.writestr(f"4-cnhubert/{Path(n).stem}.npy", b"NPY-" + n.encode())
                zf.writestr(f"5-wav32k/{n}", b"W32-" + n.encode())
            zf.writestr("6-name2semantic.tsv",
                        "".join(f"{n}|tok\n" for n in names))
        return {"files": ["products.zip"], "steps": params.get("steps"),
                "n_wavs": len(names), "device": "mps", "elapsed": 0.1}

    monkeypatch.setattr(
        worker_mac, "_RUNNERS",
        {"separate": _fake_separate, "speakers": _fake_speakers,
         "preprocess": _fake_preprocess})

    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", 0, worker_mac.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = RemoteClient(f"http://127.0.0.1:{srv.server_port}",
                          connect_timeout=2.0)
    deadline = time.time() + 5
    while time.time() < deadline:  # 等 serve_forever 真正开跑，防首连竞态
        try:
            if client.health(force=True):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.05)
    yield client
    srv.shutdown()


@pytest.fixture()
def remote_on(monkeypatch):
    monkeypatch.setenv("VC_REMOTE", "1")
    monkeypatch.setenv("VC_REMOTE_SEPARATE_BACKLOG", "0")
    monkeypatch.setenv("VC_REMOTE_HEALTH_TTL", "0")
    monkeypatch.setenv("VC_REMOTE_NEG_TTL", "0")
    # GPU 占用判定钉成无样本（不真起 NVML 采样线程、不受本机真实 GPU 影响）
    monkeypatch.setattr(remote_mod, "_ensure_gpu_sampler", lambda: None)
    with remote_mod._gpu_lock:
        remote_mod._gpu_hist.clear()
        remote_mod._gpu_vram = None
    yield
    remote_mod._CLIENT = None  # 重新解析 URL（后续测试换地址）


def _wav(tmp_path: Path) -> Path:
    p = tmp_path / "src.wav"
    p.write_bytes(b"FAKE-WAV-DATA" * 1000)
    return p


def test_health_and_full_job_cycle(worker_server, tmp_path):
    h = worker_server.health(force=True)
    assert h and h["ok"] and h["lanes"]["separate"]["max"] == 1

    sha = worker_server.push_file(_wav(tmp_path))
    assert len(sha) == 64
    # 去重：第二次 HEAD 命中，不再传
    assert worker_server.has_file(sha)

    job = worker_server.submit("separate", {"model": "htdemucs", "stems": "vocals"}, [sha])
    deadline = time.time() + 10
    state = {}
    while time.time() < deadline:
        state = worker_server.poll(job)
        if state["state"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert state["state"] == "done", state
    assert state["result"]["files"] == ["vocals.wav", "no_vocals.wav"]

    out = tmp_path / "out" / "vocals.wav"
    worker_server.fetch_file(job, "vocals.wav", out)
    assert out.read_bytes().startswith(b"VOCALS-")


def test_put_sha_mismatch_rejected(worker_server):
    bad_sha = hashlib.sha256(b"expected").hexdigest()
    req = urllib.request.Request(
        f"{worker_server.base}/files/{bad_sha}", data=b"actual", method="PUT")
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(req, timeout=5)
    assert ei.value.code == 400
    assert not worker_server.has_file(bad_sha)


def test_control_keepalive_reuses_connection():
    """客户端复用逻辑：套接字级假 HTTP/1.1 服务器验证——同一连接应答多个请求。

    不用 worker 夹具：werkzeug dev server 无条件 Connection: close（源码注释
    明说禁用 keep-alive），复用只有对接真 keep-alive 服务器才生效；本测试
    保证客户端这一侧的逻辑正确，服务端行为如何都功能无损。
    """
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    conns = []

    def _serve():
        while True:
            conn, _ = srv.accept()
            conns.append(1)
            try:
                while True:            # 同一连接持续应答（keep-alive 语义）
                    data = conn.recv(65536)
                    if not data:
                        break
                    body = b'{"ok": true, "lanes": {}}'
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: " + str(len(body)).encode()
                        + b"\r\n\r\n" + body)
            except OSError:
                break

    threading.Thread(target=_serve, daemon=True).start()
    base = f"http://127.0.0.1:{srv.getsockname()[1]}"
    c = RemoteClient(base, connect_timeout=2.0)
    for _ in range(4):
        assert c.health(force=True)
    assert len(conns) == 1               # 4 个请求 1 次拨号 = 复用生效
    srv.close()


def test_control_recovers_after_connection_drop(worker_server):
    """模拟 Mac 重启掐断连接：下一次请求自动重连，业务无感。"""
    c = worker_server
    assert c.health(force=True)
    with c._clock:
        c._drop()
    assert c.health(force=True)
    assert c.has_file("f" * 64) is False


def test_poll_unknown_job_raises_http_error(worker_server):
    from app.remote import RemoteHTTPError

    with pytest.raises(RemoteHTTPError) as ei:
        worker_server.poll("doesnotexist")
    assert ei.value.status == 404


def test_no_keepalive_escape(monkeypatch, worker_server):
    """VC_REMOTE_NO_KEEPALIVE=1：退回逐请求连接，功能等价。"""
    monkeypatch.setenv("VC_REMOTE_NO_KEEPALIVE", "1")
    c = RemoteClient(worker_server.base, connect_timeout=2.0)
    assert c.health(force=True)
    assert c.has_file("f" * 64) is False
    assert c._conn is None             # 全程未建持久连接


def test_cancel_running_job(worker_server, monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()

    def _blocking(job_id, wavs, params):
        started.set()
        release.wait(10)
        return {"files": []}

    monkeypatch.setitem(worker_mac._RUNNERS, "separate", _blocking)
    sha = worker_server.push_file(_wav(tmp_path))
    job = worker_server.submit("separate", {}, [sha])
    assert started.wait(5)
    worker_server.cancel(job)
    release.set()
    deadline = time.time() + 10
    state = {}
    while time.time() < deadline:
        state = worker_server.poll(job)
        if state["state"] in ("cancelled", "done", "error"):
            break
        time.sleep(0.05)
    assert state["state"] == "cancelled", state


def test_route_off_by_default(monkeypatch):
    monkeypatch.setenv("VC_REMOTE", "0")
    assert remote_mod.route_speakers() is None
    assert remote_mod.route_separate(99) is None


def test_route_health_down_is_none(remote_on, monkeypatch):
    # 不可达地址：health 负缓存后快速返回 None（本地兜底，不抛错）
    monkeypatch.setenv("VC_REMOTE_URL", "http://127.0.0.1:1")
    remote_mod._CLIENT = None
    t0 = time.time()
    assert remote_mod.route_separate(5) is None
    assert remote_mod.route_speakers() is None
    assert time.time() - t0 < 10


def test_route_separate_backlog_threshold(worker_server, remote_on, monkeypatch):
    """pressure 模式（旧行为）下的积压阈值语义。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setenv("VC_REMOTE_SEPARATE_MODE", "pressure")
    # 默认阈值 1：只要存在真实积压（≥1）即分流
    monkeypatch.delenv("VC_REMOTE_SEPARATE_BACKLOG", raising=False)
    assert remote_mod.route_separate(0) is None      # 无积压 → 本地
    assert remote_mod.route_separate(1) is worker_server
    # 显式抬高阈值仍然生效
    monkeypatch.setenv("VC_REMOTE_SEPARATE_BACKLOG", "2")
    assert remote_mod.route_separate(1) is None
    assert remote_mod.route_separate(2) is worker_server


def test_route_separate_balance(worker_server, remote_on, monkeypatch):
    """balance（默认）：数两侧在途单元，谁闲发谁，平局倾向 Mac。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    # 双机全闲：0 <= 0 平局 → Mac（本机 GPU 留给前台/训练）
    assert remote_mod.route_separate(0) is worker_server
    # Mac 的 speakers 道在跑（在途 1）> 本机积压 0 → 本机补位
    with worker_mac._LOCK:
        worker_mac._JOBS["j-spk"] = {"id": "j-spk", "kind": "speakers",
                                     "state": "running"}
    assert remote_mod.route_separate(0) is None
    # 本机积压也到 1：1 <= 1 平局 → Mac（分离在 Mac 上与其余道并行）
    assert remote_mod.route_separate(1) is worker_server
    # Mac separate 道满 → 不排队，无论本机多闲
    with worker_mac._LOCK:
        worker_mac._JOBS["j-sep"] = {"id": "j-sep", "kind": "separate",
                                     "state": "running"}
    assert remote_mod.route_separate(5) is None
    del worker_mac._JOBS["j-spk"]
    del worker_mac._JOBS["j-sep"]


def test_route_separate_mode_always(worker_server, remote_on, monkeypatch):
    """always 模式：只要 Mac separate 道空闲就分流，无视本机负载对比。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setenv("VC_REMOTE_SEPARATE_MODE", "always")
    with worker_mac._LOCK:
        worker_mac._JOBS["j-spk"] = {"id": "j-spk", "kind": "speakers",
                                     "state": "running"}
    assert remote_mod.route_separate(0) is worker_server
    del worker_mac._JOBS["j-spk"]


def test_try_separate_end_to_end(worker_server, remote_on, monkeypatch, tmp_path):
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    res = remote_mod.try_separate(_wav(tmp_path), tmp_path / "out", backlog=0)
    assert res is not None
    assert res["device"] == "remote:mps"
    assert Path(res["vocals"]).read_bytes().startswith(b"VOCALS-")
    assert Path(res["no_vocals"]).read_bytes() == b"NO-VOCALS"


def test_try_separate_fallback_on_runner_error(worker_server, remote_on,
                                               monkeypatch, tmp_path):
    def _boom(job_id, wavs, params):
        raise RuntimeError("mac 炸了")

    monkeypatch.setitem(worker_mac._RUNNERS, "separate", _boom)
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    assert remote_mod.try_separate(_wav(tmp_path), tmp_path / "out",
                                   backlog=0) is None


def test_try_speakers_embedder_gate(worker_server, remote_on, monkeypatch, tmp_path):
    from app import speakers as speakers_mod

    # Mac 在 ECAPA 空间、本机解析成别的空间 → 拒走远程（声纹红线）
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setattr(speakers_mod, "resolve_embedder_tag",
                        lambda: "speechbrain/spkrec-eres2net-voxceleb")
    assert remote_mod.try_speakers([{"wav_path": str(_wav(tmp_path)), "subs": []}]) is None

    # 同空间 → 远程执行并拿到同形状结果
    monkeypatch.setattr(speakers_mod, "resolve_embedder_tag",
                        lambda: "speechbrain/spkrec-ecapa-voxceleb")
    res = remote_mod.try_speakers([{"wav_path": str(_wav(tmp_path)), "subs": []}])
    assert res is not None
    assert res["n_speakers"] == 2
    assert set(res["label_embeddings"]) == {"说话人1", "说话人2"}
    assert res["label_embeddings"]["说话人1"].shape == (4,)
    assert res["items"][0]["labeled"] == 1


def test_try_speakers_runner_error_falls_back(worker_server, remote_on,
                                              monkeypatch, tmp_path):
    from app import speakers as speakers_mod

    def _boom(job_id, wavs, params):
        raise RuntimeError("mac 炸了")

    monkeypatch.setitem(worker_mac._RUNNERS, "speakers", _boom)
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setattr(speakers_mod, "resolve_embedder_tag",
                        lambda: "speechbrain/spkrec-ecapa-voxceleb")
    assert remote_mod.try_speakers([{"wav_path": str(_wav(tmp_path)),
                                     "subs": []}]) is None


class _FakeTasks:
    """run_separation 钩子的最小 tasks 桩：backlog + lane 查询。"""

    def __init__(self, bl: int, lane: str | None):
        self._bl, self._lane = bl, lane

    def backlog(self, lane: str) -> int:
        return self._bl

    def get(self, task_id: str) -> dict | None:
        return {"lane": self._lane} if self._lane else None

    def update(self, *a, **k) -> None:
        pass

    def cancelled(self, task_id: str) -> bool:
        return False


def test_run_separation_hook_real_backlog(monkeypatch, tmp_path):
    """执行期钩子必须传「真实积压」：gpu 道执行中扣除自身那一票。"""
    import app.separate as separate_mod

    captured: dict = {}

    def _fake_try_separate(wav, out, *, model="htdemucs", stems="vocals",
                           progress=None, cancelled=None, backlog=None):
        captured["backlog"] = backlog
        return {"model_dir": str(out), "vocals": "v", "no_vocals": "n",
                "device": "remote:mps"}

    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "try_separate", _fake_try_separate)
    wav = _wav(tmp_path)
    # gpu 道执行中：raw=3 含自身 → 真实积压 2
    res = separate_mod.run_separation(
        wav, tmp_path / "o1", tasks=_FakeTasks(3, "gpu"), task_id="t1")
    assert res["device"] == "remote:mps"
    assert captured["backlog"] == 2
    # cpu 道（提交期预路由）：raw 不含自身 → 真实积压 3
    separate_mod.run_separation(
        wav, tmp_path / "o2", tasks=_FakeTasks(3, "cpu"), task_id="t2")
    assert captured["backlog"] == 3
    # 无 tasks（Mac worker 自跑本函数）→ backlog 0
    separate_mod.run_separation(wav, tmp_path / "o3", tasks=None, task_id=None)
    assert captured["backlog"] == 0


def test_run_separation_hook_backlog_none_routes_local(monkeypatch, tmp_path):
    """真实积压 0（gpu 道只有自己在跑）→ 不分流，回落本地执行。"""
    import app.separate as separate_mod

    captured: dict = {}

    def _refuse(wav, out, *, model="htdemucs", stems="vocals",
                progress=None, cancelled=None, backlog=None):
        captured["backlog"] = backlog
        return None  # 路由拒绝 → 本地兜底

    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "try_separate", _refuse)

    class _Boom(Exception):
        pass

    monkeypatch.setattr(separate_mod.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(_Boom("local")))
    with pytest.raises(_Boom):  # 本地路径真走到 Popen 才算兜底成立
        separate_mod.run_separation(
            _wav(tmp_path), tmp_path / "o4",
            tasks=_FakeTasks(0, "gpu"), task_id="t3")
    assert captured["backlog"] == 0


def test_gpu_busy_decision(monkeypatch):
    """gpu_busy 判定：利用率滑动窗口均值 或 显存占比，无样本恒 False。"""
    monkeypatch.setattr(remote_mod, "_ensure_gpu_sampler", lambda: None)
    with remote_mod._gpu_lock:
        remote_mod._gpu_hist.clear()
        remote_mod._gpu_vram = None
    assert remote_mod.gpu_busy() is False            # 无样本 → 宁走本地
    with remote_mod._gpu_lock:
        remote_mod._gpu_hist.extend([95, 92, 88, 91, 90])
    assert remote_mod.gpu_busy() is True             # 均值 91.2 ≥ 80
    with remote_mod._gpu_lock:
        remote_mod._gpu_hist.clear()
        remote_mod._gpu_hist.extend([10, 12, 8, 15, 11])
        remote_mod._gpu_vram = 0.95
    assert remote_mod.gpu_busy() is True             # 利用率低但显存挤满 → 防 OOM
    with remote_mod._gpu_lock:
        remote_mod._gpu_vram = 0.5
    assert remote_mod.gpu_busy() is False


def test_route_separate_gpu_busy_dispatch(worker_server, remote_on, monkeypatch):
    """pressure 模式：积压不足但 GPU 高占用 → 分流；两者皆无 → 本地。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setenv("VC_REMOTE_SEPARATE_MODE", "pressure")
    monkeypatch.setenv("VC_REMOTE_SEPARATE_BACKLOG", "99")  # 关闭积压路径
    monkeypatch.setattr(remote_mod, "gpu_busy", lambda: True)
    assert remote_mod.route_separate(0) is worker_server
    monkeypatch.setattr(remote_mod, "gpu_busy", lambda: False)
    assert remote_mod.route_separate(0) is None      # 积压不足 + GPU 闲 → 本地
    monkeypatch.setenv("VC_REMOTE_SEPARATE_BACKLOG", "1")
    assert remote_mod.route_separate(1) is worker_server  # 积压路径不受影响


# ── status()：顶栏 Mac 路由状态快照 ────────────────────────


class _FakeClient:
    def __init__(self, base, health):
        self.base = base
        self._health = health

    def health(self, force=False):
        return self._health


def test_status_disabled(monkeypatch):
    monkeypatch.setattr(remote_mod, "enabled", lambda: False)
    assert remote_mod.status() == {"enabled": False, "online": False}


def test_status_offline(monkeypatch):
    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "_client",
                        lambda: _FakeClient("http://mac:8766", None))
    s = remote_mod.status()
    assert s == {"enabled": True, "url": "http://mac:8766", "online": False}


def test_status_online_fields(monkeypatch):
    """在线时带两侧 embedder tag、lanes；tag 一致 = 声纹可路由。"""
    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "_client", lambda: _FakeClient(
        "http://mac:8766",
        {"ok": True, "embedder": {"tag": "ecapa"},
         "lanes": {"separate": {"busy": 0, "pending": 0, "max": 1},
                   "speakers": {"busy": 1, "pending": 0, "max": 1}}}))
    monkeypatch.setattr("app.speakers.resolve_embedder_tag", lambda: "ecapa")
    s = remote_mod.status()
    assert s["online"] is True
    assert s["embedder_tag"] == s["local_embedder_tag"] == "ecapa"
    assert s["lanes"]["speakers"]["busy"] == 1
    # 本机 tag 解析失败也不炸：置空串，前端按「声纹除外」展示
    monkeypatch.setattr("app.speakers.resolve_embedder_tag",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    s2 = remote_mod.status()
    assert s2["local_embedder_tag"] == "" and s2["online"] is True


# ── preprocess 分流（GPT-SoVITS 预处理步骤 2/3） ───────────


def _gsv_env(tmp_path: Path) -> tuple[Path, dict]:
    """假 GPT-SoVITS 根 + 假 settings（含一个 1 wav 的 exp 数据集）。"""
    root = tmp_path / "gsv"
    pd = root / "GPT_SoVITS" / "prepare_datasets"
    pd.mkdir(parents=True)
    (pd / "2-get-hubert-wav32k.py").write_text("#s2", encoding="utf-8")
    (pd / "3-get-semantic.py").write_text("#s3", encoding="utf-8")
    expd = root / "logs" / "e1"
    expd.mkdir(parents=True)
    (expd / "list.txt").write_text("001.wav|spk|ja|あ\n", encoding="utf-8")
    (expd / "2-name2text.txt").write_text("001.wav|ph|bert\n", encoding="utf-8")
    (expd / "001.wav").write_bytes(b"FAKE-CLIP" * 100)
    return root, {"root": str(root), "python": "py", "exp_root": "logs",
                  "version": "v2"}


def _patch_gsv_gate(monkeypatch, tag: str = "A" * 12 + ":" + "B" * 12) -> None:
    """Mac /health 的 gptsovits 块与客户端脚本指纹钉成一致（可被单测改写）。"""
    monkeypatch.setattr(worker_mac, "_GSV_INFO",
                        {"tag": tag, "steps": ["2", "3"], "root": "/x",
                         "models": {"bert": True, "hubert": True, "s2g": True}})
    monkeypatch.setattr(remote_mod, "_gsv_local_tag", lambda s: tag)


def test_preprocess_full_cycle(worker_server, remote_on, monkeypatch, tmp_path):
    """上传→Mac 跑 2/3→下载解包：产物落到 exp 目录、无临时残留。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    root, settings = _gsv_env(tmp_path)
    _patch_gsv_gate(monkeypatch)
    res = remote_mod.try_preprocess(settings, "e1")
    assert res and res["ok"] is True and res["device"] == "remote:mps"
    assert res["n_wavs"] == 1 and res["steps"] == ["2", "3"]
    expd = root / "logs" / "e1"
    assert (expd / "4-cnhubert" / "001.npy").is_file()
    assert (expd / "5-wav32k" / "001.wav").read_bytes().startswith(b"W32-")
    tsv = (expd / "6-name2semantic.tsv").read_text(encoding="utf-8")
    assert "001.wav|tok" in tsv
    assert not (expd / ".vc_remote_unpack").exists()


def test_preprocess_tag_mismatch_refused(worker_server, remote_on,
                                         monkeypatch, tmp_path):
    """脚本指纹不一致 → 拒走远程（跨版本特征红线），None → 本地兜底。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    root, settings = _gsv_env(tmp_path)
    monkeypatch.setattr(worker_mac, "_GSV_INFO",
                        {"tag": "X" * 12 + ":" + "Y" * 12, "steps": ["2", "3"],
                         "root": "/x",
                         "models": {"bert": True, "hubert": True, "s2g": True}})
    monkeypatch.setattr(remote_mod, "_gsv_local_tag",
                        lambda s: "Z" * 12 + ":" + "Z" * 12)
    assert remote_mod.try_preprocess(settings, "e1") is None
    assert not (root / "logs" / "e1" / "4-cnhubert").exists()


def test_preprocess_switch_off(worker_server, remote_on, monkeypatch, tmp_path):
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    _, settings = _gsv_env(tmp_path)
    _patch_gsv_gate(monkeypatch)
    monkeypatch.setenv("VC_REMOTE_PREPROCESS", "0")
    assert remote_mod.try_preprocess(settings, "e1") is None


def test_preprocess_non_v2_refused(worker_server, remote_on, monkeypatch,
                                   tmp_path):
    """Mac 只部署 v2 预训练模型：v2Pro/ProPlus 一律本地。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    _, settings = _gsv_env(tmp_path)
    settings["version"] = "v2Pro"
    _patch_gsv_gate(monkeypatch)
    assert remote_mod.route_preprocess(settings) is None


def test_preprocess_worker_error_falls_back(worker_server, remote_on,
                                            monkeypatch, tmp_path):
    """runner 异常 → None；解包临时目录不残留（不留半成品）。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    root, settings = _gsv_env(tmp_path)
    _patch_gsv_gate(monkeypatch)

    def _boom(job_id, wavs, params):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_mac, "_RUNNERS",
                        {**worker_mac._RUNNERS, "preprocess": _boom})
    assert remote_mod.try_preprocess(settings, "e1") is None
    assert not (root / "logs" / "e1" / ".vc_remote_unpack").exists()
    assert not (root / "logs" / "e1" / "4-cnhubert").exists()


# ── OCR 分流道 ──


def _fake_ocr_runner(job_id, wavs, params):
    """假 OCR runner：按帧读 PNG 返回行文本（走真 HTTP + 真协议）。"""
    out = worker_mac._job_dir(job_id) / "out"
    out.mkdir(parents=True, exist_ok=True)
    by_sha = {p.stem: p for p in wavs}
    frames = []
    for fr in params.get("frames") or []:
        png = by_sha.get(str(fr.get("file") or ""))
        lines = ["帧内容" ] if png is not None else []
        frames.append({"file": fr.get("file"), "t": fr.get("t"),
                       "lines": lines, "png_size": png.stat().st_size if png else 0})
    (out / "ocr_result.json").write_text(
        json.dumps({"frames": frames}, ensure_ascii=False), encoding="utf-8")
    return {"files": ["ocr_result.json"], "n_frames": len(frames)}


def test_ocr_full_cycle(worker_server, remote_on, monkeypatch, tmp_path):
    """帧上传（sha 去重）→ ocr job → 产物回传：全链真协议。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setattr(worker_mac, "_RUNNERS",
                        {**worker_mac._RUNNERS, "ocr": _fake_ocr_runner})
    pngs = []
    for i in range(3):
        p = tmp_path / f"f{i}.png"
        p.write_bytes(b"PNG" + str(i).encode())
        pngs.append({"png": str(p), "t": 1.0 + i})
    res = remote_mod.try_ocr(pngs, tmp_path)
    assert res is not None and res["device"] == "remote:mac"
    assert len(res["frames"]) == 3
    assert all(f["lines"] == ["帧内容"] for f in res["frames"])


def test_ocr_switch_off(worker_server, remote_on, monkeypatch):
    """VC_REMOTE_OCR=0 → None（一键关闭）。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setenv("VC_REMOTE_OCR", "0")
    assert remote_mod.route_ocr(5) is None


def test_ocr_lane_missing_refused(worker_server, remote_on, monkeypatch):
    """worker 未升级（health 无 ocr 道）→ None 回落本地。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)
    monkeypatch.setattr(worker_mac, "LANE_MAX",
                        {k: v for k, v in worker_mac.LANE_MAX.items() if k != "ocr"})
    assert remote_mod.route_ocr(5) is None


def test_ocr_worker_error_falls_back(worker_server, remote_on, monkeypatch, tmp_path):
    """runner 异常 → None（调用方本地 RapidOCR 兜底）。"""
    monkeypatch.setattr(remote_mod, "_CLIENT", worker_server)

    def _boom(job_id, wavs, params):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_mac, "_RUNNERS",
                        {**worker_mac._RUNNERS, "ocr": _boom})
    p = tmp_path / "f.png"
    p.write_bytes(b"PNG")
    assert remote_mod.try_ocr([{"png": str(p), "t": 0.5}], tmp_path) is None
