# Smart Compact for Antigravity

**[简体中文](#简体中文) · [English](#english) · [v0.4.1](https://github.com/JerryGong1002/agy-smart-compact/releases/tag/v0.4.1) · [MIT](LICENSE)**

Keep project constraints, decisions and unfinished work in view when Antigravity compacts a long conversation.

[下载插件 · Download plugin ZIP](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.4.1/agy-smart-compact-0.4.1.zip)　[SHA-256](https://github.com/JerryGong1002/agy-smart-compact/releases/download/v0.4.1/SHA256SUMS.txt)　[测试记录 · Evaluation](docs/evaluation.md)

## 简体中文

Smart Compact 是为 Antigravity 桌面端设计的社区插件。它在长对话压缩前记下仍然有效的要求，在压缩后补充摘要遗漏的信息，还能从本地归档找回原文。插件使用 Python 标准库，无需单独申请模型 API 密钥。

例如，你要求“始终保留原表”，后来把“导出 CSV”改成“导出 JSON”。压缩后，插件会优先保留原表保护要求和最新格式。需要核对时，可以让模型查找当时的更正原文。

### 安装

1. 确保 Antigravity 可以运行 `python`，且 Python 自带的 SQLite 支持 FTS5 和 trigram。已在 Windows 与 Python 3.14.4 上验证。
2. 在 [Releases](https://github.com/JerryGong1002/agy-smart-compact/releases/latest) 下载 **`agy-smart-compact-0.4.1.zip`**。GitHub 自动生成的 `Source code` 压缩包供开发使用。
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

### 数据与隐私

- 本地归档和导出分别位于 `~/.gemini/antigravity/smart-compact-store/` 与 `~/.gemini/antigravity/smart-compact-exports/`。归档可能包含对话、工具输出和附件文字。完整性校验不提供加密。
- 模型可通过 `episodic_search` 和 `episodic_get_step` 查阅获授权的记录。注入与回取的内容会进入宿主模型上下文。请勿公开原始日志、导出的状态账本或访问凭证。
- 高用量会话结束后，同一工作区在 30 分钟内新建的会话可能自动接收一次交接。需要隔离的任务请使用不同工作区。

[English ↓](#english) · [从源码构建与测试](#development--开发)

## English

Smart Compact is a community plugin for the Antigravity desktop app. It saves active requirements ahead of compaction, supplements the host summary and lets the model look up earlier evidence in a local archive. It uses the Python standard library and needs no separate model API key.

For example, suppose you ask the model to preserve the original table, then change the export format from CSV to JSON. Smart Compact prioritizes the original protection rule and the revised format. You can ask it to find the exact correction later.

### Install

1. Make sure Antigravity can run `python` with SQLite FTS5 and the trigram tokenizer. Tested on Windows with Python 3.14.4.
2. Download **`agy-smart-compact-0.4.1.zip`** from [Releases](https://github.com/JerryGong1002/agy-smart-compact/releases/latest). The automatically generated `Source code` archives are for development.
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

### Data and privacy

- Archives and exports live in `~/.gemini/antigravity/smart-compact-store/` and `~/.gemini/antigravity/smart-compact-exports/`. Archives may contain messages, tool output and captured attachment text. Integrity checks do not encrypt the files.
- The model can call `episodic_search` and `episodic_get_step` for authorized records. Injected and retrieved text enters the host model’s context. Keep transcripts, exported ledgers and access credentials private.
- After a high-usage session ends, a new conversation in the same workspace within 30 minutes may receive a one-time handoff. Use separate workspaces for tasks that need isolation.

## Development / 开发

在仓库根目录运行以下命令。输出目录必须尚不存在。公开测试使用合成数据，无需模型额度。

Run these commands from the repository root. Pick a fresh output directory. The public tests use synthetic data and require no model quota.

~~~sh
python -B -X utf8 -m unittest discover -s tests -v
python -B -X utf8 scripts/release.py build dist/v0.4.1
python -B -X utf8 scripts/benchmark_cycles.py --work-dir dist --plugin dist/v0.4.1/agy-smart-compact
~~~

[Engine · 核心代码](smart_compact/) · [Plugin template · 插件模板](templates/plugins/agy-smart-compact/) · [Tests · 测试](tests/) · [Evaluation · 验证方法](docs/evaluation.md)

[MIT License](LICENSE) © 2026 JerryGong1002. Independent community project.
