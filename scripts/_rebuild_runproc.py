# -*- coding: utf-8 -*-
"""重建 _run_proc：轮询取消版（静默子进程也能被及时取消）。"""
p = "app/gptsovits.py"
s = open(p, encoding="utf-8").read()

old = '''    assert proc.stdout is not None
    for line in proc.stdout:
        if cancelled_cb and cancelled_cb():
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            proc.wait()
            raise TaskCancelled()
        line = line.rstrip("\\n")
        if line.strip():
            log_cb(line)
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"{label} 失败（exit={proc.returncode}）")
    log_cb(f"== {label} 完成 ==")'''

new = '''    assert proc.stdout is not None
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
    log_cb(f"== {label} 完成 ==")'''

# 旧 _run_proc 里 Popen 在循环前已建（含 env），重建后 Popen 移进 new 段——
# 需要把旧 Popen 段删掉（否则双 Popen）。
old_popen = '''    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )
'''
if old in s:
    s = s.replace(old, new)
    # 去掉旧 Popen（new 段里已含）
    s = s.replace(old_popen + "\n    assert proc.stdout is not None\n    # 取消不依赖",
                  "\n    # 取消不依赖", 1) if old_popen + "\n    assert" in s else s
    open(p, "w", encoding="utf-8").write(s)
    print("replaced ok")
else:
    print("OLD NOT FOUND — 打印实际内容排查")
    i = s.index("def _run_proc")
    print(s[i:i + 1800])
