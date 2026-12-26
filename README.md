# Smart Compact for Antigravity

**[简体中文](#简体中文) · [English](#english) · [v0.5.0](https://github.com/JerryGong1002/agy-smart-compact/releases/tag/v0.5.0) · [MIT](LICENSE)**

Keep project constraints, decisions and unfinished work in view when Antigravity compacts a long conversation.

[下载插件 · Download ZIP](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.5.0/agy-smart-compact-0.5.0.zip)　[SHA-256](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.5.0/SHA256SUMS.txt)　[测试记录 · Evaluation](docs/evaluation.md)　[源码构建 · Build](#development--开发)

## 简体中文

Smart Compact 是为 Antigravity 桌面端设计的社区插件。它在长对话压缩前记下仍然有效的要求，在压缩后补充摘要遗漏的信息，还能从本地归档找回原文。插件使用 Python 标准库，无需单独申请模型 API 密钥。

例如，你要求“始终保留原表”，后来把“导出 CSV”改成“导出 JSON”。压缩后，插件会优先保留原表保护要求和最新格式。需要核对时，可以让模型查找当时的更正原文。

### 安装

1. 确保 Antigravity 可以运行 `python`，且 Python 自带的 SQLite 支持 FTS5 和 trigram。已在 Windows 与 Python 3.11、3.12、3.14 上验证。
2. 下载 [agy-smart-compact-0.5.0.zip](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.5.0/agy-smart-compact-0.5.0.zip)，或按[开发说明](#development--开发)从源码构建。GitHub 自动生成的 `Source code` 压缩包供开发使用。
3. 将 ZIP 解压到一个名为 `agy-smart-compact` 的新文件夹，确保 `plugin.json` 直接位于这个文件夹下。将整个文件夹放入下列位置之一。

| 使用范围 | 安装后的清单路径 |
|---|---|
| 仅当前项目，推荐先试用 | `<项目根目录>/.agents/plugins/agy-smart-compact/plugin.json` |
| 所有项目 | `~/.gemini/config/plugins/agy-smart-compact/plugin.json` |

4. 重新打开 Antigravity，在 **Customizations → Installed** 中确认 **AGY Smart Compact** 已启用。使用 CLI 的用户也可运行 `agy plugin list`。详见 [Antigravity 插件文档](https://antigravity.google/docs/plugins/)。

升级时先退出客户端，将旧插件目录备份到插件搜索路径之外，再放入新版。避免项目级和全局同时加载。禁用插件后，已有归档仍保存在本机。

### 日常使用

开启后照常对话即可。压缩后可以直接问“请列出仍生效的限制、最终决定和待办”。如需找回原文，可以问“请用 Smart Compact 查档，找出最后一次修改输出格式的原话，省略访问凭证”。

| 触发时机 | 插件行为 | 估算 token 上限 |
|---|---|---:|
| 256K 左右 | 提前写入目标、约束、决定和待办 | 400 |
| 400K 之后 | 关键状态有实质变化时追加一次更新 | 300 |
| 检测到原生检查点 | 对照摘要补充遗漏，最多附 3 条相关证据 | 2,400 |

用量取最近一次模型响应的输入与缓存读取之和。单次增长至少 80K 且总量达到 160K 时可提前准备。原生压缩由 Antigravity 控制，首答有时早于恢复消息。预注入会占用少量上下文，插件不会扩大模型窗口。

当你先写 `待办：验证 JOB42`，再写 `已完成：验证 JOB42`，插件会更新任务状态。再次写相同待办即可重新打开。匹配需要明确的编号和相同的任务描述。如果同一编号还有一项“导出”，验证完成后导出仍保留在待办中。

多次修改同一字段后，可以问“请查档，对照我最早和最近提到‘部署区域’的两条原话”。`episodic_search` 的 `selection="first_user"` 和 `selection="last_user"` 按归档顺序各选一条匹配的用户消息，默认只看当前分支及继承记录。用 `compact=true` 精简结果，再将命中的 `record_id` 传给 `episodic_get_step` 核对原文。一次提及可能只是提问，需要结合原文判断是否更改了决定。

### 换窗口继续

从 v0.5.0 起，同一项目里的普通新对话默认独立。需要交接时，在原对话中用第一行的写法发出一条消息。等该轮响应结束，再在相同工作区的新对话中用第二行开场。

~~~text
[SC:handoff atlas/review] 请交接本次审阅的约束、结论和待办。
[SC:resume atlas/review] 继续审阅，先列出尚未完成的检查。
~~~

项目名和角色名区分大小写，每段以英文字母或数字开头，最多 64 个字符，可包含 `_`、`.` 和 `-`。交接在 30 分钟内可领取一次。并行任务请使用不同角色。若多个来源同名，可用 `[SC:resume 完整会话ID]` 指定来源。这个写法也适用于已经登记的高用量会话或检查点。子会话只恢复自身的上下文。

### 数据与隐私

- 本地归档和导出分别位于 `~/.gemini/antigravity/smart-compact-store/` 与 `~/.gemini/antigravity/smart-compact-exports/`。归档可能包含对话、工具输出和附件文字。完整性校验不提供加密。
- 模型可通过 `episodic_search` 和 `episodic_get_step` 查阅获授权的记录。注入与回取的内容会进入宿主模型上下文。请勿公开原始日志、导出的状态账本或访问凭证。
- 定向交接会把经校验的历史信息带入新会话。只有需要共享上下文时才使用交接标记。

[English ↓](#english) · [从源码构建与测试](#development--开发)

## English

Smart Compact is a community plugin for the Antigravity desktop app. It saves active requirements ahead of compaction, supplements the host summary and lets the model look up earlier evidence in a local archive. It uses the Python standard library and needs no separate model API key.

For example, suppose you ask the model to preserve the original table, then change the export format from CSV to JSON. Smart Compact prioritizes the original protection rule and the revised format. You can ask it to find the exact correction later.

### Install

1. Make sure Antigravity can run `python` with SQLite FTS5 and the trigram tokenizer. Tested on Windows with Python 3.11, 3.12 and 3.14.
2. Download [agy-smart-compact-0.5.0.zip](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.5.0/agy-smart-compact-0.5.0.zip) or [build the plugin from source](#development--开发). GitHub's automatic `Source code` archives are for development.
3. Extract the ZIP into a new folder named `agy-smart-compact`. Check that `plugin.json` sits directly inside it. Place the folder in one of these locations.

| Scope | Final manifest path |
|---|---|
| Current project, recommended for a first run | `<project-root>/.agents/plugins/agy-smart-compact/plugin.json` |
| All projects | `~/.gemini/config/plugins/agy-smart-compact/plugin.json` |

4. Reopen Antigravity and check that **AGY Smart Compact** is enabled under **Customizations → Installed**. CLI users can also run `agy plugin list`. See the [Antigravity plugin guide](https://antigravity.google/docs/plugins/).

For upgrades, close the app and back up the previous plugin folder outside the plugin search paths before replacing it. Use only one installation per project. Disabling the plugin leaves existing archives on disk.

### Usage

Continue chatting as usual. After compaction, try “List our active constraints, final decisions and open tasks.” For a source check, try “Use Smart Compact to find my last correction to the output format. Quote the instruction and omit access credentials.”

| Trigger | What happens | Estimated token cap |
|---|---|---:|
| Around 256K | Save the goal, constraints, decisions and open tasks | 400 |
| After 400K | Send one update if the state changes materially | 300 |
| Native checkpoint detected | Supplement the summary with missing context and up to three relevant excerpts | 2,400 |

Usage is the previous response’s input plus cache-read tokens. A jump of at least 80K to a total of 160K or more can trigger early preparation. Antigravity controls compaction. The first reply may precede recovery, which is why the plugin spends a small amount of context beforehand. The model’s context window stays the same size.

Start with `TODO: verify JOB42`, then write `Completed: verify JOB42`. Repeating the original TODO reopens the task. The plugin matches an explicit ID and the same task description, so a separate request to export JOB42 remains open.

If a field changed several times, try “Compare the first and last messages where I mentioned the deployment region.” In `episodic_search`, `selection="first_user"` and `selection="last_user"` each select one matching user message in archive order. By default the search covers the active branch and its inherited history. Use `compact=true`, then pass the selected `record_id` to `episodic_get_step` to verify the wording. A mention may be a question, so check the original text before treating it as a decision.

### Continue in another window

Starting with v0.5.0, ordinary new conversations in the same workspace stay independent. Send the first line in the original conversation. Once that turn finishes, use the second line as the first message in a fresh conversation in the same workspace.

~~~text
[SC:handoff atlas/review] Hand off the requirements, conclusions and open tasks.
[SC:resume atlas/review] Continue the review. List the outstanding checks first.
~~~

Project and role names are case-sensitive. Each starts with an ASCII letter or digit and can contain up to 64 letters, digits, underscores, dots or hyphens. A handoff can be claimed once within 30 minutes. Use separate roles for parallel work. If two sources have the same name, use `[SC:resume FULL-CONVERSATION-ID]`. This also works for a registered high-usage session or checkpoint. Child conversations recover only their own context.

### Data and privacy

- Archives and exports live in `~/.gemini/antigravity/smart-compact-store/` and `~/.gemini/antigravity/smart-compact-exports/`. Archives may contain messages, tool output and captured attachment text. Integrity checks do not encrypt the files.
- The model can call `episodic_search` and `episodic_get_step` for authorized records. Injected and retrieved text enters the host model’s context. Keep transcripts, exported ledgers and access credentials private.
- A directed handoff brings verified historical context into the destination conversation. Use a handoff marker only when you intend to share that context.

## Development / 开发

在仓库根目录运行以下命令。输出目录必须尚不存在。公开测试使用合成数据，无需模型额度。

Run these commands from the repository root. Pick a fresh output directory. The public tests use synthetic data and require no model quota.

~~~sh
python -B -X utf8 -m unittest discover -s tests -v
python -B -X utf8 scripts/release.py build dist/v0.5.0
python -B -X utf8 scripts/benchmark_cycles.py --work-dir dist --plugin dist/v0.5.0/agy-smart-compact
~~~

[Engine · 核心代码](smart_compact/) · [Plugin template · 插件模板](templates/plugins/agy-smart-compact/) · [Tests · 测试](tests/) · [Evaluation · 验证方法](docs/evaluation.md)

[MIT License](LICENSE) © 2026 JerryGong1002. Independent community project.
