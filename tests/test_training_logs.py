"""训练日志接口：尾部读取（大文件只读末尾固定字节）+ 路由契约。

背景：S2/S1 的日志能涨到几十 MB（tqdm/lightning 进度条占 95%），页面每 2.5s
轮询一次；原来整文件 read_text+splitlines 每次约 0.2s CPU。这里守住「只读尾部」
「半行必须丢掉」「行数上限」三条。
"""
from __future__ import annotations

import pytest

from app.config import AppConfig
from app.web import create_app
from app.web.training import LOG_TAIL_BYTES, log_tail


@pytest.fixture()
def client(tmp_path):
    app = create_app(AppConfig(workdir=tmp_path / "wd"), background=False)
    return app.test_client()


def _write_log(wd, name: str, text: str):
    d = wd / "training"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


def test_small_file_returned_whole(tmp_path):
    p = tmp_path / "small.log"
    p.write_text("第一行\n第二行\n第三行", encoding="utf-8")
    text, truncated = log_tail(p)
    assert text == "第一行\n第二行\n第三行"
    assert truncated is False


def test_byte_limit_keeps_tail_and_drops_partial_line(tmp_path):
    lines = [f"L{i:05d} " + "x" * 100 for i in range(200)]
    p = tmp_path / "big.log"
    p.write_text("\n".join(lines), encoding="utf-8")
    text, truncated = log_tail(p, max_lines=10_000, max_bytes=250)
    got = text.splitlines()
    assert truncated is True
    # seek 到任意字节后首行可能被切半：必须丢掉，不能留半截行
    assert all(ln.startswith("L") and len(ln) == 107 for ln in got)
    assert got[-1] == lines[-1]
    assert len(got) < len(lines)


def test_line_cap(tmp_path):
    p = tmp_path / "many.log"
    p.write_text("\n".join(f"line{i}" for i in range(50)), encoding="utf-8")
    text, truncated = log_tail(p, max_lines=10)
    assert text.splitlines() == [f"line{i}" for i in range(40, 50)]
    assert truncated is True


def test_multibyte_boundary_does_not_leak_garbage(tmp_path):
    """中文字符正好被 512KB 边界切开时，不能把 ReplacementChar 留在正文里。"""
    lines = ["鹿目圆" * 30 for _ in range(400)]
    p = tmp_path / "cjk.log"
    p.write_text("\n".join(lines), encoding="utf-8")
    text, _ = log_tail(p, max_lines=5)
    assert "\ufffd" not in text


def test_api_returns_tail_and_size(client, tmp_path):
    wd = tmp_path / "wd"
    _write_log(wd, "exp1.log", "开启训练\nEpoch 1/15\n完成")
    r = client.get("/api/training/roles/x/logs?exp=exp1")
    assert r.status_code == 200
    j = r.get_json()
    assert j["logs"].endswith("完成")
    assert j["truncated"] is False
    assert j["size"] > 0
    assert j["path"] and j["path"].endswith("exp1.log")


def test_api_truncates_huge_file(client, tmp_path):
    wd = tmp_path / "wd"
    line = "x" * 120
    _write_log(wd, "exp2.log", "\n".join([line] * ((LOG_TAIL_BYTES * 3) // 121)))
    r = client.get("/api/training/roles/x/logs?exp=exp2")
    j = r.get_json()
    assert j["truncated"] is True
    assert j["size"] > LOG_TAIL_BYTES * 2
    # 返回体只应是尾部一小段，而不是整个文件
    assert len(j["logs"]) <= LOG_TAIL_BYTES + 200
