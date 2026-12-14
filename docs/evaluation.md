# 验证记录 · Evaluation

[简体中文](#简体中文) · [English](#english) · [README](../README.md)

## 简体中文

### 桌面端自动压缩

2026 年 12 月 14 日，Windows 上的 Antigravity 桌面端，Gemini 4 Neon Extra High。插件组在单独的实验项目中运行，使用与发布包相同的 13 个 Python 引擎模块。原生对照与插件组各一条对话，六轮提问一致，分批加入的合成数字数据经 SHA-256 校验一致。两组均由宿主自动压缩。

| 配置 | 压缩前输入量 | 首答输入量 | 首答 | 第二答 | 误用撤销值 |
|---|---:|---:|---:|---:|---:|
| 原生 Neon | 528,877 | 22,729 | 15/15 | 15/15 | 0 |
| Neon + v0.4.1 | 529,737 | 23,003 | 15/15 | 15/15 | 0 |

输入量为输入 token 与缓存读取 token 之和。评分包含 1 个目标、6 项约束、4 项决定及最终配置、4 项待办。首答逐项核对代号和含义，第二答检查 JSON 分类。两次提问均未附答案或要求查档。两组原生摘要都提及旧值，两组回复都正确采用新值。

插件在用量达到 268,960 时预注入当时的 14 项有效信息，估算 381 tokens。达到 413,563 后，用 133 tokens 补入新增约束。压缩后第一答结束，插件才补入 372 tokens 的恢复消息。三次注入标记均在桌面系统消息中找到。另以发布版 MCP 入口从独立实验库中搜索并精确取回更正原文。

本例确认了注入顺序和两次回复的内容。原生对照也达到满分，无法推算插件的准确率增益。两组从检查点到首次响应步骤的创建时间间隔分别为 29 秒和 43 秒，包含宿主和在线服务等待。单次对照无法分离插件造成的耗时。

### 离线回放

公开测试集的 58 项测试在 Windows、Python 3.14.4 下通过。使用 [回放脚本](../scripts/benchmark_cycles.py) 对同一份持续增长的合成历史模拟 10 次检查点，从累计约 512K 增长到 5M tokens。每次将脚本指定的摘要与插件补充合并后均命中 13/13 个固定标记，撤销值和排除项命中均为 0。该指标衡量文本可见性，真实模型首答只在上面的桌面实验中评分。

## English

### Desktop auto-compaction

On December 14, 2026, we ran Gemini 4 Neon Extra High in Antigravity for Windows. The plugin ran in an isolated project with the same 13 Python engine modules as the release. We used one conversation per configuration, the same six prompts and matching SHA-256 hashes for the batches of synthetic numeric data. Antigravity triggered both checkpoints automatically.

| Configuration | Last pre-compaction input | First reply input | First reply | Second reply | Retired values used |
|---|---:|---:|---:|---:|---:|
| Native Neon | 528,877 | 22,729 | 15/15 | 15/15 | 0 |
| Neon + v0.4.1 | 529,737 | 23,003 | 15/15 | 15/15 | 0 |

Input includes cache reads. We checked one goal, six constraints, four decisions or final settings and four open tasks. We verified the meaning of each label in the first reply and its JSON category in the second. Neither prompt supplied the answers or requested retrieval. Both summaries mentioned retired values, and both sets of replies used the corrections.

At 268,960 tokens the plugin prepared all 14 facts then in effect, using an estimated 381 tokens. After 413,563 tokens it added the new constraint in a 133-token update. The 372-token recovery message arrived after the first post-checkpoint reply. All three markers appeared in desktop system messages. A separate local MCP test retrieved the original correction from the isolated archive using the release entry point.

This run verified the event order and both replies. The native control also scored full marks, so the comparison cannot establish an accuracy gain. The gaps between checkpoint and first response step creation were 29 seconds for the control and 43 seconds with the plugin. These include host and service time. A single pair cannot isolate plugin overhead.

### Offline replay

All 58 public tests passed on Windows with Python 3.14.4. The [replay script](../scripts/benchmark_cycles.py) simulated ten checkpoints on one growing synthetic transcript, from about 512K to 5M cumulative tokens. Each scripted summary plus its recovery message contained 13/13 target markers, with zero retired or excluded markers. This measures visibility in text. Only the desktop experiment above scored actual model replies.

[Build and replay · 构建与回放](../README.md#development--开发)
