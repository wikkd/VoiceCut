"""任务自动恢复：服务异常退出后，下次启动把带重跑载荷的未完成任务重新提交。

链路：路由 ``tasks.submit(..., resume={...})`` 持久化 JSON 载荷（tasks 表的
``resume_json`` 列）→ 重启时 ``_recover_interrupted`` 把残留 pending/running
标记为 interrupted → ``resume_interrupted`` 按 kind 从注册表重建同参任务
（新 task id，旧 id 留作 interrupted 历史）。

不在注册表里的 kind（import 下载 / denoise / separate 等有外部副作用或会
产生重复产物的任务）不自动恢复，仅记日志——宁可让用户手动重跑，也不冒
重复下载/重复产物的险。重跑载荷随新任务再次持久化：连续多次崩溃也不丢。
"""
from __future__ import annotations

from typing import Callable

#: kind -> 重建函数 (ctx, payload) -> 新 task_id（返回 None/None 表示放弃）
_REGISTRY: dict[str, Callable] = {}


def _h(kind: str):
    def _reg(fn: Callable) -> Callable:
        _REGISTRY[kind] = fn
        return fn
    return _reg


@_h("speakers")
def _resume_speakers(c, p: dict):
    from app.web import projects as projects_mod

    if p.get("item_id"):
        return c.tasks.submit(projects_mod._speakers_worker, c, p["item_id"],
                              gpu_small=True, kind="speakers", resume=p)
    tid = c.tasks.submit(projects_mod._project_speakers_worker, c,
                         p["project_id"], bool(p.get("reset")),
                         gpu_small=True, kind="speakers", resume=p)
    c.auto_analyze_tasks[p["project_id"]] = tid
    return tid


@_h("gapscan")
def _resume_gapscan(c, p: dict):
    from app.web import projects as projects_mod

    # use_cpu_embed 是「缓存冷暖」的路由决策，恢复时按当前状态重算而非沿用
    warm = projects_mod._emb_cache_warm(c, p["project_id"])
    return c.tasks.submit(
        projects_mod._speakers_gapscan_worker, c, p["project_id"],
        float(p.get("min_dur") or 0.6), float(p.get("max_dur") or 15.0),
        float(p.get("bind_thr") or 0.80), float(p.get("bind_margin") or 0.05),
        int(p.get("limit") or 40), use_cpu_embed=warm,
        gpu_small=not warm, kind="gapscan", resume=p)


@_h("absorb")
def _resume_absorb(c, p: dict):
    from app.web import projects as projects_mod

    return c.tasks.submit(projects_mod._speakers_absorb_worker, c,
                          p["project_id"], p.get("samples") or [],
                          gpu=False, kind="absorb", resume=p)


@_h("rescan")
def _resume_rescan(c, p: dict):
    from app.web import projects as projects_mod

    warm = projects_mod._emb_cache_warm(c, p["project_id"])
    return c.tasks.submit(projects_mod._speakers_rescan_worker, c,
                          p["project_id"], p.get("samples") or [],
                          use_cpu_embed=warm, gpu_small=not warm,
                          kind="rescan", resume=p)


@_h("feedback")
def _resume_feedback(c, p: dict):
    from app.web import projects as projects_mod

    warm = projects_mod._emb_cache_warm(c, p["project_id"])
    return c.tasks.submit(projects_mod._speakers_feedback_worker, c,
                          p["project_id"], p.get("samples") or [],
                          use_cpu_embed=warm, gpu_small=not warm,
                          kind="feedback", resume=p)


@_h("transcribe")
def _resume_transcribe(c, p: dict):
    from app.web import media as media_mod

    item = c.store.get(p.get("item_id"))
    if item is None or not item.wav_path:
        return None
    return c.tasks.submit(media_mod._transcribe_worker, c, item,
                          p.get("segs") or [], p.get("model") or "medium",
                          gpu=True, kind="transcribe", resume=p)


@_h("subs")
def _resume_subs(c, p: dict):
    from app.web import subtitles as subtitles_mod

    item = c.store.get(p.get("item_id"))
    if item is None or not item.wav_path:
        return None
    return c.tasks.submit(subtitles_mod._subs_generate_worker, c, item,
                          p.get("model") or "medium",
                          gpu=True, kind="subs", resume=p)


@_h("train")
def _resume_train(c, p: dict):
    if p.get("auto"):
        from app.web import projects as projects_mod

        return c.tasks.submit(projects_mod._auto_role_worker, c,
                              p["project_id"], p.get("role") or {},
                              gpu=True, kind="train", resume=p)
    from app.web import training as training_mod

    role = p.get("role") or {}
    with c.training_lock:
        c.training_tasks[role.get("id")] = "pending"
    try:
        tid = c.tasks.submit(training_mod._training_worker, c,
                             p["project_id"], role,
                             p.get("stages") or {}, p.get("opts") or {},
                             gpu=True, kind="train", resume=p)
    except Exception:
        with c.training_lock:
            c.training_tasks.pop(role.get("id"), None)
        raise
    # 必须把 pending 占位换成真实 task id：worker 的 finally 按
    # ``training_tasks[role_id] == tid`` 清锁，占位残留会让锁永远泄漏，
    # 「开始训练」按钮从此显示训练中不可点。
    with c.training_lock:
        if c.training_tasks.get(role.get("id")) == "pending":
            c.training_tasks[role.get("id")] = tid
    return tid


def resume_interrupted(c) -> list[str]:
    """把上次中断的可恢复任务重新提交一遍。返回 ``kind:new_task_id`` 列表。"""
    rows = c.tasks.interrupted_resume_payloads()
    resumed: list[str] = []
    for row in rows:
        handler = _REGISTRY.get(row["kind"])
        if handler is None:
            c.log.info("任务 %s(%s) 不支持自动恢复，跳过", row["id"], row["kind"])
            continue
        try:
            tid = handler(c, row["payload"])
        except Exception as exc:  # noqa: BLE001  单个恢复失败不拖垮其余
            c.log.warning("任务 %s(%s) 恢复失败: %s", row["id"], row["kind"], exc)
            continue
        if tid:
            resumed.append(f"{row['kind']}:{tid}")
            c.tasks.mark_resumed(row["id"], tid)  # 旧行转 cancelled，防下次重启再捞回
            c.log.info("已恢复中断任务 %s(%s) → 新任务 %s", row["id"], row["kind"], tid)
    return resumed
