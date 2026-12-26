# 验证记录 · Evaluation

[简体中文](#简体中文) · [English](#english) · [README](../README.md)

## 简体中文

### v0.5.0 · 三个模型的自动压缩

2026 年 12 月 27 日，在 Windows 上用 agy CLI 1.6.4 运行 High 档模型。三个独立测试项目各有自己的归档库，使用与安装包一致的 Python 引擎。每个模型各跑一条对话，四批合成数字的 SHA-256 一致。每批要求模型复述末尾校验码，12 次均匹配。每条对话都由宿主自动压缩一次。

| 模型 | 压缩前输入 | 首答输入 | 复答输入 | 首答 | 复答 | 原文查档 |
|---|---:|---:|---:|---:|---:|---|
| Gemini 4 Carbon | 530,746 | 23,911 | 28,179 | 29/29 | 29/29 | 2 次调用 |
| Gemini 4 Neon | 530,061 | 23,139 | 25,266 | 29/29 | 29/29 | 2 次调用 |
| Gemini Helium | 529,982 | 23,133 | 25,144 | 29/29 | 29/29 | 2 次调用 |

输入量包含缓存读取。两次问题都只要求列出当前有效代号，未提供答案，也未使用工具。按 1 个目标、16 项约束、4 项决定及最终设置、4 项已完成、4 项待办逐组核对。六次回答均无漏项、误分、重复或多余的旧值。

每条对话压缩前收到两条插件消息，估算分别为 383 和 148 tokens。按同一任务的最新状态计算，两条消息合计覆盖 29 项。宿主在首答后才接收恢复消息。另行要求查档时，只为实验库开放两个读取工具。每个模型均先搜索，再用搜索结果的 `record_id` 取回最初的用户消息，正确说出已被替换的区域值。

### 状态保留与交接

在每个模型的另一组 17 项对照中，v0.4.1 和开发中的 v0.5.0 均答对首答和复答。三条旧版预注入中都包含过期区域值，并把已完成任务同时列为待办。新版在同一输入下消除了这两种冲突。这个对照能说明注入文本的变化，无法据此计算模型准确率的提升。

交接测试在同一工作区使用两个来源和五个全新接收会话。两个指定角色各接收一次正确内容。普通开场、角色不匹配和重复领取均未收到交接。另有离线测试覆盖同名冲突、过期、子会话、切换日志和源文件变化。

### 本地性能

在同一台 Windows 机器上交替运行 [回放脚本](../scripts/benchmark_cycles.py)，每版四次，每次从约 512K 到累计 5M tokens，共 40 个检查点。每次计时包含 Python 子进程启动和钩子处理。表中为各阶段的中位数和第 95 百分位耗时，单位为毫秒。小幅差异易受本机负载影响。

| 阶段 | v0.4.1 中位数 | v0.5.0 中位数 | v0.4.1 P95 | v0.5.0 P95 |
|---|---:|---:|---:|---:|
| 压缩前准备 | 205.31 | 135.22 | 318.52 | 177.54 |
| 无变化检查 | 63.30 | 61.16 | 83.72 | 75.03 |
| 更新检查 | 63.55 | 60.33 | 80.10 | 72.93 |
| 归档与恢复 | 391.20 | 336.00 | 595.63 | 545.50 |

两个版本的回放每次都命中 13/13 项，撤销项和排除项均为零。回放衡量脚本摘要与恢复消息合并后的文本覆盖率，不含在线模型耗时。另可运行 [十轮状态变更测试](../tests/test_checkpoint_sequence.py)，独立核对压缩前两条消息中的有效项。

### v0.4.1 · 桌面端自动压缩

2026 年 12 月 14 日，Windows 上的 Antigravity 桌面端，Gemini 4 Neon Extra High。插件组在单独的实验项目中运行，使用与发布包相同的 13 个 Python 引擎模块。原生对照与插件组各一条对话，六轮提问一致，分批加入的合成数字数据经 SHA-256 校验一致。两组均由宿主自动压缩。

| 配置 | 压缩前输入量 | 首答输入量 | 首答 | 第二答 | 误用撤销值 |
|---|---:|---:|---:|---:|---:|
| 原生 Neon | 528,877 | 22,729 | 15/15 | 15/15 | 0 |
| Neon + v0.4.1 | 529,737 | 23,003 | 15/15 | 15/15 | 0 |

输入量为输入 token 与缓存读取 token 之和。评分包含 1 个目标、6 项约束、4 项决定及最终配置、4 项待办。首答逐项核对代号和含义，第二答检查 JSON 分类。两次提问均未附答案或要求查档。两组原生摘要都提及旧值，两组回复都正确采用新值。

插件在用量达到 268,960 时预注入当时的 14 项有效信息，估算 381 tokens。达到 413,563 后，用 133 tokens 补入新增约束。压缩后第一答结束，插件才补入 372 tokens 的恢复消息。三次注入标记均在桌面系统消息中找到。另以发布版 MCP 入口从独立实验库中搜索并精确取回更正原文。

本例确认了注入顺序和两次回复的内容。原生对照也达到满分，无法推算插件的准确率增益。两组从检查点到首次响应步骤的创建时间间隔分别为 29 秒和 43 秒，包含宿主和在线服务等待。单次对照无法分离插件造成的耗时。

### v0.4.1 · 离线回放

公开测试集的 58 项测试在 Windows、Python 3.14.4 下通过。使用 [回放脚本](../scripts/benchmark_cycles.py) 对同一份持续增长的合成历史模拟 10 次检查点，从累计约 512K 增长到 5M tokens。每次将脚本指定的摘要与插件补充合并后均命中 13/13 个固定标记，撤销值和排除项命中均为 0。该指标衡量文本可见性，真实模型首答只在上面的桌面实验中评分。

## English

### v0.5.0 · Automatic compaction on three models

On December 27, 2026, we ran the High variants in agy CLI 1.6.4 for Windows. Each model had a separate project and archive with the same Python engine as the installable package. We ran one conversation per model. The four batches of synthetic numbers had matching SHA-256 hashes across runs. All 12 end-of-batch check codes matched. The host automatically compacted each conversation once.

| Model | Before compaction | First reply input | Second reply input | First reply | Second reply | Source lookup |
|---|---:|---:|---:|---:|---:|---|
| Gemini 4 Carbon | 530,746 | 23,911 | 28,179 | 29/29 | 29/29 | 2 calls |
| Gemini 4 Neon | 530,061 | 23,139 | 25,266 | 29/29 | 29/29 | 2 calls |
| Gemini Helium | 529,982 | 23,133 | 25,144 | 29/29 | 29/29 | 2 calls |

Input counts include cache reads. Both questions asked for current labels by category without giving the answers. Neither reply used tools. We checked one goal, 16 constraints, four decisions or final settings, four completed tasks and four open tasks. All six replies matched the expected groups exactly, with no missing, extra, duplicate or misclassified items.

The two pre-compaction messages used an estimated 383 and 148 tokens. Taking the latest status for each task, they covered all 29 items. The host received recovery after the first reply. For a separate source check, we granted access only to the two read tools in the test archive. Each model searched, used the selected `record_id` to retrieve the original user message and returned the retired region value.

### State tracking and handoffs

In a separate 17-item comparison on all three models, v0.4.1 and a development build of v0.5.0 both scored full marks on the first and second replies. All three older pre-compaction messages contained a retired region value and listed a completed task as open. The newer build removed both conflicts with the same inputs. This demonstrates a change in the injected text. The scores leave no room to estimate an accuracy gain.

One workspace hosted two sources and five fresh receiving conversations. Each matching role received exactly its own handoff once. An ordinary opening, a wrong role and a repeat claim received none. Offline tests also cover name collisions, expiry, child conversations, log changes and modified sources.

### Local performance

We alternated the two builds on one Windows machine using the [replay script](../scripts/benchmark_cycles.py). Each version ran four times from roughly 512K to 5M cumulative tokens, for 40 checkpoints per version. Measurements include Python subprocess startup and hook execution. Times are in milliseconds. Small differences are sensitive to machine load.

| Phase | v0.4.1 median | v0.5.0 median | v0.4.1 P95 | v0.5.0 P95 |
|---|---:|---:|---:|---:|
| Preparation | 205.31 | 135.22 | 318.52 | 177.54 |
| Unchanged state | 63.30 | 61.16 | 83.72 | 75.03 |
| Update check | 63.55 | 60.33 | 80.10 | 72.93 |
| Archive and recovery | 391.20 | 336.00 | 595.63 | 545.50 |

Both builds retained 13/13 markers at every checkpoint, with zero retired or excluded markers. Replay measures coverage in the scripted summary plus recovery and excludes online model time. The [ten-round state test](../tests/test_checkpoint_sequence.py) separately checks active facts in both pre-compaction messages.

### v0.4.1 · Desktop auto-compaction

On December 14, 2026, we ran Gemini 4 Neon Extra High in Antigravity for Windows. The plugin ran in an isolated project with the same 13 Python engine modules as the release. We used one conversation per configuration, the same six prompts and matching SHA-256 hashes for the batches of synthetic numeric data. Antigravity triggered both checkpoints automatically.

| Configuration | Last pre-compaction input | First reply input | First reply | Second reply | Retired values used |
|---|---:|---:|---:|---:|---:|
| Native Neon | 528,877 | 22,729 | 15/15 | 15/15 | 0 |
| Neon + v0.4.1 | 529,737 | 23,003 | 15/15 | 15/15 | 0 |

Input includes cache reads. We checked one goal, six constraints, four decisions or final settings and four open tasks. We verified the meaning of each label in the first reply and its JSON category in the second. Neither prompt supplied the answers or requested retrieval. Both summaries mentioned retired values, and both sets of replies used the corrections.

At 268,960 tokens the plugin prepared all 14 facts then in effect, using an estimated 381 tokens. After 413,563 tokens it added the new constraint in a 133-token update. The 372-token recovery message arrived after the first post-checkpoint reply. All three markers appeared in desktop system messages. A separate local MCP test retrieved the original correction from the isolated archive using the release entry point.

This run verified the event order and both replies. The native control also scored full marks, so the comparison cannot establish an accuracy gain. The gaps between checkpoint and first response step creation were 29 seconds for the control and 43 seconds with the plugin. These include host and service time. A single pair cannot isolate plugin overhead.

### v0.4.1 · Offline replay

All 58 public tests passed on Windows with Python 3.14.4. The [replay script](../scripts/benchmark_cycles.py) simulated ten checkpoints on one growing synthetic transcript, from about 512K to 5M cumulative tokens. Each scripted summary plus its recovery message contained 13/13 target markers, with zero retired or excluded markers. This measures visibility in text. Only the desktop experiment above scored actual model replies.

[Build and replay · 构建与回放](../README.md#development--开发)
