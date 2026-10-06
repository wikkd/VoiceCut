"""GPT-SoVITS 训练管线驱动（集成在 VoiceCut 仓库内，经 junction 指向 D 盘本体）。

只以子进程方式驱动 GPT-SoVITS 的脚本/服务，不改其源码：
- 数据集导出：按角色复用 app.dataset.export_dataset → <root>/logs/<exp>/ + list.txt
- 预处理    ：复刻 webui open1abc 的环境变量与命令（1/2/3-get-*.py）
- 训练      ：以 TEMP/tmp_s1.yaml、tmp_s2.json 为模板替换后写回 → s1/s2_train_single.py
- 试听      ：生成 tts_infer.yaml → 懒启动 api_v2.py → POST /tts

约定：
- settings 存于 workdir/settings.json（root/python/exp_root/api_port/version/language/epochs/val_ratio）
- 所有 GPT-SoVITS 子进程 cwd = GPT-SoVITS 根目录
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from app.log import get_logger

_log = get_logger()

# 语言标签：VoiceCut(JP/ZH/EN) -> GPT-SoVITS(ja/zh/en)
LANG_MAP = {"JP": "ja", "ZH": "zh", "EN": "en", "JA": "ja", "JA-JP": "ja"}


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_root() -> Path:
    return repo_root() / "GPT-SoVITS"


def default_settings(root: str | Path | None = None) -> dict:
    root = Path(root) if root else default_root()
    from app.indextts import DEFAULT_PORT, DEFAULT_ROOT, detect_python as ix_detect

    ix_root = DEFAULT_ROOT if (Path(DEFAULT_ROOT) / "indextts").exists() else ""
    return {
        "root": str(root),
        "python": detect_python(root),
        "exp_root": "logs",
        "api_port": 9880,
        "version": "v2",
        "language": "ja",
        "epochs_s1": None,
        "epochs_s2": None,
        "val_ratio": 0.0,
        "indextts_root": ix_root,
        "indextts_python": ix_detect(ix_root) if ix_root else "",
        "indextts_port": DEFAULT_PORT,
    }


def detect_python(root: str | Path) -> str | None:
    root = Path(root)
    for cand in (root / ".venv" / "Scripts" / "python.exe",
                 root / "runtime" / "python.exe",
                 root / ".venv" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


# ── 设置读写 ────────────────────────────────────────────
def settings_path(workdir: str | Path) -> Path:
    return Path(workdir) / "settings.json"


def load_settings(workdir: str | Path) -> dict:
    p = settings_path(workdir)
    data: dict = {}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
    base = default_settings()
    base.update({k: v for k, v in (data or {}).items() if v is not None})
    if not base.get("python"):
        base["python"] = detect_python(base.get("root") or default_root())
    return base


def save_settings(workdir: str | Path, data: dict) -> dict:
    p = settings_path(workdir)
    p.parent.mkdir(parents=True, exist_ok=True)
    merged = load_settings(workdir)
    for k in ("root", "python", "exp_root", "api_port", "version",
              "language", "epochs_s1", "epochs_s2", "val_ratio", "batch_s2",
              "min_score", "hq_model", "webui_port", "llm",
              "indextts_root", "indextts_python", "indextts_port"):
        if k in data and data[k] is not None:
            merged[k] = data[k]
    p.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def require_root(settings: dict) -> Path:
    root = Path(settings.get("root") or default_root())
    if not root.exists():
        raise RuntimeError(
            f"GPT-SoVITS 根目录不存在: {root}\n"
            "请确认 junction（VoiceCut\\GPT-SoVITS → D:\\projects\\ai-agent-test\\GPT-SoVITS）已建立，"
            "或在「训练交付 → 配置」里修改 GPT-SoVITS 根目录。")
    return root


def resolve(settings: dict, *parts: str) -> str:
    return str(Path(require_root(settings), *parts))


def exp_dir(settings: dict, exp: str) -> Path:
    root = require_root(settings)
    return root / (settings.get("exp_root") or "logs") / exp


# ── 名称 / 语言 ─────────────────────────────────────────
def sanitize(name: str) -> str:
    out = []
    for ch in str(name or ""):
        out.append("_" if (ch in '/\\:*?"<>|\x00' or ch.isspace()) else ch)
    s = "".join(out).strip("._ ") or "speaker"
    return s[:48]


def unique_exp(settings: dict, name: str) -> str:
    base = sanitize(name)
    cand = base
    i = 2
    while exp_dir(settings, cand).exists():
        cand = f"{base}_{i}"
        i += 1
    return cand


def lang_map(code: str | None) -> str:
    return LANG_MAP.get((code or "").upper(), (code or "ja").lower())


# ── 数据集导出（按角色） ─────────────────────────────────
def build_dataset(
    settings: dict,
    exp: str,
    segments: list,
    sources: dict,
    *,
    speaker: str = "",
    language: str = "ja",
    val_ratio: float = 0.0,
    min_score: float = 0.0,
    tasks=None,
    task_id: str | None = None,
) -> dict:
    from app.dataset import export_dataset  # 延迟导入（避免循环依赖）

    out_dir = exp_dir(settings, exp)
    out = export_dataset(
        sources, segments, out_dir,
        speaker=speaker or exp, language=language,
        sample_rate=32000, trim=True, normalize=True,
        layout="flat", min_score=min_score, tasks=tasks, task_id=task_id,
    )
    # 预留验证集：每 N 条抽 1 条进 val_list.txt（确定性，与现有导出语义一致）
    if val_ratio and val_ratio > 0:
        list_file = Path(out["list_file"])
        lines = [ln for ln in list_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        n = max(1, int(round(1.0 / val_ratio)))
        val_lines = [ln for i, ln in enumerate(lines) if (i + 1) % n == 0]
        train_lines = [ln for i, ln in enumerate(lines) if (i + 1) % n != 0]
        list_file.write_text("\n".join(train_lines) + ("\n" if train_lines else ""), encoding="utf-8")
        val_list = list_file.with_name("val_list.txt")
        val_list.write_text("\n".join(val_lines) + ("\n" if val_lines else ""), encoding="utf-8")
        out["val_holdout"] = len(val_lines)
        out["train_after_holdout"] = len(train_lines)
    return out


# ── 预处理（复刻 webui open1abc） ────────────────────────
_PRETRAINED_GPT = {
    "v1": "s1bert25hz-2kh-longer-epoch=68e-step=50232.ckpt",
    "v2": "gsv-v2final-pretrained/s1bert25hz-5kh-longer-epoch=12-step=369668.ckpt",
    "v3": "s1v3.ckpt",
    "v4": "s1v3.ckpt",
    "v2Pro": "s1v3.ckpt",
    "v2ProPlus": "s1v3.ckpt",
}
_PRETRAINED_SOVITS_G = {
    "v1": "s2G488k.pth",
    "v2": "gsv-v2final-pretrained/s2G2333k.pth",
    "v3": "s2Gv3.pth",
    "v4": "gsv-v4-pretrained/s2Gv4.pth",
    "v2Pro": "v2Pro/s2Gv2Pro.pth",
    "v2ProPlus": "v2Pro/s2Gv2ProPlus.pth",
}
_PRETRAINED_SOVITS_D = {
    "v1": "s2D488k.pth",
    "v2": "gsv-v2final-pretrained/s2D2333k.pth",
    "v3": "s2Dv3.pth",
    "v4": "gsv-v4-pretrained/s2Dv4.pth",
    "v2Pro": "v2Pro/s2Dv2Pro.pth",
    "v2ProPlus": "v2Pro/s2Dv2ProPlus.pth",
}


def _pretrained_ckpt(root: Path, table: dict, version: str, what: str) -> Path:
    """按版本从官方映射解析预训练模型路径；支持顶层/子目录双布局，找不到即报错
    （错误里列出候选，供配置阶段早失败）。"""
    base = root / "GPT_SoVITS" / "pretrained_models"
    rel = table[version]
    cands = [base / rel, base / Path(rel).name]
    for p in cands:
        if p.exists():
            return p
    raise RuntimeError(
        f"缺少 {version} 的 {what} 预训练模型: {base / rel}"
        + "（候选: " + ", ".join(str(c) for c in cands) + "）")


def _s1_pretrained_ckpt(root: Path, version: str = "v2") -> Path:
    return _pretrained_ckpt(root, _PRETRAINED_GPT, version, "S1(GPT)")


def _s2_pretrained_s2g(settings: dict, version: str = "v2") -> str:
    """S2 预训练 s2G 路径。TEMP/tmp_s2.json 是上轮**产物**，其值可能属于别的
    版本（v2 残留喂 v2ProPlus → size mismatch 全灭）——只信 version 一致的
    缓存，否则按官方映射。"""
    root = require_root(settings)
    tmp = root / "TEMP" / "tmp_s2.json"
    if tmp.exists():
        try:
            v = json.loads(tmp.read_text(encoding="utf-8")).get(
                "train", {}).get("pretrained_s2G")
            if v and version in str(v):
                return str(v)
        except Exception:  # noqa: BLE001
            pass
    # 兜底：官方映射路径（不校验存在——preprocess_steps 在 fake/未部署环境
    # 也要能生成步骤定义；强校验在 write_training_configs 阶段做）
    return str(root / "GPT_SoVITS" / "pretrained_models" /
               _PRETRAINED_SOVITS_G[version])


def preprocess_steps(settings: dict, exp: str, version: str = "v2",
                     *, is_half: str = "True") -> list[dict]:
    root = require_root(settings)
    expd = exp_dir(settings, exp)
    inp_text = str(expd / "list.txt")
    gpu = "0"
    common = {"i_part": "0", "all_parts": "1", "_CUDA_VISIBLE_DEVICES": gpu}
    s2config = str(root / "GPT_SoVITS" / "configs" / "s2.json")
    if version in ("v2Pro", "v2ProPlus"):
        s2config = str(root / "GPT_SoVITS" / "configs" / f"s2{version}.json")
    steps = [
        {
            "name": "1-文本/格式化",
            "script": "GPT_SoVITS/prepare_datasets/1-get-text.py",
            "env": dict(common,
                        inp_text=inp_text, inp_wav_dir=str(expd), exp_name=exp,
                        opt_dir=str(expd),
                        bert_pretrained_dir=str(root / "GPT_SoVITS" / "pretrained_models" /
                                                "chinese-roberta-wwm-ext-large"),
                        is_half=is_half),
            "merge": ("2-name2text", [0], ".txt", "2-name2text.txt"),
        },
        {
            "name": "2-语义SSL特征",
            "script": "GPT_SoVITS/prepare_datasets/2-get-hubert-wav32k.py",
            "env": dict(common,
                        inp_text=inp_text, inp_wav_dir=str(expd), exp_name=exp,
                        opt_dir=str(expd),
                        cnhubert_base_dir=str(root / "GPT_SoVITS" / "pretrained_models" /
                                              "chinese-hubert-base"),
                        sv_path=str(root / "GPT_SoVITS" / "pretrained_models" / "sv" /
                                    "pretrained_eres2netv2w24s4ep4.ckpt"),
                        is_half=is_half),
            "merge": None,
        },
        {
            "name": "3-语义Token",
            "script": "GPT_SoVITS/prepare_datasets/3-get-semantic.py",
            "env": dict(common,
                        inp_text=inp_text, exp_name=exp, opt_dir=str(expd),
                        pretrained_s2G=_s2_pretrained_s2g(settings, version),
                        s2config_path=s2config, is_half=is_half),
            "merge": ("6-name2semantic", [0], ".tsv", "6-name2semantic.tsv"),
        },
    ]
    # v2Pro/v2ProPlus 需要 7-sv_cn 说话人嵌入（官方 webui 在 2 之后跑 2-get-sv；
    # 2-get-sv.py 顶层 `import kaldi` 由 GPT-SoVITS/kaldi.py 垫片转发 torchaudio）
    if version in ("v2Pro", "v2ProPlus"):
        steps.append({
            "name": "4-说话人嵌入",
            "script": "GPT_SoVITS/prepare_datasets/2-get-sv.py",
            "env": dict(common,
                        inp_text=inp_text, inp_wav_dir=str(expd), exp_name=exp,
                        opt_dir=str(expd),
                        sv_path=str(root / "GPT_SoVITS" / "pretrained_models" /
                                    "sv" / "pretrained_eres2netv2w24s4ep4.ckpt"),
                        is_half=is_half),
            "merge": None,
        })
    return steps


def _merge_parts(expd: Path, prefix: str, parts: list[int], suffix: str, outname: str) -> None:
    lines: list[str] = []
    for p in parts:
        f = expd / f"{prefix}-{p}{suffix}"
        if f.exists():
            lines += [ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()]
            try:
                f.unlink()
            except OSError:
                pass
    (expd / outname).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def run_preprocess(settings: dict, exp: str, *, version: str = "v2",
                   steps: list[str] | tuple[str, ...] | None = None,
                   is_half: str = "True",
                   log_cb=None, cancelled_cb=None, progress_cb=None,
                   start_progress: float = 0.0, span: float = 1.0) -> None:
    """跑预处理步骤（可子集）。``steps`` 按步骤名首字符过滤（"1"/"2"/"3"），
    None=全部。Mac 分流时本机先跑 ("1",)，远程跑 ("2","3")——见
    app/remote.py::try_preprocess。"""
    all_steps = preprocess_steps(settings, exp, version=version, is_half=is_half)
    if steps:
        want = {str(x) for x in steps}
        all_steps = [st for st in all_steps if st["name"][:1] in want]
    n = max(1, len(all_steps))
    for i, step in enumerate(all_steps):
        if cancelled_cb and cancelled_cb():
            from app.tasks import TaskCancelled
            raise TaskCancelled()
        if progress_cb:
            progress_cb(start_progress + span * (i / n))
        run_step(settings, step, log_cb=log_cb, cancelled_cb=cancelled_cb)
        merge = step.get("merge")
        if merge:
            _merge_parts(exp_dir(settings, exp), *merge)
    if progress_cb:
        progress_cb(start_progress + span)


# ── 子进程执行 ──────────────────────────────────────────
def _proc_env(root: Path, step_env: dict | None = None) -> dict:
    """子进程环境：当前 GSV 根的盘符视图钉死在最前。

    GPT-SoVITS 是 junction（C 盘入口 → D 盘实体），venv 里的 users.pth 又把
    D 盘真实路径塞进 sys.path——一旦 tools/text 按 D: 解析而 cwd 停在 C:，
    i18n 的 relpath 跨盘符直接 ValueError（实测 2026-10-01 预处理全挂）。
    PYTHONPATH 优先于 site/.pth，把当前根视图放最前即免疫。"""
    env = dict(os.environ)
    if step_env:
        env.update({k: str(v) for k, v in step_env.items()})
    paths = [str(root), str(root / "GPT_SoVITS")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def run_step(settings: dict, step: dict, *, log_cb=None, cancelled_cb=None) -> None:
    root = require_root(settings)
    cmd = [settings["python"], step["script"]]
    _run_proc(cmd, cwd=root, env=_proc_env(root, step["env"]), label=step["name"],
              log_cb=log_cb, cancelled_cb=cancelled_cb)


def run_training(settings: dict, stage: str, *, log_cb=None, cancelled_cb=None) -> None:
    root = require_root(settings)
    script = "s2_train_single.py" if stage == "s2" else "s1_train_single.py"
    _run_proc([settings["python"], script], cwd=root, env=_proc_env(root),
              label="SoVITS(S2)" if stage == "s2" else "GPT(S1)",
              log_cb=log_cb, cancelled_cb=cancelled_cb)


def _run_proc(cmd, cwd, env, *, label: str, log_cb=None, cancelled_cb=None) -> None:
    from app.tasks import TaskCancelled

    log_cb = log_cb or (lambda s: None)
    log_cb(f"== {label} 开始 ==")
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
    # 取消不依赖下一行 stdout：轮询线程发现 cancelled_cb 为真即杀进程
    # （静默子进程也能被及时取消）。PYTHONUNBUFFERED=1：管道块缓冲曾致
    # 训练 2h 主日志 0 行 + 崩溃堆栈全丢。
    import threading as _threading
    import time as _time
    from collections import deque as _deque

    env = dict(env or {})
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )
    assert proc.stdout is not None
    api_out = _deque(maxlen=400)

    def _drain() -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                api_out.append(line.rstrip())
        except Exception:  # noqa: BLE001  进程被杀时读循环正常 EOF/异常收尾
            pass

    _threading.Thread(target=_drain, daemon=True).start()
    try:
        while proc.poll() is None:
            if cancelled_cb and cancelled_cb():
                try:
                    _kill_tree(proc)
                except Exception:  # noqa: BLE001
                    pass
                raise TaskCancelled()
            while api_out:
                log_cb(api_out.popleft())
            _time.sleep(0.3)
    finally:
        proc.wait()
        while api_out:   # 排干余量（崩溃 traceback 全部落日志）
            log_cb(api_out.popleft())
    if proc.returncode != 0:
        raise RuntimeError(f"{label} 失败（exit={proc.returncode}）")
    log_cb(f"== {label} 完成 ==")


# ── 训练配置（模板替换） ─────────────────────────────────
def write_training_configs(settings: dict, exp: str, *,
                           epochs_s1: int | None = None,
                           epochs_s2: int | None = None,
                           batch_s2: int | None = None) -> tuple[str, str]:
    """从 GPT-SoVITS 出厂配置生成 TEMP/tmp_s1.yaml + tmp_s2.json。

    每次都从 ``GPT-SoVITS/configs/`` 的出厂配置（s1longer-v2.yaml / s2.json）
    重新生成——TEMP 里的旧文件是上一轮的**产物**，当模板会把上轮缺键/旧参数
    原样带回（gpu_numbers 就是这么丢的）。新装的 GPT-SoVITS TEMP 是空的，
    此前直接 raise 会让训练管线死在第一步。
    """
    root = require_root(settings)
    temp = root / "TEMP"
    temp.mkdir(parents=True, exist_ok=True)
    expd = exp_dir(settings, exp)
    version = settings.get("version") or "v2"
    # 断点目录必须预建：s2_train 的 my_save 用 shutil.move 落盘，不建目录，
    # webui 流程靠界面侧预建——我们自己的管线不建的话，首次存盘即崩
    # （epoch 5 存 G_365.pth 报 WinError 3「系统找不到指定的路径」）。
    expd.mkdir(parents=True, exist_ok=True)
    (expd / f"logs_s2_{version}").mkdir(exist_ok=True)
    (expd / ("logs_s1" if version == "v1" else f"logs_s1_{version}")).mkdir(exist_ok=True)
    s1p = temp / "tmp_s1.yaml"
    s2p = temp / "tmp_s2.json"
    s1_src = root / "GPT_SoVITS" / "configs" / (
        "s1longer.yaml" if version == "v1" else "s1longer-v2.yaml")
    s2_src = root / "GPT_SoVITS" / "configs" / (
        f"s2{version}.json" if version in ("v2Pro", "v2ProPlus")
        else "s2.json")
    if not s2_src.exists():
        s2_src = root / "GPT_SoVITS" / "configs" / "s2.json"
    if not s1_src.exists():
        raise RuntimeError(f"缺少 S1 配置模板: {s1_src}")
    if not s2_src.exists():
        raise RuntimeError(f"缺少 S2 配置模板: {s2_src}")

    s1_data = yaml.safe_load(s1_src.read_text(encoding="utf-8"))
    s1_tr = s1_data.setdefault("train", {})
    s1_tr["exp_name"] = exp
    if epochs_s1:
        s1_tr["epochs"] = int(epochs_s1)
    s1_tr["pretrained_s1"] = str(
        _s1_pretrained_ckpt(root, version)).replace("\\", "/")
    # 官方 webui 把 pretrained_s1 写在**顶层**——t2s_lightning_module 只读顶层键
    s1_data["pretrained_s1"] = s1_tr["pretrained_s1"]
    # S1 微调必须压 LR：出厂 optimizer.lr=0.01 是底模预训练档（37 万步配
    # 4 万步衰减）。小数据从 pretrained_s1 续训照搬会打碎 AR 的节奏先验——
    # 实测生成语义 token 密度减半，整句被快放 ~2.3 倍。
    s1_data.setdefault("optimizer", {})["lr"] = 0.0005
    s1_tr["if_save_every_weights"] = True
    s1_tr["if_save_latest"] = False
    s1_tr["if_dpo"] = False
    s1_tr["half_weights_save_dir"] = str(
        _gpt_weight_dir(root, version)).replace("\\", "/")
    s1_data.setdefault("data", {})["training_files"] = str(
        expd / "list.txt").replace("\\", "/")
    # s1_train.py 直接 dict 取值——基础 yaml 里没有这三个顶层键，必须补上
    s1_data["train_semantic_path"] = str(expd / "6-name2semantic.tsv").replace("\\", "/")
    s1_data["train_phoneme_path"] = str(expd / "2-name2text.txt").replace("\\", "/")
    s1_data["output_dir"] = str(
        expd / ("logs_s1" if version == "v1" else f"logs_s1_{version}")).replace("\\", "/")
    s1p.write_text(yaml.dump(s1_data, allow_unicode=True, sort_keys=False),
                   encoding="utf-8")

    # S2 键集镜像官方 webui（s2_train.py 无条件读 train.gpu_numbers 等，
    # 基础 s2.json 里没有——漏一个就 AttributeError）
    s2_data = json.loads(s2_src.read_text(encoding="utf-8"))
    s2_tr = s2_data.setdefault("train", {})
    s2_tr["name"] = exp
    s2_tr["gpu_numbers"] = "0"
    if epochs_s2:
        s2_tr["epochs"] = int(epochs_s2)
    # 出厂 s2.json 是 batch 32——16GB 卡上占 ~15.7GB 零余量，默认 16
    s2_tr["batch_size"] = int(batch_s2) if batch_s2 else 16
    s2_tr["pretrained_s2G"] = str(
        _pretrained_ckpt(root, _PRETRAINED_SOVITS_G, version,
                         "S2(G)")).replace("\\", "/")
    s2_tr["pretrained_s2D"] = str(
        _pretrained_ckpt(root, _PRETRAINED_SOVITS_D, version,
                         "S2(D)")).replace("\\", "/")
    s2_tr["if_save_latest"] = False
    s2_tr["if_save_every_weights"] = True
    s2_tr["save_every_epoch"] = 5
    s2_tr["save_weight_dir"] = str(
        _sovits_weight_dir(root, version)).replace("\\", "/")
    s2_tr["exp_dir"] = str(expd).replace("\\", "/")
    s2_data.setdefault("model", {})["version"] = version
    s2_data.setdefault("data", {})["exp_dir"] = str(expd).replace("\\", "/")
    s2_data["s2_ckpt_dir"] = str(expd).replace("\\", "/")
    s2_data["save_weight_dir"] = str(
        _sovits_weight_dir(root, version)).replace("\\", "/")
    s2_data["name"] = exp
    s2_data["version"] = version
    s2p.write_text(json.dumps(s2_data, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_train_wrappers(root, "tmp_s1.yaml", "tmp_s2.json")
    return str(s1p), str(s2p)


# ── 训练包装脚本（单卡 Windows 适配） ────────────────────
# s1/s2_train_single.py 的头三行把 config/chdir/sys.path 钉死在生成时的根。
# 这些文件可能来自旧检出搬迁残留（实测：D 盘路径残留，本机新根的
# TEMP/tmp_s2.json 根本不被读 → 训练读旧配置 FileNotFoundError）。
# 每轮训练前按当前根重新生成——monkeypatch 块是本仓库 fork 的单卡适配，
# 保持与模板逐字一致。
_TRAIN_WRAPPER_TEMPLATE = '''import sys
import os

sys.argv = ["{module}.py", {argv}]
os.chdir(r"{gsv_dir}")
sys.path.insert(0, r"{gsv_dir}")

{patch}
from {module} import main

if __name__ == "__main__":
{tail}'''

_S2_PATCH = '''import torch
import torch.distributed as dist
import torch.multiprocessing as mp

# Monkey-patch dist.init_process_group to no-op on Windows
_orig_init = dist.init_process_group
def _fake_init(*args, **kwargs):
    pass
dist.init_process_group = _fake_init

# Monkey-patch DDP to be a passthrough wrapper
from torch.nn.parallel import DistributedDataParallel as RealDDP
class FakeDDP(RealDDP):
    def __init__(self, module, **kwargs):
        # Skip RealDDP.__init__, just store the module
        torch.nn.Module.__init__(self)
        self.module = module
    def forward(self, *args, **kwargs):
        return self.module(*args, **kwargs)

import torch.nn.parallel
torch.nn.parallel.DistributedDataParallel = FakeDDP'''

_S1_PATCH = '''import torch
import pathlib
torch.serialization.add_safe_globals([pathlib.WindowsPath])

import torch.distributed as dist
import torch

# Fake distributed
def _fake_init(*args, **kwargs):
    pass
dist.init_process_group = _fake_init
dist.get_world_size = lambda: 1
dist.get_rank = lambda: 0
dist.is_initialized = lambda: True
dist.barrier = lambda: None

class _FakeGroup:
    def monitored_barrier(self, *a, **kw): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
dist.new_group = lambda *a, **kw: _FakeGroup()
dist.destroy_process_group = lambda *a, **kw: None

# Patch Trainer to force single-process
import pytorch_lightning
_orig_trainer_init = pytorch_lightning.Trainer.__init__
def _patched_trainer_init(self, *args, **kwargs):
    kwargs["strategy"] = "auto"
    kwargs["devices"] = 1
    _orig_trainer_init(self, *args, **kwargs)
pytorch_lightning.Trainer.__init__ = _patched_trainer_init'''

_S1_TAIL = '''    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("-c", "--config_file", type=str, default="configs/s1longer.yaml")
    args = parser.parse_args()
    main(args)'''


def _write_train_wrappers(root: Path, s1_yaml: str, s2_json: str) -> None:
    """按当前根重生成 s1/s2_train_single.py（单卡 Windows 适配包装）。

    GPT-SoVITS 是 junction，磁盘上的包装可能钉着另一盘符视图的路径
    （chdir/config 与其他环节视图混用 → 读错配置，2026-10-01 实测）。
    每轮写配置时一并重写，视图与本次运行完全一致。
    """
    gsv_dir = root / "GPT_SoVITS"
    common = {"gsv_dir": str(gsv_dir)}
    (root / "s2_train_single.py").write_text(
        _TRAIN_WRAPPER_TEMPLATE.format(
            module="s2_train", argv=f'"--config", r"{root / "TEMP" / s2_json}"',
            patch=_S2_PATCH, tail="    main()", **common),
        encoding="utf-8")
    (root / "s1_train_single.py").write_text(
        _TRAIN_WRAPPER_TEMPLATE.format(
            module="s1_train", argv=f'"--config_file", r"{root / "TEMP" / s1_yaml}"',
            patch=_S1_PATCH, tail=_S1_TAIL, **common),
        encoding="utf-8")

def _latest(files, pat: str):
    """按 mtime 取最新——只按 epoch 号挑会把上一轮的旧 e40 注册成本轮产物
    （实测事故：本轮 15 轮训完，评估/试听吃的还是旧 40 轮权重）。"""
    best = None
    for f in files:
        if not re.search(pat, f.name):
            continue
        if best is None or f.stat().st_mtime > best.stat().st_mtime:
            best = f
    return best


_GPT_WEIGHT_ROOT = {
    "v1": "GPT_weights", "v2": "GPT_weights_v2", "v3": "GPT_weights_v3",
    "v4": "GPT_weights_v4", "v2Pro": "GPT_weights_v2Pro",
    "v2ProPlus": "GPT_weights_v2ProPlus",
}
_SOVITS_WEIGHT_ROOT = {
    "v1": "SoVITS_weights", "v2": "SoVITS_weights_v2", "v3": "SoVITS_weights_v3",
    "v4": "SoVITS_weights_v4", "v2Pro": "SoVITS_weights_v2Pro",
    "v2ProPlus": "SoVITS_weights_v2ProPlus",
}


def _gpt_weight_dir(root: Path, version: str = "v2") -> Path:
    return Path(root) / _GPT_WEIGHT_ROOT[version]


def _sovits_weight_dir(root: Path, version: str = "v2") -> Path:
    return Path(root) / _SOVITS_WEIGHT_ROOT[version]


def discover_weights(settings: dict, exp: str) -> dict:
    """最新一次训练的权重（mtime 优先）；v2 导出命名 {exp}_e{n}_s{n}.pth
    （无 _infer 后缀）也命中。目录按版本解析，不存在时返回 None 不报错。"""
    root = require_root(settings)
    version = settings.get("version") or "v2"
    gpt_dir = _gpt_weight_dir(root, version)
    sov_dir = _sovits_weight_dir(root, version)
    gpt = _latest(gpt_dir.glob(f"*{exp}*.ckpt"), r"e(\d+)") if gpt_dir.exists() else None
    sov = _latest(sov_dir.glob(f"*{exp}*.pth"), r"_e(\d+)_") if sov_dir.exists() else None
    return {"gpt": str(gpt) if gpt else None, "sovits": str(sov) if sov else None}


# ── 试听（api_v2 服务管理 + POST /tts） ──────────────────
_api_proc: subprocess.Popen | None = None
_api_sig: str | None = None


def write_tts_infer(settings: dict, exp: str, weights: dict | None = None) -> str:
    root = require_root(settings)
    w = weights or discover_weights(settings, exp)
    if not w.get("gpt") or not w.get("sovits"):
        raise RuntimeError(f"角色「{exp}」还没有训练好的权重（GPT/SSoVITS 需都存在）")
    version = settings.get("version") or "v2"
    yaml_text = (
        "custom:\n"
        f"  bert_base_path: {str(root / 'GPT_SoVITS' / 'pretrained_models' / 'chinese-roberta-wwm-ext-large').replace(chr(92), '/')}\n"
        f"  cnhuhbert_base_path: {str(root / 'GPT_SoVITS' / 'pretrained_models' / 'chinese-hubert-base').replace(chr(92), '/')}\n"
        "  device: cuda\n"
        "  is_half: true\n"
        f"  t2s_weights_path: {w['gpt'].replace(chr(92), '/')}\n"
        f"  version: {version}\n"
        f"  vits_weights_path: {w['sovits'].replace(chr(92), '/')}\n"
    )
    temp = root / "TEMP"
    temp.mkdir(parents=True, exist_ok=True)
    yaml_path = temp / f"tts_infer_{exp}.yaml"
    yaml_path.write_text(yaml_text, encoding="utf-8")
    return str(yaml_path)


def _drain_api_out(proc, tail) -> None:
    """持续读子进程输出进 tail（保留末尾若干行供报错用）。

    api_v2 启动日志量远超管道缓冲：无人读会让子进程卡死在 print 上、
    永远绑不上端口（2026-10-01 评估全灭的根因），必须边起边排。
    """
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            tail.append(line.rstrip())
    except Exception:  # noqa: BLE001  进程被杀时读循环正常 EOF/异常收尾
        pass


def api_running(settings: dict) -> bool:
    return _api_proc is not None and _api_proc.poll() is None


def stop_api() -> None:
    global _api_proc, _api_sig
    if _api_proc is not None and _api_proc.poll() is None:
        try:
            _api_proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            _api_proc.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                _api_proc.kill()
            except Exception:  # noqa: BLE001
                pass
    _api_proc = None
    _api_sig = None


def _kill_port_owner(settings: dict, *, port: int | None = None) -> None:
    """杀掉占用推理端口的外部进程（跨进程遗留 api）。

    场景：训练/评估任务被杀后其 api_v2 子进程常驻 9880；后续任何进程
    start_api 时绑不上端口，而健康检查只看「9880 通」——把别的权重的旧
    api 当成了自己刚起的，整轮评估全评到同一模型（2026-10-02 实锤）。
    只在「9880 有监听且不属于本进程 _api_proc」时杀。
    """
    port = port or int(settings.get("api_port") or 9880)
    if _api_proc is not None and _api_proc.poll() is None:
        return  # 本进程自己占着，由 stop_api 管
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             text=True, encoding="gbk", errors="replace",
                             timeout=15).stdout
    except Exception:  # noqa: BLE001
        return
    pids = set()
    for ln in out.splitlines():
        if f":{port} " in ln and "LISTENING" in ln.upper():
            parts = ln.split()
            if parts and parts[-1].isdigit() and int(parts[-1]) != os.getpid():
                pids.add(int(parts[-1]))
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            pass


def start_api(settings: dict, exp: str, *, log_cb=None, weights: dict | None = None) -> bool:
    global _api_proc, _api_sig
    root = require_root(settings)    # sig 带权重指纹：自动选版对每档 ckpt/pth 逐个评估时，换档必须真重启
    # 推理服务（只按 exp 签名会让第二档复用第一档的模型，全档评出同一结果）。
    sig = exp + (f"|{weights['gpt']}|{weights['sovits']}"
                 if weights else "")
    if api_running(settings) and _api_sig == sig:
        return True
    stop_api()
    _kill_port_owner(settings, port=None)  # 先清跨进程遗留：别的进程占着 9880 时新 api 绑不上
    log_cb = log_cb or (lambda s: None)
    yaml = write_tts_infer(settings, exp, weights=weights)
    port = int(settings.get("api_port") or 9880)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    log_cb("启动 GPT-SoVITS 推理服务（首次加载模型较慢）…")
    _api_proc = subprocess.Popen(
        [settings["python"], "api_v2.py", "-a", "127.0.0.1",
         "-p", str(port), "-c", yaml],
        cwd=str(root), env=dict(os.environ),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )
    _api_sig = sig
    import threading as _threading
    from collections import deque as _deque

    api_tail: "deque[str]" = _deque(maxlen=40)
    _drain_t = _threading.Thread(target=_drain_api_out, args=(_api_proc, api_tail),
                                 daemon=True)
    _drain_t.start()
    url = f"http://127.0.0.1:{port}/"
    waited = 0.0
    while waited < 240:
        if _api_proc.poll() is not None:
            # 排水线程可能还没读到 EOF，join 收尾再取完整尾部日志
            _drain_t.join(timeout=3)
            out = "\n".join(api_tail)[-2000:]
            _api_proc = None
            _api_sig = None
            raise RuntimeError("GPT-SoVITS 推理服务启动失败:\n" + out)
        try:
            urllib.request.urlopen(url, timeout=1)
            log_cb("推理服务就绪")
            return True
        except urllib.error.HTTPError:
            log_cb("推理服务就绪")
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
            waited += 0.5
            if int(waited) % 15 == 0:
                log_cb(f"等待推理服务就绪… {int(waited)}s")
    raise RuntimeError("GPT-SoVITS 推理服务启动超时（240s）")


def _expected_speech_s(text: str) -> float:
    """文本预期发声时长下限（秒）：按快语速估算——日文 9 字/秒、中文 6 字/秒。

    只用于截断检测的下限——真实语速更慢（日 6~7 / 中 4~5 字/秒），快语速
    估算 × 0.8 的阈值正好卡在「真截断（半句就停）」之下、正常合成之上。
    中文若沿用日文 9 字/秒，阈值 0.089s/字连半截句都拦不住，故按文本判语种
    （判别规则见 train_eval.chars_per_sec：假名=日文，无假名有汉字=中文）。"""
    import re as _re

    from app.train_eval import chars_per_sec

    core = _re.sub(r"[\s、。！？!?…「」『』（()），,．.：:；;]+", "", text or "")
    return len(core) / chars_per_sec(text) if core else 0.0


def _wav_stats(wav_bytes: bytes) -> tuple[float, float | None]:
    """合成 wav 的 (时长秒, RMS)；解析失败 → (0.0, None)。RMS 用于静音塌缩检测。"""
    import io as _io

    try:
        import soundfile as _sf

        with _sf.SoundFile(_io.BytesIO(wav_bytes)) as f:
            data = f.read(dtype="float32")
            dur = f.frames / f.samplerate if f.samplerate else 0.0
        import numpy as _np

        rms = (float(_np.sqrt(_np.mean(data.astype(_np.float64) ** 2)))
               if data.size else 0.0)
        return dur, rms
    except Exception:  # noqa: BLE001
        return 0.0, None


def _retry_seed(seed: int, attempt: int) -> int:
    """截断重试用的下一个 seed：非法值是历次 400 的根因——默认 -1（随机）
    递减成 -2 会让 np.random.seed 抛「Seed must be between 0 and 2**32-1」。
    规则：随机(-1)保持随机（每次天然不同）；固定 seed 递增取模 2**32，
    永不越界且与已用值不同。"""
    return seed if seed < 0 else (seed + attempt + 1) % 4294967296


def _is_exclaim_short(text: str) -> bool:
    """感叹短句判定：≤25 字且以 ！?！？!? 结尾。

    这是 GPT 提前停/塌缩的高发区（评估实测 ~20-25%），生产 infer 对这类
    句子自动启用 Best-of-N 择优（多 seed 候选 + CER/DNSMOS 打分）。
    """
    import re as _re

    t = (text or "").strip()
    return bool(t) and len(t) <= 25 and bool(_re.search(r"[！?！？!?]$", t))


def infer(settings: dict, exp: str, *, text: str, ref_wav: str,
          prompt_text: str, text_lang: str = "ja", prompt_lang: str = "ja",
          log_cb=None, weights: dict | None = None,
          seed: int = -1, temperature: float = 1.0,
          text_split_method: str = "cut5") -> bytes:
    """生产合成入口。带截断兜底：感叹短句等 GPT 提前停在评估里实测 ~15-25%，
    用户试听/批量导出时同样会发生——合成时长低于文本预期下限的 80%、
    静音塌缩（RMS<0.03）或复读 runaway（时长超预期 6 倍）都视为废品，
    自动换 seed 重试最多 2 次（与 train_eval 的重试同源；重试后仍废就按
    最后一次返回，不无限烧 GPU）。
    seed/temperature/text_split_method 可选注入（默认=历史行为），供
    参数扫描在固定采样噪声下做对照。
    感叹短句（≤25 字 ！?结尾）自动启用 Best-of-N=3 择优——这是提前停/塌缩
    高发区，重试同参数在固定 seed 下是确定性复读，必须换 seed 才有效。"""
    # 感叹短句：时长/RMS 闸都测不出「内容错了」（半截句时长可能正常），
    # 直接走 Best-of-N=3 内容级打分择优 + 感叹专用采样档（t0.85 扫描实测最优）；
    # 普通句子维持时长/RMS/runaway 闸。
    if _is_exclaim_short(text):
        return infer_best_of_n(settings, exp, text=text, ref_wav=ref_wav,
                               prompt_text=prompt_text, text_lang=text_lang,
                               prompt_lang=prompt_lang, log_cb=log_cb,
                               weights=weights, seed=seed, n=3, exclaim=True,
                               temperature=temperature,
                               text_split_method=text_split_method)
    return _infer_direct(settings, exp, text=text, ref_wav=ref_wav,
                         prompt_text=prompt_text, text_lang=text_lang,
                         prompt_lang=prompt_lang, log_cb=log_cb,
                         weights=weights, seed=seed, temperature=temperature,
                         text_split_method=text_split_method)


def _infer_direct(settings: dict, exp: str, *, text: str, ref_wav: str,
                  prompt_text: str, text_lang: str = "ja",
                  prompt_lang: str = "ja", log_cb=None,
                  weights: dict | None = None, seed: int = -1,
                  temperature: float = 1.0,
                  text_split_method: str = "cut5") -> bytes:
    """单次合成 + 时长/RMS/runaway 闸——**不做感叹句分派**。

    infer 的感叹短句分支和 infer_best_of_n 的候选生成都走这里，
    避免 infer→best_of_n→infer 的无限递归。"""
    start_api(settings, exp, log_cb=log_cb, weights=weights)
    port = int(settings.get("api_port") or 9880)
    expect = _expected_speech_s(text)

    def _one(s: int, t: float) -> bytes:
        body = {
            "text": text,
            "text_lang": text_lang,
            "ref_audio_path": str(ref_wav),
            "prompt_text": prompt_text,
            "prompt_lang": prompt_lang,
            "top_k": 15, "top_p": 1.0, "temperature": t,
            "text_split_method": text_split_method, "batch_size": 1,
            "batch_threshold": 0.75, "split_bucket": True,
            "speed_factor": 1.0, "fragment_interval": 0.3,
            "seed": s, "parallel_infer": True,
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/tts",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:2000]
            raise RuntimeError(f"合成失败（HTTP {exc.code}）: {detail}") from exc

    wav = _one(seed, temperature)
    if expect >= 2.0:  # <2s 的短句检测信噪比低，不兜底（评估路径有 ref 时长兜底）
        for attempt in range(2):
            dur, rms = _wav_stats(wav)
            too_short = dur < expect * 0.8
            # 静音塌缩：RMS 远低于正常语音（正常 ≥0.08，塌缩样本实测 0.007~0.014）
            silent = rms is not None and dur >= expect * 0.8 and rms < 0.03
            runaway = dur > expect * 6.0  # 采样循环复读：远超语速上限
            if not (too_short or silent or runaway):
                break
            if log_cb:
                why = ("时长异常" if too_short else
                       f"静音塌缩(rms={rms:.3f})" if silent else "疑似复读(runaway)")
                log_cb(f"疑似{why}（{dur:.1f}s，预期 ≥{expect * 0.8:.1f}s），"
                       f"重试 {attempt + 1}/2")
            wav = _one(_retry_seed(seed, attempt), temperature)
    return wav


def _score_candidate(wav_bytes: bytes, text: str, lang: str) -> tuple[float, str]:
    """Best-of-N 候选打分（越低越好）：CER 为主（内容对不对）、DNSMOS 微调
    （音质差距打平 CER 时作次序）。ASR/DNSMOS 任一不可用即跳过该项。
    返回 (score, 摘要)；score=inf 表示合成废品（空/解析失败）。"""
    import io as _io
    from pathlib import Path as _Path

    dur, rms = _wav_stats(wav_bytes)
    if dur <= 0:
        return float("inf"), "空音频"
    score = 0.0
    parts = []
    try:
        import tempfile as _tempfile

        from app import train_eval as _te
        from app.transcribe import transcribe_clips_full as _tcf

        with _tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            tmp = _Path(tf.name)
        try:
            hyps = _tcf(str(tmp), [(0.0, dur)], language=lang, model="large-v3")
            hyp = hyps[0] if hyps else ""
            c = _te.cer(text, hyp)
            score += c * 100.0          # CER 0~1 → 主导项
            parts.append(f"cer={c:.2f}")
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    except Exception:  # noqa: BLE001  ASR 不可用：只按音质/时长兜底排序
        parts.append("asr=skip")
    try:
        from app.train_eval import dnsmos_score as _dns
        with _tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            tmp2 = _Path(tf.name)
        try:
            m = _dns(tmp2)
            if m is not None:
                score += (5.0 - m) * 2.0    # MOS 5 最高 → 罚分 0~8，次序项
                parts.append(f"mos={m:.2f}")
        finally:
            try:
                tmp2.unlink()
            except OSError:
                pass
    except Exception:  # noqa: BLE001
        parts.append("dns=skip")
    if rms is not None and rms < 0.03:
        score += 50.0                       # 静音塌缩一票重罚
        parts.append("silent")
    return score, " ".join(parts)


def infer_best_of_n(settings: dict, exp: str, *, text: str, ref_wav: str,
                    prompt_text: str, text_lang: str = "ja",
                    prompt_lang: str = "ja", log_cb=None, weights: dict | None = None,
                    seed: int = -1, n: int = 3, exclaim: bool = False, **kw) -> bytes:
    """Best-of-N 择优合成：同一文本生成 n 个不同 seed 的候选，用 CER+DNSMOS
    打分取最优。对付两类采样运气翻车——短句塌缩、近音崩坏（「餌」→「箸大佐」）。
    n=1 或打分栈全不可用时退化为单次 infer（首个候选），行为与从前一致。
    任何单候选合成失败只丢弃该候选，n 个全失败 → 抛最后一个异常。

    ``exclaim=True``：感叹句专用采样档（t=0.85/k=15，2026-10-02 扫描实测
    CER 均值 23.6% vs 默认档 28.2%，3 seed 内未达标率 0% vs 默认 20%）。"""
    log_cb = log_cb or (lambda s: None)
    if n <= 1:
        return _infer_direct(settings, exp, text=text, ref_wav=ref_wav,
                             prompt_text=prompt_text, text_lang=text_lang,
                             prompt_lang=prompt_lang, log_cb=log_cb,
                             weights=weights, seed=seed, **kw)
    import random as _random

    base = seed if seed >= 0 else _random.randint(0, 2**32 - 1)
    best: tuple[float, bytes, str] | None = None
    last_exc: Exception | None = None
    for i in range(n):
        s = (base + i * 7919) % 4294967296   # 素数步长，跨候选不共振
        call_kw = dict(kw)
        if exclaim:
            call_kw["temperature"] = 0.85    # 感叹专用档覆盖调用方传入值
        try:
            wav = _infer_direct(settings, exp, text=text, ref_wav=ref_wav,
                                prompt_text=prompt_text, text_lang=text_lang,
                                prompt_lang=prompt_lang, log_cb=log_cb,
                                weights=weights, seed=s, **call_kw)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log_cb(f"候选 {i + 1}/{n} 合成失败：{str(exc)[:120]}")
            continue
        score, why = _score_candidate(wav, text, text_lang)
        log_cb(f"候选 {i + 1}/{n} seed={s} 得分 {score:.1f}（{why}）")
        if best is None or score < best[0]:
            best = (score, wav, why)
        if score <= 0.01:                    # 满分候选没必要烧剩余次数
            break
    if best is None:
        raise last_exc or RuntimeError("全部候选合成失败")
    log_cb(f"择优完成（{best[2]}）")
    return best[1]

def loudnorm_wav(wav_bytes: bytes, *, target_i: float = -16.0) -> bytes:
    """合成音频响度归一（EBU R128 loudnorm 单遍）。

    GPT-SoVITS 输出响度随 ref/采样波动（实测 MOS 低分条目常见于响度异常），
    统一拉到 target LUFS 让批量导出的音频听感一致。ffmpeg 不可用或失败时
    原样返回（不阻塞合成主链）。"""
    import os as _os

    try:
        from app.config import find_ffmpeg
        ff = find_ffmpeg()
    except Exception:  # noqa: BLE001
        return wav_bytes
    flags = subprocess.CREATE_NO_WINDOW if _os.name == "nt" else 0
    try:
        p = subprocess.run(
            [ff, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-af", f"loudnorm=I={target_i}:TP=-1.5:LRA=11",
             "-ar", "32000", "-ac", "1", "-f", "wav", "pipe:1"],
            input=wav_bytes, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=flags, timeout=120)
        if p.returncode == 0 and len(p.stdout) > 44:
            return p.stdout
    except Exception:  # noqa: BLE001
        pass
    return wav_bytes


# ── 导出/预处理指纹（断点防护：文本/源/list/版本任一变化 → 重导出） ──
_EXPORT_MARKER = ".vc_export_done.json"


def export_signature(settings: dict, exp: str, segs: list, sources: dict, *,
                     speaker: str = "", language: str = "ja",
                     val_ratio: float = 0.0, min_score: float = 0.0) -> str:
    """导出输入的确定性指纹：片段集合 + 源音频内容指纹 + 导出参数。

    文本/边界/评分/锁定/语言任一变化、或源 wav 被重新生成都改变指纹 → 重导出；
    全链重跑而数据未动 → 指纹命中。
    """
    h = hashlib.sha256()
    for seg in sorted(segs, key=lambda x: (x.item_id, x.start, x.end)):
        h.update(f"|{seg.item_id}|{seg.start:.3f}|{seg.end:.3f}|{seg.text}"
                 f"|{seg.language}|{seg.score}|{seg.locked}".encode("utf-8"))
    for item_id in sorted(sources):
        p = sources[item_id]
        if p and Path(p).exists():
            hh = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    hh.update(chunk)
            h.update(f"|src:{item_id}:{hh.hexdigest()}".encode("utf-8"))
        else:
            h.update(f"|src:{item_id}:<missing>".encode("utf-8"))
    h.update(f"|v={settings.get('version')}|spk={speaker}|lang={language}"
             f"|val={val_ratio}|min_score={min_score}".encode("utf-8"))
    return h.hexdigest()[:16]


def export_up_to_date(settings: dict, exp: str, sig: str) -> bool:
    """指纹命中且 list.txt 引用的 wav 全部还在 → 跳过重导出。"""
    expd = exp_dir(settings, exp)
    m = expd / _EXPORT_MARKER
    if not m.exists() or not (expd / "list.txt").exists():
        return False
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
    except Exception:
        return False
    if data.get("sig") != sig:
        return False
    try:
        for ln in (expd / "list.txt").read_text(encoding="utf-8").splitlines():
            wav = ln.split("|", 1)[0]
            if wav and not Path(wav).exists():
                return False
    except Exception:
        return False
    return True


def mark_export_done(settings: dict, exp: str, sig: str, count: int) -> None:
    expd = exp_dir(settings, exp)
    (expd / _EXPORT_MARKER).write_text(json.dumps(
        {"sig": sig, "count": count, "time": time.time()}), encoding="utf-8")


def preprocess_signature(settings: dict, exp: str) -> str:
    """预处理输入指纹：list.txt 内容 + 版本/预训练模型路径。"""
    h = hashlib.sha256()
    expd = exp_dir(settings, exp)
    lf = expd / "list.txt"
    h.update(lf.read_bytes() if lf.exists() else b"<no-list>")
    version = settings.get("version") or "v2"
    h.update(f"|v={version}".encode("utf-8"))
    try:
        h.update(f"|s2g={_s2_pretrained_s2g(settings, version)}".encode("utf-8"))
    except Exception:
        pass
    return h.hexdigest()[:16]


def preprocess_up_to_date(settings: dict, exp: str) -> bool:
    """list 未变（指纹命中）+ 产物齐全（2/6 与 v2Pro 系 7-sv_cn）→ 跳过。"""
    expd = exp_dir(settings, exp)
    m = expd / ".vc_preprocess_done.json"
    if not m.exists():
        return False
    try:
        data = json.loads(m.read_text(encoding="utf-8"))
    except Exception:
        return False
    if data.get("sig") != preprocess_signature(settings, exp):
        return False
    need = [expd / "2-name2text.txt", expd / "6-name2semantic.tsv"]
    if (settings.get("version") or "v2") in ("v2Pro", "v2ProPlus"):
        need.append(expd / "7-sv_cn")
    for p in need:
        if not p.exists():
            return False
    return True


def mark_preprocess_done(settings: dict, exp: str) -> None:
    expd = exp_dir(settings, exp)
    (expd / ".vc_preprocess_done.json").write_text(json.dumps(
        {"sig": preprocess_signature(settings, exp),
         "time": time.time()}), encoding="utf-8")


# ── S1 断点防护：数据指纹变化 → 归档旧断点（防新数据被旧 epoch 续训跳过） ──
def _archive_stale_checkpoints(settings: dict, exp: str, log_cb=None) -> None:
    """export_signature 与断点目录里记录的不一致时，把旧断点目录改名归档。

    实测事故：CD01 定稿重训，S2 从 epoch16 立即 done——新数据被旧断点
    「续训」到旧 epoch 数后直接结束，新数据一口没吃。
    """
    import shutil as _sh
    version = settings.get("version") or "v2"
    expd = exp_dir(settings, exp)
    fp_file = expd / f".vc_train_fp_{version}"
    sig_src = expd / _EXPORT_MARKER
    cur = ""
    if sig_src.exists():
        try:
            cur = json.loads(sig_src.read_text(encoding="utf-8")).get("sig") or ""
        except Exception:
            cur = ""
    if not cur:
        return
    prev = fp_file.read_text(encoding="utf-8").strip() if fp_file.exists() else ""
    if prev == cur:
        return
    if prev:
        for d in (expd / f"logs_s2_{version}",
                  expd / ("logs_s1" if version == "v1" else f"logs_s1_{version}")):
            if Path(d).exists():
                dst = Path(str(d) + "_stale_" + time.strftime("%Y%m%d%H%M%S"))
                _sh.move(str(d), str(dst))
                if log_cb:
                    log_cb(f"数据指纹变化：旧断点归档 → {dst.name}")
    fp_file.write_text(cur, encoding="utf-8")


# ── GPT-SoVITS WebUI 快捷启动 ─────────────────────────────
WEBUI_PORT = 9874
_webui_proc = None


def webui_port(settings: dict) -> int:
    return int(settings.get("webui_port") or WEBUI_PORT)


def webui_running(settings: dict) -> bool:
    """句柄活着 或 端口有响应 → 运行中。"""
    global _webui_proc
    if _webui_proc is not None and _webui_proc.poll() is None:
        return True
    import socket as _socket
    with _socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex(("127.0.0.1", webui_port(settings))) == 0


def start_webui(settings: dict, *, log_cb=None) -> dict:
    """起 GPT-SoVITS 自带 webui（训练页快捷入口）；已在运行直接返回地址。"""
    global _webui_proc
    port = webui_port(settings)
    url = f"http://127.0.0.1:{port}/"
    if webui_running(settings):
        return {"url": url, "already": True, "ready": True}
    root = require_root(settings)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    log_cb = log_cb or (lambda s: None)
    log_cb("启动 GPT-SoVITS WebUI…")
    env = dict(os.environ)
    if settings.get("python"):
        py_dir = str(Path(settings["python"]).resolve().parent)
        env["PATH"] = py_dir + os.pathsep + env.get("PATH", "")
    _webui_proc = subprocess.Popen(
        [settings["python"], "webui.py", "--port", str(port)],
        cwd=str(root), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags)
    return {"url": url, "already": False, "ready": False}


def stop_webui() -> bool:
    global _webui_proc
    if _webui_proc is None:
        return False
    try:
        _webui_proc.terminate()
        _webui_proc.wait(timeout=8)
    except Exception:
        try:
            _webui_proc.kill()
        except Exception:
            pass
    _webui_proc = None
    return True


# ── 训练子进程守护：显存预检 + 杀进程树 ────────────────────
def _vram_free_mib():
    """本机（GPU 0）空闲显存 MiB；pynvml 不可用/无 GPU 时返回 None（跳过预检）。"""
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            m = pynvml.nvmlDeviceGetMemoryInfo(pynvml.nvmlDeviceGetHandleByIndex(0))
            return int(m.free / (1024 * 1024))
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        return None


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _check_vram_for_training(label: str, *, min_free_mib=None, retries: int = 3) -> None:
    """起跑前显存预检：桌面侧消耗把空闲显存挤到阈值以下时，训练大概率在
    若干 epoch 后硬死——宁可现在明确报错。阈值默认 8GB（VC_TRAIN_VRAM_MIN_MIB
    可调）；低于阈值时重试（驱动回收/瞬时占用误判），N 次仍低才拒绝。"""
    import time as _t

    thr = min_free_mib if min_free_mib is not None else _int_env("VC_TRAIN_VRAM_MIN_MIB", 8192)
    free = None
    for attempt in range(1, retries + 1):
        free = _vram_free_mib()
        if free is None:
            return  # 无 GPU/pynvml 不可用：跳过（CPU 环境测试友好）
        if free >= thr:
            return
        if attempt < retries:
            _t.sleep(2.0)
    raise RuntimeError(
        f"{label} 显存预检失败：空闲 {free} MiB < 阈值 {thr} MiB。"
        "请关闭占显存的程序（游戏/壁纸引擎/残留训练进程）后重试。")


def _kill_tree(proc) -> None:
    """杀掉整个进程树。训练壳脚本内部 mp.spawn 出真正的训练子进程——
    proc.kill() 只杀壳，持 15GB 显存的孙进程会变孤儿继续跑。Windows 用 taskkill /T。"""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        proc.kill()

# ── 预处理产物清单（Mac 分流解包后的完整性校验；7-sv_cn 由调用方按版本附加） ──
_PREPROCESS_PRODUCTS = ["4-cnhubert", "5-wav32k", "6-name2semantic.tsv"]
