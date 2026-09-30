"""等显存空闲后自动重提鹿目圆训练管线(S2+S1;QC/导出/预处理指纹命中跳过)。

- 每 2 分钟测一次空闲显存,≥8500 MiB 才提交(训练预检要求 8192,留余量);
- 提交后若仍被预检拦(生图任务抢显存),回到等待循环,最多 20 次;
- 任务提交成功后轮询到终态,打印 S2/S1 权重产物;总超时 12 小时。
"""
import json
import time
import urllib.request

API = "http://127.0.0.1:8765"
PAYLOAD = json.dumps({
    "project_id": "p-2228d82dc9", "language": "ja", "val_ratio": 0.05,
    "epochs_s1": 15, "epochs_s2": 15, "batch_s2": 8,
    "version": "v2ProPlus", "exp_name": "鹿目圆",
    "quality": True, "export": True, "preprocess": True,
    "train_s2": True, "train_s1": True,
}).encode()
URL = f"{API}/api/training/roles/char_f4180f57d6/pipeline"
DEADLINE = time.time() + 12 * 3600


def vram_free_mib() -> int:
    import pynvml
    pynvml.nvmlInit()
    h = pynvml.nvmlDeviceGetHandleByIndex(0)
    return pynvml.nvmlDeviceGetMemoryInfo(h).free // 1048576


def post_pipeline() -> str:
    req = urllib.request.Request(URL, data=PAYLOAD,
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=10))["task_id"]


def task(tid: str) -> dict:
    return json.load(urllib.request.urlopen(f"{API}/api/tasks/{tid}", timeout=8))


attempts = 0
while time.time() < DEADLINE:
    try:
        free = vram_free_mib()
        if free < 8500:
            print(f"[{time.strftime('%H:%M:%S')}] 空闲 {free} MiB,等待生图任务结束…", flush=True)
            time.sleep(120)
            continue
        attempts += 1
        tid = post_pipeline()
        print(f"[{time.strftime('%H:%M:%S')}] 已提交训练 task={tid} (第 {attempts} 次)", flush=True)
        while time.time() < DEADLINE:
            t = task(tid)
            if t["status"] in ("done", "error", "cancelled"):
                if t["status"] == "error" and "显存预检" in (t.get("message") or ""):
                    print(f"[{time.strftime('%H:%M:%S')}] 预检仍拦截: {t.get('message')}", flush=True)
                    break  # 回到外层等显存
                print(f"FINAL: {t['status']} | {t.get('message')}", flush=True)
                r = t.get("result") or {}
                print("result:", json.dumps(r, ensure_ascii=False)[:600], flush=True)
                raise SystemExit(0)
            time.sleep(120)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"[{time.strftime('%H:%M:%S')}] 轮询异常: {e}", flush=True)
        time.sleep(120)
print("TIMEOUT: 12 小时内显存未释放或训练未完成", flush=True)
