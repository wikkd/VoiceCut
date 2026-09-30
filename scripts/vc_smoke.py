"""vc-smoke — 起一次性 VoiceCut 实例，用 vc.py 跑全链路场景后销毁。

目的：补上 pytest（进程内、不经过真实 HTTP）与浏览器 e2e（GUI、碰运行中
实例）之间缺的集成层——**真实服务进程 + 真实 HTTP + 任务编排**，且全程
不碰用户在 8765 的实例（临时 workdir + 随机端口，测完即毁）。

场景链（每步都经 CLI 子进程，等价于 agent 实际调用方式）：
    1  status                    健康检查
    2  projects                  读默认项目
    3  create-project            建场景项目
    4  settings off + 核对       关 auto_analyze（防自动分析链误触发）
    5  import --wait             合成 wav → 导入 → 等任务 → 拿 item_id
    6  items -p                  素材落库
    7  subs 上传                 SRT 绑定
    8  subs 查看                 字幕可读回
    9  settings on + 核对        开关回环
    10 delete-item / items       回收站
    11 restore-item / items      恢复
    12 wait 未知任务             负例：应退出码 1

用法:
    .venv/Scripts/python.exe scripts/vc_smoke.py            # 全链路
    .venv/Scripts/python.exe scripts/vc_smoke.py --keep     # 保留现场（排查用）
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEALTH_WAIT = 90.0


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def make_wav(path: Path, seconds: float = 1.5, rate: int = 16000) -> None:
    """stdlib wave 合成 440Hz 正弦波（不需要 ffmpeg）。"""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            v = int(12000 * math.sin(2 * math.pi * 440 * i / rate))
            frames += struct.pack("<h", v)
        w.writeframes(bytes(frames))


SRT = "1\r\n00:00:00,000 --> 00:00:01,000\r\nスモーク試験の第一段落\r\n\r\n" \
      "2\r\n00:00:01,000 --> 00:00:01,500\r\nふたつ目\r\n"


class Runner:
    """CLI 子进程跑 step：stdout 收 JSON，非零退出码抛错。"""

    def __init__(self, base: str) -> None:
        self.base = base

    def run(self, *args: str, expect: int = 0) -> tuple[int, str]:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "vc.py"), "--base", self.base, *args],
            capture_output=True, text=True, encoding="utf-8", timeout=600,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if proc.returncode != expect:
            raise AssertionError(
                f"退出码 {proc.returncode}（期望 {expect}）\n"
                f"  命令: vc {' '.join(args)}\n"
                f"  stdout: {proc.stdout.strip()[:500]}\n"
                f"  stderr: {proc.stderr.strip()[:500]}")
        return proc.returncode, proc.stdout

    def json(self, *args: str, expect: int = 0) -> dict | list:
        _, out = self.run("--json", *args, expect=expect)
        return json.loads(out)


def wait_health(proc: subprocess.Popen, base: str, log: Path) -> None:
    deadline = time.time() + HEALTH_WAIT
    url = f"{base}/api/health"
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = log.read_text("utf-8", "replace")[-2000:]
            raise SystemExit(f"服务进程提前退出（code={proc.returncode}）。\n日志尾部:\n{tail}")
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:  # noqa: BLE001  还没起来，继续等
            pass
        time.sleep(0.4)
    proc.terminate()
    raise SystemExit(f"{HEALTH_WAIT:.0f}s 内健康检查未通过: {url}")


def main() -> int:
    ap = argparse.ArgumentParser(description="vc-smoke 一次性实例全链路场景")
    ap.add_argument("--keep", action="store_true", help="保留临时目录与日志（排查用）")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="vc-smoke-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log = tmp / "server.log"

    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "VC_IDLE_EVOLVE_MIN": "0"}
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "voicecut.py"), "--port", str(port),
         "--no-browser", "--no-reload", "--workdir", str(tmp)],
        stdout=log.open("wb"), stderr=subprocess.STDOUT, env=env)

    results: list[tuple[str, bool, str]] = []
    try:
        wait_health(proc, base, log)
        cli = Runner(base)
        wav = tmp / "sine.wav"
        srt = tmp / "sine.srt"

        def step(name: str, fn):
            try:
                note = fn() or ""
                results.append((name, True, note))
                print(f"  ✓ {name}  {note}")
                return True
            except Exception as e:  # noqa: BLE001
                results.append((name, False, str(e)))
                print(f"  ✗ {name}\n    {e}")
                return False

        print(f"[vc-smoke] 实例 {base}  workdir {tmp}")
        pid_holder: dict = {}
        item_holder: dict = {}

        def do_import() -> str:
            make_wav(wav)
            r = cli.json("import", str(wav), "-p", pid_holder["pid"], "--wait")
            item = r["result"]["item_id"]
            item_holder["item"] = item
            return f"item={item}"

        def do_subs_upload() -> str:
            # newline="" 保持 CRLF 原样（write_text 默认会把 \n 再译成 \r\n → \r\r\n）
            with open(srt, "w", encoding="utf-8", newline="") as f:
                f.write(SRT)
            r = cli.json("subs", item_holder["item"], str(srt))
            return f"{r['count']} 条"

        ok = step("status 健康检查", lambda: (cli.run("status"), "")[1])
        ok = ok and step("projects 读列表", lambda: (
            lambda ps: f"默认项目 {ps[0]['id']} ({ps[0]['item_count']} items)")(
            cli.json("projects")))
        ok = ok and step("create-project", lambda: (
            lambda r: pid_holder.update(pid=r["id"]) or f"pid={r['id']}")(
            cli.json("create-project", "vc-smoke-场景项目")))
        ok = ok and step("settings auto-analyze=off + 核对", lambda: (
            cli.run("settings", pid_holder["pid"], "auto-analyze=off"),
            _check_flag(cli, pid_holder["pid"], "auto_analyze", False))[1])
        ok = ok and step("import --wait", do_import)
        ok = ok and step("items -p 落库核对", lambda: (
            lambda items: f"{len(items)} 条" if len(items) == 1
            else (_ for _ in ()).throw(AssertionError(f"期望 1 条，实得 {len(items)}")))(
            cli.json("items", "-p", pid_holder["pid"])))
        ok = ok and step("subs 上传 SRT", do_subs_upload)
        ok = ok and step("subs 查看回读", lambda: (
            lambda r: f"{len(r['subs'])} 条" if len(r.get("subs") or []) == 2
            else (_ for _ in ()).throw(AssertionError("回读字幕应为 2 条")))(
            cli.json("subs", item_holder["item"])))
        ok = ok and step("settings auto-analyze=on + 核对", lambda: (
            cli.run("settings", pid_holder["pid"], "auto_analyze=on"),
            _check_flag(cli, pid_holder["pid"], "auto_analyze", True))[1])
        ok = ok and step("delete-item → 回收站", lambda: (
            cli.run("delete-item", item_holder["item"]),
            _count_items(cli, pid_holder["pid"], 0))[1])
        ok = ok and step("restore-item → 恢复", lambda: (
            cli.run("restore-item", item_holder["item"]),
            _count_items(cli, pid_holder["pid"], 1))[1])
        ok = ok and step("wait 未知任务（负例，期望退出码 1）", lambda: (
            cli.run("wait", "task-nonexistent", "--timeout", "2", expect=1),
            "")[1])

        all_ok = ok
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if args.keep:
            print(f"[vc-smoke] 现场保留: {tmp}（服务日志 {log.name}）")
        else:
            for _ in range(5):
                try:
                    shutil.rmtree(tmp, ignore_errors=False)
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in results if not r[1]]
    print(f"\n[vc-smoke] {'全部通过' if all_ok else '存在失败'}："
          f"{len(results) - len(failed)}/{len(results)} 步"
          + (f"，失败: {', '.join(r[0] for r in failed)}" if failed else ""))
    return 0 if all_ok else 1


def _check_flag(cli: Runner, pid: str, key: str, want: bool) -> str:
    got = cli.json("project", pid).get(key)
    if got is not want:
        raise AssertionError(f"{key} 期望 {want}，实得 {got}")
    return f"{key}={got}"


def _count_items(cli: Runner, pid: str, want: int) -> str:
    got = len(cli.json("items", "-p", pid))
    if got != want:
        raise AssertionError(f"项目内素材期望 {want} 条，实得 {got} 条")
    return f"items={got}"


if __name__ == "__main__":
    sys.exit(main())
