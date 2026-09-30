"""优雅报错 / 日志增强测试：JSON 错误、request_id 关联、错误自省、轮转、级别。

覆盖 app/log.py（轮转 + VC_LOG_LEVEL + RecentErrorsHandler）与
app/web/__init__.py 的 _install_error_reporting（500/HTTPException JSON 化、
访问日志分级、propagate 语义保持）。
"""
from __future__ import annotations

import logging

import pytest

from app import log as log_mod
from app.config import AppConfig
from app.web import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(AppConfig(workdir=tmp_path / "wd"), background=False)

    @app.route("/api/_boom", methods=["GET"])
    def _boom():
        raise RuntimeError("boom 引爆测试异常")

    yield app.test_client()


def test_parse_level():
    assert log_mod.parse_level("debug") == logging.DEBUG
    assert log_mod.parse_level(" WARNING ") == logging.WARNING
    assert log_mod.parse_level("ERROR") == logging.ERROR
    assert log_mod.parse_level("bogus", 30) == 30
    assert log_mod.parse_level(None, 20) == 20


def test_500_returns_clean_json_and_correlates(client):
    before = len(log_mod.recent_errors())
    r = client.get("/api/_boom")
    assert r.status_code == 500
    j = r.get_json()
    assert "boom 引爆测试异常" in j["error"]
    assert j["request_id"] and len(j["request_id"]) == 8
    errs = log_mod.recent_errors()
    assert len(errs) > before
    hit = [e for e in errs if e.get("request_id") == j["request_id"]
           and e["level"] == "ERROR"]
    assert hit, "500 必须带 request_id 进错误环形缓冲"
    assert "请求异常" in hit[-1]["message"]
    assert "RuntimeError" in hit[-1]["exc"] and "boom" in hit[-1]["exc"]
    # 同一 request_id 还应带出一条 WARNING 访问日志（非 2xx 恒 WARNING）
    assert any(e.get("request_id") == j["request_id"] and e["level"] == "WARNING"
               and "-> 500" in e["message"] for e in errs)


def test_api_404_is_json_page_404_stays_html(client):
    r = client.get("/api/no-such-route")
    assert r.status_code == 404 and r.is_json
    j = r.get_json()
    assert j["error"] and j["status"] == 404 and j["request_id"]
    r2 = client.get("/definitely-not-a-route")
    assert r2.status_code == 404 and not r2.is_json


def test_non2xx_request_lands_in_recent_errors(client):
    before = len(log_mod.recent_errors())
    client.get("/api/no-such-route")
    assert len(log_mod.recent_errors()) > before


def test_propagate_semantics_preserved(tmp_path):
    """TESTING=True 时未处理异常照旧上抛（不破坏既有测试/调试行为）。"""
    app = create_app(AppConfig(workdir=tmp_path / "wd2"), background=False)
    app.testing = True

    @app.route("/api/_boom2", methods=["GET"])
    def _boom2():
        raise RuntimeError("propagate-me")

    with pytest.raises(RuntimeError, match="propagate-me"):
        app.test_client().get("/api/_boom2")


def test_recent_buffer_capacity(tmp_path):
    lg = log_mod._build_logger("vc-ring-test", workdir=None, level=logging.DEBUG,
                               max_bytes=10 * 1024 * 1024, backups=1)
    try:
        for i in range(log_mod.RECENT_CAPACITY + 10):
            lg.warning("cap-check-%03d", i)
        errs = log_mod.recent_errors()
        cap = [e for e in errs if e["message"].startswith("cap-check-")]
        assert len(cap) == log_mod.RECENT_CAPACITY
        assert cap[-1]["message"].endswith(f"-{log_mod.RECENT_CAPACITY + 9:03d}")
        assert cap[0]["message"].endswith("-010")
    finally:
        for h in lg.handlers[:]:
            lg.removeHandler(h)
            h.close()


def test_rotation(tmp_path):
    lg = log_mod._build_logger("vc-rotate-test", workdir=tmp_path,
                               level=logging.INFO, max_bytes=400, backups=2)
    try:
        for i in range(15):
            lg.info("rotate-check-%03d %s", i, "x" * 60)
        assert (tmp_path / "voicecut.log").exists()
        assert (tmp_path / "voicecut.log.1").exists(), "超限后必须滚动出 .1"
        assert (tmp_path / "voicecut.log").stat().st_size < 1200, "主文件必须保持在小额"
    finally:
        for h in lg.handlers[:]:
            lg.removeHandler(h)
            h.close()


def test_env_overrides(tmp_path, monkeypatch):
    """VC_LOG_LEVEL / VC_LOG_MAX_BYTES 经纯函数解析，非法值安全回落。"""
    monkeypatch.setenv("VC_LOG_LEVEL", "error")
    monkeypatch.setenv("VC_LOG_MAX_BYTES", "2048")
    assert log_mod.env_level() == logging.ERROR
    assert log_mod.env_max_bytes() == 2048
    monkeypatch.setenv("VC_LOG_LEVEL", "bogus")
    monkeypatch.setenv("VC_LOG_MAX_BYTES", "not-a-number")
    assert log_mod.env_level() == logging.INFO
    assert log_mod.env_max_bytes() == log_mod.DEFAULT_MAX_BYTES
    monkeypatch.setenv("VC_LOG_MAX_BYTES", "5")
    assert log_mod.env_max_bytes() == 1024  # 下限钳制
