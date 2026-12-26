# 鹿目圆 GPT-SoVITS 语音模型 v3-final（g4v15）

基于 GPT-SoVITS v2ProPlus 训练的鹿目圆（まどか）日语语音合成模型。
训练素材 3651 段 / 308.4 分钟：《魔法少女まどか☆マギカ》TV・剧场版・广播剧 + 游戏《原神》荧（日配）。
仅供个人学习与研究使用，素材版权归原权利方所有。

## 文件清单
- `GPT_weights_v2ProPlus/鹿目圆-v3-final-e4.ckpt` — GPT 权重（epoch 4）
- `SoVITS_weights_v2ProPlus/鹿目圆-v3-final_e15_s4965.pth` — SoVITS v2ProPlus 权重（epoch 15，step 4965）
- `refs/` — 精选参考音频 4 条（3~10s），`prompt_texts.tsv` 为各条对应的提示文本
- `samples/` — 未调参直出的验收样音 5 条（同号 .txt 为合成文本）
- `EVALUATION.md` — 评估方法与结果
- `CHECKSUMS.txt` / `RELEASE.json` — 校验和与元数据

## 独立 GPT-SoVITS 环境使用
1. 两个权重分别放入 GPT-SoVITS 的 `GPT_weights_v2ProPlus/` 与 `SoVITS_weights_v2ProPlus/`；
2. WebUI「推理」页选择该组权重（v2ProPlus），加载；
3. 参考音频从 `refs/` 取，提示文本必须与 ref 内容一字不差；
4. 推荐参数：top_k 15 / top_p 1.0 / temperature 1.0 / 文本切分 cut5 / 语速 1.0；
5. 感叹短句（≤25 字、！?结尾）建议 temperature 0.85；出现截断或半句换 seed 重试。

## VoiceCut 内使用
已在训练页登记为 best 权重（gpt e4 + sovits e15），直接合成即可：
- 感叹短句自动 Best-of-N=3 择优 + t0.85 采样档，失败自动换 seed 重试；
- 合成文本自动按层级（感叹/普通/长句）挑选同类参考音频；
- 输出默认 EBU R128 -16 LUFS 响度归一。

## 已知限制
- 外来语人名（アリョーシャ/ディシア/ナヒーダ 等）偶发错读——训练语料外来语密度低，需后续补素材；
- 「わたし/私」「身体/体」等同音异写在 CER 统计中计为错误，实际发音正确（测量假阳性）；
- 情绪幅度整体偏稳（DNSMOS 2.71），极端情绪样本密度不足。
