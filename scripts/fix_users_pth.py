"""一次性修复 GPT-SoVITS venv 的 users.pth：C: junction 路径改写为 D: 真实路径。

cwd（D:）与 import 到的模块（C: junction）跨盘符时，GPT-SoVITS 的
tools/i18n/i18n.py 里 os.path.relpath(__file__) 直接 ValueError——
预处理步骤 1 必挂。统一到 D: 真实路径后两边同盘。
"""
from pathlib import Path

base = r"D:\projects\ai-agent-test\GPT-SoVITS"
lines = [
    base,
    base + "/GPT_SoVITS/BigVGAN",
    base + "/tools",
    base + "/tools/asr",
    base + "/GPT_SoVITS",
    base + "/tools/uvr5",
]
p = Path(r"GPT-SoVITS\.venv\Lib\site-packages\users.pth")
bak = p.with_suffix(".pth.bak2")
bak.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(p.read_text(encoding="utf-8"))
