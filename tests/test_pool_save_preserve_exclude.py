"""训练素材筛选防覆盖测试：剪辑页的整池替换（POST /characters，来源是
前端内存快照）不得把训练页刚保存的 ``train_exclude`` 抹掉。

症状（回归）：训练页勾选素材后几秒内自动弹回——剪辑页任何一次池落盘
（改名 / 识别收尾 / beforeunload beacon）都用旧快照整池覆盖。与
a876bab「识别/反馈写回不得覆盖人工说话人指派」同一防覆盖哲学。
"""
from __future__ import annotations

import pytest

from app.config import AppConfig
from app.web import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(AppConfig(workdir=tmp_path / "wd"), background=False)
    yield app.test_client()


@pytest.fixture()
def pid(client):
    r = client.post("/api/projects", json={"name": "筛选防覆盖测试"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["id"]


def _pool(client, pid):
    r = client.get(f"/api/projects/{pid}/characters")
    assert r.status_code == 200
    return {c["id"]: c for c in r.get_json()["characters"]}


def test_stale_full_replace_preserves_train_exclude(client, pid):
    """旧快照（无 train_exclude 键）整池覆盖 → 已存筛选保留。"""
    # 训练页已保存的筛选
    r = client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1", "train_exclude": ["m-aaa", "m-bbb"]},
        {"id": "c2", "name": "说话人2"},
    ]})
    assert r.status_code == 200
    # 剪辑页旧快照（加载于筛选保存之前）：没有 train_exclude 键
    r = client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1"},
        {"id": "c2", "name": "说话人2"},
        {"id": "c3", "name": "新增角色"},
    ]})
    assert r.status_code == 200
    pool = _pool(client, pid)
    assert pool["c1"]["train_exclude"] == ["m-aaa", "m-bbb"]
    assert "train_exclude" not in pool["c2"]
    assert "train_exclude" not in pool["c3"]  # 新角色不带筛选


def test_items_endpoint_still_writes_exclude(client, pid):
    """训练页专用端点照常可改筛选（防覆盖不等于写死）。"""
    client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1"},
    ]})
    r = client.post("/api/training/roles/c1/items",
                    json={"project_id": pid, "excluded": ["m-x1"]})
    assert r.status_code == 200
    assert _pool(client, pid)["c1"]["train_exclude"] == ["m-x1"]
    # 再来一次旧快照覆盖，筛选仍在
    client.post(f"/api/projects/{pid}/characters",
                json={"characters": [{"id": "c1", "name": "说话人1"}]})
    assert _pool(client, pid)["c1"]["train_exclude"] == ["m-x1"]


def test_delta_merge_single_item(client, pid):
    """单素材增量：与已存清单合并，勾了再取消不残留。"""
    client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1", "train_exclude": ["m-a"]},
    ]})
    P = "/api/training/roles/c1/items"
    r = client.post(P, json={"project_id": pid, "item_id": "m-b", "excluded": True})
    assert r.get_json()["excluded"] == ["m-a", "m-b"]
    r = client.post(P, json={"project_id": pid, "item_id": "m-b", "excluded": True})
    assert r.get_json()["excluded"] == ["m-a", "m-b"]   # 幂等
    r = client.post(P, json={"project_id": pid, "item_id": "m-b", "excluded": False})
    assert r.get_json()["excluded"] == ["m-a"]
    r = client.post(P, json={"project_id": pid, "item_id": "m-a", "excluded": False})
    assert r.get_json()["excluded"] == []


def test_delta_concurrent_stale_view_does_not_clobber(client, pid):
    """回归（用户症状）：旧视图以为清单是空的，它勾选一个素材时不得把
    别处已保存的排除项整单抹掉。旧全量语义会得到 [m-b]；增量语义保留 [m-a, m-b]。"""
    client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1", "train_exclude": ["m-a"]},
    ]})
    r = client.post("/api/training/roles/c1/items",
                    json={"project_id": pid, "item_id": "m-b", "excluded": True})
    assert r.get_json()["excluded"] == ["m-a", "m-b"]


def test_delta_add_batch_preserves_existing(client, pid):
    """按评分预筛的批量 add：保留既有排除项。"""
    client.post(f"/api/projects/{pid}/characters", json={"characters": [
        {"id": "c1", "name": "说话人1", "train_exclude": ["m-a"]},
    ]})
    r = client.post("/api/training/roles/c1/items",
                    json={"project_id": pid, "add": ["m-b", "m-c"]})
    assert r.get_json()["excluded"] == ["m-a", "m-b", "m-c"]
