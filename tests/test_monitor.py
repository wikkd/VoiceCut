"""副屏监视页离线测试：worker 端点（/monitor /stats/win /monitor/data）、
shell 采样解析器、Windows 推送聚合（monitor_push）与 RemoteClient.push_stats。

不依赖 Mac、不下载模型；真实 HTTP 栈只在 push_stats 往返用例里起临时端口。
"""
from __future__ import annotations

import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest

import worker_mac
from app import monitor_push
from app import remote as remote_mod
from app.remote import RemoteClient


@pytest.fixture()
def mclient(tmp_path, monkeypatch):
    """Flask test_client：数据目录换临时区，Windows 推送缓存清零。"""
    monkeypatch.setattr(worker_mac, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(worker_mac, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(worker_mac, "JOB_TTL", 60.0)
    monkeypatch.setattr(worker_mac, "_JOBS", {})
    monkeypatch.setattr(worker_mac, "_WIN_STATS", None)
    worker_mac.FILES_DIR.mkdir(parents=True, exist_ok=True)
    return worker_mac.app.test_client()


@pytest.fixture()
def live_worker(tmp_path, monkeypatch):
    """真 HTTP 临时端口（RemoteClient.push_stats 往返用例）。"""
    monkeypatch.setattr(worker_mac, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(worker_mac, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(worker_mac, "JOB_TTL", 60.0)
    monkeypatch.setattr(worker_mac, "_JOBS", {})
    worker_mac.FILES_DIR.mkdir(parents=True, exist_ok=True)
    from werkzeug.serving import make_server

    srv = make_server("127.0.0.1", 0, worker_mac.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


# ── worker 端点 ────────────────────────────────────────────

def test_stats_win_and_monitor_data(mclient):
    ts = time.time()
    r = mclient.post("/stats/win", json={"ts": ts, "host": "WIN-PC",
                                         "sysperf": {"cpu": 42.0},
                                         "tasks": [], "logs": ["L1"]})
    assert r.status_code == 200 and r.get_json()["ok"]
    d = mclient.get("/monitor/data").get_json()
    assert d["win"]["host"] == "WIN-PC"
    assert d["win"]["sysperf"]["cpu"] == 42.0
    assert 0 <= d["win"]["age"] < 10
    assert d["health"]["ok"] is True
    assert d["health"]["lanes"]["separate"]["max"] == 1
    assert "cpu" in d["mac"] and "loadavg" in d["mac"] and "uptime_s" in d["mac"]
    assert d["jobs"] == []
    assert isinstance(d["worker_log"], list)
    assert isinstance(d["events"], list)


def test_stats_win_bad_payload(mclient):
    assert mclient.post("/stats/win", data="notjson",
                        content_type="application/json").status_code == 400
    assert mclient.post("/stats/win", json={"no_ts": 1}).status_code == 400


def test_stats_win_stale_age(mclient):
    mclient.post("/stats/win", json={"ts": time.time() - 100, "host": "h"})
    d = mclient.get("/monitor/data").get_json()
    assert d["win"]["age"] > 90


def test_monitor_page_served(mclient):
    r = mclient.get("/monitor")
    assert r.status_code == 200
    assert "VoiceCut".encode("utf-8") in r.data


def test_event_ring_shown_in_monitor(mclient):
    worker_mac._event("测试事件 hello")
    d = mclient.get("/monitor/data").get_json()
    assert any("测试事件 hello" in e["msg"] for e in d["events"])


def test_job_lifecycle_emits_events(mclient, tmp_path):
    # 最小 fake runner：提交 → 跑完 → 事件里应出现提交与完成
    monkey_target = worker_mac._RUNNERS
    original = dict(monkey_target)

    def _fake(job_id, wavs, params):
        return {"files": []}

    monkey_target["separate"] = _fake
    try:
        import hashlib
        data = b"x" * 64
        sha = hashlib.sha256(data).hexdigest()
        p = worker_mac.FILES_DIR / sha[:2] / sha
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        job = mclient.post("/jobs", json={"kind": "separate", "params": {},
                                          "inputs": [sha]}).get_json()["job_id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            if mclient.get(f"/jobs/{job}").get_json()["state"] in ("done", "error"):
                break
            time.sleep(0.05)
        d = mclient.get("/monitor/data").get_json()
        msgs = [e["msg"] for e in d["events"]]
        assert any("提交" in m and "separate" in m for m in msgs)
        assert any("完成" in m and job in m for m in msgs)
        assert any(j["id"] == job for j in d["jobs"])
    finally:
        worker_mac._RUNNERS.clear()
        worker_mac._RUNNERS.update(original)


# ── shell 采样解析器（Mac 无 psutil 的兜底路径）─────────────

def test_parse_iostat_cpu_two_frames():
    txt = ("            disk0               disk1       cpu\n"
           " KB/t tps MB/s  KB/t tps MB/s  us sy id\n"
           " 4.23  12 0.05  5.33  2 0.01   8  3 89\n"
           " 4.23  12 0.05  5.33  2 0.01  12  6 82\n")
    assert worker_mac._parse_iostat_cpu(txt) == 18.0


def test_parse_iostat_cpu_single_frame_is_none():
    txt = " KB/t tps MB/s  us sy id\n 4.2 12 0.05 8 3 89\n"
    assert worker_mac._parse_iostat_cpu(txt) is None
    assert worker_mac._parse_iostat_cpu("") is None


def test_parse_vm_stat():
    txt = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
           "Pages free: 49356.\nPages active: 500000.\nPages inactive: 200000.\n"
           "Pages speculative: 12000.\nPages wired down: 300000.\n"
           "Pages occupied by compressor: 100000.\n")
    assert worker_mac._parse_vm_stat(txt) == 900000 * 16384
    assert worker_mac._parse_vm_stat("") is None


def test_self_stats_shape():
    d = worker_mac._self_stats()
    assert d["cpu_cores"] and d["platform"]
    assert d["source"] in ("psutil", "shell")


# ── Windows 推送（monitor_push）────────────────────────────

def test_tail_lines(tmp_path):
    f = tmp_path / "a.log"
    f.write_text("\n".join(f"line{i}" for i in range(50)), encoding="utf-8")
    tail = monitor_push._tail_lines(f, 10)
    assert len(tail) == 10 and tail[-1] == "line49"
    assert monitor_push._tail_lines(tmp_path / "nope.log", 5) == []


def test_pick_tasks_active_first_and_trim():
    ts = [{"id": str(i), "kind": "k", "status": "done", "created": float(i)}
          for i in range(20)]
    ts.append({"id": "r1", "kind": "k", "status": "running", "created": 999.0})
    ts.append({"id": "r2", "kind": "k", "status": "pending", "created": 998.0})
    out = monitor_push._pick_tasks(ts)
    assert out[0]["id"] == "r1" and out[1]["id"] == "r2"
    assert len(out) <= 15
    # 终态任务只保留最近 10 条
    done_ids = [t["id"] for t in out if t["status"] == "done"]
    assert done_ids == [str(i) for i in range(19, 9, -1)]
    # 字段裁剪：重量级 result 不外发
    assert all("result" not in t for t in out)


def test_trim_task_fields():
    t = monitor_push._trim_task({"id": "a", "kind": "train", "status": "running",
                                 "progress": 0.5, "message": "m", "error": None,
                                 "lane": "gpu", "created": 1.0, "finished": None,
                                 "result": {"huge": [1] * 1000}, "_private": 1})
    assert set(t) == {"id", "kind", "status", "progress", "message", "error",
                      "lane", "created", "finished"}


def test_gather_payload(tmp_path, monkeypatch):
    (tmp_path / "voicecut.log").write_text(
        "2026-09-27 INFO x\n" * 3, encoding="utf-8")
    monkeypatch.setattr(monitor_push, "_proxy_status",
                        lambda: {"alive": True, "recent_ok": 3, "log_age_s": 5})
    tasks = [{"id": "a", "kind": "train", "status": "running", "progress": 0.5,
              "message": "训练中", "error": None, "lane": "gpu",
              "created": 100.0, "finished": None, "result": {"big": 1}},
             {"id": "b", "kind": "separate", "status": "done", "progress": 1.0,
              "message": "ok", "error": None, "lane": "gpu",
              "created": 200.0, "finished": 210.0, "result": None}]
    ctx = SimpleNamespace(cfg=SimpleNamespace(workdir=tmp_path),
                          tasks=SimpleNamespace(all=lambda: tasks))
    p = monitor_push.gather_payload(ctx)
    assert "cpu" in p["sysperf"] and "remote" in p["sysperf"]
    assert [t["id"] for t in p["tasks"]] == ["b", "a"]   # created 倒序
    assert p["logs"][-1].strip().endswith("x")
    assert p["host"] and p["ts"] and p["uptime_s"] >= 0
    assert p["proxy"] == {"alive": True, "recent_ok": 3, "log_age_s": 5}


def test_proxy_status(monkeypatch, tmp_path):
    # 探测端口换成必关端口 → alive=False；日志按内容计数 + mtime 年龄
    monkeypatch.setenv("VC_SOCKS_BIND", "127.0.0.1")
    monkeypatch.setenv("VC_SOCKS_PORT", "1")
    log = tmp_path / "vc_socks5.log"
    log.write_text(
        "09-27 15:53:27 CONNECT weixin.qq.com:443 ok\n"
        "09-27 15:53:28 CONNECT x:443 ok\n"
        "09-27 15:53:29 CONNECT y:443 fail: boom\n", encoding="utf-8")
    monkeypatch.setenv("VC_SOCKS_LOG", str(log))
    st = monitor_push._proxy_status()
    assert st["alive"] is False
    assert st["recent_ok"] == 2
    assert isinstance(st["log_age_s"], int) and st["log_age_s"] >= 0
    # 日志缺失 → 计数 0、age None，仍不抛错
    monkeypatch.setenv("VC_SOCKS_LOG", str(tmp_path / "nope.log"))
    st = monitor_push._proxy_status()
    assert st == {"alive": False, "recent_ok": 0, "log_age_s": None}


def test_monitor_push_enabled_env(monkeypatch):
    monkeypatch.setenv("VC_MONITOR_PUSH", "0")
    assert monitor_push.enabled() is False
    monkeypatch.setenv("VC_MONITOR_PUSH", "1")
    assert monitor_push.enabled() is True


def test_start_guards(monkeypatch):
    # VC_MONITOR_PUSH=0 → 不启动
    monkeypatch.setenv("VC_MONITOR_PUSH", "0")
    monitor_push.start(object())
    assert monitor_push._started is False
    # conftest 已设 VC_REMOTE=0：无推送目标同样不启动
    monkeypatch.setenv("VC_MONITOR_PUSH", "1")
    monitor_push.start(object())
    assert monitor_push._started is False


# ── RemoteClient.push_stats / push_monitor_stats ───────────

def test_push_stats_live_roundtrip(live_worker):
    c = RemoteClient(live_worker, connect_timeout=2.0)
    assert c.push_stats({"ts": time.time(), "host": "W",
                         "sysperf": {"cpu": 1}}) is True
    with urllib.request.urlopen(live_worker + "/monitor/data", timeout=5) as r:
        d = __import__("json").loads(r.read().decode("utf-8"))
    assert d["win"]["host"] == "W"


def test_push_stats_down_is_false():
    c = RemoteClient("http://127.0.0.1:1", connect_timeout=1.0)
    assert c.push_stats({"ts": time.time()}) is False


def test_push_monitor_stats_disabled_by_env(monkeypatch):
    monkeypatch.setenv("VC_REMOTE", "0")
    assert remote_mod.push_monitor_stats({"ts": 1}) is False


def test_push_monitor_stats_delegates_to_client(monkeypatch):
    monkeypatch.setenv("VC_REMOTE", "1")
    captured: dict = {}

    class _Fake:
        def push_stats(self, payload):
            captured["payload"] = payload
            return True

    monkeypatch.setattr(remote_mod, "_CLIENT", _Fake())
    assert remote_mod.push_monitor_stats({"ts": 2}) is True
    assert captured["payload"] == {"ts": 2}
