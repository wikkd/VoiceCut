# 评估报告 — 鹿目圆-v3-final（g4v15）

## 选版
固定 30 条 val（seed 20261002），交叉配对 GPT{4,6,8}×SoVITS{10,15,20} 共 9 组
+ 上一代 v2-clean 同卷对照，g4v15 优胜。
明细：`workdir/training/v3final_scan_20261002-220446.json`。

## 60 条扩容复核（2026-10-02）
| 版本 | CER 均值 | CER 中位 | 声纹相似度 | DNSMOS |
|---|---|---|---|---|
| **v3-final g4v15（本版）** | 5.3% | **3.7%** | 0.566 | 2.71 |
| v2-clean g8v20（上一代） | 7.7% | 4.8% | 0.562 | 2.68 |

分层（g4v15）：exclaim 13.6%（n=6，截断 0）／ normal 3.7%（n=37，截断 0）／ long 3.9%（n=17，截断 0）。
原始数据：`workdir/training/reeval60_20261002-221651.json`。

## 口径
- CER：faster-whisper（large-v3）转写 vs 人工标注，NFKC 归一去标点后编辑距离；
- 声纹相似度：合成音频与参考音频的说话人嵌入余弦；
- MOS：DNSMOS（speechmos，onnxruntime CPU，12s 截断）；
- 评估链合成走与生产一致的兜底（感叹自动择优、截断换 seed 重试）；
- 同音异写（わたし/私 等）计入 CER，属测量假阳性，实际发音正确。
