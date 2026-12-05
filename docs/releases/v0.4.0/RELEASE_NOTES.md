## 谐律 v0.4.0

这一版改进了跨会话记忆的写入、检索和注入，并加入可独立启动的记忆引擎与 MCP 服务。

### 主要更新

- **记忆更容易查找和管理。** 检索考虑事实的作用域、时态和有效期。写入区分重复、修正与取代，并保留变更记录。DeepSeek Harness 的管理入口支持查看、修改、遗忘和恢复记忆，常驻注入需显式确认。
- **开箱即可离线试用。** 用 Python 3.11 或更新版本，在 `engine` 目录运行 `python bootstrap.py --demo`，即可用临时 SQLite 库体验写入和检索。持久路径及可选服务通过环境变量配置。
- **新增独立 MCP 接入。** 提供 Cursor 与 Claude Desktop 的 stdio 配置模板，以及带 HTTP 鉴权的 Docker Compose 启动方式。MCP 提供只读的 `memory_search` 工具。
- **可选向量检索。** SQLite 保存事实与变更历史。可启用 OpenAI 或 Ollama 嵌入，并选择 SQLite、Chroma 或 Milvus 作为向量索引。默认使用本机词法检索，无需 API Key。
- **评测可复算。** 更新 LoCoMo 和 LongMemEval 的回放、逐题校验与对照工具。原始数据集与运行记录不随发布包分发。

### 安装与升级

下载并解压 `dsh-attune-memory-v0.4.0.zip`。首次使用可从根目录的 `README.md` 开始。DeepSeek Harness 用户请先退出宿主，备份现有 SQLite 数据库，再按 `INSTALL.md` 更新插件路径并重启。升级前的数据库备份可用于恢复旧版本。

本版提供 Cursor 和 Claude Desktop 配置示例。实际桌面客户端与外部服务的联调仍待验证。启用远程嵌入时，正文或检索查询会发送至配置的服务。
