# 谐律 · Attune Memory

[![License: MIT](https://img.shields.io/badge/License-MIT-black.svg)](LICENSE)

谐律为 AI 助手保存跨会话记忆。它能记录用户偏好、领域约定、当前状态和经历，并在后续对话需要时找回相关内容。默认使用本机 SQLite 和离线词法检索，无需 API Key 或模型服务。

本文适用于基于 v0.4.0 候选的可移植运行分支。公开稳定版目前是 [v0.3.0](https://github.com/Lyricxvy/dsh-attune-memory/tree/main)，可移植改动见 [PR #1](https://github.com/Lyricxvy/dsh-attune-memory/pull/1)。

## 三分钟上手

需要 Git 和 Python 3.11 或更新版本。演示无需安装 Python 依赖。

```sh
git clone --branch feature/portable-runtime https://github.com/Lyricxvy/dsh-attune-memory.git
cd dsh-attune-memory/engine
python bootstrap.py --demo
```

看到 `Demo passed` 表示写入、重开数据库和检索都已成功。演示使用临时库和示例记忆。要初始化自己的持久库，可在同一目录运行 `python bootstrap.py`。通过 `ATTUNE_DB_PATH` 为多个宿主指定同一个绝对数据库路径。

## 接入你的工具

| 用法 | 接入方式 |
| --- | --- |
| DeepSeek Harness | 按[插件安装指南](INSTALL.md)配置 profile 并重启。插件负责向对话注入相关记忆，并提供管理界面。 |
| Cursor / Claude Desktop | 在 `engine` 目录运行 `python -m pip install .`，再导入对应的 [Cursor 模板](engine/examples/cursor_mcp.json)或 [Claude Desktop 模板](engine/examples/claude_desktop_config.json)。MCP 提供只读的 `memory_search` 工具。 |
| Docker Compose | 在 `engine` 目录运行 `docker compose up --build -d`。MCP HTTP 默认从本机 `http://127.0.0.1:8765/mcp` 接入，需要 Bearer 令牌。SQLite 数据保存在命名卷中。 |

各宿主的路径、HTTP 令牌和排障步骤见[引擎 Quickstart](engine/README.md#quickstart)。

## 记忆如何工作

- **写入**会判断一条候选记忆是否值得保留、是否与已有事实重复，以及是否应修正或取代旧事实。
- **检索**结合查询、作用域和有效期选取记忆。接入 DeepSeek Harness 后，常驻记忆和本轮相关记忆按各自的注入条件进入上下文。
- **管理**可通过 DeepSeek Harness 查看记忆及变更历史，修改、遗忘或恢复条目。整体结构见[架构说明](docs/DESIGN.md)。

## 可选配置

引擎读取环境变量，也可安装 dotenv 扩展后使用 [.env.example](engine/.env.example) 创建自己的配置。可选嵌入服务包括 OpenAI 和 Ollama，向量索引可用 SQLite、Chroma 或 Milvus。SQLite 始终保存事实和变更历史。启用外部嵌入服务后，索引和检索会向所配置的服务发送记忆正文或查询。设置和重建步骤见[配置说明](engine/README.md#可选配置与语义检索)。

## 验证与许可

引擎、插件和 Docker Compose 已通过 [GitHub Actions](https://github.com/Lyricxvy/dsh-attune-memory/pull/1/checks)。CI 覆盖容器启动、HTTP 鉴权和 MCP 握手。桌面宿主与真实外部服务的联调仍待验证。

项目使用 [MIT 许可证](LICENSE)。
