# 验证记录 · Evaluation

[简体中文](#简体中文) · [English](#english) · [README](../README.md)

## 简体中文

### v0.5.0 · 每条对话连续压缩十次

2026 年 12 月 27 日，在 Windows 的 agy CLI 1.6.4 上，每个 High 档模型各跑一条独立长对话。31 批合成数据按相同顺序进入每条对话，校验码全部匹配。期间反复更正字段、完成和重新打开任务。每轮有效项从 17 项逐步增加至 29 项。详见[逐轮数据](checkpoints-v0.5.0.csv)。

| 模型 | 累计输入估算 | 批次校验 | 首答全对 | 复答全对 | 压缩前有效项 | 初次查档调用 |
|---|---:|---:|---:|---:|---:|---:|
| Gemini 4 Carbon | 5,079,289 | 31/31 | 10/10 | 10/10 | 239/239 | 9 |
| Gemini 4 Neon | 5,066,616 | 31/31 | 10/10 | 10/10 | 239/239 | 3 |
| Gemini Helium | 5,068,389 | 31/31 | 10/10 | 10/10 | 239/239 | 6 |

累计输入取首次压缩前的输入量，再按轮累加本轮压缩前输入量与上轮复答输入量之差。输入包括缓存读取。这个数字表示同一条对话持续处理的规模，单次上下文窗口仍由宿主管理。

每次压缩后，首答在恢复消息送达前完成，复答在送达后完成。两次都只凭对话回答，逐组检查目标、约束、决定、已完成和待办。缺项、重复、多余旧值和误分均判错。30 次首答与 30 次复答均完全匹配。表中 239 是各轮有效项的累计次数，同一项可跨轮重复计入。30 份归档的精简日志和完整日志逐条配对成功。

十轮测试完成后，先要求每个模型按字段名搜索最多 20 条结果，再读取最早的用户原文。三个模型最终都找到正确记录。表中初次查档计入了重试。宿主有时会将大结果转存到文件，Helium 还曾误用步骤号，改用 `record_id` 后成功。随后仅更新了查档模块和查档说明，压缩与恢复代码保持一致。已安装版本对全部 30 轮的回放均复现了两条压缩前消息。

### 按顺序查找用户原话

用安装版在 30 份长测归档中搜索同一字段，另用最初消息中的独特短语做对照。常规搜索检查目标是否出现在返回的列表中。按顺序查找时，还用 `record_id` 读取整条消息，逐字核对原文。

| 查询 | 目标用户消息 | 命中 | 返回字节中位数 |
|---|---|---:|---:|
| 字段名，前 5 条 | 最早 | 3/30 | 3,588.5 |
| 字段名，前 20 条 | 最早 | 27/30 | 11,382 |
| 独特短语，前 5 条 | 最早 | 30/30 | 3,468 |
| 字段名，`first_user` | 最早 | 30/30 | 869 |
| 字段名，`last_user` | 最近 | 30/30 | 800 |

表内各组查询均使用 `compact=true`。字节数只计算搜索返回的 UTF-8 JSON 正文。三个模型随后在各自原来的长对话中使用 `first_user` 和 `last_user`，从 12 条匹配的用户消息中各选出首尾两条。每个模型调用两次搜索、两次原文读取，6 条消息全部核对成功，无转存或报错。该功能按提及顺序选择原文，是否构成有效决定仍需结合上下文判断。

### v0.5.0 · 高密度单次压缩

2026 年 12 月 27 日，在 Windows 上用 agy CLI 1.6.4 运行 High 档模型。每个模型分别在启用和关闭 Smart Compact 的独立项目中各跑一条对话。启用组使用独立归档库，13 个 Python 引擎模块与安装包逐字节一致。关闭组已核对日志中没有插件消息。六条对话在评分结束前收到的测试指令相同，四批合成数字的 SHA-256 一致。每批要求模型复述末尾校验码，24 次均匹配。每条对话都由宿主自动压缩一次。

| 模型 | 压缩前输入 | 首答输入 | 复答输入 | 首答 | 复答 | 原文查档 |
|---|---:|---:|---:|---:|---:|---|
| Gemini 4 Carbon + v0.5.0 | 530,896 | 23,495 | 26,953 | 29/29 | 29/29 | 2 次调用 |
| Gemini 4 Carbon 关闭插件 | 529,723 | 23,423 | 27,851 | 29/29 | 29/29 | — |
| Gemini 4 Neon + v0.5.0 | 530,078 | 23,192 | 25,374 | 29/29 | 29/29 | 2 次调用 |
| Gemini 4 Neon 关闭插件 | 529,597 | 23,195 | 25,148 | 29/29 | 29/29 | — |
| Gemini Helium + v0.5.0 | 530,095 | 23,168 | 25,145 | 29/29 | 29/29 | 2 次调用 |
| Gemini Helium 关闭插件 | 529,186 | 23,043 | 24,695 | 29/29 | 29/29 | — |

输入量包含缓存读取。两次问题都只要求列出当前有效代号，未提供答案，也未使用工具。按 1 个目标、16 项约束、4 项决定及最终设置、4 项已完成、4 项待办逐组核对。12 次回答均无漏项、误分、重复或多余的旧值。两组同为满分，本次对照无法估计准确率增益。

启用组每条对话压缩前收到两条插件消息，估算分别为 383 和 148 tokens。按同一任务的最新状态计算，两条消息合计覆盖 29 项。宿主在首答后才接收恢复消息。评分结束后，启用组另行查档，只为实验库开放两个读取工具。每个模型均先搜索，再用搜索结果的 `record_id` 取回最初的用户消息，正确说出已被替换的区域值。三个模型均使用 `first_user` 返回唯一记录。

### 状态保留与交接

在每个模型的另一组 17 项对照中，v0.4.1 和开发中的 v0.5.0 均答对首答和复答。三条旧版预注入中都包含过期区域值，并把已完成任务同时列为待办。新版在同一输入下消除了这两种冲突。这个对照能说明注入文本的变化，无法据此计算模型准确率的提升。

交接测试在同一工作区使用两个来源和五个全新接收会话。两个指定角色各接收一次正确内容。普通开场、角色不匹配和重复领取均未收到交接。另有离线测试覆盖同名冲突、过期、子会话、切换日志和源文件变化。

### 本地性能

公开测试集的 96 项测试在 Windows 的 Python 3.11.15、3.12.10、3.14.4 上全部通过。

在同一台 Windows 机器上交替运行[回放脚本](../scripts/benchmark_cycles.py)，每版四次，每次从约 512K 到累计 5M tokens，每版共 40 个检查点。每次计时包含 Python 子进程启动和钩子处理。表中为各阶段的中位数和第 95 百分位耗时，单位为毫秒。小幅差异易受本机负载影响。

| 阶段 | v0.4.1 中位数 | v0.5.0 中位数 | v0.4.1 P95 | v0.5.0 P95 |
|---|---:|---:|---:|---:|
| 压缩前准备 | 205.31 | 135.22 | 318.52 | 177.54 |
| 无变化检查 | 63.30 | 61.16 | 83.72 | 75.03 |
| 更新检查 | 63.55 | 60.33 | 80.10 | 72.93 |
| 归档与恢复 | 391.20 | 336.00 | 595.63 | 545.50 |

两个版本的回放每次都命中 13/13 项，撤销项和排除项均为零。回放衡量脚本摘要与恢复消息合并后的文本覆盖率，不含在线模型耗时。另可运行 [十轮状态变更测试](../tests/test_checkpoint_sequence.py)，独立核对压缩前两条消息中的有效项。

### 归档写入量

将同一份合成完整日志按时间顺序追加，在三个独立目录中各回放 51 轮请求、10 次压缩。按来源、步骤类型、步骤号和正文识别相同记录，只累计首次之后重复写入的正文字节。

| 版本 | 生成归档 | 在 Stop 阶段生成 | 重复正文（字节） |
|---|---:|---:|---:|
| v0.3.1 | 52 | 31 | 131,989,139 |
| v0.4.1 | 10 | 0 | 23,622,858 |
| v0.5.0 | 10 | 0 | 23,622,858 |

v0.5.0 比 v0.3.1 少写 82.1% 的重复正文。这项改善从 v0.4.1 起就已实现。该指标只计算记录内容，不含索引和文件系统开销。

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

### v0.5.0 · Ten checkpoints in each conversation

On December 27, 2026, we ran one long conversation per High model in agy CLI 1.6.4 for Windows. Each received 31 batches of synthetic data in the same order. All receipt codes matched. We repeatedly corrected fields, closed tasks and reopened them. The number of active items grew from 17 to 29. See the [per-checkpoint data](checkpoints-v0.5.0.csv).

| Model | Estimated cumulative input | Receipts | Exact first replies | Exact second replies | Active items before compaction | Initial lookup calls |
|---|---:|---:|---:|---:|---:|---:|
| Gemini 4 Carbon | 5,079,289 | 31/31 | 10/10 | 10/10 | 239/239 | 9 |
| Gemini 4 Neon | 5,066,616 | 31/31 | 10/10 | 10/10 | 239/239 | 3 |
| Gemini Helium | 5,068,389 | 31/31 | 10/10 | 10/10 | 239/239 | 6 |

To estimate cumulative input, start with the input before the first checkpoint. For each following checkpoint add its preceding input minus the input at the previous second reply. Inputs include cache reads. This estimates work across one continuing conversation. The host still controls the size of each context window.

At every checkpoint the model finished its first reply before recovery arrived and its second reply after recovery. Both answered without tools. We checked the goal, constraints, decisions, completed tasks and open tasks. Missing, extra, duplicated and misclassified items counted as errors. All 30 first replies and 30 second replies matched exactly. The 239 items per model count active items each time they were checked. We verified each record against the paired compact and full transcripts in all 30 archives.

After ten checkpoints, each model searched for up to 20 matches for a field and retrieved the first original user message. All three eventually found the correct record. The initial lookup counts include retries. The host sometimes redirected large results to a file. Helium also passed a step number once and succeeded with `record_id` on retry. We then changed only the lookup module and its instructions. The compaction and recovery code stayed unchanged. Replaying all 30 checkpoints with the installed build reproduced both pre-compaction messages at every checkpoint.

### Finding the first and last user messages

We used the installed version to search all 30 archives for a recurring field. A distinctive phrase from the first message served as a control. For ordinary search, a hit required the requested record to appear in the returned list. For the two selection modes, we also fetched the complete message by `record_id` and verified the exact text.

| Query | Target user message | Hits | Median response bytes |
|---|---|---:|---:|
| Field, top 5 | First | 3/30 | 3,588.5 |
| Field, top 20 | First | 27/30 | 11,382 |
| Distinctive phrase, top 5 | First | 30/30 | 3,468 |
| Field, `first_user` | First | 30/30 | 869 |
| Field, `last_user` | Last | 30/30 | 800 |

All searches in the table used `compact=true`. Sizes cover only the UTF-8 JSON search result. In their original conversations, all three models then used `first_user` and `last_user` to select the earliest and latest of 12 matching user messages. Each model made two searches and two reads. We verified all six messages, with no redirected output or failed calls. These options locate mentions in archive order. Check the wording to determine whether the user changed a decision.

### v0.5.0 · Single compaction with 29 active items

On December 27, 2026, we ran the High variants in agy CLI 1.6.4 for Windows. Each model ran once with Smart Compact enabled and once with it disabled in separate projects. Each enabled project had its own archive and 13 Python engine modules identical to those in the release. We checked that the controls had no plugin messages. All six conversations received the same prompts through scoring and four batches of synthetic numbers with matching SHA-256 hashes. All 24 end-of-batch check codes matched. The host automatically compacted each conversation once.

| Model | Before compaction | First reply input | Second reply input | First reply | Second reply | Source lookup |
|---|---:|---:|---:|---:|---:|---|
| Gemini 4 Carbon + v0.5.0 | 530,896 | 23,495 | 26,953 | 29/29 | 29/29 | 2 calls |
| Gemini 4 Carbon, plugin off | 529,723 | 23,423 | 27,851 | 29/29 | 29/29 | — |
| Gemini 4 Neon + v0.5.0 | 530,078 | 23,192 | 25,374 | 29/29 | 29/29 | 2 calls |
| Gemini 4 Neon, plugin off | 529,597 | 23,195 | 25,148 | 29/29 | 29/29 | — |
| Gemini Helium + v0.5.0 | 530,095 | 23,168 | 25,145 | 29/29 | 29/29 | 2 calls |
| Gemini Helium, plugin off | 529,186 | 23,043 | 24,695 | 29/29 | 29/29 | — |

Input counts include cache reads. Both questions asked for current labels by category without giving the answers. Neither reply used tools. We checked one goal, 16 constraints, four decisions or final settings, four completed tasks and four open tasks. All 12 replies matched the expected groups exactly, with no missing, extra, duplicate or misclassified items. Both groups scored full marks, so this comparison cannot estimate an accuracy gain.

With the plugin enabled, the two pre-compaction messages used an estimated 383 and 148 tokens. Taking the latest status for each task, they covered all 29 items. The host received recovery after the first reply. After scoring, we granted access to the two read tools in the test archive for a separate source check. Each model searched, used the selected `record_id` to retrieve the original user message and returned the retired region value. All three used `first_user` to select one result.

### State tracking and handoffs

In a separate 17-item comparison on all three models, v0.4.1 and a development build of v0.5.0 both scored full marks on the first and second replies. All three older pre-compaction messages contained a retired region value and listed a completed task as open. The newer build removed both conflicts with the same inputs. This demonstrates a change in the injected text. The scores leave no room to estimate an accuracy gain.

One workspace hosted two sources and five fresh receiving conversations. Each matching role received exactly its own handoff once. An ordinary opening, a wrong role and a repeat claim received none. Offline tests also cover name collisions, expiry, child conversations, log changes and modified sources.

### Local performance

All 96 public tests passed on Windows under Python 3.11.15, 3.12.10 and 3.14.4.

We alternated the two builds on one Windows machine using the [replay script](../scripts/benchmark_cycles.py). Each version ran four times from roughly 512K to 5M cumulative tokens, for 40 checkpoints per version. Measurements include Python subprocess startup and hook execution. Times are in milliseconds. Small differences are sensitive to machine load.

| Phase | v0.4.1 median | v0.5.0 median | v0.4.1 P95 | v0.5.0 P95 |
|---|---:|---:|---:|---:|
| Preparation | 205.31 | 135.22 | 318.52 | 177.54 |
| Unchanged state | 63.30 | 61.16 | 83.72 | 75.03 |
| Update check | 63.55 | 60.33 | 80.10 | 72.93 |
| Archive and recovery | 391.20 | 336.00 | 595.63 | 545.50 |

Both builds retained 13/13 markers at every checkpoint, with zero retired or excluded markers. Replay measures coverage in the scripted summary plus recovery and excludes online model time. The [ten-round state test](../tests/test_checkpoint_sequence.py) separately checks active facts in both pre-compaction messages.

### Archive writes

We replayed one growing synthetic full transcript in three separate directories. Each run covered 51 requests and ten checkpoints. We identified records by source, step type, step index and body. Repeated bytes count only copies of each body after its first write.

| Version | Archives created | Created at Stop | Repeated body bytes |
|---|---:|---:|---:|
| v0.3.1 | 52 | 31 | 131,989,139 |
| v0.4.1 | 10 | 0 | 23,622,858 |
| v0.5.0 | 10 | 0 | 23,622,858 |

v0.5.0 wrote 82.1% fewer repeated body bytes than v0.3.1. v0.4.1 had already achieved the same reduction. The metric excludes indexes and filesystem overhead.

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
