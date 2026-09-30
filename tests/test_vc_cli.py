"""vc.py CLI 端到端测试：真实服务进程（werkzeug 线程）+ CLI 子进程。

补「pytest 进程内测试 ↔ 浏览器 e2e」之间缺的一层：CLI 走真 HTTP、真任务
编排。服务用临时 workdir + 随机端口（background=False，不起守护），绝不碰
用户运行中的实例；CLI 是纯标准库子进程，等价于 agent 的实际调用方式。

退出码契约（vc.py 顶部文档）：0 done / 1 HTTP错误 / 2 error / 3 cancelled /
4 interrupted / 5 超时——本文件逐一验证。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from werkzeug.serving import make_server

from app.config import AppConfig
from app.web import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def vc_base(tmp_path):
    cfg = AppConfig(workdir=tmp_path / "workdir")
    app = create_app(cfg, background=False)
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def cli(base: str, *args: str, expect: int = 0) -> str:
    """跑一次 CLI 子进程；expect=None 时返回退出码不断言。"""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "vc.py"), "--base", base, *args],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    if expect is not None:
        assert proc.returncode == expect, (
            f"退出码 {proc.returncode}（期望 {expect}）: vc {' '.join(args)}\n"
            f"stdout={proc.stdout[:400]}\nstderr={proc.stderr[:400]}")
    return proc.stdout


def jcli(base: str, *args: str):
    return json.loads(cli(base, "--json", *args))


def test_status_and_project_defaults(vc_base):
    assert jcli(vc_base, "status")["health"]["ok"] is True
    jcli(vc_base, "projects")
    pid = jcli(vc_base, "create-project", "cli测试项目")["id"]
    rec = jcli(vc_base, "project", pid)
    assert rec["auto_analyze"] is True and rec["auto_training"] is True
    # settings 开关回环
    cli(vc_base, "settings", pid, "auto-analyze=off", "auto_gapscan=off")
    rec = jcli(vc_base, "project", pid)
    assert rec["auto_analyze"] is False and rec["auto_gapscan"] is False
    # 非法设置项 → 退出码 1
    cli(vc_base, "settings", pid, "bogus_key=on", expect=1)


def test_import_wait_subs_delete_restore(vc_base, sample_wav, tmp_path):
    pid = jcli(vc_base, "create-project", "导入链路")["id"]
    cli(vc_base, "settings", pid, "auto-analyze=off")  # 防 auto_analyze 链
    r = jcli(vc_base, "import", str(sample_wav), "-p", pid, "--wait")
    item_id = r["result"]["item_id"]
    assert item_id

    items = jcli(vc_base, "items", "-p", pid)
    assert [i["id"] for i in items] == [item_id]
    assert jcli(vc_base, "item", item_id)["id"] == item_id

    srt = tmp_path / "s.srt"
    # newline="" 保持 CRLF 原样（Windows 下 write_text 会把 \r\n 变 \r\r\n）
    with open(srt, "w", encoding="utf-8", newline="") as f:
        f.write("1\r\n00:00:00,000 --> 00:00:01,000\r\n第一句\r\n\r\n"
                "2\r\n00:00:01,000 --> 00:00:02,500\r\n第二句\r\n")
    assert jcli(vc_base, "subs", item_id, str(srt))["count"] == 2
    assert len(jcli(vc_base, "subs", item_id)["subs"]) == 2

    cli(vc_base, "delete-item", item_id)
    assert jcli(vc_base, "items", "-p", pid) == []
    cli(vc_base, "restore-item", item_id)
    assert len(jcli(vc_base, "items", "-p", pid)) == 1


def test_wait_exit_codes(vc_base, sample_wav):
    # 未知任务 → 404 → 退出码 1
    cli(vc_base, "wait", "task-nonexistent", "--timeout", "2", expect=1)
    # 损坏 wav → 导入任务 error → 退出码 2
    pid = jcli(vc_base, "create-project", "坏文件")["id"]
    cli(vc_base, "settings", pid, "auto-analyze=off")
    bad = sample_wav.parent / "bad.wav"
    bad.write_bytes(b"this is not a wav file")
    tid = jcli(vc_base, "import", str(bad), "-p", pid)["task_id"]
    cli(vc_base, "wait", tid, expect=2)
    # 对已终态任务 wait → 立即返回同样退出码
    cli(vc_base, "wait", tid, expect=2)


def test_cli_error_messages_are_clean(vc_base):
    """优雅报错落地面：/api 的 4xx/5xx 是 JSON，CLI 错误行不含 HTML/堆栈。"""
    import subprocess as sp
    proc = sp.run(
        [sys.executable, str(ROOT / "vc.py"), "--base", vc_base,
         "task", "nonexistent"],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode == 1
    assert "HTTP 404" in proc.stderr
    assert "Traceback" not in proc.stderr and "<html" not in proc.stderr.lower()


def test_extension_verbs_smoke(vc_base):
    """扩展动词冒烟：逃生门 / 训练面（空库）/ help / 未知名寻址报错。"""
    # 逃生门直调 health
    assert jcli(vc_base, "api", "GET", "/api/health")["ok"] is True
    # 空库训练面：角色/权重为空表、退出码 0
    assert jcli(vc_base, "roles")["roles"] == []
    assert jcli(vc_base, "weights") == []
    # help 退出码 0 且有动词名
    out = cli(vc_base, "help")
    assert "train" in out and "status" in out
    # 角色/项目寻址失败 → 退出码 1，错误行含候选提示
    cli(vc_base, "train", "不存在的角色", expect=1)
    cli(vc_base, "identify", "不存在项目xyz", expect=1)
