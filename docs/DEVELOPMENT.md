# VoiceCut 开发文档

## 1. 技术栈

| 层 | 方案 | 备注 |
|---|---|---|
| GUI | 纯浏览器 HTML + wavesurfer.js v7 | 本地 vendor，离线可用 |
| 后端 | Flask (Python 3.12.14) | 127.0.0.1:8765 |
| 解码/导出 | FFmpeg 7.1 (subprocess) | 自动探测：FFMPEG_PATH → PATH → D:\ffmpeg |
| 音频 I/O | soundfile + numpy | 波形 / 指标 |
| 降噪 | noisereduce | 保守参数 |
| 人声分离 | demucs htdemucs (GPU torch) | RTX 5060 Ti (Blackwell sm_120) |
| ASR | faster-whisper | 默认 medium，可切 large-v3 |
| B 站流 | yt-dlp 解析 + 后端 Range 代理 | 方案 A：免登录 480p 单文件 MP4 |

## 2. 目录结构

```
VoiceCut/
├── voicecut.py               # 启动入口 (argparse + Flask + 自动开浏览器)
├── requirements.txt
├── README.md
├── app/
│   ├── __init__.py
│   ├── config.py             # AppConfig: 路径 / ffmpeg 探测 / 采样率常量
│   ├── ffmpeg_util.py        # ffmpeg/ffprobe 封装: probe / extract / export / trim / remux / 静音检测
│   ├── audio_ops.py          # 音频分析: 波形峰值 / 质量指标 / 响度标准化 / 数据集校验
│   ├── db.py                 # SQLite 数据层: projects/items/item_projects + v1→v2 迁移
│   ├── emb_cache.py          # 段级声纹持久缓存 (seg_embeddings 表; 区间键 + wav 指纹失效)
│   ├── asr_cache.py          # 转写结果持久缓存 (asr_cache 表; 原始词流/分段流 + wav 指纹失效)
│   ├── idle_evolve.py        # 闲置进化守护线程: 无人使用时逐项目升级声纹模型
│   ├── media_store.py        # MediaStore: SQLite 素材注册表 (线程安全, 重启不丢)
│   ├── project.py            # 每素材项目状态 + 项目级角色池读写
│   ├── tasks.py              # TaskManager: 后台任务 + 进度轮询 (GPU/CPU 双池 + 取消)
│   ├── denoise.py            # noisereduce 封装 (保守降噪)
│   ├── separate.py           # demucs CLI 封装 (two-stems=vocals + 进度解析)
│   ├── transcribe.py         # faster-whisper 封装 (日语, 批量/分段转写, 模型缓存)
│   ├── subtitles.py          # SRT/ASS 解析 / 内嵌字幕提取 / SRT 写出
│   ├── autosplit.py          # 按静音自动切分 (纯函数)
│   ├── speakers.py           # 说话人: 声纹嵌入 + 自适应聚类 + 角色池记忆归并
│   ├── trainprep.py          # 训练前质检纯函数层 (派生链查找 / 识别文本合并规则)
│   ├── dataset.py            # GPT-SoVITS 数据集导出 (001.wav+001.txt+list.txt)
│   ├── gptsovits.py          # GPT-SoVITS 训练管线驱动 (导出/预处理/训练/试听)
│   ├── bilibili.py           # URL 导入: yt-dlp 解析 + 后台下载 + 外部下载器钩子 + 代理
│   ├── streaming.py          # HTTP Range 流式响应 (音频/视频 seek)
│   ├── log.py                # 日志 (控制台 + workdir/voicecut.log)
│   ├── server.py             # 兼容入口: 转发到 app.web.create_app
│   ├── web/                  # Flask 路由 (Blueprint 拆分)
│   │   ├── __init__.py       # create_app 组装 + 静态页 + health/config
│   │   ├── context.py        # WebContext (路由/worker 共享状态与助手)
│   │   ├── media.py          # 素材/导入/流式/清洗/转写/训练集导出
│   │   ├── projects.py       # 项目 CRUD/角色池/片段/说话人识别
│   │   ├── subtitles.py      # 字幕上传/生成
│   │   ├── training.py       # 训练交付 (配置/管线/试听)
│   │   ├── tasks.py          # 任务查询/取消
│   │   ├── terminal.py       # 内置终端：exec 起子进程跑 vc.py + poll/kill
│   │   └── bilibili.py       # URL 导入: 登记 job + 后台下载音频/视频
│   └── static/               # 前端 (index.html / css / js / vendor)
├── tests/                    # pytest 单元测试
├── scripts/
│   ├── smoke_test.py         # 环境+管线冒烟测试 (6 阶段)
│   ├── e2e_test.py           # 对运行中服务的后端 E2E
│   └── browser_test.js       # 前端 CDP 浏览器验证
└── docs/
    ├── DESIGN.md
    ├── DEVELOPMENT.md        # 本文档
    └── TESTING.md
```

## 3. 模块职责与依赖方向

```
server.py ──► app/web/* Blueprints ──► config / media_store / db / tasks / ffmpeg_util / 各处理模块
ffmpeg_util.py        (不依赖其他 app 模块)
audio_ops.py  ──►     ffmpeg_util (读 wav / 归一)
denoise.py    ──►     audio_ops (读 wav)
separate.py   ──►     tasks (进度上报)
transcribe.py ──►     tasks (进度上报)
subtitles.py  ──►     ffmpeg_util (内嵌字幕提取)
speakers.py   ──►     ffmpeg_util (解码 16k) + project (颜色/角色池)
project.py    ──►     db
media_store.py──►     db
emb_cache.py  ──►     db (seg_embeddings 表；speakers 经注入的 store 读写，保持纯函数可测)
asr_cache.py  ──►     db (asr_cache 表；transcribe 经注入的 cache 读写，transcribe 不依赖 db)
dataset.py    ──►     ffmpeg_util + audio_ops (切分/去静音/校验)
gptsovits.py  ──►     dataset (导出) + subprocess 驱动 GPT-SoVITS 脚本/服务
bilibili.py   ──►     (yt-dlp CLI / 外部下载器 / 网络代理)

- GPT-SoVITS 经 junction 并进仓库：`GPT-SoVITS/ → D:\projects\ai-agent-test\GPT-SoVITS`
  （文件物理存 D 盘，D 盘即数据本体；VoiceCut 只读代码 + 写 logs/权重）
- 训练管线只以子进程驱动 GPT-SoVITS 脚本（不改其源码）；训练/预处理走 GPU 串行池
```

- 处理模块均接收 **WAV 路径**作为输入，产出新 WAV / 新素材条目
- 长操作一律经 `TaskManager.submit()` 后台执行，前端轮询 `/api/tasks/<id>`
- 前端只与 `server.py` 的 REST API 交互

## 4. API 约定（REST，JSON）

| 方法 | 路径 | 说明 | 状态 |
|---|---|---|---|
| GET | `/api/health` | 健康检查 | ✅ |
| GET | `/api/config` | ffmpeg 路径 / 采样率等 | ✅ |
| GET | `/api/items` | 素材列表 | ✅（骨架） |
| GET | `/api/tasks` / `/api/tasks/<id>` | 任务列表 / 进度 | ✅（骨架） |
| POST | `/api/import` | 上传文件（multipart），返回素材 | ⏳ 阶段03 |
| GET | `/api/audio/<id>` | WAV Range 流（播放/seek） | ⏳ 阶段03 |
| GET | `/api/peaks/<id>` | 波形峰值 JSON | ⏳ 阶段03 |
| GET | `/api/video/<id>` | 预览 MP4 Range 流 | ⏳ 阶段03 |
| POST | `/api/export` | 导出选区 {start,end,format,sr} | ⏳ 阶段03 |
| POST | `/api/denoise` | 降噪（任务） | ⏳ 阶段04 |
| POST | `/api/separate` | 人声分离（任务） | ⏳ 阶段04 |
| POST | `/api/transcribe` | 批量转写（任务） | ⏳ 阶段05 |
| POST | `/api/dataset/export` | 导出训练集 | ⏳ 阶段05 |
| POST | `/api/url/open` | URL 批量导入：登记 job + 后台下载（音频→素材，视频→本地预览） | ✅ |
| POST | `/api/bilibili/open` | 单链接兼容入口（同上） | ✅ |
| GET | `/api/bilibili/proxy/<job>` | 直链 Range 代理流（下载完成前的预览兜底） | ✅ |
| GET | `/api/config` | 含 `downloader`：当前下载引擎 / 外部下载器路径 / cookie 状态 | ✅ |

命名约定：导出文件 `原文件名_开始-结束.wav`（如 `anime_ep1_00-03.2-00-08.5.wav`）。

### URL 导入相关环境变量（可选）

| 变量 | 作用 |
|---|---|
| `VC_BILIBILI_COOKIE` / `VC_SESSDATA` | B 站登录态 cookie（`SESSDATA=...` 或仅值）；配置后解析可解锁 720p/1080p |
| `VC_BBDOWN` / `VC_YUTTO` | 指定外部下载器可执行文件路径（存在则优先于 yt-dlp 下载视频） |
| `VC_HF_ENDPOINT` | HuggingFace 镜像覆盖（模型下载） |
| `VC_SPEAKER_MODEL` | 指定说话人声纹模型源（如 `speechbrain/spkrec-eres2net-voxceleb`） |
| `VC_BG_AFFINITY` | 后台 worker 线程亲和核：`auto`（默认，前台留 1/3 逻辑核）/ `4-11` 区间 / `4,5,8` 列表 / `off` 不限 |
| `VC_TORCH_CPU_THREADS` | torch CPU 推理线程数（CPU 池声纹实例，默认 4） |
| `VC_IDLE_EVOLVE_MIN` | 闲置进化触发阈值（系统键鼠空闲分钟数，默认 20；`0` 关闭）。触发后逐项目把声纹底座升级到最强模型（ERES2Net，必要时下载），用户回来自动取消 |

## 5. 环境准备

```powershell
uv venv .venv --python "D:\uv-python\cpython-3.12.14-windows-x86_64-none\python.exe"
uv pip install --python .venv\Scripts\python.exe -r requirements.txt
```

- 依赖经 `requirements.txt` 管理；demucs 自动拉取 Windows PyPI 默认 **GPU 版 torch**
- 首次运行 `smoke_test.py` 阶段 5/6 会下载模型（htdemucs ~300MB / whisper tiny ~75MB）
- whisper 模型缓存于 HF 默认目录；demucs 模型缓存于 torch hub 目录

## 6. 构建与测试命令

```powershell
# 冒烟测试（全部 6 阶段）
.\.venv\Scripts\python.exe scripts\smoke_test.py

# 单元测试
.\.venv\Scripts\python.exe -m pytest tests\ -v

# 编排层基准（任务轮询 / 刷新挂接 / 落库成本，重构前后对比用）
.\.venv\Scripts\python.exe scripts\bench_orchestration.py

# CLI（vc.py：纯标准库，只调 REST API，零业务逻辑；网页「终端」页跑的也是它）
.\.venv\Scripts\python.exe vc.py status          # 总览：健康/性能/活动任务/训练状态
vc tasks                                         # 仓库根有 vc.cmd / vc 垫片，可直接敲 vc
.\.venv\Scripts\python.exe vc.py roles           # 训练角色总览（数据集/权重/运行态）
.\.venv\Scripts\python.exe vc.py train 鹿目圆 s2 --epochs-s2 30 --wait
.\.venv\Scripts\python.exe vc.py infer 鹿目圆 "こんにちは" --out out.wav
.\.venv\Scripts\python.exe vc.py --json items -p p-xxxx
.\.venv\Scripts\python.exe vc.py import clip.wav -p p-xxxx --wait   # URL 也走这条
#   角色/项目/素材支持「id 或名称（唯一前缀也算）」双寻址；全局开关（--base/
#   --json/--http-timeout）放动词前后都行。退出码：0 成功 / 1 HTTP或参数错 /
#   2 任务error / 3 cancelled / 4 interrupted / 5 wait超时。全动词表见 vc.py 顶部文档。
#
# 网页终端页（app/web/terminal.py + static/js/modules/terminal.js）：exec 起
#   子进程跑 vc.py（--base 注入自请求 Host，永远与当前实例对话），400ms 轮询
#   增量回传；并发上限 4，Ctrl+C 可杀当前命令。

# CLI 集成场景（一次性实例：临时 workdir + 随机端口，不碰运行中实例，测完即毁）
.\.venv\Scripts\python.exe scripts\vc_smoke.py
#   agent / 自动化测试写动词一律走这种方式；pytest 侧对应 tests/test_vc_cli.py

# 启动
.\.venv\Scripts\python.exe voicecut.py --port 8765
# 默认「文件更改自动重启」：app/ 下已导入的 .py 与入口脚本变更后自动重启服务；
# 前端 static 文件**不在监听之列**（不参与进程状态，改完浏览器刷新即生效，
# 重启只会中断正在跑的任务）；--no-reload 关闭
```

DB 持久化策略：WAL + `synchronous=NORMAL`（SQLite 官方推荐组合）。commit
不逐次 fsync（Windows 单次 ~2ms 且握全局写锁），进程崩溃不丢已提交事务；
仅整机断电可能丢最后一次 checkpoint 后的写入，任务状态有 interrupted 恢复兜底。

数据安全三件套（2026-09）：
- **滚动备份**：进程首次 get_conn（= 服务启动）用 sqlite backup API 快照
  `voicecut.db` 到 `workdir/backups/`，保留最近 5 份；pytest 环境跳过。
- **回收站删除**：DELETE /api/items/<id> 不再直接删——items/item_projects 行
  快照进 `deleted_items` 表（同一事务），wav/预览/字幕/来源副本（限 workdir 内）
  **移**到 `workdir/trash/<id>/`（demucs 中间目录直接删，可再分离再生）。
  撤销：POST /api/items/<id>/restore（文件移回 + 快照重插；声纹/转写缓存清空
  属首次重算）。超期（14 天）回收站启动时清理。
- **孤儿清扫**：启动时删 `items/` 下不被任何素材行引用、mtime>1h 的残留 wav
  （历史上 register 前写盘后异常会漏文件）。

日志与优雅报错（2026-09-27）：
- **文件**：`workdir/voicecut.log`，RotatingFileHandler 单文件 10MB×5 份
  （`VC_LOG_MAX_BYTES` 可调；默认级别 info，`VC_LOG_LEVEL=debug/info/warning/error` 可配）。
- **访问日志分级**：非 2xx 一律 WARNING 进文件（带 request_id）；2xx 打 DEBUG
  ——默认档不落盘，轮询接口不刷屏，调 debug 才开启完整轨迹。
- **优雅报错**：`/api/*` 的 HTTPException（404/405/413…）与未处理异常一律返回
  JSON（`error` + `request_id`），前端 toast 与 CLI 错误行都是干净单行；完整
  traceback 带 `req=<id>` 进日志，两边可对账。页面路由保持默认行为；
  TESTING/debug 下异常照旧上抛，不破坏测试语义。
- **自省**：`GET /api/logs/recent` 返回最近 100 条 WARNING+（含截断 traceback），
  不必登机器翻文件；历史仍在 voicecut.log。
- 导入成功有领域级打点：`imported <文件> -> <item_id> (<kind>, project=<pid>)`。

## 7. 阶段规划

| 阶段 | 内容 | 状态 |
|---|---|---|
| 01 | git 环境 / 项目结构 / 开发文档 | ✅ |
| 02 | 环境安装 + 冒烟测试 | 进行中 |
| 03 | 核心管线：导入 / 波形 / 选区 / 播放 / 导出 | ⏳ |
| 04 | 清洗：降噪 / 分离 / 去静音 / 响度标准化 | ⏳ |
| 05 | 片段列表 + ASR 转写 + 训练集导出 | ⏳ |
| 06 | B 站直链代理 | ⏳ |
| 07 | 双机离线算力扩展（Mac worker / speakers+separate 智能路由） | ✅ 已上线；事实见 `docs/HANDOVER-MAC-WORKER.md`，经验总结见 `docs/DUAL-MACHINE-EXPERIENCE.md` |

## 8. 多线程 / 并行策略

- GPU **双车道**：主池（1 worker，whisper / demucs / 训练，大显存串行防 OOM）+
  小任务副道 `vc-gpu2`（1 worker，ECAPA 声纹类 ~1GB）——声纹任务与 whisper/demucs
  **并行**执行，用小前向填满大任务的 GPU 空档，主池串行防 OOM 规则不受影响。
- 多素材扫描（识别 / 重匹配）带**预解码流水线**：下一素材的 ffmpeg 解码与当前
  素材的 GPU 批量前向重叠（`_pf_pool` 单线程 + read_mono16k 缓存）。
- CPU 池默认 2 worker（ffmpeg / 下载 / 降噪等），另承接**小声纹任务**：声纹缓存
  已暖时，声纹反馈 / 空白区补扫直接提交 CPU 池并用同模型 CPU 实例（`use_cpu_embed`），
  不排在 whisper/demucs 长任务后面；冷缓存首轮仍走 GPU 批量（见 `_emb_cache_warm`）。
- 声纹反馈打包：前端把静默期（10s 防抖）修正分批 `/speakers/absorb`（只并质心，
  CPU 池），修正彻底安静后链尾调一次 `/speakers/rescan`（全量比对+写回）——
  多轮修正只做一次全量比对；一站式 `/speakers/feedback` 保留兼容。
- 后台 worker 线程（两个池）统一低于正常优先级 + 亲和核限制（Windows，默认
  前台留 1/3 逻辑核，`VC_BG_AFFINITY` 可调），子进程（ffmpeg 等）继承掩码——
  用户前台操作（浏览器/UI）永远优先。
- 数据集导出按片段并行：每片段独立 ffmpeg（切+去静音 → 归一 → 校验），
  顺序预分配编号后放入有界线程池（默认 min(4, cpu)），输出文件/list.txt 与串行逐字节一致。
- 视频导入时 抽音频 / 转预览 / 提内嵌字幕 三路并行。
- **剪辑页渲染内存**（浏览器侧防崩溃）：训练吃满 15GB 显存时，Chrome GPU 进程
  的 canvas/纹理分配一旦失败就把标签页打崩（STATUS_BREAKPOINT）。代码侧减压：
  ① 波形 zoom 上限按素材时长动态封顶（总滚动宽度 ≤80k px，旧上限 200 对
  3.5h 素材意味着 2.5M px 滚动宽 + 每秒一个 notch 克隆 × 上万个）；
  ② Ctrl+滚轮缩放 120ms 节流 + 步幅 1.5→1.25（每格都是全画布重绘）；
  ③ 波形 `<audio>` 全页复用一个（外部媒体模式 + preload=metadata），阻止
  浏览器默认把整条 wav 灌进媒体缓存、也不逐次遗弃 detached 媒体元素；
  ④ 项目切换时清 peaksCache（item id 不跨项目，纯白占堆内存）。
- **闲置进化**（`app/idle_evolve.py`）：Windows `GetLastInputInfo` 系统键鼠空闲超
  `VC_IDLE_EVOLVE_MIN`（默认 20 分钟）且无任何任务时，逐项目把声纹底座升级到最强
  模型（ERES2Net，必要时下载）。worker 全程用**私有**强源实例（不动全局），成功
  收尾才 `adopt_embedder` 切全局 + 池记 `emb_model` tag；吸收/重扫/补扫入口有
  `_voiceprint_gate` 跨空间守卫（池 tag ≠ 当前源 → 跳过声纹写，绝不把 A 空间嵌入
  并进 B 空间质心）。用户一键鼠恢复 → 下一跳取消任务（≤60s）。
- **任务自动恢复**（`app/web/resume.py`）：提交任务时传 `resume={...}`（JSON 可
  序列化重跑载荷，落 `tasks.resume_json` 列）；服务意外退出后下次启动把 interrupted
  且带载荷的任务按 kind 注册表**重新提交同参任务**（speakers / gapscan / absorb /
  rescan / feedback / transcribe / subs / train；import/denoise/separate 等有外部
  副作用或会重复产物的不恢复）。载荷随新任务再次持久化，连续崩溃也不丢；链式任务
  （depends_on）不恢复。前端轮询遇 404（旧 id 失踪）清幽灵任务、解冻反馈链并重挂
  新任务（tasks.js pollTasks / pool.js resetFeedbackChain）。
- **转写结果缓存**（`app/asr_cache.py`）：`asr_cache` 表按「素材 + 模型 + 语言 +
  task + 输出形态（词流/分段流）」缓存 Whisper 的**原始输出**，行内带 wav 指纹
  （mtime+size），素材重生成后读时失效、写时覆盖；素材删除级联清理。片段文本是
  词流映射出来的，所以**与切分无关**——换片段切分、重跑识别、换模型再换回来都
  命中。命中路径与未命中路径各自重做规范化/映射等轻量后处理，产物逐位一致。
  `transcribe_clips_full` / `transcribe_timed` 经可选 `cache` + `item_id` 参数接入
  （transcribe.py 不依赖 db），worker 传 `AsrCache(c.cfg.workdir)`。取消发生在
  Whisper 消费阶段不入库（词流不完整）；收齐后的取消先入库再抛——恢复重跑直接命中。
  这与任务自动恢复互补：转写完之后的任何阶段崩溃，重跑都不再重过 GPU。
- **训练前质检链**（`app/web/training.py` `_quality_gate` + `app/trainprep.py`）：
  「开始训练」（一键全链）第一步强制执行 **人声提纯（demucs）→ 降噪 → 高质量识别
  → 评分**，跑完才允许导出/训练。要点：
  - 提纯链能复用就复用：按 `derived_from`+`kind` 找最新 vocal→denoised 派生项
    （与手工清洗同一登记路径），没有才跑 demucs/降噪；导出源整体替换为提纯音频
    （时间轴逐秒对齐，片段无需迁移）。**单跑导出**（质检关）也会用同一判据
    解析已有提纯链换源（`trainprep.resolve_purified`，纯 DB 查找）——去静音
    （trimmed）派生会移时间轴，永不参与换源。
  - 高质量识别跑在提纯音频上（模型 `settings.hq_model` 默认 large-v3，走 asr_cache
    重跑免费；语言按素材内片段多数 `trainprep.majority_language`，不再硬编码 ja）；
    识别文本只回填**未 locked** 的片段（locked=人工成果任何自动流程不得
    覆盖，同全库契约；`settings.hq_retext` 可整体关闭文本更新）。
  - 评分打在提纯音频上写回 seg["q"]；`merge_locked_segments` 对 locked 片段收敛
    人工字段时放行 q 刷新（机器指标非人工成果）。
  - `settings.min_score`（默认 0=不过滤）经 `build_dataset` 透传给数据集导出；
    `role_clips` 把片段 q 带进 `DatasetSegment.score`——导出按分数降序、
    min_score 过滤由此真正生效。
  - **训练素材筛选**（按角色）：训练页可逐素材勾选参与与否，存角色池
    `ch["train_exclude"]`（排除清单——新素材默认参与）。质检门/导出
    （`role_clips(exclude_items=…)`）/试听参考按此过滤；剪辑页展示不受影响。
    「按评分预筛」按素材平均 q 一键排除低分素材。
  - **指纹跳过**（重训加速）：导出与预处理各存确定性指纹（`app/gptsovits.py`
    `.vc_export.json` / `.vc_preprocess.json`）——片段/文本/评分/源音频/参数
    未变时整段跳过，「数据没动只重训」时全链只剩训练本身的花费。
  - **资源与磁盘**：评分走 `read_wav_windows` 流式逐窗口解码（整素材 wav 不再
    整份进内存，1h 素材 ≈700MB→O(窗口)，口径与全量路径逐值一致）；质检门
    提纯后人声即提走、demucs 伴奏 stem 即弃回收；「清理提纯缓存」按钮把项目内
    vocal/denoised 派生送回收站（14 天可恢复；代价是派生 id 变化 → asr_cache
    失效，下次训练重新提纯+识别）。试听参考音频取提纯源（与训练数据同域）。
  - **校验拦截**：导出片段经 `validate_dataset_clip`（1~15s / 静音占比 / 削波）
    校验不通过 → **不写入训练集**、进 skipped（此前只记录不拦截，坏片段直接
    进 list.txt 参与训练）。
  - **长片段切分**：>15s 的片段导出前按句子均衡切分（`trainprep.split_long_segments`，
    纯内存不动项目文件；音频切点优先取质检词流缓存的词间隙≈停顿；人工文本
    只被切分、从不替换）。
  - **自适应降噪**：固定强度降噪有损音色风险——降噪前后各评分一次（流式窗口），
    平均 q 提升 < 1.5 分即丢弃降噪结果、采用提纯原声（`_DENOISE_MIN_GAIN`）。
  - **训练后自动评估（试金石）**：val_ratio>0 时训练结束取 `val_list.txt` 样本
    重建合成 → Whisper 回验 CER + ECAPA 声纹相似度（`app/train_eval.py`，依赖
    注入可单测），写入 `training_runs` 表与训练日志——重训对比从此有数字；
    评估顺带把推理服务拉起，可直接试听。
  - **断点防护**：训练管线在写训练配置时比对数据指纹与断点目录旁记录的
    `.vc_train_sig`——不一致（数据变了）就把 logs_s*/s1* 断点目录归档为
    `.pre<时间戳>`，本次从头训练。否则续训会「从上次 epoch+1 继续」静默跳过
    新数据（实测事故：素材定稿后重训，S2 显示 epoch16 起步瞬间 done）。
    注意训练页的**排除清单**同样影响数据：定稿新素材后记得在「训练素材」列表
    取消勾选排除，否则导出根本不含它。
  - **权重发现按 mtime**：`discover_weights` 取「最近一次训练落盘」的权重
    （mtime 新者优先，同秒才比 epoch 号）。只按 epoch 号取最大在「重训把轮数
    调小」时会把上一轮的高号旧权重（如旧 e40）当成本轮产物注册进角色——
    评估、试听、推理全部吃旧权重且无从察觉（实测事故）。换数据重训请配合
    归档/清理旧权重目录（logs_*.prev* 只归档训练中间态，权重目录同查同清）。
  - 单阶段入口（仅预处理 / 仅 S2 / 仅 S1）不触发质检；质检中断后自动恢复重跑时
    提纯链与识别缓存全部命中，只补未完成的部分。
  - **训练页日志**：日志坞独立在页面底部（整页宽，可拖高 / 折叠 / 放大；高度与
    「跟随」「进度条」开关记在 `localStorage`），原先挂在中间列末尾——素材列表
    一长就被压成两三行，S2/S1 的长进度行根本没法读。「开始训练」钉在管线标题栏，
    不随阶段卡列表滚动。日志接口只读文件尾部（`LOG_TAIL_BYTES` 512KiB / 2000 行：
    日志能涨到几十 MB 且 95% 是进度条，页面 2.5s 轮询一次，全量 `read_text` 每次
    白花约 0.2s CPU）；前端默认折叠 tqdm/lightning 进度行、保留最新一条当读数，
    「进度条行」可切回全量。三列栅格的中列用 `minmax(0, 1fr)`：`1fr` 的最小尺寸
    是内容宽度，长素材名会把右列配置栏挤出视口。
- 后台 worker 线程没有 Flask app context：worker 一律接收 WebContext 实例，
  不要调用 current_app（那是请求线程专用）。

## 9. 开发约束

- 处理模块（非 server.py）**不 import flask**，保持可单测
- 长任务必须后台执行并上报进度，禁止阻塞 HTTP 请求线程
- 导出/写文件统一 utf-8；路径一律 `Path` 处理
- 训练集导出遵守 GPT-SoVITS 规范（32k 单声道 / 1~15s / list.txt 格式）
- 降噪保持保守默认，绝不默认过度处理
