"""内置终端路由测试：exec/poll/kill 任务模型 + 真 vc.py 端到端。

fake 命令用 monkeypatch 替换 _build_argv（不依赖真实服务地址）；
端到端用 make_server 起一次性实例——exec 注入的 --base 来自请求 host，
vc.py 子进程打回同一实例，绝不碰用户运行中的 8765。
"""
from __future__ import annotations

import json
import sys
import threading
import time

import pytest
from werkzeug.serving import make_server

from app.config import AppConfig
from app.web import create_app
from app.web import terminal as term_mod


@pytest.fixture()
def client(tmp_path, monkeypatch):
    app = create_app(AppConfig(workdir=tmp_path / "wd"), background=False)
    yield app.test_client()


def _fake(monkeypatch, code: str):
    """把 exec 的子进程替换为指定 python -c 片段。"""
    monkeypatch.setattr(term_mod, "_build_argv", lambda cmd: [sys.executable, "-c", code])


def _poll(client, jid, offset=0):
    r = client.get(f"/api/terminal/poll/{jid}?offset={offset}")
    assert r.status_code == 200
    return r.get_json()


def _wait_done(client, jid, timeout=15.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = _poll(client, jid)
        if j["done"]:
            return j
        time.sleep(0.05)
    raise AssertionError("job 未在时限内结束")


def test_exec_poll_roundtrip(client, monkeypatch):
    _fake(monkeypatch, "print('你好 terminal'); print('second line')")
    r = client.post("/api/terminal/exec", json={"cmd": "status"})
    assert r.status_code == 200
    jid = r.get_json()["job_id"]
    j = _wait_done(client, jid)
    assert "你好 terminal" in j["output"] and "second line" in j["output"]
    assert j["returncode"] == 0 and j["done"] is True and j["offset"] > 0
    # offset 语义：从已读位置续读为空
    again = _poll(client, jid, offset=j["offset"])
    assert again["output"] == ""


def test_exec_rejects_empty_and_bad_quotes(client):
    r = client.post("/api/terminal/exec", json={"cmd": "   "})
    assert r.status_code == 400
    r = client.post("/api/terminal/exec", json={"cmd": "train '未闭合引号"})
    assert r.status_code == 400
    r = client.post("/api/terminal/exec", json={})
    assert r.status_code == 400


def test_exec_quotes_and_vc_prefix_stripped(client, monkeypatch):
    seen = {}
    real_build = term_mod._build_argv

    def spy(cmd):
        argv = real_build(cmd)
        seen["args"] = argv[2:]  # 去掉 python 与 vc.py 本体
        return [sys.executable, "-c", "pass"]

    monkeypatch.setattr(term_mod, "_build_argv", spy)
    client.post("/api/terminal/exec", json={"cmd": 'vc status --json "D:\\a b\\c.wav"'})
    assert seen["args"] == ["status", "--json", "D:\\a b\\c.wav"]


def test_poll_kill_unknown_404(client):
    assert client.get("/api/terminal/poll/nope").status_code == 404
    assert client.post("/api/terminal/kill/nope").status_code == 404


def test_kill_running_job(client, monkeypatch):
    _fake(monkeypatch, "import time; print('started', flush=True); time.sleep(30)")
    jid = client.post("/api/terminal/exec", json={"cmd": "wait x"}).get_json()["job_id"]
    deadline = time.time() + 10
    while time.time() < deadline and "started" not in _poll(client, jid)["output"]:
        time.sleep(0.05)
    r = client.post(f"/api/terminal/kill/{jid}")
    assert r.status_code == 200 and r.get_json()["killed"] is True
    j = _wait_done(client, jid)
    assert j["done"] and j["returncode"] is not None and j["returncode"] != 0


def test_real_vc_end_to_end(tmp_path):
    """exec 跑真 vc.py（--base 注入自请求 host）→ 输出可解析 JSON。

    子进程打回的是本测试起的一次性实例（随机端口），绝不碰 8765。
    """
    cfg = AppConfig(workdir=tmp_path / "wd")
    app = create_app(cfg, background=False)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = app.test_client()
        # 真实浏览器请求的 Host 恒带端口（--base 注入依赖它）；test_client 默认
        # Host 不带端口，这里显式给上，模拟真实访问形态。
        host = {"Host": f"127.0.0.1:{srv.server_port}"}
        r = client.post("/api/terminal/exec", json={"cmd": "status --json"}, headers=host)
        assert r.status_code == 200
        jid = r.get_json()["job_id"]
        deadline = time.time() + 60
        j = {}
        while time.time() < deadline:
            j = _poll(client, jid)
            if j["done"]:
                break
            time.sleep(0.1)
        assert j.get("done") and j.get("returncode") == 0, j
        payload = json.loads(j["output"])
        assert payload["health"]["ok"] is True
    finally:
        srv.shutdown()
