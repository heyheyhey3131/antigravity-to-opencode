# antigravity-to-opencode

把 Google Antigravity 的本地对话记录导入 OpenCode，生成可读的 Markdown 转录，并通过 OpenCode 自带的 `session import` 写入会话列表。

## 原理

Antigravity 把对话保存在：

```text
~/.gemini/antigravity/
├── conversation_summaries.db
└── brain/<conversationId>/
    └── .system_generated/logs/transcript.jsonl
```

脚本读取 `transcript.jsonl`（逐 step 转录）和 `conversation_summaries.db`（标题、工作区、时间），转换成 OpenCode 的会话导出 JSON，再调用：

```powershell
opencode session import <session.json> --directory <project-directory>
```

数据库运行时会被 Antigravity 锁定，因此脚本先复制一份只读快照，不修改原始数据。

## 环境要求

- Python 3.10+
- OpenCode 2.x（提供 `opencode session import`）
- 本机已安装 Google Antigravity，并存在 `~/.gemini/antigravity/`

不需要第三方 Python 包。

## 使用

```powershell
# 列出所有会话
python antigravity_to_opencode.py --list

# 按标题导入（子串匹配）
python antigravity_to_opencode.py --title "Adding Icons" `
    --out-dir . --directory "D:\path\to\project"

# 按会话 ID 导入（支持前缀）
python antigravity_to_opencode.py --id <conversation-id> `
    --out-dir . --directory "D:\path\to\project"

# 只生成文件，不写入 OpenCode
python antigravity_to_opencode.py --title "Adding Icons" --no-import
```

参数：

| 参数 | 说明 |
| --- | --- |
| `--list` | 列出所有 Antigravity 会话 |
| `--id` | 会话 ID，支持前缀 |
| `--title` | 标题子串匹配 |
| `--index` | 按 `--list` 的序号选择，0 为最新 |
| `--out-dir` | 输出目录，默认当前目录 |
| `--directory` | 导入到哪个 OpenCode 项目，默认当前目录 |
| `--no-import` | 只生成 Markdown / JSON / 原始转录，不调用 OpenCode |
| `--tool-output-limit` | 会话 JSON 中单个工具输出的字符上限，默认 20000 |

## 输出

每个会话生成三个文件（文件名由标题 slug 化）：

- `<slug>.md`：人类可读转录，包含用户消息、思考、工具调用和输出
- `<slug>.opencode-session.json`：OpenCode 会话导出格式
- `<slug>.transcript.jsonl`：Antigravity 原始转录备份

## 续聊兼容性

导入时做了两个关键处理，确保会话可以在 OpenCode 中继续：

1. **本地工具使用 `executed: false`**  
   OpenCode 用 `executed: true` 表示服务端/模型侧执行。如果把本地工具标成 `true`，回放时工具结果会进入 assistant 消息，OpenAI Chat 协议会报：
   ```text
   OpenAI Chat assistant messages only support text, reasoning, and tool-call content for now
   ```

2. **工具名映射到 OpenCode**

   | Antigravity | OpenCode |
   | --- | --- |
   | `read_file` | `read` |
   | `run_command` | `shell` |
   | `write_file` | `write` |
   | `update_focus` | `todowrite` |

历史工具调用只作为上下文展示，不会被重新执行。

## 隐私

脚本只读取本机 Antigravity 数据，不上传任何内容。生成的 Markdown / JSON 可能包含本地路径、命令输出等敏感信息，请不要提交到公开仓库。仓库的 `.gitignore` 已默认忽略这些导出文件。
