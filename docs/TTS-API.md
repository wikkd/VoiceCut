# 语音合成（TTS）接口与方法文档

> 更新日期：2026-10-07 · 适用版本：混合策略引擎上线后（commit 081bbfb 之后）
>
> VoiceCut 语音合成有**两个引擎**：
> - **GPT-SoVITS**（微调模型 g4v15，端口 9880）——日/英语，音色本尊
> - **IndexTTS-2.5**（零样本克隆，端口 9881）——中文母语韵律（须录音棚级 ref）
>
> 服务均懒启动：首次合成请求自动拉起，训练任务起跑前自动停止以释放显存。

---

## 1. HTTP API

服务地址：`http://127.0.0.1:8765`（Web 实例）。以下示例用 Python urllib（**中文文本必须走 UTF-8 编码的 HTTP 库，curl 直接发中文 body 会 400**）。

### 1.1 单句合成

```
POST /api/training/roles/<role_id>/infer
```

请求体（JSON）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `text` | str | **必填** | 合成文本；空 → 400 |
| `project_id` | str | 默认项目 | 项目 id |
| `exp_name` | str | 角色的训练 exp | 实验名（决定用哪个角色模型与权重） |
| `engine` | str | `"auto"` | `auto` / `gptsovits` / `indextts`，见 [§3 引擎分派](#3-引擎分派语义) |
| `text_lang` | str | 跟随 `language` | **合成文本语言**（`ja`/`zh`/`en`）。传 `zh` 即跨语中文 |
| `language` | str | settings 的 `language`（默认 `ja`） | ref 提示语言；未传 `text_lang` 时也作合成语言 |
| `ref_name` | str | null | 指定导出片段名做 ref（在 exp 目录 list.txt 中匹配）；不传走智能选 ref |
| `best_of_n` | int | `0` | `>1` 时启用 Best-of-N 择优（**仅 GPT-SoVITS 生效**，IndexTTS 无 seed 机制） |
| `loudnorm` | bool | `true` | EBU R128 -16 LUFS 响度归一 |

响应 200：

```json
{"audio_url": "/api/training/infer-audio/<exp>", "path": "…/workdir/training/infer_<exp>.wav", "ref": "<所用 ref wav 绝对路径>"}
```

`audio_url` 用 `GET` 取音频（`audio/wav`）；文件不存在 404。

错误码：`400` 文本为空 / `404` 角色不存在 / `409` 该角色训练进行中（显存冲突）/ `500` 合成失败（含 IndexTTS 未部署提示）。

示例：

```python
import json, urllib.request
body = {"project_id": "p-2228d82dc9", "exp_name": "鹿目圆-v3-final",
        "text": "你好，我是鹿目圆。", "text_lang": "zh", "engine": "auto",
        "loudnorm": False}
req = urllib.request.Request(
    "http://127.0.0.1:8765/api/training/roles/char_f4180f57d6/infer",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=600) as r:
    result = json.loads(r.read().decode("utf-8"))
# 结果 wav：result["path"]；播放：http://127.0.0.1:8765 + result["audio_url"]
```

### 1.2 批量合成

```
POST /api/training/roles/<role_id>/batch-infer
```

请求体：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `texts` | list[str] | **必填** | 台词列表，每句一条；空 → 400；**上限 200 句** → 400 |
| `project_id` | str | 默认项目 | |
| `exp_name` | str | 角色 exp | |
| `engine` | str | `"auto"` | `auto` 时**逐句判语言**（中文句→IndexTTS、日/英句→GPT-SoVITS），混排台词无需分组 |
| `text_lang` | str | settings.language | 批级语言（auto 逐句判定时的拉丁字符句回落此值） |
| `best_of_n` | int | `3` | 仅 GPT-SoVITS 句生效 |
| `loudnorm` | bool | `true` | |

响应 200（**异步任务**）：`{"task_id": "<12位hex>", "count": 5, "exp": "…"}`

轮询任务（3 秒间隔即可）：

```
GET /api/tasks/<task_id>
```

任务结构：`{id, kind: "tts", status: pending|running|done|error|cancelled, progress: 0~1, message, result, error, …}`。`done` 时 `result`：

```json
{"zip": "/api/training/batch-audio/batch_<exp>_<ts>.zip",
 "dir": "…/workdir/training/batch_<exp>_<ts>",
 "ok": 5, "total": 5,
 "lines": [{"index": 1, "text": "…", "file": "001.wav", "ok": true, "engine": "indextts"},
           {"index": 2, "text": "…", "ok": false, "error": "…(≤160字)"}]}
```

下载 zip：`GET /api/training/batch-audio/<name>`（name 须 `.zip` 结尾，`as_attachment`）。

其他任务端点：`GET /api/tasks/active`（运行中快照）、`POST /api/tasks/<task_id>/cancel`。

### 1.3 合成相关配置

`GET /api/training/config` → `{"settings": {...}}`；`POST` body `{"settings": {...}}`。合成相关键（持久化于 `workdir/settings.json`）：

| 键 | 默认 | 说明 |
|---|---|---|
| `api_port` | `9880` | GPT-SoVITS api_v2 端口 |
| `indextts_root` | `<仓库>/index-tts`（存在时） | IndexTTS 仓库根 |
| `indextts_python` | 自动探测其 `.venv` | IndexTTS 专属解释器（py3.11 + torch cu128） |
| `indextts_port` | `9881` | IndexTTS 服务端口 |
| `language` | `"ja"` | 默认合成语言（训练数据语言同一键） |

### 1.4 训练状态与权重

`GET /api/training/status?project_id=<pid>` → `roles[].weights` 为**磁盘最新**权重（mtime）。推理实际使用的是 `weight_registry` 登记的 **best 权重**（`is_best=1`，训练完自动评估登记；未登记或文件缺失回落最新轮）。日志 `workdir/training/<exp>.infer.log` 记录实际权重来源。

---

## 2. Python 内部调用层

### 2.1 GPT-SoVITS 引擎（`app/gptsovits.py`）

```python
gptsovits.infer(settings, exp, *, text, ref_wav, prompt_text,
                text_lang="ja", prompt_lang="ja", log_cb=None,
                weights=None, seed=-1, temperature=1.0,
                text_split_method="cut5") -> bytes
```

- **感叹短句自动分派**：≤25 字且 `！?！？!?` 结尾 → 自动转 `infer_best_of_n(n=3)`，专用采样档 t=0.85。
- **兜底三闸**（预期时长 ≥2s 时启用）：过短（<80% 预期）/静音塌缩（RMS<0.03）/复读 runaway（>6 倍预期），命中换 seed 重试最多 2 次。预期时长按语速假设估算：日文 9 字/秒、中文 6 字/秒。
- `weights` 不传时**调用方**（web 层）已注入登记 best；直接调用传 None 则用 mtime 最新轮。

```python
gptsovits.infer_best_of_n(settings, exp, *, text, ref_wav, prompt_text,
                          text_lang="ja", prompt_lang="ja", log_cb=None,
                          weights=None, seed=-1, n=3, exclaim=False, **kw) -> bytes
```

n 个候选（seed 素数步长 7919 递推）→ CER×100 + (5−DNSMOS)×2 + 静音罚 50 打分取最优；满分提前停；全败抛最后异常。服务管理：`start_api(settings, exp, *, log_cb, weights)`（单例+签名防重启+端口遗留清理，240s 超时）、`stop_api()`。后处理：`loudnorm_wav(wav_bytes, target_i=-16.0)`。

### 2.2 IndexTTS 引擎（`app/indextts.py`）

```python
indextts.infer(settings, *, text, ref_wav, lang="ZH", log_cb=None) -> bytes
```

- `ref_wav` 必须是**本地存在的 wav 文件路径**（3~10s 干净人声，录音棚来源优先）。
- 无 seed/BoN/温度参数——同参数重合成有采样随机性，偶发质量波动重合成一次即可。
- 服务管理：`start_server(settings, *, log_cb)`（单例+签名，首次加载模型 20~40s）、`stop_server()`（幂等，训练前调）、`settings_ready(settings=None)`（部署完整性）。

### 2.3 服务本体协议（`scripts/indextts_server.py`，跑在 index-tts 专属 venv）

- `GET /health` → `{"ok": true, "model": "IndexTTS-2.5", "loaded": bool}`
- `POST /tts`：body `{"text", "ref_wav", "lang"}`（lang 大小写不敏感）→ 200 `audio/wav` bytes；`400` 参数缺失/ref 不存在；`500` 推理异常。推理全局串行。

### 2.4 参考音频选择

```python
train_eval.pick_ref_for_text(segs, sources, text, *, ref_dir=None) -> (ref_wav路径, prompt文本)
```

选择规则（按序）：
1. **硬约束**：片段 3~10s（api 硬校验），排除含 `♪`；
2. **tier 同层优先**：exclaim（≤4s 感叹）/ long（>8s）/ normal，按合成文本估时长分层；
3. **来源三层优先**：广播剧人声提纯版（`_人声`/`_降噪`，圆本尊声线）> 游戏素材（+5）> 非录音棚（+50）；层内时长贴近期望 + 高分优先；
4. **底噪实测门**：切出后 50ms 帧 RMS 10 分位 >0.004 换次优，全脏取最低者兜底；
5. **切片缓存**：`workdir/training/ref_cache/ref_{item_id}_{start}_{end}.wav`（PCM_16 单声道，绝对路径）。

web 层入口 `_pick_ref_clip(segs, sources, text)`：text 非空走上述逻辑，空文本走旧的时长贴近 4s 逻辑。权重解析 `_infer_weights(c, exp)`：weight_registry best 优先（gpt/sovits 各一条，缺一回落 discover_weights）。

---

## 3. 引擎分派语义

`_resolve_engine(engine, text_lang)`：

| engine 值 | 行为 |
|---|---|
| `auto`（默认） | `text_lang=zh` → IndexTTS（中文母语韵律）；`ja`/`en` → GPT-SoVITS（本尊音色） |
| `gptsovits` | 强制 GPT-SoVITS（含跨语中文，输出带日语腔） |
| `indextts` | 强制 IndexTTS（含日文跨语）；未部署 → 500 明确报错，不静默回落 |

批量 `auto` 的逐句判定 `_auto_line_lang(text, fallback)`：**有假名 → ja；无假名有汉字 → zh；其余 → 回落批级 text_lang**。BoN 只对 GPT-SoVITS 句生效。

前端（training.js）：单句 `doInfer` 传全部字段；批量 `doBatchInfer` 传 `project_id/exp_name/texts/text_lang/engine`（best_of_n/loudnorm 吃服务端默认 3/true），3 秒轮询任务、done 挂 zip 链接。

---

## 5. 快速响应式合成（流式）

长段对话不想等整段合成完：提交后按 **2~3 句一段**（30~80 字）切分，逐段合成，每段就绪即可播放。

### 5.1 提交

```
POST /api/training/roles/<role_id>/stream-infer
```

请求体与单句 infer 同构（`text` 放整段长文本）；响应：

```json
{"task_id": "<12位hex>", "segments": 7, "exp": "鹿目圆-v3-final"}
```

切分规则：按标点（`，。！？、；：,.!?;:\n`）断句，累积 2~3 句且 30~80 字成段；无标点超长文本按 80 字硬切。`engine=auto` 时逐段判语言（假名→ja 走 GPT-SoVITS、无假名有汉字→zh 走 IndexTTS）。### 5.2 轮询分段就绪清单

```
GET /api/training/roles/<role_id>/stream-segments/<task_id>
```

```json
{"task_id": "…", "status": "running", "ready": 2, "total": 7,
 "segments": [{"index": 1, "url": "/api/training/stream-audio/<task_id>_001.wav",
               "text": "…", "duration": 6.8, "engine": "indextts"}]}
```

`segments` 只含已就绪段（按 index 升序）；`status=done` 后含 `ok`（成功段数）与 `full`（整段拼接 `full.wav` 的下载 url）。运行中读 partial 内存通道，结束后读任务 result。

### 5.3 取分段音频

```
GET /api/training/stream-audio/<task_id>_<NNN>.wav
```

URL 带 task_id 前缀防跨任务串名；非法格式 400，不存在 404。

### 5.4 前端行为（参考实现，training.js doStreamInfer）

轮询 1.2s → 新就绪段按 index 入播放队列 → `<audio>` 顺序播放（`onended` 接下一段）→ done 后显示整段下载链接。典型延迟：模型暖机后**首段约 10~15s** 就绪；冷启动首请求额外含双引擎模型加载（GPT-SoVITS api + IndexTTS 各 20~40s）。

### 5.5 与普通合成的取舍

- 段间衔接是 200ms 静音（各自独立合成），韵律连贯性弱于整段一次合成；
- 段级 loudnorm，整段响度一致性略降；
- 某段合成失败不中断整体（该段标记失败，其余照常）；
- IndexTTS 段无 seed，偶发质量波动重合成该段即可。

---

## 6. 产物路径约定（`workdir/training/` 下）

| 产物 | 路径 | 说明 |
|---|---|---|
| 单句音频 | `infer_{exp}.wav` | 覆盖式，仅保留最后一次 |
| 单句日志 | `{exp}.infer.log` | 追加式，含引擎/权重来源行 |
| 批量目录 | `batch_{exp}_{unix时间戳}/` | 每批独立 |
| 批量句子 | `{i:03d}.wav`（001.wav 起） | 仅成功句 |
| 批量清单 | `manifest.json` | `{exp, role, lines[], engines 计数, weights 来源}` |
| 批量包 | `batch.zip` | 成功 wav + manifest（STORED 不压缩） |
| ref 缓存 | `ref_cache/ref_{item_id}_{start}_{end}.wav` | 跨请求复用 |

`exp` 在文件名中经 `sanitize()`：非法字符与空白→`_`，最长 48 字符。

**默认值速查**：GPT-SoVITS 9880 / IndexTTS 9881 / WebUI 9874；服务启动超时 240s；合成 HTTP 超时 600s；批量上限 200 句；BoN 批量默认 3；感叹自动 BoN=3 + t=0.85；loudnorm -16 LUFS；ref 窗口 3~10s。

**许可提醒**：IndexTTS-2.5 输出受 bilibili 模型许可约束——仅限配音使用，**不得用于训练其他模型**。
