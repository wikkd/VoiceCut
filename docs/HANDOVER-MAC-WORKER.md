# 交接文档：双机离线算力扩展（Mac Worker）

> 状态快照日期：2026-09-26 23:4x（校园网第二次封禁已自动解除、Windows 已恢复上网、Mac 隔离复验完好之后）
> 本文档是「VoiceCut 双机离线算力扩展」专项的交接 / 开发说明 / 计划要求合一。项目本体契约见 `docs/DESIGN.md`、`docs/DEVELOPMENT.md`、`docs/TESTING.md`，本文不重复。

---

## 1. 交接摘要（进度快照）

> **2026-09-27 更新：专项 A-E 已全部实施并通过端到端验证**，见文末 §8 实施记录。
> 生产默认已放开（`VC_REMOTE` 默认 1）；用户 8765 实例重启一次后生效。

### ✅ 已完成（2026-09-27）

- **步骤 A pf 出站加固**：anchor 已生效（出站默认拒绝 + loopback/LAN/链路本地/组播白名单 + LAN 入站 22/8766 显式放行）；开机持久化 `/Library/LaunchDaemons/com.voicecut.pf`（boot 脚本拆分 `-f`/`-e`，绕开 `-ef` 卡死坑）。实测：外网断（curl 000）、SSH 稳定、LAN 出站通。
- **步骤 B worker**：`worker_mac.py` 部署于 `~/vc-deploy/voicecut/`，launchd 守护 `com.voicecut.worker`（KeepAlive + 开机自启 + 预热 torch/ECAPA）。双端 `/health` 验证通过（mps=true, embedder tag ECAPA）。
- **步骤 C 智能路由**：`app/remote.py`（RemoteClient + route_speakers/route_separate + embedder 空间门控）；`run_separation`/`generate_speakers_project` 接入远程优先/本地兜底钩子；`tasks.py` 加 `lane` 字段 + `backlog()`；db 迁移 v4。离线测试 10/10（tests/test_remote.py）。
- **步骤 D 端到端**：separate 经 Mac MPS 20s 素材 5.1s 完成、speakers 经 Mac 1.2s 出 192 维质心、embedder 门控与断 worker 兜底全过（scripts/e2e_remote.py，E2E PASS）。
- **步骤 E**：全量 pytest 326 passed（2 个失败为 trainprep/subtitles 在途工作的既有失败，与本专项无关，有 stash 对照验证）；ruff 本专项文件全绿。
- **自救看门狗**：`com.voicecut.watchdog`（root LaunchDaemon，心跳 45s 失效自动 `pfctl -d`，窗口标记在 /tmp，重启自动撤防）。

### 🔧 运行要点（新增，详见 §8）

- **生产实例（8765）必须以 ECAPA 钉住启动**，speakers 才会路由到 Mac（本机同时缓存了
  ERES2Net/ECAPA，不钉会解析成 ERES2Net → 与 Mac 空间不一致 → 门控正确回落本地）：
  `set VC_SPEAKER_MODEL=speechbrain/spkrec-ecapa-voxceleb && .venv\Scripts\python.exe voicecut.py --port 8765 --no-browser --no-reload`
  （2026-09-27 已按此重启；钉住同时使闲置进化 `strong_target()` 不再升级模型）。
- 重启 worker：`launchctl kickstart -k system/com.voicecut.worker`（需 sudo）。
- Mac 侧应用防火墙已放行 homebrew Python（3.12/3.14 framework 二进制）与 venv python——**新 Python 大版本升级后需重新 `--add`**。
- pf 修复记录：`set skip on lo0` 必须保留；anchor 中 LAN 入站 22/8766 的 pass 是 SSH 防锁死的关键。
- 生产自检脚本：`scripts/prod_routing_check.py`（建临时项目→导入→字幕→speakers→清理）。

### ⏳ 待办

- 观察路由在生产中的分流表现（separate 阈值已改为「存在真实积压即分流」
  `VC_REMOTE_SEPARATE_BACKLOG=1`，提交期预路由 + 执行期复核；Mac 双道并发=1
  是否合适待观察）。
- 可选：Mac 补装 rustc/cargo 后启用 vc-audio 扩展。

---

## 2. 要求与设计目的

### 2.1 项目本体契约（不可破坏）

- 本地离线的 GPT-SoVITS 训练集制作工具；纯浏览器 GUI（绑 `127.0.0.1:8765`，`voicecut.py:74`——这是「Mac 起服务」方案的由来）。
- **locked 人工成果任何自动流程不得覆盖**；识别/反馈写回只碰未 locked 字段。
- **声纹 `_voiceprint_gate` 跨模型空间守卫**：池 emb tag ≠ 当前 embedder 源 → 跳过声纹写，绝不把 A 空间嵌入并进 B 空间质心。→ 本专项引申出远程路由的 embedder 一致性门控（§4.4）。
- 处理模块（非 server.py）不 import flask、可单测；长任务后台执行 + 进度上报，禁止阻塞 HTTP 线程；路径一律 `Path`；导出 utf-8。
- 降噪保守默认；训练集导出遵守 GPT-SoVITS 规范。

### 2.2 双机专项用户拍板决策

| # | 决策 | 内容 | 理由 |
|---|---|---|---|
| 1 | Mac worker 职责 | **声纹 speakers + 人声分离 separate**；做一个**智能路由**：优先跑小任务，当主机大任务太多排队时也适当分担压力 | speakers 在 Mac 上有实测可用速度（MPS 1.76s/60s）；separate RTF 0.43 可作吞吐补充；transcribe **不上 Mac**（CPU RTF 0.15 vs Windows GPU 0.013，慢 11 倍，纯亏） |
| 2 | 通信方式 | **Mac 起 worker HTTP 服务**（监听 `192.168.137.243`，Windows 主动推任务+音频、拉回结果） | 不改 VoiceCut 的 127.0.0.1 绑定、不需要 Windows 提权；与校园网「只从 Windows 单终端出站」的隔离姿态兼容（Mac 服务只收 LAN 来包） |

### 2.3 环境约束（硬性）

- **校园网两次封禁**：释放 20:32:15、23:32:23。校园网只从 Windows 出站；**Mac 必须保持出站隔离**（方案与验证见 §6）。
- Mac 离线：无外网（2026-09-27 起唯一例外：**应用级 SOCKS5 代理**，见 §11——
  仅显式配代理的应用可用，后台流量仍被 pf 拦死）、DNS 黑洞、宿主 hosts 已屏蔽
  github/huggingface。新依赖仍走离线 wheels，模型只能走已拷贝缓存。
- Mac `ssh` 非交互 PATH 不含 `/opt/homebrew/bin` → worker 进程必须自己设 `PATH` 或 `FFMPEG_PATH`（`app/config.py::find_ffmpeg` 认 `FFMPEG_PATH` 环境变量）。
- Mac 无 rustc/cargo → `vc-audio` 扩展跳过（未向用户确认是否补装）。
- torchaudio 2.11 `torchaudio.load` 需要 torchcodec（未装）→ **一律用 soundfile**；demucs 的音频 IO 走 ffmpeg 子进程。

---

## 3. 环境与资产清单

### 3.1 双机

| 项 | Windows（主） | Mac（worker） |
|---|---|---|
| 角色 | VoiceCut 服务 + 单终端校园网出站 + GPU 算力 | 离线 worker，仅 LAN |
| 地址 | `192.168.137.1`（ICS 热点网关） | `192.168.137.243`（en0 手动 IP） |
| 机器名 | DESKTOP-ARLS1JF（热点 SSID `DESKTOP-ARLS1JF 8249`） | 用户 `shuangyuexingxun` |
| 服务 | `127.0.0.1:8765`（不改绑定） | 待建 worker `:8766` |
| GPU | RTX 5060 Ti (Blackwell)，ASR RTF 0.013 | Apple M3 Pro / 18GB / MPS |
| Python | D 盘 3.12.14 venv | `~/vc-deploy/venv`（python3.12） |
| ffmpeg | `D:/ffmpeg/ffmpeg.exe` | `/opt/homebrew/bin/ffmpeg` |

### 3.2 SSH / 传输模板

```bash
SSH='ssh -i ~/.ssh/voicecut_mac -o StrictHostKeyChecking=no -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=8 shuangyuexingxun@192.168.137.243'
SCP='scp -i ~/.ssh/voicecut_mac -o StrictHostKeyChecking=no -o IdentitiesOnly=yes'
# 传文件：scp <files> shuangyuexingxun@192.168.137.243:~/vc-deploy/
# sudo（临时 askpass，用完删）：**密码不落仓库**——执行时手动替换 <SUDO_PW>
printf '#!/bin/sh\nprintf %s <SUDO_PW>\n' > ~/.askpass.sh && chmod +x ~/.askpass.sh
SUDO_ASKPASS=$HOME/.askpass.sh sudo -A <cmd> ; rm -f ~/.askpass.sh
```

> 注意：bash 内嵌 powershell 须落 `.ps1` 后 `-File` 执行；DNS 类查询在黑洞下会挂起，必须加超时（`curl -m`、`log show --last`）。

### 3.3 Mac 资产位置

```
~/vc-deploy/venv                 # 虚拟环境（70 包）
~/vc-deploy/wheels               # 离线 wheels（70，含 setuptools-81.0.0）
~/vc-requirements.txt            # requirements 源
~/vc-deploy/bench60.wav          # 60s 48k mono 基准音频
~/vc-deploy/bench20.wav          # 20s 44.1k stereo 基准音频
~/.cache/huggingface/hub/models--Systran--faster-whisper-medium
~/.cache/huggingface/hub/models--speechbrain--spkrec-ecapa-voxceleb
~/.cache/torch/hub/checkpoints/955717e8-8726e21a.th   # htdemucs
```

Windows 本地临时产物（`C:/Users/FrostStarInquire/AppData/Local/Temp/opencode/`）：`mac-wheels/`、`mac-wheels.tar.gz`、`vc-models.tar.gz`、`bench60.wav`、`bench20.wav`。

### 3.4 关键命令速查（Mac 上实测过的）

```bash
# 离线加载验证
HF_HUB_OFFLINE=1 ~/vc-deploy/venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('medium', device='cpu', compute_type='int8')"
# demucs MPS 实测可跑（必须 HF_HUB_OFFLINE=1，否则重试 HF HEAD 浪费 4 分钟）
HF_HUB_OFFLINE=1 venv/bin/python -m demucs.separate -d mps -n htdemucs --two-stems vocals -o /tmp/demucs_test bench20.wav
```

坑：
- `demucs.api`/`get_model("htdemucs")` 传 list 会报 `'list' object has no attribute 'startswith'` → 传字符串。
- `model.forward(...)` 直接调会抛 `NotImplementedError: Call apply_model on this.` → 用 `demucs.apply.apply_model(..., device="mps")`。
- torch 2.11 `setuptools<82`，wheels 里必须只有 setuptools-81。
- 离线下 demucs CLI 会反复重试 `huggingface.co` HEAD（DNS 失败每轮 8s×5）→ **worker 环境变量必须 `HF_HUB_OFFLINE=1`**（证据：`Retrying in 8s [Retry 5/5] ... 'nodename nor servname provided'`；同时证明 DNS 黑洞生效、无包外泄）。

---

## 4. 开发说明

### 4.1 任务系统架构（`app/tasks.py`，调研结论）

- `TaskManager` 三池：`_gpu_pool`(`vc-gpu`, 1 worker, :115) / `_gpu_small_pool`(`vc-gpu2`, 1, :118) / `_cpu_pool`(`vc-cpu`, 2, :121)；`_pool_for` :134-140。
- `submit` :241-331——**lane 在 :290 决定，优先级 gpu_small > gpu > cpu**；`_run` :357-399；`pipeline` :340-354；`update`/`cancel`/`current_task_id`（threading.local :446-448）；持久化 :170-196，表定义 `app/db.py:86-99`；`_recover_interrupted` :198-203；`interrupted_resume_payloads` :216-238。
- **kind 不参与执行路由**，只影响恢复。kind 注册表 `app/web/resume.py:17`（decorators `_h` :20-24）：speakers :27 / gapscan :41 / absorb :55 / rescan :64 / feedback :75 / transcribe :86 / subs :98 / train :110；消费点 resume.py:134-151 ← `app/web/__init__.py:94-98`（启动时）。
- 装配：`app/web/__init__.py:48` `TaskManager(conn=db_mod.get_conn(cfg.workdir))`。
- **repo 内没有任何分布式/remote 钩子**——本专项全部新增。
- DB 写回、池内合并永远留在 Windows 本地；Mac worker 只做纯计算。

### 4.2 三个接入点（远程钩子插入位置）

| 任务 | 函数 | 调用方 |
|---|---|---|
| 人声分离 | `app/separate.py::run_separation(wav_path, out_dir, *, model="htdemucs", stems="vocals", device="auto", task_id, tasks)` → `{model_dir, vocals, no_vocals, device}` | `app/web/media.py:269` `_separate_worker`（提交 gpu=True）；`app/web/training.py:301` 质检链（经 `_SubTasks` 适配器，带 update/cancelled） |
| 声纹 | `app/speakers.py::generate_speakers_project(sources, *, progress_cb=None)` :1113 → `{quality, n_speakers, label_embeddings, items:[{speaker_segments, sub_labels, total, labeled, mixed}]}`（items 与 sources 平行） | `app/web/projects.py:346` `_speakers_worker`、:1160 `_project_speakers_worker`、:1333 `_project_speakers_run` |

相关辅助：`resolve_device`（separate.py:20，需加 `mps` 分支——目前 Windows 语境）；`read_mono16k`（speakers.py:332，经 ffmpeg）；`embedding_to_b64` / `match_labels_*`（speakers.py，`np.asarray` 消费，远程返回 list[float] 即可）；`_init_runtime`（speakers.py:75，`Path(sys.prefix)/"Lib"/...` 是 Windows 路径，Mac 上不存在会跳过，安全）。

### 4.3 待新建文件（接口草图）

**`worker_mac.py`（仓库根，Mac 上运行）**
- Flask，绑 `0.0.0.0:8766`，启动时强制 `HF_HUB_OFFLINE=1`、设 `PATH` 含 `/opt/homebrew/bin`（或 `FFMPEG_PATH`）。
- `GET /health` → `{ok, idle, lanes: {separate, speakers}, embedder: {name, model_hash}, busy_count, pending}`。
- `PUT/HEAD /files/<sha256>` → 上传去重（按内容哈希落盘）。
- `POST /jobs` → `{kind: "separate"|"speakers", params, inputs: [sha256...]}` → `{job_id}`；后台双 lane 执行器（separate lane 可 MPS、speakers lane 可 MPS；并发上限待定，18GB 内存需保守）。
- `GET /jobs/<id>` → `{state, progress, error, result}`；`DELETE /jobs/<id>` → 取消。
- `GET /jobs/<id>/files/<name>` → 下载产物（separate: vocals/no_vocals wav；speakers: JSON）。
- 结果序列化：`label_embeddings` → `list[float]`；numpy 标量 → JSON 化（`np.generic.item()` 或自定义 encoder）。
- 进度上报格式参照 demucs CLI 的 stdout 正则 `(\d+)\s*/\s*(\d+)\s*\|`，本地直接调 `apply_model` 时用回调。

**`app/remote.py`（Windows 侧，不 import flask，符合 §2.1 约束）**
- `RemoteClient`：`health()`（TTL 缓存，默认 30s）、`push_file(sha256, bytes)`、`submit(kind, params, files)`、`poll(job_id)`、`fetch_result(job_id)`。
- 智能路由 `route(kind, ctx)`：
  - **speakers**：默认走 Mac（远程优先）；embedder tag 不一致或 health 失败 → 本地。
  - **separate**：仅当本机 `vc-gpu` lane backlog ≥ 阈值（可配，如 2）且 Mac health 显示空闲 → 远程；否则本地。小任务优先级高（本来就在 gpu_small，与 separate 无冲突）；大任务在主机排队深时分担。
  - 任何远程失败（超时/5xx/传输失败）→ **全量本地兜底重跑**，不降级半成品。
- 所有阈值/开关走环境变量（`VC_REMOTE_*`），默认关闭直到 e2e 通过。

**`app/tasks.py`**：`submit` 落库时增加 `lane` 字段（记录实际池），供路由统计 backlog；resume/恢复逻辑不受影响（kind 不参与路由，lane 也不参与恢复）。

### 4.4 embedder 一致性门控（声纹红线）

`_build_encoder`（`app/speakers.py:129`）离线解析规则：本地缓存优先级 **ERES2Net > ECAPA**（`_EMBEDDER_SOURCES`、`_model_cached`），可被 `VC_SPEAKER_MODEL` 钉死，源有 `_frozen_src` 进程级冻结。Windows 实例可能在 ERES2Net 空间，Mac 只有 ECAPA → **两空间嵌入不可比**。

规则：`/health` 返回 Mac 的 embedder name/model_hash；Windows 侧与本地 `resolve_embedder_tag()` 比对，**不一致 → speakers 拒走远程（本地兜底）**，绝不把 A 空间结果并入 B 空间质心（等同 `_voiceprint_gate` 语义）。separate 无此问题（demucs 结果与模型空间无关）。

### 4.5 质检链兼容

`app/web/training.py` 的 `_SubTasks` 适配器给 `run_separation` 提供 `update`/`cancelled` 回调。远程路径必须：
- 进度：Mac 轮询进度映射回 `update`（分阶段：上传 / 排队 / 执行 / 下载）。
- 取消：`cancelled()` 为真 → `DELETE` 远程 job + 中止本地等待，且不落半成品产物。

---

## 5. 计划与要求（执行清单）

> 顺序即依赖序；每步有验收。

### 步骤 A：pf 出站加固（当前进行中，先于 worker）

1. 重建 `~/.askpass.sh`（sudo 密码手动填入 <SUDO_PW> 占位，勿写进仓库；用完删）。
2. 写 `/etc/pf.anchors/voicecut`：默认拒绝出站，放行 `127.0.0.0/8`、`192.168.137.0/24`、`169.254.0.0/16`（链路本地）、`224.0.0.0/4`（组播）；IPv6 仅 `::1/128`、`fe80::/10`、`ff00::/8`；入站保持 pass（现状依赖 socketfilterfw，不动）。
3. `/etc/pf.conf` 追加 `anchor "voicecut"` + `load anchor "voicecut" from "/etc/pf.anchors/voicecut"`（**不覆盖**原有 Apple 规则），然后 `sudo pfctl -ef /etc/pf.conf`。
4. 持久化：`/Library/LaunchDaemons/com.voicecut.pf.plist` 开机执行 `pfctl -ef /etc/pf.conf`。
5. 验证：Mac `curl -m 5 http://www.baidu.com` 失败；`curl -m 5 http://192.168.137.1` 仍 404（LAN 通）；SSH/ scp 通。
6. 关闭方法写进本文档：`sudo pfctl -d`（紧急恢复用）。

**验收**：LAN 通、外网断、重启后仍生效、关闭命令可用。

### 步骤 B：`worker_mac.py`

- 见 §4.3 草图；启动前完成 socketfilterfw 放行：`sudo /usr/libexec/ApplicationFirewall/socketfilterfw --add <venv python 路径> --unblockapp`（Mac 应用防火墙已启用 State=1，入站监听需要放行）。
- 本地先在 Mac 上手测：`/health`、上传一个小 wav 跑 separate、跑一次 speakers、取消一个 job。

**验收**：Mac 本机 curl 全接口通过；离线无 HF 重试日志。

### 步骤 C：`app/remote.py` + 接入钩子

- 见 §4.3/§4.4；`run_separation` 与 `generate_speakers_project` 内部先 `route()`，远程走通则直接返回同形状结果，失败回落本地且**不留半成品**。
- `app/tasks.py` 加 `lane` 字段（提交时写入实际池名）。
- 不改 `app/web/*` 调用方签名（media/training/projects 无感知）。

**验收**：`VC_REMOTE=0` 时行为与改前逐字节一致（回归）；`VC_REMOTE=1` 时两任务经 Mac 产出、locked/gate 契约不破。

### 步骤 D：部署与端到端

- scp `worker_mac.py`（及依赖的 app 模块）到 Mac → 起 worker → Windows `curl http://192.168.137.243:8766/health`。
- e2e 用例：① separate 一个小素材，比对远程 vs 本地产物形状与耗时；② speakers 一个小项目，验证 embedder 门控一致时走远程、故意不一致时回落本地；③ 断网/关 worker 时自动兜底本地。

**验收**：三个用例全过；拔掉 Mac 服务后主流程无感。

### 步骤 E：测试与静态检查

- `pytest`（全量）+ `ruff`（line-length=100、py312、exclude workdir/GPT-SoVITS）。
- 按 `docs/TESTING.md` 跑冒烟。

### 红线（全程）

- `HF_HUB_OFFLINE=1` 进 worker 环境；ffmpeg 路径显式；locked 与 `_voiceprint_gate` 语义不破；远程失败全量本地兜底；处理模块不 import flask；长任务不阻塞请求线程；Windows 侧不提权、不改 8765 绑定；Mac 永不出站到校园网以外（pf 保证；唯一例外=§11 应用级代理，连接由 Windows 亲自发起，无多终端签名）。

---

## 6. 网络与封禁处置

### 6.1 时间线

| 时刻 | 事件 |
|---|---|
| ~20:30 | 第一次封禁（门户页 `Downloads/上网认证.html`，保存于 20:30） |
| 20:32:15 | 第一次自动解除 |
| ~21:50 | Mac 隔离（死网关+DNS 黑洞+关 IPv6）远程执行并验证 |
| 22:20-22:38 | Windows 侧 uv/pip 批量下载 wheels（~235MB，HTTPS→pypi，单终端） |
| ~23:32:23 | 第二次自动解除 |
| 23:37 | 诊断：Windows 恢复、Mac 隔离完好、无代理进程 |

### 6.2 第二次封禁疑似触发源（未定论，门户 `getErrorMsg` 为空、无历史接口）

1. **20:32:15→21:50 窗口 Mac 仍在线**：第一次解除后到隔离完成前，Mac 背景流量经热点 NAT 出站（多终端特征）——与「释放即刻重新检测」时间吻度最高，但与 21:55 左右 HTTP 200 的观测有矛盾（校园封禁可能只拦 80 或异步签发）。
2. **22:20-22:38 大批量并行 PyPI 下载**（70 wheel，行为特征接近代理中继）——若封禁为 22:32:23 签发 + 1 小时，则 23:32:23 释放，时间严丝合缝；但无法排除其它签发时刻。
3. **手机等其它设备自动连热点**（Mac 首选网络列表存在大量历史 SSID；用户手机 `霜月星询的mate70 pro+` 在列）——需用户确认。

结论：Mac 侧「泄漏已阻断」有实测证据（DNS 黑洞下 HF HEAD 解析失败、`curl baidu` 000、无 v6、默认路由死网关）；**Windows 侧的签发时刻无法确证**，故对 Mac 加装 pf 默认拒绝作为结构性保证。

### 6.3 pf 加固方案（设计完，待执行——见步骤 A）

- 默认拒绝出站；白名单仅 loopback / 192.168.137.0/24 / 链路本地 / 组播；IPv6 白名单仅回环+链路本地+组播。
- 用 anchor 挂到现有 `/etc/pf.conf`，不覆盖 Apple 规则；LaunchDaemon 持久化。
- 残余风险（如实记录）：
  - **手机/其它设备自动加入本热点** → 校园网看到多终端；只能靠热点密码与用户习惯，无法由 Mac 侧 pf 防。
  - Mac 隔离是「配置态」（手动 IP/死网关），系统升级或重新入网可能漂移；pf 是「规则态」，即使配置漂移也出不去——两者叠加。
  - 封禁若源自 Windows 本机行为（如批量下载特征），与 Mac 无关，需观察再犯。

---

## 7. 关联文档

- `docs/DUAL-MACHINE-EXPERIENCE.md` — **经验总结**：设计判断、踩坑实录、
  观测方法论、性能数字（本文讲事实与命令，它讲为什么与教训）。
- `docs/DESIGN.md` — 产品设计、关键决策、已知限制。
- `docs/DEVELOPMENT.md` — 技术栈、目录结构、API 约定、并行策略、开发约束（本专项须遵守其 §9）。
- `docs/TESTING.md` — 冒烟与测试矩阵。

---

## 8. 实施记录（2026-09-27）

### 8.1 步骤 A 事故与修复（重要教训）

1. **`pfctl -ef` 卡死**：首次以 `pfctl -ef /etc/pf.conf` 加载时进程挂起，pf 半启用，
   入站 TCP 全被丢（ICMP 仍通），SSH 锁死，靠用户现场 `sudo pfctl -d` 恢复。
   **修复**：boot 脚本拆分 `pfctl -f` 与 `pfctl -e` 两步；执行 pf 操作全程启用
   「死人开关」看门狗（§8.3）+ Windows 心跳。
2. **`set skip on lo0` 缺失**：pf 启用后 loopback 的 TCP 全被吞（worker/本机 curl
   全部 connect 后无响应）。**修复**：`/etc/pf.conf` 追加 `set skip on lo0`（有
   `pf.conf.lo0.bak` 备份）。
3. **应用防火墙吞非 loopback 入站**：pf 启用激活 socketfilterfw 的包级执行，
   homebrew Python（adhoc 签名）的监听连接被静默吸收（TCP 握手成功但无响应，
   极难排查）。**修复**：对实际运行的 framework 二进制
   `Python.framework/.../MacOS/Python`（3.12 与 3.14 两个）执行
   `socketfilterfw --add/--unblockapp`；anchor 同时显式放行 LAN 入站 22/8766
   （last-match-wins + quick，压过 com.apple 锚点）。
   **教训**：对照实验（裸 http.server vs Flask）+ `sample <pid>` 线程采样 +
   `log show` 内核 tcp 日志是定位三板斧。

### 8.2 最终形态

- **Mac 侧常驻**：`com.voicecut.pf`（开机恢复 pf 规则）、`com.voicecut.watchdog`
  （自救看门狗，仅当 `/tmp/vc_pf_enabled` 存在时武装）、`com.voicecut.worker`
  （KeepAlive 拉起 worker_mac.py，StandardOut 到 `~/vc-deploy/worker.log`）。
- **anchor 规则**（`/etc/pf.anchors/voicecut`）：出站默认拒绝，白名单 loopback /
  192.168.137.0/24 / 169.254/16 / 224/4 / DHCP 客户端；入站仅 LAN 的 22/8766。
- **worker 设计要点**：环境强制（HF_HUB_OFFLINE 等）在 `main()` 内设置——模块级
  写 os.environ 会在 pytest 收集期泄漏进测试进程（曾致 test_idle_evolve 污染）；
  启动预热 torch + ECAPA(MPS)，`/health` 与首个任务不吃冷导入；separate runner
  把 demucs 产物拷平到 `out/` 根供 `/files/<name>` 下载。
- **路由要点**：speakers 远程优先但 embedder tag 不一致强制本地（等同
  `_voiceprint_gate`）；separate 双触发——本机 `gpu` 道存在**真实积压**（≥1，
  阈值 `VC_REMOTE_SEPARATE_BACKLOG`，2026-09-27 起默认 1——「只要存在积压就
  可以发 mac 调度」）**或**主机 GPU 高占用（NVML 1Hz 采样 ~5s 滑窗均值 ≥
  `VC_REMOTE_GPU_BUSY`(80)%，或显存占比 ≥ `VC_REMOTE_GPU_VRAM`(0.9) 防 OOM；
  覆盖任务道计数看不到的消耗——试听、外部程序）——且 Mac separate 道空闲即
  分流。真实积压 = pending+running 扣除本任务自身（gpu 道执行中 backlog 会把
  自己数进去）；`/api/separate` 提交期先做一次预探测，命中则任务放 cpu 道
  不排本机 GPU 队，执行期钩子复核健康，Mac 中途失联仍全量回落本地；质检链
  的人声提纯经 `_SubTasks` 代理 backlog/get，同样参与分流。任何远程失败
  返回 None → 调用方全量本地重跑，不留半成品。`run_separation` 内的钩子必须
  以 `enabled()` 为前置（Mac worker 自身也执行该函数，参数求值有副作用）。

### 8.3 看门狗 / 运维速查

```bash
# 武装（做 pf 相关操作前）：touch /tmp/vc_pf_enabled，Windows 侧每 12s touch 心跳
ssh mac 'touch /tmp/vc_pf_heartbeat /tmp/vc_pf_enabled'
# 撤防：rm /tmp/vc_pf_enabled（心跳停止也不会触发）
# 自救日志：/tmp/vc_pf_rescue.log（dryrun tick 与 HEARTBEAT STALE 记录）
ssh mac 'launchctl kickstart -k system/com.voicecut.worker'  # 重启 worker（需 sudo）
ssh mac 'tail -20 ~/vc-deploy/worker.log'                    # worker 日志
# 同步代码到 Mac（app/ 与 worker_mac.py）：
#   tar -C . --exclude=__pycache__ -czf - app worker_mac.py | ssh mac 'tar -C ~/vc-deploy/voicecut -xzf -'
.venv/Scripts/python.exe scripts/e2e_remote.py   # 需先 VC_REMOTE=1 VC_REMOTE_URL=...
```

### 8.4 验证结论

- 离线协议测试 `tests/test_remote.py` 10/10（上传去重/全链路/取消/门控/兜底）。
- 真实局域网 e2e（`scripts/e2e_remote.py`）：separate 20s 素材经 Mac MPS 5.1s
  （device=remote:mps，双轨时长对齐）；speakers 经 Mac 1.2s（192 维质心，items
  与 sources 平行）；embedder 门控实测（本地 ECAPA==Mac ECAPA → 走远程）；断
  worker → None（本地兜底）。**E2E PASS**。
- 全量 pytest 326 passed；2 个失败（test_vc_cli 的 subs 上传、test_trainprep 的
  gate 流）经 stash 对照确认为 subtitles/trainprep 在途工作的既有失败，与本
  专项无关。

## 9. preprocess 分流（2026-09-27 新增）

一键全链的预处理**步骤 2/3**（2-get-hubert-wav32k / 3-get-semantic）可分流到
Mac；**步骤 1（BERT 文本）留 Windows**——它只读 list.txt，且 text 前端依赖
（pyopenjtalk 等）在 Mac 构建风险高。契约与 separate/speakers 相同：任何远程
失败 → None → 本地 `run_preprocess` 全量重跑，不留半成品。

### 9.1 路由门（app/remote.py::route_preprocess）

`VC_REMOTE` + `VC_REMOTE_PREPROCESS`(默认1) + 健康 + **脚本指纹一致**
（tag = 步骤 2/3 脚本 sha256 前 12hex，两侧同算法；跨版本特征红线）+
**仅 v2**（Mac 只部署 gsv-v2final-pretrained）+ hubert/s2g 模型在场 +
preprocess 道空闲。`/health` 新增 `gptsovits: {tag, steps, models, root}`。

### 9.2 协议

- 输入（全部 sha 寻址 push）：list.txt + 2-name2text.txt（本机步骤 1 产物）+
  全部 wav；params: `{exp, version, steps, list_sha, text_sha, wav_names}`。
- runner 在 `VC_WORKER_GSV_ROOT`(默认 ~/vc-deploy/GPT-SoVITS) 下每次全新物化
  `logs/<exp>/`，用 Mac 侧 app.gptsovits 步骤机制跑（is_half=False）→ 产物
  zip 成单个 `out/products.zip` → 客户端解包到临时目录、校验四件产物齐全后
  才搬入 exp 目录 → `mark_preprocess_done`。成功即删物化目录。
- 道位：`VC_WORKER_PREPROCESS_MAX`（默认 1）。

### 9.3 部署（scripts/mac_gsv_deploy.sh）

1. 代码：GPT-SoVITS/（除 pretrained_models）+ tools/ + config.py →
   `~/vc-deploy/GPT-SoVITS/`；worker 代码（app/ + worker_mac.py）→
   `~/vc-deploy/voicecut/`。
2. 模型：chinese-hubert-base + gsv-v2final-pretrained（约 580MB；步骤 1 的
   roberta 不部署）。
3. 依赖：**离线 wheel**（Mac pf 默认拒绝出站）。wheel 下载见脚本注释——
   要点：`transformers==4.57.6`（5.x 按 checkpoint fp16 加载 hubert →
   "expected Float but found Half"）、`huggingface-hub==0.36.0`、
   `tokenizers==0.22.0`（abi3, 11_0 tag）、ffmpeg-python(+future)、gradio
   （tools/my_utils.py 顶层 import）、x-transformers(+einx/loguru/
   optree/torch-einops-utils，f5_tts 链)。闭包以 Mac 侧 import 探针为准。
4. 重启 worker（launchctl kickstart，预热数十秒）→ /health 验证 tag 一致。

### 9.4 顺手修掉的生产 bug

`run_step` 的子进程 cwd 原为 C: junction，而 GPT-SoVITS venv 的 .pth 使
`tools/i18n/i18n.py` 的 `os.path.relpath(__file__)` 解析到 D: 真实路径 →
跨盘符 ValueError，**预处理三步在 junction 部署下全灭**（madoka 产物停在
9/8）。现 cwd 用 `Path(root).resolve()`（D: 真实路径），不改正游文件、
不影响脚本指纹。另：e2e/本地裸跑预处理时需保证 ffmpeg 在 PATH
（VoiceCut 配置为 D:\ffmpeg）。

### 9.5 验证结论（2026-09-27）

- 离线：tests/test_remote.py 17/17（preprocess 门控/全链路/失败兜底）、
  tests/test_gptsovits.py 全绿（steps 子集/is_half 覆盖/webui 字段）。
- 真机 e2e（`scripts/e2e_preprocess.py`，5 条合成音频）：本机步骤1 9.6s →
  本机步骤2+3 24.3s（基线）→ 远程 2+3 **7.6s**（含上传/计算/zip/回传）→
  产物等价（hubert/wav32k 文件集、时长 ±0.2s、tsv 行数/名称一致；fp16 CUDA
  vs fp32 CPU 数值本有差，训练消费特征无碍）→ 死 worker → None 本地兜底。
  **E2E PASS**。

### 4.5 separate 双机均衡调度（2026-09-27 更新，用户拍板「两台机器算力同等对待」）

`route_separate` 从「仅本机积压/高占用才分流」升级为**双机均衡**：

- 数两侧在途单元：Mac = `/health` 三道位 busy+pending 之和；Windows = gpu 道
  **真实积压**（`run_separation` 钩子扣除自身占票）+ `gpu_busy()`（NVML 利用率
  ≥80% 或显存 ≥90%，捕捉试听/外部程序的消耗）。
- **谁闲发谁，平局倾向 Mac**（本机 5060Ti 留给前台交互/训练/Whisper）；
- Mac separate 道满 → 不排队，本机即时算力；Mac 不健康 → 本地；
- `VC_REMOTE_SEPARATE_MODE`：`balance`（默认）/ `always`（只要 Mac 道空闲就
  分流）/ `pressure`（旧行为，`VC_REMOTE_SEPARATE_BACKLOG` 仅此模式生效）；
- speakers（远程优先 + embedder 红线）与 preprocess（远程优先 + 脚本指纹红线
  + 仅 v2）不参与均衡——它们的正确性绑定 Mac 侧模型空间，且为轻量任务。
- 兜底契约不变：远程失败 → None → 全量本地重跑。

## 10. 副屏监视页（2026-09-27 新增）

**地址**：`http://192.168.137.243:8766/monitor`（Mac 本机打开用
`http://127.0.0.1:8766/monitor`）。副屏挂机用：页面右上「全屏」+「保持亮屏」
（Wake Lock，支持时生效）。

### 10.1 架构：页面只从 Mac 本机取数

Mac 的 pf 出站默认拒绝、Windows→Mac 单向可达——这个单向性正好构成数据通路：

```
Windows (app/monitor_push.py 守护线程，~5s)
    │ POST /stats/win  {ts, host, sysperf, tasks, logs, errors}
    ▼
Mac worker (worker_mac.py)
    ├─ POST /stats/win    只保留最新一份（_WIN_STATS）
    ├─ GET  /monitor      app/static/monitor.html（自包含，无外部依赖）
    └─ GET  /monitor/data 聚合快照 = mac 自身采样 + /health + jobs
                            + 事件环形缓冲 + worker.log 尾 + win 推送块
```

浏览器无论在 Windows 还是 Mac 打开页面都只连 Mac 一个源：没有跨机请求、
没有 CORS、不受 Mac 出站封锁影响。Windows 数据断推时页面徽章转「离线/
过期」（>25s 判过期），保留最后一帧画面。

### 10.2 各侧数据

- **Mac 自身**（`worker_mac._self_stats`，2s 缓存）：psutil 优先（venv 已装
  7.x），缺失时 shell 兜底（`iostat -c 2` 第二帧 CPU——首帧是开机以来均值、
  `vm_stat` 内存、`sysctl kern.boottime` 开机时长）；另有 loadavg/pid/核数。
- **Windows 推送**（`app/monitor_push.gather_payload`）：`sysinfo.collect()`
  （与 /api/sysperf 同源，含 GPU/路由状态）→ 任务列表（活动置顶 + 最近 10
  条终态，字段裁剪）→ `workdir/voicecut.log` 尾 120 行 → WARNING+ 环形缓冲
  （/api/logs/recent 同源，页面置顶展示最近 3 条）。
- **Mac 任务动态**：`_JOBS` 最近 12 条 + `_event()` 进程内事件流（提交/开始/
  完成/失败/取消，重启清空）+ worker.log 尾（launchd StandardOutPath）。
- **页面客户端**：4s 轮询，CPU/GPU/内存迷你曲线（内存 150 点），日志 ERROR/
  WARNING 行着色、贴底自动滚动（用户上翻即停）。

### 10.3 开关与运维

- `VC_MONITOR_PUSH=0` 关推送；`VC_MONITOR_PUSH_INTERVAL` 秒（默认 5，下限 2）；
  `VC_REMOTE=0` 时不启动（pytest 与 Mac worker 自身天然不启动）。
- 推送是纯观测通道：任何失败静默（60s 限频记一条 INFO），绝不影响业务任务。
- worker 侧不新增依赖；`VC_WORKER_LOG` 可覆盖日志路径（默认
  `~/vc-deploy/worker.log`）。
- 测试：`tests/test_monitor.py`（端点/解析器/推送聚合/HTTP 往返，14 例）。
- 部署：随 `scripts/mac_gsv_deploy.sh` 的 app+worker tar 自动同步；单文件
  更新只需 scp `worker_mac.py` 与 `app/static/monitor.html` 后 kickstart。

## 11. Mac 出网：Windows 应用级 SOCKS5 代理（2026-09-27）

用户需要在 Mac 上用微信（收发消息）。**禁止 NAT 方案**：§2.3/§6 的封禁事故
分析认定「Mac 背景流量经热点 NAT 出站的多终端特征」与二次封禁时间最吻度
（转发包 TTL-1、流指纹混杂）。当日实测 NAT 通路 10 分钟内即撤销（anchor
从备份恢复、网关退回死网关 .2），改用**应用级代理**：

### 11.1 架构

```
Mac 应用(微信) --SOCKS5--> Windows vc_socks5.py --Windows进程亲自connect--> 校园网/外网
     |                            (192.168.137.1:7890, 仅监听 ICS 内网地址)
     └─ 不走代理的流量 → pf 出站默认拒绝照旧拦死（零泄漏，§6 结构不变）
```

- **签名安全**：连接由 Windows 进程重新发起（TTL 128、原生栈、原生 DNS），
  校园网视角与 Windows 自身应用流量无差别——「转换成本机的请求」的字面实现。
- **系统 SOCKS 代理：长开**（2026-09-27 用户确认「自动代理所有外网请求」）：
  认系统代理的应用（Safari/微信/App Store 等）自动走代理；终端工具经
  `~/.zshrc` 的 vc-net-proxy 标记块自动拿 `ALL_PROXY=socks5://192.168.137.1:7890`
  （含 no_proxy 排除本机/LAN）。Mac 的可达性 = Windows 的可达性
  （github/huggingface 依旧不通：Windows hosts 屏蔽 + 网络本身 GFW 重置，
  属网络属性非本架构缺陷；想通需 Windows 上游梯子）。极少数无视系统代理
  的自绘网络栈应用无法覆盖（NAT 是禁用方案），遇到再单独配。
  防大包杂音配套：macOS 自动更新检查保持关闭
  （AutomaticCheckEnabled=0、commerce AutoUpdate=0，读回确认）。
- Mac 侧其余不变：网关仍是死网关 .2、pf anchor 与 §6 完全一致、worker
  与监视页零影响（HF_HUB_OFFLINE=1 继续生效，worker 不会下载模型）。

### 11.2 组成与开关

- Windows：**独立工具 `Desktop\vc-net-proxy\`**（2026-09-27 从本项目
  scripts/ 提取，用户要求项目只做调用）：`socks5.py`（stdlib 零依赖，
  无认证仅 CONNECT，域名在 Windows 侧解析；日志 `%TEMP%\vc_socks5.log`，
  >1MB 截断）+ `install.ps1`/`uninstall.ps1` + `run.cmd`/`watchdog.cmd`。
  环境变量 `VC_SOCKS_BIND/PORT/LOG`。
- 可靠性三件套（2026-09-27）：① 启动文件夹 `vc_socks5.cmd` → 工具
  `run.cmd` 自启；② 计划任务 `VcNetProxyWatchdog` 每 5 分钟跑工具目录
  `watchdog.cmd`（7890 无监听则拉起；**.cmd 必须纯 ASCII**——中文注释被
  cmd 以 GBK 解码会炸出乱码命令）；③ 监视页 Windows 卡片「SOCKS5 代理」
  指示条（`monitor_push._proxy_status`：TCP 探测 + 日志尾部 ok 连接计数，
  `tests/test_monitor.py` 21 例）。
- Mac 微信：登录窗口/设置里「代理」→ SOCKS5 → `192.168.137.1:7890`。
- DNS：Mac DNS 指向 `192.168.137.1`（ICS DNS 代理，LAN 内放行，仅为
  走代理的应用提供本地解析）。

### 11.3 验证与回滚

- 验证（2026-09-27）：Mac `curl --socks5-hostname 192.168.137.1:7890`
  → weixin.qq.com 200 / baidu 200；直连 `curl baidu` → 000（拦死）。
- 回滚（恢复完全离线）：系统代理关（`networksetup -setsocksfirewallproxystate
  "Wi-Fi" off`）+ 关微信里的代理设置 + 跑 `vc-net-proxy\uninstall.ps1`；
  DNS 改回 `127.0.0.1`
  （`networksetup -setdnsservers "Wi-Fi" 127.0.0.1`）；自动更新检查写回
  true（`/Library/Preferences/com.apple.SoftwareUpdate
  AutomaticCheckEnabled`、`com.apple.commerce AutoUpdate`）。pf 无需动（未改）。

### 11.4 通信优化（2026-09-27）

实测（SoftAP Wi-Fi 链路）：吞吐 **25.2 MB/s**（scp 200MB/7.9s）；/health 单请求
往返 ~23ms，其中 TCP 握手占比 ~0.6ms——**连接复用在此链路上收益≈0**，网线
直连暂不值得（单角色训练量级 25MB/s + 预热足够）。

- **预热上传**（app/prewarm.py，已上线）：服务空闲时把全部项目角色 exp 目录
  的 list.txt + 引用 wav 预先 sha 推到 Mac，任务提交时零上传。门控 =
  VC_REMOTE + route_preprocess 全红线（指纹/版本/健康/道空闲）+ **Mac 全部
  道位空闲**（绝不与在途任务抢带宽，任一不过整周期跳过、中途立刻收手）；
  (路径,size,mtime) 缓存避免重复哈希；线程 below-normal + 限核。
  开关：`VC_PREWARM=0` 关、`VC_PREWARM_INTERVAL` 秒（默认 60）。
- **控制路径持久连接**（app/remote.py RemoteClient）：health/submit/poll/
  stats/HEAD 走带锁复用的 http.client 连接，断线自动重连重试一次，4xx/5xx
  抛 RemoteHTTPError（has_file 用它识别 404）；大文件上传/下载仍走流式
  urlopen。注意：werkzeug dev server 无条件 `Connection: close`（源码明说
  禁用 keep-alive），当前收益≈0——纯前瞻性改动，未来换 keep-alive 服务器
  自动生效。开关：`VC_REMOTE_NO_KEEPALIVE=1` 退回逐请求连接。
- **不建议**：长轮询/SSE（1s 轮询 + 4s 刷新对本场景足够）、传输压缩
  （音频压不动）、加认证加密（内网两端皆本机、pf 已隔离）。
- 测试：tests/test_remote.py（复用/断线重连/404/逃生门）+
  tests/test_prewarm.py（候选/门控/缓存/收手），共 11 例。

---

## ESP32 断电开机方案评估（2026-10-01）

硬件事实：
- 主板：ASUS PRIME B650M-R（AMI BIOS 3263），ATX +5VSB 待机供电
- 有线网卡：Realtek 2.5GbE（PCIe，已在 wake_armed 列表）——但当前没插网线（媒体已断开）
- WiFi：TP-LINK **USB** 适配器（USB 网卡 S5 WOL 不可靠）
- ESP32：经 CP2102 USB 转串口连机（当前设备未上电/未枚举出 COM 口）
- Windows：快速启动开启（点「关机」实际是休眠态）；BIOS 有 ErP 开关（默认决定 S5 期间 USB/网卡是否带电）

结论：**ESP32 用数据线插机箱 USB 口做「断电后来电唤醒」不可行**——断电期间它自己也断电，
来电后 Windows 已经被 BIOS「来电自启」拉起来了，ESP32 没有任何可做的时机。

可行的两条路（按推荐排序）：

1. **ESP32 独立供电 + 接主板开机跳线（PWR_BTN）**（真正的「ESP32 做唤醒」）
   - ESP32 用手机充电头/充电宝独立供电（不接机箱 USB）
   - GPIO 输出 → 光耦/小继电器 → 并联主板面板跳线针的 PWR_BTN 两针
   - 主板电池旁 F_PANEL 针位，与机箱按钮并联即可（点按 100ms 脉冲）
   - ESP32 连宿舍 WiFi，NTP 到 06:30 拉低脉冲 → 效果等于人按电源键
   - 兼容一切状态（S5/断电/掉驱动），最可靠
   - 注意：校园网严禁 NAT（既有红线），ESP32 只出站连 WiFi 不做任何转发

2. **不用 ESP32，走 WOL**（零接线，但要插网线）
   - Realtek 有线网卡已武装唤醒；需：①机箱插网线 ②BIOS 开「Power On by PCI-E/PCI」+
     ErP 关闭（ErP 开启时 S5 网卡不带电，WOL 必失效）③Windows 关快速启动
     （HiberbootEnabled=1 → 0，否则「关机」是休眠混合态，行为不定）
   - 魔术包从任一局域网设备发（Mac/手机都能发）

当晚定时链不受影响：睡眠/休眠用已注册的 VoiceCut_Wake_0630；断电真 S5 走 BIOS 来电自启 + vc_boot.cmd。

### 修正（用户指正）：ESP32 关机后有电

用户确认 ESP32 所在 USB 口在关机（S5）后主板仍供电（+5VSB；ASUS 默认 ErP=Disabled）。
那么「断电→来电→S5 关机过夜」场景里 ESP32 全程存活，方案升级为：

**最终方案：ESP32（USB 口取电，常供电）+ GPIO 定时脉冲拉 PWR_BTN**
- 供电：机箱 USB 口（+5VSB），无需独立电源
- 触发：一个 GPIO（如 GPIO26）→ 1kΩ 电阻 → 光耦（PC817）→ 集电极/发射极并联主板
  F_PANEL 的 PWR_BTN± 两针（与机箱按钮并联，方向无关）
- 固件行为：NTP 对时 → 每天检查到 06:30 → 拉低 150ms 脉冲（等效按电源键）→
  之后每小时看一眼（WiFi 掉线也有 RTC 兜底：ESP32 内部 RTC 醒来再补一次判定）
- 防呆：只「按一下」，长按=强切；Windows 侧已有看门狗，不会出现按了没反应要连按的情况
- 若宿舍断电重启：BIOS 来电自启先拉起机器 → ESP32 到点再脉冲一次也无害（开机状态下
  PWR_BTN 脉冲=软关机！必须防：固件需先用 WiFi ping 通 Windows 或探测「系统已在跑」再决定是否脉冲——
  简化规则：**仅当 ESP32 从上电起持续看到「主板未开机」状态才脉冲**。探测方法：把光耦输出并联
  PWR_BTN 之外，再接一根线到 PWR_LED+/+5VSB：PWR_LED 有电=已开机，跳过脉冲。）

固件模板（Arduino 框架）与接线图见 scripts/esp32_wake_0630/（后续补）。

### 最终定稿（单板版）：不需要光耦/继电器/第二块板

- GPIO26 用 **OUTPUT_OPEN_DRAIN** 直驱 PWR_BTN（回路本身是 3.3VSB 上拉的干接点，
  开漏拉低=等效按下；上电默认高阻=不按，GPIO26 非 strapping 引脚无误触发风险）
- PWR_LED+ 经 10kΩ 串阻进 GPIO27（INPUT_PULLDOWN）做「已开机」检测
- BOM：一块 ESP32 + 两根杜邦线 + 一颗 10kΩ（可选再加一颗 1kΩ 串在 GPIO26）
- 固件与接线：scripts/esp32_wake_0630/


## 网络现状（2026-10-02 实测）

- **连通性：OK**。Windows(192.168.137.1) ↔ Mac(192.168.137.243) 双向直达，TCP 22/8766、HTTP /health 均通，RTT 2-3ms。
- **吞吐：劣化严重**。上传 0.1-0.2MB/s（历史 25.2MB/s 的 ~1/150），ping 丢包 16-50%。根因在无线链路本身：Mac 端 airport 报 Transmit Rate: 0、Windows 侧 WLAN(校园网 usywireless 802.11ax, 信号 82%) 同时承载 ICS 热点——两台机器是隔空直连，中间隔着人体/墙体/桌面摆放的变化都可能劣化。历史 25MB/s 是当时摆放环境下的实测，不是代码问题。
- **对 OCR 分流的影响：可接受**。帧图经 640px 缩放后 ~220KB/帧，2500 帧 ≈ 550MB @0.15MB/s ≈ 60-90 分钟——但这发生在夜间链的空闲时段，且 TCP 保证不丢数据、Mac 端 sha 去重保证断点不重传。白天手动跑嫌慢可 `--no-remote` 全回本地（本机 RapidOCR 也就 20-40 分钟，会占 CPU）。
- **建议（如果要恢复 25MB/s）**：插网线是最优解（Realtek 有线口空着；一根网线同时解决 WOL 诉求——见上文 ESP32 评估）；其次把 Mac 挪近 Windows 热点网卡。
