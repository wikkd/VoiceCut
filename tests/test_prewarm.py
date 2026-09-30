"""预热上传的离线测试：候选筛选 / 门控 / 缓存节流，不依赖真实 Mac。"""
from __future__ import annotations

import hashlib

import pytest

from app import prewarm


class _FakeClient:
    """记录 push 调用的假 worker 客户端；sha 按文件名派生。"""

    def __init__(self, lane=(0, 0, 1)):
        self.lane = {"busy": lane[0], "pending": lane[1], "max": lane[2]}
        self.pushed: list = []
        self.down = False

    def health(self, force=False):
        if self.down:
            return None
        return {"ok": True, "lanes": {"preprocess": dict(self.lane),
                                      "separate": {"busy": 0, "pending": 0, "max": 1}}}

    def has_file(self, sha):
        return False

    def push_file(self, path, progress=None):
        h = hashlib.sha256()
        h.update(path.name.encode())
        self.pushed.append(path)
        return h.hexdigest()


@pytest.fixture()
def fake_ctx(tmp_path, monkeypatch):
    """一个项目一个角色；exp 目录含 list.txt + 两个 wav。"""
    expd = tmp_path / "logs" / "exp1"
    expd.mkdir(parents=True)
    (expd / "list.txt").write_text(
        "wav1.wav|第一句|ja\nwav2.wav|第二句|ja\n", encoding="utf-8")
    (expd / "wav1.wav").write_bytes(b"a" * 10)
    (expd / "wav2.wav").write_bytes(b"b" * 10)

    class Cfg:
        workdir = tmp_path

    class Ctx:
        cfg = Cfg()

        def project_pool(self, pid):
            return [{"exp": "exp1"}]

    monkeypatch.setattr(prewarm, "_project_ids", lambda ctx: ["p1"])
    monkeypatch.setattr(
        "app.gptsovits.load_settings",
        lambda w: {"root": str(tmp_path), "exp_root": "logs", "version": "v2"})
    monkeypatch.setattr(prewarm, "_known", set())
    return Ctx(), expd


def _wire_remote(monkeypatch, client, route=True):
    import app.remote as remote_mod

    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "_client", lambda: client)
    monkeypatch.setattr(remote_mod, "route_preprocess",
                        lambda settings: client if route else None)


def test_candidates_lists_dataset_files(fake_ctx):
    ctx, expd = fake_ctx
    cands = [p.name for p in prewarm._candidates(ctx)]
    assert cands == ["list.txt", "wav1.wav", "wav2.wav"]


def test_cycle_pushes_missing_then_cached(fake_ctx, monkeypatch):
    ctx, _ = fake_ctx
    fake = _FakeClient()
    _wire_remote(monkeypatch, fake)
    assert prewarm._cycle(ctx) == 3
    assert [p.name for p in fake.pushed] == ["list.txt", "wav1.wav", "wav2.wav"]
    # 第二轮：全部命中 (path,size,mtime) 缓存，零推送
    assert prewarm._cycle(ctx) == 0
    assert len(fake.pushed) == 3


def test_cycle_skips_when_route_gate_closed(fake_ctx, monkeypatch):
    ctx, _ = fake_ctx
    fake = _FakeClient()
    _wire_remote(monkeypatch, fake, route=False)   # 指纹/版本/道忙任一不过
    assert prewarm._cycle(ctx) == 0
    assert fake.pushed == []


def test_cycle_stops_midway_when_route_closes(fake_ctx, monkeypatch):
    ctx, _ = fake_ctx
    fake = _FakeClient()
    state = {"n": 0}

    def route(settings):               # 推完第 1 个文件后门关闭（模拟起了任务）
        state["n"] += 1
        return fake if state["n"] <= 2 else None

    import app.remote as remote_mod
    monkeypatch.setattr(remote_mod, "enabled", lambda: True)
    monkeypatch.setattr(remote_mod, "_client", lambda: fake)
    monkeypatch.setattr(remote_mod, "route_preprocess", route)
    assert prewarm._cycle(ctx) == 1    # list.txt 推完即收手，不让路不及时
    assert len(fake.pushed) == 1


def test_start_guards(monkeypatch):
    monkeypatch.setenv("VC_PREWARM", "0")
    prewarm.start(object())
    assert prewarm._started is False
    # conftest 已设 VC_REMOTE=0：无推送目标同样不启动
    monkeypatch.setenv("VC_PREWARM", "1")
    prewarm.start(object())
    assert prewarm._started is False
