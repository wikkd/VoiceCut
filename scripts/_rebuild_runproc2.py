# -*- coding: utf-8 -*-
"""清理 _run_proc 的双 Popen：删旧 Popen 块（新块已含 PYTHONUNBUFFERED）。"""
p = "app/gptsovits.py"
s = open(p, encoding="utf-8").read()

old_block = '''    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(
        cmd, cwd=str(cwd), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )
    assert proc.stdout is not None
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
    assert proc.stdout is not None'''

new_block = '''    flags = 0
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
    assert proc.stdout is not None'''

assert old_block in s, "old block not found"
s = s.replace(old_block, new_block, 1)
open(p, "w", encoding="utf-8").write(s)
print("dedup ok")
