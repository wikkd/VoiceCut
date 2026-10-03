"""gptsovits \u9a71\u52a8\u5c42\u5355\u5143\u6d4b\u8bd5\uff08\u7eaf\u51fd\u6570/\u914d\u7f6e\u66ff\u6362/\u8def\u5f84/\u63a5\u53e3\uff0c\u4e0d\u771f\u8dd1\u8bad\u7ec3\uff09\u3002"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import gptsovits
from app.dataset import DatasetSegment


def _fake_root(tmp_path: Path) -> Path:
    root = tmp_path / "gpt"
    for d in [
        "GPT_SoVITS/prepare_datasets",
        "GPT_SoVITS/configs",
        "GPT_SoVITS/pretrained_models/chinese-roberta-wwm-ext-large",
        "GPT_SoVITS/pretrained_models/chinese-hubert-base",
        "GPT_SoVITS/pretrained_models/sv",
        "GPT_SoVITS/pretrained_models/gsv-v2final-pretrained",
        "TEMP", "logs", "GPT_weights_v2", "SoVITS_weights_v2",
    ]:
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def _settings(root: Path) -> dict:
    return {"root": str(root), "python": "py", "exp_root": "logs",
            "api_port": 9880, "version": "v2"}


def test_sanitize_and_lang_map() -> None:
    assert gptsovits.sanitize("A/B*C?") == "A_B_C"
    assert gptsovits.sanitize("  ") == "speaker"
    assert gptsovits.lang_map("JP") == "ja"
    assert gptsovits.lang_map("ZH") == "zh"
    assert gptsovits.lang_map("EN") == "en"
    assert gptsovits.lang_map("ja") == "ja"
    assert gptsovits.lang_map("") == "ja"


def test_settings_roundtrip(tmp_path: Path) -> None:
    s = gptsovits.load_settings(tmp_path)
    assert s["exp_root"] == "logs" and s["api_port"] == 9880
    s2 = gptsovits.save_settings(tmp_path, {"api_port": 9999, "language": "zh"})
    assert s2["api_port"] == 9999 and s2["language"] == "zh"
    s3 = gptsovits.load_settings(tmp_path)
    assert s3["api_port"] == 9999 and s3["language"] == "zh"


def test_unique_exp(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    settings = _settings(root)
    assert gptsovits.unique_exp(settings, "\u89d2\u8272 A") == "\u89d2\u8272_A"
    gptsovits.exp_dir(settings, "\u89d2\u8272_A").mkdir(parents=True, exist_ok=True)
    assert gptsovits.unique_exp(settings, "\u89d2\u8272 A") == "\u89d2\u8272_A_2"


def test_preprocess_steps_env(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    settings = _settings(root)
    steps = gptsovits.preprocess_steps(settings, "exp1", version="v2")
    assert [s["name"] for s in steps] == [
        "1-\u6587\u672c/\u683c\u5f0f\u5316", "2-\u8bed\u4e49SSL\u7279\u5f81", "3-\u8bed\u4e49Token"]
    e0 = steps[0]["env"]
    assert e0["exp_name"] == "exp1" and e0["i_part"] == "0" and e0["all_parts"] == "1"
    assert e0["opt_dir"] == str(root / "logs" / "exp1")
    assert e0["bert_pretrained_dir"] == str(root / "GPT_SoVITS/pretrained_models/chinese-roberta-wwm-ext-large")
    e2 = steps[2]["env"]
    assert e2["s2config_path"] == str(root / "GPT_SoVITS" / "configs" / "s2.json")


def test_proc_env_pins_current_root_first(tmp_path: Path, monkeypatch) -> None:
    """子进程 PYTHONPATH 必须把当前 GSV 根放最前。

    回归：2026-10-01 venv 里残留 users.pth 指向 D 盘旧检出，tools/text 被
    抢先解析，i18n 的 relpath 跨盘符 ValueError → 预处理步骤 1 全挂。
    PYTHONPATH 优先于 site/.pth，放当前根即免疫；已有 PYTHONPATH 追加在后。
    """
    root = tmp_path / "gsv"
    root.mkdir()
    monkeypatch.setenv("PYTHONPATH", r"D:\stale\other")
    env = gptsovits._proc_env(root, {"inp_text": "x"})
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == str(root)
    assert parts[1] == str(root / "GPT_SoVITS")
    assert r"D:\stale\other" in parts           # 原值保留在后面，不清除
    assert env["inp_text"] == "x"               # step env 照常合入
    env2 = gptsovits._proc_env(root)            # 训练路径：无 step env
    assert env2["PYTHONPATH"].startswith(str(root))


def test_write_training_configs(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    # 出厂配置是唯一模板来源；TEMP 里的旧产物必须被重新生成覆盖
    (root / "GPT_SoVITS/configs/s1longer-v2.yaml").write_text(
        "train:\n  epochs: 20\n  batch_size: 8\n  precision: 16-mixed\n", encoding="utf-8")
    (root / "GPT_SoVITS/configs/s2.json").write_text(json.dumps({
        "train": {"epochs": 100, "batch_size": 32},
        "data": {}, "model": {},
    }), encoding="utf-8")
    # S1 预训练 ckpt 按本机实际布局放在 gsv-v2final-pretrained/ 子目录
    ckpt_dir = root / "GPT_SoVITS/pretrained_models/gsv-v2final-pretrained"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt").write_bytes(b"x")
    for f in ("s2G2333k.pth", "s2D2333k.pth"):
        (ckpt_dir / f).write_bytes(b"x")
    (root / "TEMP" / "tmp_s1.yaml").write_text("train:\n  epochs: 999\n", encoding="utf-8")
    (root / "TEMP" / "tmp_s2.json").write_text(json.dumps({"train": {"epochs": 999}}),
                                               encoding="utf-8")
    settings = _settings(root)
    (root / "logs" / "exp1").mkdir(parents=True, exist_ok=True)
    gptsovits.write_training_configs(settings, "exp1", epochs_s1=5, epochs_s2=3)
    s1 = (root / "TEMP" / "tmp_s1.yaml").read_text(encoding="utf-8")
    assert "epochs: 5" in s1 and "exp_name: exp1" in s1
    assert "lr: 0.0005" in s1                    # 微调压 LR（出厂 0.01 会打碎节奏先验）
    assert "999" not in s1                                  # 旧产物不作模板
    assert str(ckpt_dir / "s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt"
               ).replace("\\", "/") in s1                   # 指向真实存在的 ckpt
    assert str(root / "logs" / "exp1" / "list.txt").replace("\\", "/") in s1
    assert str(root / "GPT_weights_v2").replace("\\", "/") in s1
    s2 = json.loads((root / "TEMP" / "tmp_s2.json").read_text(encoding="utf-8"))
    assert s2["name"] == "exp1" and s2["train"]["epochs"] == 3
    assert s2["train"]["gpu_numbers"] == "0"                # s2_train.py 无条件读
    assert s2["train"]["batch_size"] == 16                  # 出厂 32 在 16GB 卡零余量
    assert "pretrained_s2G" in s2["train"]
    assert str(root / "SoVITS_weights_v2").replace("\\", "/") in s2["train"]["save_weight_dir"]

    # 断点目录必须预建：不建的话 s2_train 首次存盘 shutil.move 报 WinError 3
    assert (root / "logs" / "exp1" / "logs_s2_v2").is_dir()

    # 包装脚本按当前根重生成——磁盘上的残留（如 D 盘旧检出的搬迁拷贝）
    # 会让训练 chdir/读配置全指向错误位置（2026-10-01 实测 FileNotFoundError）
    s2w = (root / "s2_train_single.py").read_text(encoding="utf-8")
    s1w = (root / "s1_train_single.py").read_text(encoding="utf-8")
    assert str(root / "TEMP" / "tmp_s2.json") in s2w
    assert str(root / "GPT_SoVITS") in s2w and "FakeDDP" in s2w
    assert str(root / "TEMP" / "tmp_s1.yaml") in s1w
    assert "import argparse" in s1w            # __main__ 里要用（NameError 回归）
    assert "D:/projects" not in s2w and "D:/projects" not in s1w
    assert (root / "logs" / "exp1" / "logs_s1_v2").is_dir()


def test_write_training_configs_batch_override(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    (root / "GPT_SoVITS/configs/s1longer-v2.yaml").write_text(
        "train:\n  epochs: 20\n", encoding="utf-8")
    (root / "GPT_SoVITS/configs/s2.json").write_text(
        json.dumps({"train": {"epochs": 100, "batch_size": 32}}), encoding="utf-8")
    ckpt_dir = root / "GPT_SoVITS/pretrained_models/gsv-v2final-pretrained"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt").write_bytes(b"x")
    for f in ("s2G2333k.pth", "s2D2333k.pth"):
        (ckpt_dir / f).write_bytes(b"x")
    settings = _settings(root)
    (root / "logs" / "exp1").mkdir(parents=True, exist_ok=True)
    gptsovits.write_training_configs(settings, "exp1", batch_s2=24)
    s2 = json.loads((root / "TEMP" / "tmp_s2.json").read_text(encoding="utf-8"))
    assert s2["train"]["batch_size"] == 24


def test_write_training_configs_s1_ckpt_missing(tmp_path: Path) -> None:
    """S1 ckpt 不在任何候选位置 → 配置阶段就报错（S2 开跑前），且错误里列出候选。"""
    root = _fake_root(tmp_path)
    (root / "GPT_SoVITS/configs/s1longer-v2.yaml").write_text(
        "train:\n  epochs: 20\n", encoding="utf-8")
    (root / "GPT_SoVITS/configs/s2.json").write_text("{}", encoding="utf-8")
    settings = _settings(root)
    (root / "logs" / "exp1").mkdir(parents=True, exist_ok=True)
    with pytest.raises(RuntimeError, match="S1\(GPT\) 预训练"):
        gptsovits.write_training_configs(settings, "exp1")


def test_discover_weights(tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    settings = _settings(root)
    (root / "GPT_weights_v2" / "madoka-e5.ckpt").write_bytes(b"x")
    (root / "GPT_weights_v2" / "madoka-e10.ckpt").write_bytes(b"x")
    (root / "SoVITS_weights_v2" / "madoka_e8_s0_infer.pth").write_bytes(b"x")
    (root / "SoVITS_weights_v2" / "madoka_e12_s440.pth").write_bytes(b"x")
    w = gptsovits.discover_weights(settings, "madoka")
    assert "madoka-e10.ckpt" in (w["gpt"] or "")
    # v2 导出命名 {exp}_e{epoch}_s{steps}.pth（无 _infer 后缀）也要命中，
    # 且按 epoch 取最新
    assert "madoka_e12_s440.pth" in (w["sovits"] or "")


def test_discover_weights_prefers_fresh_run_over_higher_epoch(tmp_path: Path) -> None:
    """重训轮数变小：旧轮的 e40 留在目录里，刚训完的 e15 必须胜出。

    只按 epoch 号挑会把上一轮的旧 e40 注册成本轮产物（实测事故：本轮 15 轮
    训完，评估与试听吃的还是旧 40 轮权重）。mtime 新的才是「最近一次训练」。
    """
    root = _fake_root(tmp_path)
    settings = _settings(root)
    old = root / "GPT_weights_v2" / "madoka-e40.ckpt"
    new = root / "GPT_weights_v2" / "madoka-e15.ckpt"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    past = time.time() - 3600
    os.utime(old, (past, past))
    w = gptsovits.discover_weights(settings, "madoka")
    assert "madoka-e15.ckpt" in (w["gpt"] or "")

    old_s = root / "SoVITS_weights_v2" / "madoka_e40_s5600.pth"
    new_s = root / "SoVITS_weights_v2" / "madoka_e15_s3495.pth"
    old_s.write_bytes(b"x")
    new_s.write_bytes(b"x")
    os.utime(old_s, (past, past))
    w = gptsovits.discover_weights(settings, "madoka")
    assert "madoka_e15_s3495.pth" in (w["sovits"] or "")


def test_build_dataset_val_holdout(sample_wav: Path, tmp_path: Path) -> None:
    root = _fake_root(tmp_path)
    settings = _settings(root)
    segs = [DatasetSegment(start=0.1 + i * 0.05, end=1.2 + i * 0.05,
                           text=f"text{i}", item_id="i1", language="ja",
                           speaker="role1") for i in range(4)]
    out = gptsovits.build_dataset(settings, "exp1", segs, {"i1": str(sample_wav)},
                                  speaker="role1", language="ja", val_ratio=0.25)
    list_file = root / "logs" / "exp1" / "list.txt"
    assert list_file.exists()
    train_lines = [ln for ln in list_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    val_file = root / "logs" / "exp1" / "val_list.txt"
    assert val_file.exists()
    val_lines = [ln for ln in val_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(train_lines) + len(val_lines) == out["count"] == 4
    assert out["val_holdout"] == len(val_lines) == 1
    for ln in train_lines + val_lines:
        assert ln.split("|")[2] == "ja"


def test_build_dataset_min_score_passthrough(sample_wav: Path, tmp_path: Path) -> None:
    """min_score 必须透传到 export_dataset——训练管线按它过滤低分段。

    回归：2026-10-01 重建版漏了该参数，A/B 实验提交后
    ``build_dataset() got an unexpected keyword argument 'min_score'``。
    """
    root = _fake_root(tmp_path)
    settings = _settings(root)
    segs = [DatasetSegment(start=0.1 + i * 0.05, end=1.2 + i * 0.05,
                           text=f"text{i}", item_id="i1", language="ja",
                           speaker="role1", score=50.0) for i in range(4)]
    out = gptsovits.build_dataset(settings, "exp1", segs, {"i1": str(sample_wav)},
                                  speaker="role1", language="ja", min_score=85.0)
    assert out["count"] == 0  # 全部低于 85 → 全被过滤
    out2 = gptsovits.build_dataset(settings, "exp2", segs, {"i1": str(sample_wav)},
                                   speaker="role1", language="ja", min_score=0.0)
    assert out2["count"] == 4


def test_training_api_endpoints(tmp_path: Path) -> None:
    from app.config import AppConfig
    from app.server import create_app

    cfg = AppConfig(workdir=tmp_path)
    app = create_app(cfg)
    c = app.test_client()
    r = c.get("/api/training/config")
    assert r.status_code == 200
    r = c.get("/api/training/status")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True and j["roles"] == []
    r = c.post("/api/training/config", json={"settings": {"api_port": 9999}})
    assert r.status_code == 200
    assert r.get_json()["settings"]["api_port"] == 9999
    r = c.get("/api/training/weights")
    assert r.status_code == 200 and r.get_json() == []


def test_training_status_follows_project_id(tmp_path: Path) -> None:
    """角色池跟 project_id 走：训练页必须显示所传项目的角色（此前前端漏传，
    后端回落默认项目 → 训练页角色目录与剪辑页角色池对不上）。"""
    from app import project as pr
    from app.config import AppConfig
    from app.db import ensure_default_project, get_conn, insert_project
    from app.server import create_app

    cfg = AppConfig(workdir=tmp_path)
    conn = get_conn(cfg.workdir)
    default_pid = ensure_default_project(conn)   # created=now → 默认项目 = 最早创建
    pid2 = "p-pooltest001"
    import time as _time
    # created 必须晚于默认项目，否则 ensure_default_project 会把 pid2 当默认
    insert_project(conn, pid2, "第二项目", _time.time() + 100, _time.time() + 100, {})
    pr.save_pool(cfg.workdir, pid2,
                 [{"id": "r-2", "name": "乙", "color": "#123456"}])

    app = create_app(cfg)
    c = app.test_client()
    j2 = c.get(f"/api/training/status?project_id={pid2}").get_json()
    assert j2["project_id"] == pid2
    assert [r["id"] for r in j2["roles"]] == ["r-2"]
    assert j2["roles"][0]["name"] == "乙"
    # 不带参数 → 默认项目（前端现在会显式传当前项目，此为兜底语义）
    jd = c.get("/api/training/status").get_json()
    assert jd["project_id"] == default_pid and jd["roles"] == []


def test_training_role_items_filter_roundtrip(tmp_path: Path) -> None:
    """训练素材筛选端点：保存排除清单 → 状态返回 → 池文件持久化（重跑可读）。"""
    import time as _time

    from app import project as pr
    from app.config import AppConfig
    from app.db import ensure_default_project, get_conn, insert_project
    from app.server import create_app

    cfg = AppConfig(workdir=tmp_path)
    conn = get_conn(cfg.workdir)
    ensure_default_project(conn)
    pid2 = "p-pooltest002"
    insert_project(conn, pid2, "筛选项目", _time.time() + 100, _time.time() + 100, {})
    pr.save_pool(cfg.workdir, pid2,
                 [{"id": "r-9", "name": "丙", "color": "#345678"}])

    app = create_app(cfg)
    c = app.test_client()
    r = c.post("/api/training/roles/r-nope/items",
               json={"project_id": pid2, "excluded": ["m-1"]})
    assert r.status_code == 404    # 角色不存在

    r = c.post("/api/training/roles/r-9/items",
               json={"project_id": pid2, "excluded": ["m-a", "m-b"]})
    assert r.status_code == 200 and r.get_json()["excluded"] == ["m-a", "m-b"]
    j = c.get(f"/api/training/status?project_id={pid2}").get_json()
    assert j["roles"][0]["excluded"] == ["m-a", "m-b"]
    pool = pr.load_pool(cfg.workdir, pid2)
    assert pool["characters"][0]["train_exclude"] == ["m-a", "m-b"]

    c.post("/api/training/roles/r-9/items",
           json={"project_id": pid2, "excluded": []})
    pool = pr.load_pool(cfg.workdir, pid2)
    assert pool["characters"][0]["train_exclude"] == []


# ── GPT-SoVITS WebUI 快捷启动 ─────────────────────────────


def test_webui_port_default_and_override(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path / "gpt")
    assert gptsovits.webui_port(s) == gptsovits.WEBUI_PORT
    s["webui_port"] = 9999
    assert gptsovits.webui_port(s) == 9999
    # 无句柄 + 端口无响应 → 未运行
    monkeypatch.setattr(gptsovits, "_webui_proc", None)
    assert gptsovits.webui_running(s) is False


def test_start_webui_already_running(tmp_path: Path, monkeypatch) -> None:
    """已在运行时 start_webui 直接返回地址，不得再起进程。"""
    monkeypatch.setattr(gptsovits, "webui_running", lambda st: True)
    r = gptsovits.start_webui(_settings(_fake_root(tmp_path)))
    assert r == {"url": "http://127.0.0.1:9874/", "already": True, "ready": True}


def test_stop_webui_without_handle(monkeypatch) -> None:
    monkeypatch.setattr(gptsovits, "_webui_proc", None)
    assert gptsovits.stop_webui() is False


def test_training_status_exposes_webui(tmp_path: Path) -> None:
    from app.config import AppConfig
    from app.server import create_app

    app = create_app(AppConfig(workdir=tmp_path))
    j = app.test_client().get("/api/training/status").get_json()
    assert set(j["webui"]) == {"running", "port", "url"}
    assert j["webui"]["port"] == gptsovits.WEBUI_PORT


# ── 预处理步骤子集 / is_half 覆盖（Mac 分流用） ────────────


def test_run_preprocess_steps_subset(tmp_path: Path, monkeypatch) -> None:
    """steps 子集只跑选中步骤（按步骤名首字符过滤）；is_half 覆盖进脚本环境。"""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gptsovits, "run_step",
        lambda s, st, **kw: calls.append((st["name"][:1], st["env"]["is_half"])))
    root = _fake_root(tmp_path)
    (root / "logs" / "e1").mkdir(parents=True)   # merge 落盘目录
    settings = _settings(root)

    gptsovits.run_preprocess(settings, "e1", steps=("1",))
    assert [c[0] for c in calls] == ["1"]
    assert calls[0][1] == "True"                 # 缺省仍是 CUDA 半精度

    calls.clear()
    gptsovits.run_preprocess(settings, "e1", steps=("2", "3"), is_half="False")
    assert [c[0] for c in calls] == ["2", "3"]   # Mac 分流：跳过步骤 1
    assert all(c[1] == "False" for c in calls)   # MPS 无半精度 → fp32

    calls.clear()
    gptsovits.run_preprocess(settings, "e1")
    assert [c[0] for c in calls] == ["1", "2", "3"]   # 缺省全三步


def test_export_and_preprocess_fingerprints(tmp_path: Path) -> None:
    """导出/预处理指纹：命中→跳过语义；文本/源/list/版本任一变化→失效。"""
    root = _fake_root(tmp_path)
    settings = _settings(root)
    expd = root / "logs" / "exp1"
    expd.mkdir(parents=True, exist_ok=True)
    (expd / "001.wav").write_bytes(b"w1")
    (expd / "list.txt").write_text(f"{expd}/001.wav|spk|ja|你好\n", encoding="utf-8")
    segs = [DatasetSegment(start=0.0, end=1.0, text="你好",
                           item_id="m1", language="ja")]
    sources = {"m1": str(tmp_path / "src.wav")}   # 不存在的源 → 指纹仍确定
    kw = dict(speaker="spk", language="ja")
    sig = gptsovits.export_signature(settings, "exp1", segs, sources, **kw)
    assert sig == gptsovits.export_signature(settings, "exp1", segs, sources, **kw)

    # 导出：无 marker → 未命中；mark → 命中；list 引用的 wav 缺失 → 失效
    assert not gptsovits.export_up_to_date(settings, "exp1", sig)
    gptsovits.mark_export_done(settings, "exp1", sig, 1)
    assert gptsovits.export_up_to_date(settings, "exp1", sig)
    (expd / "001.wav").unlink()
    assert not gptsovits.export_up_to_date(settings, "exp1", sig)

    # 片段文本变化 → 导出指纹变化
    segs2 = [DatasetSegment(start=0.0, end=1.0, text="变了",
                            item_id="m1", language="ja")]
    assert gptsovits.export_signature(settings, "exp1", segs2, sources, **kw) != sig

    # 预处理：产物齐全 + list 未变 → 命中；list/版本变化 → 失效
    (expd / "001.wav").write_bytes(b"w1")
    for p in ("2-name2text.txt", "6-name2semantic.tsv"):
        (expd / p).write_text("", encoding="utf-8")
    for d in ("4-cnhubert", "5-wav32k"):
        (expd / d).mkdir(exist_ok=True)
    assert not gptsovits.preprocess_up_to_date(settings, "exp1")
    gptsovits.mark_preprocess_done(settings, "exp1")
    assert gptsovits.preprocess_up_to_date(settings, "exp1")
    (expd / "list.txt").write_text(f"{expd}/001.wav|spk|ja|改了\n", encoding="utf-8")
    assert not gptsovits.preprocess_up_to_date(settings, "exp1")
    gptsovits.mark_preprocess_done(settings, "exp1")
    assert not gptsovits.preprocess_up_to_date(
        {**settings, "version": "v2Pro"}, "exp1")


# ── 取消杀进程树 / 显存预检 ──────────────────────────────

@pytest.mark.skipif(os.name != "nt", reason="taskkill /T 是 Windows 语义")
def test_kill_tree_kills_grandchild(tmp_path: Path) -> None:
    """取消训练必须连 mp.spawn 的孙进程一起杀：parent(python) → child(python)。"""
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "print(c.pid, flush=True)\n"
        "time.sleep(120)\n",
        encoding="utf-8")
    parent = subprocess.Popen(
        [sys.executable, str(parent_script)],
        stdout=subprocess.PIPE, text=True)
    try:
        child_pid = int(parent.stdout.readline().strip())
        gptsovits._kill_tree(parent)
        parent.wait(timeout=15)
        # 孙进程也应随之死亡（Windows 上 proc.kill() 做不到这一点）
        deadline = time.time() + 10
        while time.time() < deadline:
            probe = subprocess.run(
                ["tasklist", "/FI", f"PID eq {child_pid}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if str(child_pid) not in (probe.stdout or ""):
                break
            time.sleep(0.5)
        probe = subprocess.run(
            ["tasklist", "/FI", f"PID eq {child_pid}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert str(child_pid) not in (probe.stdout or ""), f"孙进程 {child_pid} 仍存活"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)


def test_vram_preflight_blocks_when_low(monkeypatch) -> None:
    monkeypatch.setattr(gptsovits, "_vram_free_mib", lambda: 4096)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="显存预检"):
        gptsovits._check_vram_for_training("SoVITS(S2)")


def test_vram_preflight_retries_then_passes(monkeypatch) -> None:
    """前两次低于阈值（驱动未回收/瞬时占用），第三次恢复 → 放行。"""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = {"n": 0}

    def fake_free() -> int:
        calls["n"] += 1
        return 4096 if calls["n"] < 3 else 20000

    monkeypatch.setattr(gptsovits, "_vram_free_mib", fake_free)
    gptsovits._check_vram_for_training("SoVITS(S2)")
    assert calls["n"] == 3


def test_vram_preflight_skips_when_unknown(monkeypatch) -> None:
    monkeypatch.setattr(gptsovits, "_vram_free_mib", lambda: None)
    gptsovits._check_vram_for_training("GPT(S1)")  # 不抛即过


def test_v2proplus_pretrained_mapping(tmp_path: Path) -> None:
    """v2ProPlus：S1 用 s1v3.ckpt，S2 用 v2Pro/ 子目录模型，权重目录切换。"""
    root = _fake_root(tmp_path)
    (root / "GPT_SoVITS/configs/s1longer-v2.yaml").write_text(
        "train:\n  epochs: 20\n", encoding="utf-8")
    (root / "GPT_SoVITS/configs/s2.json").write_text(
        json.dumps({"train": {"epochs": 100, "batch_size": 32}}), encoding="utf-8")
    base = root / "GPT_SoVITS/pretrained_models"
    (base / "s1v3.ckpt").write_bytes(b"x")
    pro = base / "v2Pro"
    pro.mkdir(parents=True, exist_ok=True)
    for f in ("s2Gv2ProPlus.pth", "s2Dv2ProPlus.pth"):
        (pro / f).write_bytes(b"x")
    settings = _settings(root)
    settings["version"] = "v2ProPlus"
    (root / "logs" / "exp1").mkdir(parents=True, exist_ok=True)
    s1p, s2p = gptsovits.write_training_configs(settings, "exp1", epochs_s2=3)
    s1 = Path(s1p).read_text(encoding="utf-8")
    s2 = json.loads(Path(s2p).read_text(encoding="utf-8"))
    assert "s1v3.ckpt" in s1
    assert "v2Pro/s2Gv2ProPlus.pth" in s2["train"]["pretrained_s2G"].replace("\\", "/")
    assert "v2Pro/s2Dv2ProPlus.pth" in s2["train"]["pretrained_s2D"].replace("\\", "/")
    assert "SoVITS_weights_v2ProPlus" in s2["train"]["save_weight_dir"]
    assert "GPT_weights_v2ProPlus" in s1
    w = gptsovits.discover_weights(settings, "exp1")
    assert w == {"gpt": None, "sovits": None}  # 目录按版本解析，不报错


def test_preprocess_steps_v2pro_has_sv(tmp_path: Path) -> None:
    """v2ProPlus 的预处理步骤含「4-说话人嵌入」；v2 没有。"""
    root = _fake_root(tmp_path)
    settings = _settings(root)
    names_v2 = [st["name"] for st in gptsovits.preprocess_steps(settings, "e1")]
    assert all(not n.startswith("4-") for n in names_v2)
    settings_pro = {**settings, "version": "v2ProPlus"}
    names_pro = [st["name"] for st in gptsovits.preprocess_steps(settings_pro, "e1", version="v2ProPlus")]
    assert any(n.startswith("4-") for n in names_pro)
    sv_step = next(st for st in gptsovits.preprocess_steps(settings_pro, "e1", version="v2ProPlus")
                   if st["name"].startswith("4-"))
    assert "2-get-sv.py" in sv_step["script"]
    assert "sv_path" in sv_step["env"]


def test_settings_whitelist_version_and_batch(tmp_path: Path) -> None:
    gptsovits.save_settings(tmp_path, {"version": "v2ProPlus", "batch_s2": 24})
    merged = gptsovits.load_settings(tmp_path)
    assert merged["version"] == "v2ProPlus"
    assert merged["batch_s2"] == 24


def test_drain_api_out_keeps_tail() -> None:
    """排水助手：读全部输出进 tail，且只保留末尾 maxlen 行。"""
    import io
    from collections import deque

    class _P:
        stdout = io.StringIO("".join(f"line{i}\n" for i in range(100)))

    tail: "deque[str]" = deque(maxlen=5)
    gptsovits._drain_api_out(_P(), tail)
    assert list(tail) == [f"line{i}" for i in range(95, 100)]


def test_start_api_failure_reports_drained_tail(tmp_path: Path, monkeypatch) -> None:
    """api 启动即退：报错带尾部日志（排水线程不能和失败分支抢管道）。"""
    import io

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = io.StringIO("loading bert\nCUDA out of memory\n")
            self.args = None

        def poll(self) -> int:
            return 1  # 已退出

    fake = _FakeProc()
    monkeypatch.setattr(gptsovits.subprocess, "Popen", lambda *a, **k: fake)
    root = _fake_root(tmp_path)
    with pytest.raises(RuntimeError, match="out of memory"):
        gptsovits.start_api(_settings(root), "exp",
                            weights={"gpt": "a.ckpt", "sovits": "b.pth"})


def test_infer_params_passthrough(tmp_path, monkeypatch) -> None:
    """seed/temperature/text_split_method 必须进请求体（参数扫描的前提）。"""
    captured = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"RIFF"

    def _fake_urlopen(req, timeout=None):
        captured.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    monkeypatch.setattr(gptsovits.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(gptsovits, "start_api", lambda *a, **k: True)
    settings = {"root": str(tmp_path), "api_port": 9880}
    gptsovits.infer(settings, "exp", text="あ", ref_wav="r.wav", prompt_text="あ",
                    seed=42, temperature=0.8, text_split_method="cut0")
    assert captured[0]["seed"] == 42
    assert captured[0]["temperature"] == 0.8
    assert captured[0]["text_split_method"] == "cut0"
    # 默认值保持历史行为
    gptsovits.infer(settings, "exp", text="あ", ref_wav="r.wav", prompt_text="あ")
    assert captured[1]["seed"] == -1
    assert captured[1]["temperature"] == 1.0
    assert captured[1]["text_split_method"] == "cut5"


# ── 合成兜底：seed 重试合法性 / 静音塌缩 / 复读 runaway ──────────


def test_retry_seed_never_invalid() -> None:
    """重试 seed 必须落在 [0, 2**32-1]：负 seed（默认 -1=随机）重试保持随机，
    不再产出 -2/-3 打爆 np.random.seed（历次 400 根因）；固定 seed 递增取模。"""
    assert gptsovits._retry_seed(-1, 0) == -1          # 随机保持随机
    assert gptsovits._retry_seed(-1, 1) == -1
    assert gptsovits._retry_seed(0, 0) == 1
    assert gptsovits._retry_seed(0, 1) == 2
    assert gptsovits._retry_seed(4294967295, 0) == 0   # 取模回卷
    assert gptsovits._retry_seed(42, 2) == 45
    for s in (-1, 0, 5, 4294967295):
        for a in range(3):
            v = gptsovits._retry_seed(s, a)
            assert v == -1 or 0 <= v <= 2**32 - 1


def _wav_bytes(seconds: float, rms: float = 0.13, sr: int = 32000) -> bytes:
    import io as _io

    import numpy as _np
    import soundfile as _sf

    n = int(sr * seconds)
    t = _np.arange(n) / sr
    data = (rms / 0.7) * _np.sin(2 * _np.pi * 440 * t)  # 正弦 RMS≈幅值/√2
    buf = _io.BytesIO()
    _sf.write(buf, data, sr, format="WAV")
    return buf.getvalue()


def test_wav_stats() -> None:
    dur, rms = gptsovits._wav_stats(_wav_bytes(3.0, rms=0.13))
    assert abs(dur - 3.0) < 0.05
    assert 0.10 < rms < 0.16
    assert gptsovits._wav_stats(b"not a wav") == (0.0, None)


def test_infer_retry_on_silent_and_runaway(tmp_path, monkeypatch) -> None:
    """静音塌缩/复读 runaway 都触发换 seed 重试；合法音频不重试。"""
    captured = []
    calls = {"n": 0}
    replies = []  # 每次调用返回的 wav bytes

    class _Resp:
        def __init__(self, payload):
            self._p = payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self._p

    def _fake_urlopen(req, timeout=None):
        captured.append(json.loads(req.data.decode("utf-8")))
        i = min(calls["n"], len(replies) - 1)
        calls["n"] += 1
        return _Resp(replies[i])

    monkeypatch.setattr(gptsovits.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(gptsovits, "start_api", lambda *a, **k: True)
    settings = {"root": str(tmp_path), "api_port": 9880}
    logs = []
    # 文本 27 字 → expect≈3s；第一次回 3.5s 静音（时长够但 RMS 0.01），
    # 第二次回 20s 正常响度（runaway：3s×6=18s 上界），第三次合法 3.5s。
    replies = [_wav_bytes(3.5, rms=0.01), _wav_bytes(20.0, rms=0.13),
               _wav_bytes(3.5, rms=0.13)]
    gptsovits.infer(settings, "exp", text="あ" * 27, ref_wav="r.wav",
                    prompt_text="あ", seed=100, log_cb=logs.append)
    assert calls["n"] == 3
    assert captured[1]["seed"] == 101      # 固定 seed 递增
    assert captured[2]["seed"] == 102
    assert any("静音" in s for s in logs) and any("复读" in s for s in logs)
    # 合法音频：只调一次；默认随机 seed 重试不产生非法负值
    calls["n"] = 0
    captured.clear()
    replies.clear()
    replies.append(_wav_bytes(3.5, rms=0.13))
    gptsovits.infer(settings, "exp", text="あ" * 27, ref_wav="r.wav",
                    prompt_text="あ")
    assert calls["n"] == 1
    assert captured[0]["seed"] == -1


# ── Best-of-N 择优合成 ──────────────────────────────────────────


def test_infer_best_of_n_picks_lowest_score(tmp_path, monkeypatch) -> None:
    """三个候选打分不同 → 采纳得分最低的；日志含各候选得分。"""
    picked = []

    def _fake_infer(settings, exp, *, text, ref_wav, prompt_text, seed=-1,
                    log_cb=None, weights=None, **kw):
        picked.append(seed)
        # 7919 步长固定序列：第 1 候选带静音（罚 50）、第 2 正常（低分）、
        # 第 3 内容全错（CER 罚 100）
        if len(picked) == 1:
            return _wav_bytes(3.5, rms=0.01)
        if len(picked) == 2:
            return _wav_bytes(3.5, rms=0.13)
        return _wav_bytes(3.5, rms=0.13)

    monkeypatch.setattr(gptsovits, "_infer_direct", _fake_infer)
    scores = iter([(50.0, "silent"), (2.0, "cer=0.02"), (100.0, "cer=1.00")])
    monkeypatch.setattr(gptsovits, "_score_candidate",
                        lambda wb, t, lang: next(scores))
    logs = []
    wav = gptsovits.infer_best_of_n(
        {"root": str(tmp_path)}, "exp", text="あ" * 27, ref_wav="r.wav",
        prompt_text="あ", n=3, log_cb=logs.append)
    assert len(picked) == 3
    assert wav == _wav_bytes(3.5, rms=0.13)   # 第 2 候选的 bytes
    assert any("候选 2/3" in s for s in logs)
    assert any("择优" in s for s in logs)


def test_infer_best_of_n_early_exit_and_degradation(tmp_path, monkeypatch) -> None:
    """满分候选提前停（不烧剩余次数）；n=1 直接退化单次 infer。"""
    picked = []

    def _fake_infer(settings, exp, *, text, seed=-1, log_cb=None, **kw):
        picked.append(seed)
        return b"RIFF-ok"

    monkeypatch.setattr(gptsovits, "_infer_direct", _fake_infer)
    monkeypatch.setattr(gptsovits, "_score_candidate",
                        lambda wb, t, lang: (0.0, "cer=0.00"))
    wav = gptsovits.infer_best_of_n(
        {"root": str(tmp_path)}, "exp", text="あ" * 27, ref_wav="r.wav",
        prompt_text="あ", n=5)
    assert len(picked) == 1 and wav == b"RIFF-ok"   # 满分即停
    # n=1：不进择优路径
    picked.clear()
    gptsovits.infer_best_of_n(
        {"root": str(tmp_path)}, "exp", text="あ", ref_wav="r.wav",
        prompt_text="あ", n=1, seed=42)
    assert picked == [42]


def test_infer_best_of_n_all_fail_reraises(tmp_path, monkeypatch) -> None:
    """全部候选失败 → 抛最后一个异常，不静音返回。"""
    def _boom(*a, **k):
        raise RuntimeError("合成失败（HTTP 500）: boom")

    monkeypatch.setattr(gptsovits, "_infer_direct", _boom)
    with pytest.raises(RuntimeError, match="boom"):
        gptsovits.infer_best_of_n(
            {"root": str(tmp_path)}, "exp", text="あ" * 27, ref_wav="r.wav",
            prompt_text="あ", n=2)


def test_infer_exclaim_short_routes_to_best_of_n(tmp_path, monkeypatch) -> None:
    """感叹短句（≤25 字 ！?结尾）infer 自动走 Best-of-N=3；普通长句不走。"""
    bon_calls = []
    direct_calls = []

    def _fake_bon(settings, exp, *, text, n, seed=-1, **kw):
        bon_calls.append((text, n))
        return b"RIFF-bon"

    def _fake_direct(settings, exp, *, text, **kw):
        direct_calls.append(text)
        return b"RIFF-direct"

    monkeypatch.setattr(gptsovits, "infer_best_of_n", _fake_bon)
    monkeypatch.setattr(gptsovits, "_infer_direct", _fake_direct)
    monkeypatch.setattr(gptsovits, "start_api", lambda *a, **k: True)
    # 感叹短句 → bon
    assert gptsovits.infer({"root": str(tmp_path)}, "exp", text="うん！",
                           ref_wav="r.wav", prompt_text="うん") == b"RIFF-bon"
    assert bon_calls == [("うん！", 3)]
    # 普通长句 → direct
    assert gptsovits.infer({"root": str(tmp_path)}, "exp", text="あ" * 27,
                           ref_wav="r.wav", prompt_text="あ") == b"RIFF-direct"
    assert len(direct_calls) == 1
    # 长感叹句（>25 字）不触发
    assert gptsovits.infer({"root": str(tmp_path)}, "exp", text="あ" * 26,
                           ref_wav="r.wav", prompt_text="あ") == b"RIFF-direct"
    assert len(direct_calls) == 2 and not bon_calls[1:]
    # 感叹判定本身：边界钉死（≤25 字才触发，26 字不触发）
    assert gptsovits._is_exclaim_short("うん！")
    assert gptsovits._is_exclaim_short("立ってくれないかな?")
    assert gptsovits._is_exclaim_short("あ" * 24 + "！")   # 25 字
    assert not gptsovits._is_exclaim_short("あ" * 25 + "！")  # 26 字
    assert not gptsovits._is_exclaim_short("普通の文章です。")
    assert not gptsovits._is_exclaim_short("")


def test_expected_speech_s_language_aware() -> None:
    """中文按 6 字/秒估预期时长（30 字 → 5s）；日文维持 9 字/秒（27 字 → 3s）。
    9 字/秒用在中文上阈值低到 0.089s/字，半截句都能通过截断闸。"""
    assert gptsovits._expected_speech_s("あ" * 27) == pytest.approx(3.0)
    assert gptsovits._expected_speech_s("今" * 30) == pytest.approx(5.0)
    assert gptsovits._expected_speech_s("") == 0.0
