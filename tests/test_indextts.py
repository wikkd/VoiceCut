"""IndexTTS-2.5 客户端模块测试（混合策略中文引擎）。"""
from __future__ import annotations

import json
import urllib.error
from io import StringIO
from pathlib import Path

import pytest

from app import gptsovits, indextts


@pytest.fixture(autouse=True)
def _clean_proc():
    """每个测试前后清空模块级单例，互不污染。"""
    indextts._proc = None
    indextts._sig = None
    yield
    indextts._proc = None
    indextts._sig = None


def test_settings_keys_persist(tmp_path: Path) -> None:
    """indextts 三键进 default_settings 与 save_settings 白名单。"""
    s = gptsovits.default_settings()
    assert s["indextts_port"] == 9881
    merged = gptsovits.save_settings(tmp_path, {"indextts_port": 9890})
    assert merged["indextts_port"] == 9890


def test_settings_ready_detects_default_repo() -> None:
    """本仓库已部署 index-tts/ → ready=True；假根 → False。"""
    assert indextts.settings_ready({}) is True
    assert indextts.settings_ready({"indextts_root": "Z:/no/such/dir"}) is False


def test_start_server_failure_reports_tail(monkeypatch) -> None:
    """服务启动即崩 → 报错带排空的日志尾（照 gptsovits.start_api 模式）。"""

    class _FakeProc:
        def __init__(self):
            self.stdout = StringIO(">> loading...\n>> model load FAILED: boom\n")
            self.pid = 12345

        def poll(self):
            return 1  # 立即退出

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 1

    monkeypatch.setattr(indextts.subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(indextts, "_kill_port_owner", lambda port: None)
    with pytest.raises(RuntimeError, match="IndexTTS 服务启动失败"):
        indextts.start_server({}, log_cb=lambda s: None)
    assert indextts._proc is None


def test_infer_posts_tts_body(monkeypatch) -> None:
    """infer 走 POST /tts，body 三字段正确、lang 大写化。"""
    captured = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        @property
        def status(self):
            return 200

        def read(self):
            return b"wavbytes"

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    monkeypatch.setattr(indextts.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(indextts, "start_server", lambda settings, log_cb=None: True)
    out = indextts.infer({}, text="你好", ref_wav="r.wav", lang="zh")
    assert out == b"wavbytes"
    assert captured["url"].endswith(":9881/tts")
    assert captured["body"] == {"text": "你好", "ref_wav": "r.wav", "lang": "ZH"}


def test_infer_http_error_raises(monkeypatch) -> None:
    """服务 500 → RuntimeError 带 detail。"""

    def fake_urlopen(req, timeout=0):
        from io import BytesIO

        raise urllib.error.HTTPError(req.full_url, 500, "oops", {},
                                     BytesIO('{"error": "模型炸了"}'.encode("utf-8")))

    monkeypatch.setattr(indextts.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(indextts, "start_server", lambda settings, log_cb=None: True)
    with pytest.raises(RuntimeError, match="模型炸了"):
        indextts.infer({}, text="你好", ref_wav="r.wav")


def test_stop_server_idempotent(monkeypatch) -> None:
    """未启动时 stop 也安全；有进程时 terminate+kill 兜底。"""
    indextts.stop_server()  # 无进程，不抛
    killed = {"term": 0, "kill": 0}

    class _Proc:
        pid = 1
        stdout = StringIO()

        def poll(self):
            return None

        def terminate(self):
            killed["term"] += 1

        def kill(self):
            killed["kill"] += 1

        def wait(self, timeout=None):
            raise TimeoutError()  # 逼 kill 分支

    indextts._proc = _Proc()
    indextts._sig = "x"
    indextts.stop_server()
    assert killed["term"] == 1 and killed["kill"] == 1
    assert indextts._proc is None and indextts._sig is None
