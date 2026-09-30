# 双机分担经验总结（Windows 主机 + Mac Worker）

> 定位：本文是「经验层」——把双机算力扩展专项（2026-09-26 ~ 09-27 落地，
> 此后持续运行）中被验证的判断、被踩出来的坑沉淀成可复用的结论。
> 事实、命令速查、部署步骤的唯一事实来源是 `docs/HANDOVER-MAC-WORKER.md`，
> 本文不重复它，只讲「为什么这么设计」和「下次遇到类似问题怎么办」。

---

## 1. 总体架构：一句话与三个关键词

**Windows 是大脑，Mac 是外挂肌肉**：Windows 保留全部状态（DB、项目池、声纹
质心、任务系统），把「纯计算」整包推给 Mac；Mac 不回连、不出网、不落状态。

三个关键词：

1. **单向数据流**。Windows 主动推任务+音频、拉回产物，Mac 从不主动连
   Windows。这个单向性最初是被校园网封禁事故逼出来的（Mac 必须出站隔离），
   后来发现它顺手解决了三件事：8765 绑定不用动、Windows 不用提权、监视页
   天然有了数据通路（§6.2）。
2. **内容寻址传输**。音频按 sha256 上传去重（`PUT/HEAD /files/<hash>`），
   同一素材绝不传两次；配合预热上传（`app/prewarm.py`，空闲时把角色 exp
   数据集预推过去）做到「任务提交时零上传」。
3. **无状态 worker**。Mac 上没有 DB、没有项目池、没有恢复逻辑；崩溃只丢
   一个 job，Windows 侧全量本地兜底。所有「聪明」都放在 Windows 侧，
   `app/remote.py` 是唯一接入点——不 import flask、不碰 DB，因此可以
   离线协议单测（tests/test_remote.py）。

## 2. 分工边界：什么上 Mac，什么打死不上

判断标准不是「Mac 能不能跑」，而是三件事：**正确性绑定**（结果是否依赖某侧
模型空间/脚本版本）、**速度实测**（RTF 对比，不猜）、**失败兜底成本**
（半成品会不会污染下游）。

| 任务 | 姿态 | 依据 |
|---|---|---|
| speakers 声纹 | **远程优先**（embedder 门控） | Mac MPS 实测 1.76s/60s 音频；结果正确性绑模型空间 → 必须门控 |
| separate 人声分离 | **双机均衡**（谁闲发谁，平局倾向 Mac） | Mac RTF 0.43 是有效吞吐补充；demucs 结果与模型空间无关 |
| preprocess 步骤 2/3 | **远程优先**（脚本指纹门 + 仅 v2） | e2e 远程 7.6s vs 本机 24.3s；生产 1137 wav 268~329s 完成 |
| preprocess 步骤 1（BERT） | **永不** | 只读 list.txt，收益小；pyopenjtalk 等文本前端在 Mac 构建风险高 |
| transcribe 识别 | **永不** | Mac CPU RTF 0.15 vs 本机 GPU 0.013，慢 11 倍，纯负收益 |
| 训练（S2/S1） | **永不（现阶段）** | Mac 无训练栈、MPS 训练未验证，正确性风险不可接受（§2.1） |
| DB 写回 / 声纹质心合并 | **永远本地** | Mac 无状态红线；远程只返回纯数据，写回语义留在本机 |

### 2.1 「显卡爆满时 Mac 在分担什么」——最容易误解的一点

训练（S2/S1）**不会**也不应该上 Mac。S2 训练跑满 GPU 是预期行为；此时 Mac
分担的是**同一时段新提交的 separate / speakers / preprocess**——它们被
GPU 高占用触发器分流走，不跟训练抢卡。若发现「训练时 Mac 没活干」，先确认
是不是根本没有新任务提交，而不是怀疑路由坏了。

## 3. 调度与路由：核心设计经验（app/remote.py）

### 3.1 三种路由姿态，别混着用

- **远程优先**（speakers、preprocess）：正确性有门控兜底，健康且门过就发
  Mac，Mac 满了才本地。适合「Mac 上更快/更省」且失败可全量重跑的任务。
- **双机均衡**（separate，`VC_REMOTE_SEPARATE_MODE=balance` 默认）：数两侧
  在途单元（Mac = /health 三道位 busy+pending 之和；Windows = gpu 道真实
  积压 + GPU 高占用计 1），谁闲发谁。适合「两边都能跑、想最大化吞吐」的任务。
- **永不**（transcribe、训练、DB 写回）：RTF 或正确性否决，写死在代码里，
  不留环境变量后门——负收益的事不给「配置错误」留机会。

另有 `always`（Mac 道空闲就分流）与 `pressure`（仅本机积压/GPU 高占用才
分流）两个 separate 模式可切，默认 balance。

### 3.2 道计数看不见的东西：NVML 触发器的由来

任务道的 backlog 只数「任务」。试听播放、外部程序这类 GPU 消耗对任务系统
完全不可见——出现过「backlog=0 但 GPU 100%」的时段。所以 separate 除积压
外还有第二个触发器：NVML 1Hz 采样、5s 滑动窗口均值，利用率 ≥80%
（`VC_REMOTE_GPU_BUSY`）或显存 ≥90%（`VC_REMOTE_GPU_VRAM`，防本机 OOM）。
滑窗是为了不被瞬时尖峰反复横跳；1Hz 是为了对训练这种长负载足够快地反应。

### 3.3 真实积压：backlog 要扣掉自己那一票

执行中的任务自己就占着 gpu 道，`backlog("gpu")` 会把自己数进去 → 永远 ≥1
→ 每次执行都触发分流（自我纠缠）。`run_separation` 钩子里必须扣除本任务
自身那一票；提交期预路由出来的任务已放在 cpu 道，不占 gpu 票，不用扣。
「真实积压」= pending+running − 自己。

### 3.4 平局倾向 Mac + 道满不排队

- **平局倾向 Mac**：balance 模式里 Mac 在途单元 ≤ 本机读数就发 Mac——
  本机 5060Ti 是前台交互 / Whisper / 训练的稀缺资源，能外移就外移。
- **道满不排队**：Mac separate 道满时**不**远程排队，直接本机算。远程排队
  意味着「本机闲着等远程」，还把状态机搞复杂（排队中取消/超时/失联都要
  处理），不如本机即时算力。

### 3.5 提交期预路由 + 执行期复核，两次判定解耦

`/api/separate` 提交时先做一次预探测（`route_separate`），命中则任务直接放
cpu 道、不排本机 GPU 队（省一次排队延迟）；真正执行时钩子**再**复核一次
Mac 健康与道位。两次判定解耦：预路由决定「排哪个队」，执行期决定「最终谁
来算」。Mac 中途失联 → 返回 None → 全量本地重跑，用户无感。

### 3.6 指纹复用：脚本即契约

preprocess 的 Mac 产物按「脚本指纹」复用：tag = 步骤 2/3 脚本 sha256 前
12hex，两侧同算法计算；脚本一升级 tag 变，旧产物自动失效——把「跨版本
特征不兼容」这条红线做成了自动机制，而不是靠人记版本号。同指纹的产物
（生产中两次 1137 wav 的预处理）第二次直接命中，零计算。

## 4. 红线（每条都有事故或事理背景）

1. **远程失败 → None → 全量本地重跑，绝不降级半成品。** 半成品是最坏状态：
   下游拿到 70% 的产物会当真。所有远程路径的异常都收敛成 None，由调用方
   原地重跑本地全流程。
2. **embedder 空间门控**（speakers）：本地 `resolve_embedder_tag()` 必须
   等于 Mac /health 的 tag 才走远程。本机可能停在 ERES2Net 空间（闲置进化
   升级过），Mac 只有 ECAPA——A 空间嵌入并进 B 空间质心是**静默数据损坏**，
   与 `_voiceprint_gate` 同一条红线。
3. **脚本指纹门**（preprocess）：见 §3.6。两侧 GPT-SoVITS 脚本不一致时
   宁可本地算。
4. **Mac 永不出校园网之外**：pf 出站默认拒绝；唯一例外是 Windows 应用级
   SOCKS5（连接由 Windows 进程亲自发起，校园网视角与 Windows 自身流量
   无差别）。NAT 方案永久禁用（有封禁史）。
5. **Mac worker 无状态**：不碰 DB、不写项目池、不做任何「聪明决策」。
   决策集中在 Windows 一处，Mac 只是可替换的计算单元。
6. **Windows 侧不提权、不改 8765 绑定**；locked 人工成果任何自动流程
   （含远程路径）不得覆盖。

## 5. 踩坑实录（现象 → 根因 → 对策）

### 5.1 Mac 侧

| 现象 | 根因 | 对策 |
|---|---|---|
| `pfctl -ef` 卡死，SSH 被锁死，只能现场 `pfctl -d` | pf 半启用态丢全部入站 TCP | boot 脚本拆 `pfctl -f` 与 `-e` 两步；执行 pf 操作前武装看门狗（心跳失效自动 `-d`），操作完撤防 |
| pf 启用后本机 curl 全部无响应 | `set skip on lo0` 缺失，loopback 被 pf 吞 | /etc/pf.conf 补 `set skip on lo0`（备份后改） |
| **最难排查的一个**：非 loopback 入站 TCP 握手成功但无响应 | pf 启用激活了应用防火墙的包级执行，homebrew Python（adhoc 签名）监听被**静默吸收** | 对实际运行的 framework 二进制 `socketfilterfw --add/--unblockapp`；anchor 显式放行 LAN 入站 22/8766。定位三板斧：裸 `http.server` vs Flask 对照实验、`sample <pid>` 线程采样、`log show` 内核 tcp 日志 |
| 离线跑 demucs 卡 4 分钟才开始算 | DNS 黑洞下对 huggingface.co 反复重试（每轮 8s×5） | worker 环境强制 `HF_HUB_OFFLINE=1`——顺带证明 DNS 黑洞确实生效 |
| transformers 5.x 加载 hubert 报 "expected Float but found Half" | 5.x 按 checkpoint 精度(fp16)加载，Mac 无 CUDA | 离线 wheel 钉 `transformers==4.57.6`（连带 huggingface-hub/tokenizers 版本闭包，以 Mac 侧 import 探针为准） |
| `torchaudio.load` 直接炸 | torch 2.11 需要 torchcodec（未装，也不打算装） | 一律 soundfile；demucs 的音频 IO 走 ffmpeg 子进程 |
| `demucs.api`/`get_model` 传 list 报 `'list' object has no attribute 'startswith'`；直接 `model.forward` 抛 NotImplementedError | API 细节 | 传字符串模型名；用 `demucs.apply.apply_model(..., device="mps")` |
| pytest 收集期行为被污染（test_idle_evolve） | worker_mac.py **模块级**写 `os.environ`，import 即泄漏进测试进程 | 环境强制（HF_HUB_OFFLINE 等）全部搬进 `main()` |
| GPT-SoVITS 依赖装不上/装错 | Mac 无外网，pip 镜像不可用 | 一律离线 wheels（Windows 侧单终端批量下载后 scp），闭包用 import 探针收敛 |

### 5.2 Windows 侧

| 现象 | 根因 | 对策 |
|---|---|---|
| 杀掉「监听 8765 的进程」后页面还能打开，且 curl 与浏览器可能连到**不同实例** | uv venv 的 python.exe 是 **trampoline**（父子两个进程项）；Flask dev server 在 Windows 上 SO_REUSEADDR 允许多进程同时绑 8765 | 重启实例必须按命令行匹配**杀全部** voicecut python（`wmic process where "commandline like '%voicecut.py%'"` 级别），杀完确认 8765 无监听再起 |
| 预处理三步在 junction 部署下全灭（产物停在 9/8） | GPT-SoVITS 是 C:→D: junction；新版 `tools/i18n/i18n.py` 的 `os.path.relpath(__file__)` 跨盘符 ValueError | 子进程 cwd 一律 `Path(root).resolve()`（D: 真实路径）；**同族问题还有一半**：venv `users.pth` 里也是 C: 路径，tools 系包仍从 C: 导入——一并改写成 D: 真实路径 |
| S2 data-loader 报 `FileNotFoundError [WinError 2]`（裸 ffmpeg） | ffmpeg 不在服务进程 PATH | `_run_proc` 给子进程 PATH 注入 `find_ffmpeg()` 目录；Mac 侧同理用 `FFMPEG_PATH`（ssh 非交互 PATH 不含 homebrew） |
| 「改完说话人又被改回去」类写回互相覆盖 | 两个视图 + 8s 轮询并发，全量替换语义丢更新 | 写回一律**增量语义**（{item_id, excluded} / add/remove 列表），服务端合并；api_pool_save 服务端保留已存的 train_exclude |
| 训练按钮莫名不可点 | 训练角色锁泄漏：排队中被取消（worker finally 没机会清）+ resume 的 'pending' 占位 | `_heal_training_locks`（status 端点自愈：任务不存在/终态即清锁）+ resume 提交后立刻回填真实 tid |
| 每次重启都把 interrupted 积压重捞一遍，15 条重复任务 | 恢复雪球：旧 interrupted 行不转移，下次重启再捞 | `TaskManager.mark_resumed`：重提成功后把旧行转 cancelled，雪球根治 |

### 5.3 训练链（S2 为主）

- **存盘粒度**：base 配置 `save_every_epoch = epochs = 100` → S2 崩在
  epoch 14 时 2.5 小时全丢。对策：write_training_configs 固定
  `save_every_epoch = 5`，再崩最多损 5 个 epoch（约 40 分钟）。教训：
  **长任务的可恢复性不靠「不崩」，靠崩的时候丢多少**。
- **S2 epoch 14 崩溃（ProcessExitedException，无子进程 traceback）**：疑似
  显存边缘（batch_size=32、16GB 卡、15.7GB 占用）。未定论；若在 epoch 边界
  复现，先降 batch_size（32→24/16）再查深因。
- **write_training_configs 必须从出厂配置结构化重建**（s1longer-v2.yaml /
  s2.json）并镜像 webui 键集：`gpu_numbers`、`pretrained_s2G/s2D` 缺一个
  s2_train.py 就 AttributeError；临时目录里的旧配置不可信，每次重新生成。
- **断点目录必须预建**：s2_train 的 `my_save` 用 `shutil.move` 落盘但不建
  目录——webui 流程靠界面侧预建 `logs_s2_v2/`，自建管线不建的话**首次存盘
  （epoch 5）必炸** WinError 3（2026-09-28 实测）。S1 的 output_dir 同理。
- **子进程必须 `PYTHONUNBUFFERED=1`**：stdout 是管道时 Python 块缓冲——
  训练 2 小时主日志 0 行（实测），硬死时缓冲区连崩溃堆栈一起丢，排查者
  只剩一句 exit=1。开了之后同一天的崩溃直接给出完整 traceback 定位到
  save_checkpoint。
- **S1 预训练 ckpt 路径要按候选解析**（gsv-v2final-pretrained / 
  gsv-v2pretrained / 根目录），写死一个位置曾让 S1 在 S2 跑完后才
  FileNotFoundError——错得越晚，浪费越多。
- **取消要杀进程树**：训练壳（s2_train_single.py）内部 `mp.spawn` 出真
  训练进程，`proc.kill()` 只杀壳，15GB 孤儿继续占卡；Windows 用
  `taskkill /F /T`（测试：真进程树孙进程死亡断言）。
- **batch 32 在 16GB 卡零余量**（15.7GB）：桌面任何 GPU 消耗（游戏/壁纸
  引擎）都可能把它挤死。默认 16（省 ~5GB，单 epoch 耗时基本不变）+ 起跑前
  VRAM 预检（空闲 <8GB 拒开，短暂低值重试 3 次防驱动回收误判）。

### 5.4 工程习惯类

- **.cmd 文件必须纯 ASCII**：中文注释被 cmd 以 GBK 解码会炸出乱码命令
  （计划任务 watchdog 踩过）。
- **bash 内嵌 powershell 先落 .ps1 再 `-File` 执行**；DNS 黑洞环境下一切
  网络命令必须带超时（`curl -m`、`log show --last`），否则挂死。
- **远程钩子必须以 `enabled()` 为前置**：Mac worker 自身也会执行同一函数
  （如 run_separation），参数求值有副作用，不做前置会在 Mac 上递归找 Mac。
- **观测通道绝不打扰业务**：监视页推送任何失败静默（限频记一条 INFO），
  路由决策与推送互不依赖。

## 6. 观测与验证方法论

### 6.1 每一步都要有「生产证据行」

分流是否真的发生了，不靠推断靠日志。远程路径成功时打形如
`预处理 2+3 由 Mac 完成（remote:mps，268s，1137 wav）` 的一行——含
设备来源、耗时、数据量。事后排查「有没有走 Mac」只 grep 这一行。
separate 的 device 字段同理（`remote:mps` vs `cuda`/`cpu`）。

### 6.2 单向网络的意外红利：副屏监视页

Windows→Mac 单向可达这个限制，反过来成了监视页的架构：Windows 只 POST
推快照（~5s）给 Mac，页面**只连 Mac 一个源**（/monitor/data 聚合 = Mac
自采样 + Windows 推送 + worker 事件流）。没有跨机请求、没有 CORS、不受
Mac 出站封锁影响。Windows 断推 >25s 页面转「离线/过期」并保留最后一帧。
**教训：网络约束不必对抗，顺着它往往能长出更简单的架构。**

### 6.3 测试纪律

- **绝不拿 browser_test 等回归套件碰用户正在用的 8765 实例**（会干扰运行中
  任务、可能互相污染状态）。调试用浏览器只做针对性定位；验证靠静态检查 +
  隔离 pytest；写操作走 vc_smoke。
- 远程协议先离线测（fake worker / 协议单测），再真机 e2e（合成小素材），
  再生产观察——三层证据逐级升格。
- e2e 必须有**基线对照计时**（本机 vs 远程跑同一份输入），否则无法回答
  「分流到底值不值」。
- 回归验证用 stash 对照：确认失败用例是「在途工作的既有失败」还是本改动
  引入。

### 6.4 「感觉没分流到 Mac」排查清单（按序）

1. `VC_REMOTE` 总开关是否为 1（默认 1；pytest/Mac worker 自身天然关闭）；
2. `curl http://192.168.137.243:8766/health` 通不通（不通查 launchd
   `com.voicecut.worker`、Mac 应用防火墙放行、pf 入站规则）；
3. **speakers**：本机 8765 是否以 ECAPA 钉住启动（`VC_SPEAKER_MODEL`）——
   本机 ERES2Net vs Mac ECAPA → tag 不一致，门控正确回落本地，这不是 bug；
4. **preprocess**：两侧脚本指纹是否一致（改动过 GPT-SoVITS 脚本没同步
   Mac → tag 不一致）、是否 v2、hubert/s2g 模型是否在场、Mac 道位是否空闲；
5. **separate**：当前模式（balance 下 Mac 在途更多会本机补位；道满不排队）；
6. Mac 道位是否已满（/health 的 lanes）；worker.log（`~/vc-deploy/worker.log`）
   与监视页（`http://192.168.137.243:8766/monitor`）看事件流；
7. 以上全过仍不走 → 看本机日志里 route_* 的 debug 输出，确认是哪个门返回
   了 None。

## 7. 性能数字备忘（2026-09-27 实测）

| 项 | 数字 | 备注 |
|---|---|---|
| speakers（Mac MPS） | 1.76s / 60s 音频；e2e 小项目 1.2s 出 192 维质心 | 远程优先的底气 |
| separate（Mac MPS） | RTF 0.43；e2e 20s 素材 5.1s | 吞吐补充定位 |
| preprocess 2+3 | e2e 远程 7.6s vs 本机 24.3s；生产 1137 wav 268~329s | 指纹命中时为 0 |
| transcribe | Mac CPU RTF 0.15 vs Windows GPU 0.013 | 永不上 Mac 的依据 |
| SoftAP Wi-Fi 吞吐 | 25.2 MB/s（scp 200MB/7.9s） | 单角色训练量级足够，网线不值得 |
| /health 往返 | ~23ms（TCP 握手仅 0.6ms） | keep-alive 收益≈0（werkzeug 无条件 Connection: close），属前瞻性改动 |
| 预热上传收益 | 任务提交时零上传 | app/prewarm.py，门控 = preprocess 全红线 + Mac 全道位空闲 |

## 8. 未解与待观察

- **S2 训练 epoch 14 崩溃**（ProcessExitedException，无 traceback）：疑
  显存边缘；存盘粒度已改 5 epoch 保护。复现则先降 batch_size。
- **~~实例无端重启之谜~~（已破案，2026-09-28）**：Windows 事件日志
  6008/41 显示是**机器意外断电**（9/27 一天 3 次：13:25、13:42、23:10），
  不是软件问题——典型电源/散热/强断电特征，13h 级训练撞上必死，软件侧只能
  靠 5-epoch 存盘兜底。硬件层面建议用户自查电源与温度。
- **Mac 双道并发 = 1 是否合适**：保守起步（18GB 内存），跑久了按观察放宽。
- Mac 补装 rustc/cargo 后可启用 vc-audio 扩展（未装，未确认）。
- 极少数无视系统代理的自绘网络栈应用覆盖不到（NAT 禁用），遇到再单独配。

---

## 关联文档

- `docs/HANDOVER-MAC-WORKER.md` — 事实来源：部署、命令速查、协议、实施记录。
- `docs/DESIGN.md` / `docs/DEVELOPMENT.md` / `docs/TESTING.md` — 项目本体契约。
