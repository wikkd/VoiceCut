#!/usr/bin/env bash
# mac_gsv_deploy.sh — 把 GPT-SoVITS（代码 + 步骤 2/3 所需预训练模型）部署到
# Mac worker，供 worker_mac.py 的 preprocess job 使用。幂等，可重复执行。
#
# 用法（Windows Git Bash，仓库根）：
#     bash scripts/mac_gsv_deploy.sh            # 全量：代码+模型+依赖+重启+验证
#     bash scripts/mac_gsv_deploy.sh --skip-models   # 只同步代码/依赖/重启（模型已就位时）
#
# 部署内容：
#   1. GPT-SoVITS 代码（GPT_SoVITS/ 除 pretrained_models、tools/、config.py）
#      → ~/vc-deploy/GPT-SoVITS/
#   2. 预训练模型 chinese-hubert-base + gsv-v2final-pretrained（约 580MB）。
#      步骤 1 的 chinese-roberta-wwm-ext-large 不部署（步骤 1 留 Windows，
#      其 text 前端依赖 pyopenjtalk 在 Mac 构建风险高）。
#   3. Mac venv 补装 transformers/librosa/scipy/soundfile/tqdm。
#   4. 重启 worker daemon（launchctl kickstart，需 sudo）并验证 /health
#      的 gptsovits.tag 与本机脚本指纹一致。
set -euo pipefail

MAC_USER="shuangyuexingxun"
MAC_HOST="192.168.137.243"
MAC="${MAC_USER}@${MAC_HOST}"
KEY="$HOME/.ssh/voicecut_mac"
SSH_OPTS=(-i "$KEY" -o StrictHostKeyChecking=no -o IdentitiesOnly=yes
          -o BatchMode=yes -o ConnectTimeout=8)
REPO="$(cd "$(dirname "$0")/.." && pwd)"
GSV_ROOT="$REPO/GPT-SoVITS"
MAC_DIR="~/vc-deploy/GPT-SoVITS"
SKIP_MODELS=0
[[ "${1:-}" == "--skip-models" ]] && SKIP_MODELS=1

log() { echo "[gsv-deploy] $*"; }
sshmac() { ssh "${SSH_OPTS[@]}" "$MAC" "$@"; }

[[ -d "$GSV_ROOT" ]] || { log "本机 GPT-SoVITS 不存在: $GSV_ROOT"; exit 1; }
[[ -f "$KEY" ]] || { log "ssh key 不存在: $KEY"; exit 1; }
sshmac 'mkdir -p ~/vc-deploy/GPT-SoVITS/GPT_SoVITS/pretrained_models'

# 0) Mac 磁盘余量检查（全量需约 2GB）
if [[ $SKIP_MODELS -eq 0 ]]; then
  AVAIL=$(sshmac "df -k ~ | awk 'NR==2 {print \$4}'")
  if (( AVAIL < 2 * 1024 * 1024 )); then
    log "Mac 磁盘余量不足（$((AVAIL / 1024))MB < 2GB），中止"; exit 1
  fi
  log "Mac 磁盘余量 $((AVAIL / 1024 / 1024))GB，OK"
fi

# 1) 代码同步（GPT_SoVITS 源码 + tools + config.py；排除模型/缓存/产物）
log "同步代码 → $MAC_DIR"
tar -C "$GSV_ROOT" --exclude='GPT_SoVITS/pretrained_models' \
    --exclude='__pycache__' --exclude='*.pyc' \
    -czf - GPT_SoVITS tools config.py \
  | ssh "${SSH_OPTS[@]}" "$MAC" "tar -C $MAC_DIR -xzf -"

# 1b) worker 自身代码（worker_mac.py + app/，含新的 preprocess runner）
log "同步 worker 代码 → ~/vc-deploy/voicecut"
tar -C "$REPO" --exclude='__pycache__' --exclude='*.pyc' \
    -czf - app worker_mac.py \
  | ssh "${SSH_OPTS[@]}" "$MAC" "tar -C ~/vc-deploy/voicecut -xzf -"

PYEXE="$REPO/.venv/Scripts/python.exe"

# 2) 预训练模型（hubert + s2G v2）
if [[ $SKIP_MODELS -eq 0 ]]; then
  log "同步预训练模型（chinese-hubert-base + gsv-v2final-pretrained，约 580MB）…"
  tar -C "$GSV_ROOT/GPT_SoVITS/pretrained_models" -czf - \
      chinese-hubert-base gsv-v2final-pretrained \
    | ssh "${SSH_OPTS[@]}" "$MAC" "tar -C $MAC_DIR/GPT_SoVITS/pretrained_models -xzf -"
fi

# 3) Mac venv 依赖：**离线** wheel 安装（pf 默认拒绝出站，Mac 无外网）。
#    wheel 来源（Windows 侧预下载后 scp，已就位于 ~/vc-deploy/mac_wheels*）：
#      uv-python -m pip download --dest %TMP%\mac_wheels2 \
#        --platform macosx_14_0_arm64 --python-version 3.12 --abi cp312 \
#        --only-binary=:all: transformers librosa
#      ... --no-deps 补齐闭包：ffmpeg-python future typer typer-slim shellingham \
#          x-transformers einx loguru optree torch-einops-utils \
#          "tokenizers==0.22.0"(abi3,11_0) "huggingface-hub==0.36.0" \
#          "transformers==4.57.6"(与 Windows GPT-SoVITS venv 对齐，5.x 会按
#           checkpoint fp16 加载 hubert 致 dtype 冲突)
log "离线安装 Mac venv 依赖（transformers 4.57.6 / librosa / ffmpeg-python / x-transformers）…"
sshmac "~/vc-deploy/venv/bin/pip install -q --no-index \
    --find-links ~/vc-deploy/wheels-prep --find-links ~/vc-deploy/mac_wheels2 \
    --find-links ~/vc-deploy/mac_wheels3 \
    \"transformers==4.57.6\" \"huggingface-hub==0.36.0\" \"tokenizers==0.22.0\" \
    librosa ffmpeg-python x-transformers" \
  || { log "pip 离线安装失败——确认 ~/vc-deploy/mac_wheels* 已就位"; exit 1; }

# 4) 重启 worker daemon（加载新 worker_mac.py / _RUNNERS）
log "重启 worker daemon…"
sshmac "echo '200711' | sudo -S launchctl kickstart -k system/com.voicecut.worker" \
  >/dev/null 2>&1 || { log "kickstart 失败（sudo/launchctl）"; exit 1; }
sleep 6

# 5) 验证：/health 的 gptsovits.tag 与本机脚本指纹一致（worker 预热可达数十秒）
log "等待 worker 就绪并验证 /health gptsovits 块…"
HEALTH=""
for _ in $(seq 1 36); do
  HEALTH=$(sshmac "curl -s --max-time 5 127.0.0.1:8766/health" 2>/dev/null || true)
  case "$HEALTH" in \{*) break ;; esac
  sleep 5
done
LOCAL_TAG=$("$PYEXE" - "$GSV_ROOT" <<'EOF'
import hashlib, sys
from pathlib import Path
pd = Path(sys.argv[1]) / "GPT_SoVITS" / "prepare_datasets"
h = lambda n: hashlib.sha256((pd / n).read_bytes()).hexdigest()[:12]
print(f"{h('2-get-hubert-wav32k.py')}:{h('3-get-semantic.py')}")
EOF
)
HEALTH="$HEALTH" LOCAL_TAG="$LOCAL_TAG" "$PYEXE" - <<'EOF'
import json, os, sys
g = (json.loads(os.environ["HEALTH"]).get("gptsovits") or {})
local = os.environ["LOCAL_TAG"]
print(f"[gsv-deploy] Mac tag = {g.get('tag')!r}  本机 tag = {local!r}")
print(f"[gsv-deploy] models = {g.get('models')}  steps = {g.get('steps')}")
ok = bool(g.get("tag")) and g["tag"] == local \
    and all((g.get("models") or {}).get(k) for k in ("hubert", "s2g"))
print("[gsv-deploy] " + ("OK 验证通过：预处理分流可用" if ok
      else "FAIL 验证失败：tag/模型不一致，路由将拒绝（走本地）"))
sys.exit(0 if ok else 1)
EOF
log "完成。"
