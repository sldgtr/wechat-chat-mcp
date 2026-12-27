# wechat-chat MCP

English | [中文](#中文说明)

A small, **read-only** MCP server that captures the currently open WeChat (Windows 4.x) chat with background screenshot + OCR, archives it in local SQLite, and lets an AI search or export the history.

- **No focus stealing**: screenshots are taken through GuiPilot's background `PrintWindow` and scrolling is done with posted key messages. Your physical mouse and keyboard stay free.
- **Read-only**: it never sends messages, clicks the input box, or changes WeChat settings.
- **Local storage**: everything lives in SQLite (`./data/chat.db` by default). Nothing is sent to any external service.
- **Who it is for**: people who want an AI assistant to read the chat that is currently open in WeChat and build a searchable personal archive over time.

## Requirements

- Windows with **WeChat 4.x** installed (process `Weixin.exe`).
- A running **GuiPilot** host that exposes the HTTP API used here (default `http://127.0.0.1:38420`). The server expects a bearer token in `%LOCALAPPDATA%\GuiPilot\token` (or `GUIPILOT_TOKEN`). If the host is down, the server tries to start the scheduled task named by `GUIPILOT_TASK` (default `GUI Pilot Host`) and reports an error if it cannot connect.
- Python 3.11+ is recommended for [Pillow](https://python-pillow.org/) 13 or later. Python 3.10 uses the older compatibility line. Run `pip install -r requirements.txt`.

> GuiPilot is a separate companion service that provides background window capture, Windows OCR, and posted input (`gui_windows`, `gui_snapshot`, `gui_click`, `gui_keys`). This repository contains only the MCP server; point it at your own GuiPilot host with `GUIPILOT_URL`.

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## MCP stdio configuration

Use any MCP host that supports stdio servers. Example (`mcpServers` format; adjust paths to your checkout and Python):

```json
{
  "mcpServers": {
    "wechat-chat": {
      "command": "python",
      "args": ["C:\\path\\to\\wechat-chat-mcp\\server.py"],
      "env": {
        "WECHAT_CHAT_DB_PATH": "C:\\path\\to\\wechat-chat-mcp\\data\\chat.db",
        "GUIPILOT_URL": "http://127.0.0.1:38420"
      }
    }
  }
}
```

## Harness adapters

Ready-made configurations live under [`adapters/`](adapters). Replace the placeholder checkout and Python paths with your own before use.

| Harness | Files | How to use |
| --- | --- | --- |
| DSH | [`adapters/dsh/`](adapters/dsh) | Configuration-only `@deepseek-ai/dsh-mcp-client` stdio bundle. Edit `cordis.patch.yml` (`command`, `args`, `env`) and install the folder with DSH `plugin_manager` (`install_bundle`). |
| Codex | [`adapters/codex/config.toml.example`](adapters/codex/config.toml.example), [`adapters/codex/SKILL.md`](adapters/codex/SKILL.md) | Merge `[mcp_servers.wechat-chat]` into `~/.codex/config.toml`; copy `SKILL.md` to `~/.codex/skills/wechat-chat/`. |
| Claude Code | [`adapters/claude-code/`](adapters/claude-code) | Plugin folder containing `.mcp.json`, `.claude-plugin/plugin.json`, and `skills/wechat-chat/SKILL.md`. Load it as a plugin or merge `.mcp.json` into your project. |
| OpenCode | [`adapters/opencode/opencode.example.json`](adapters/opencode/opencode.example.json), [`adapters/opencode/skills/wechat-chat/SKILL.md`](adapters/opencode/skills/wechat-chat/SKILL.md) | Merge `mcp.wechat-chat` into `opencode.json`; copy the skill to your OpenCode skills directory. |
| Cursor | [`adapters/cursor/mcp.example.json`](adapters/cursor/mcp.example.json) | Merge `mcpServers.wechat-chat` into `.cursor/mcp.json`. |

## Tools

| Tool | Purpose |
| --- | --- |
| `chat_status` | Show archive stats and open WeChat windows. Start here. |
| `chat_capture` | Capture the currently open chat one screen at a time, parse bubbles, deduplicate, and store. Read-only. |
| `chat_backfill` | Scroll up inside a **popped-out chat window** and capture history step by step; by default returns to the newest message. |
| `chat_watch` | `start` / `stop` / `status`: capture a screen every N seconds while the MCP server process is alive. |
| `chat_recent` | Read the most recent N archived messages in chronological order. |
| `chat_search` | Full-text keyword search with surrounding context. |
| `chat_contacts` | List contacts in the archive with message counts and time ranges. |
| `chat_export` | Export an archived chat as Markdown or JSON. |

### Example calls

```text
chat_status()
chat_capture(contact="Alice")
chat_backfill(contact="Alice", max_screens=40, keys_per_step=6)
chat_search(contact="Alice", query="dinner")
chat_export(contact="Alice", format="md")
```

For a first-time archive, use `chat_backfill(..., reset=true, start_at_bottom=true)` to capture continuously from the bottom upward and avoid gaps in the middle. With `reset=true`, parsed screens are buffered in memory. Only after capture finishes does one transaction replace this contact's messages and capture records. An error, empty screen or unmerged screen (including the return to the bottom) preserves the old archive. A successful run replaces **all** prior history for this contact, even if the screen limit was reached before the top. If another capture updates this chat during a rebuild, the rebuild aborts. Stop watching before retrying.

Automatic targeting requires a unique full title match (ignoring whitespace and case). Use an explicit `hwnd` for an alias. With `allow_main_window=true`, backfill may use the sole main window if no title matches. Verify the active conversation yourself in both cases. If watch stop returns `stopping: true`, wait for `running: false` before restarting.

## How it works

1. `gui_snapshot` (GuiPilot) captures the foreground target window in the background and runs Windows OCR, returning text blocks with coordinates.
2. Pixel colors around each text block decide left/right: green bubbles are you (`right`), grey/white bubbles are the other side (`left`).
3. OCR lines are grouped into messages by vertical spacing; centered time/date separators are detected and parsed.
4. New screens are aligned against the SQLite archive with fuzzy sequence matching: new messages append at the bottom, older ones prepend at the top, and overlaps are deduplicated by similarity.
5. Scrolling posts `PageUp` / `PageDown` / `Up` to the window. WeChat 4.x is a self-drawn Qt UI, so background wheel messages often do nothing while posted keys work.

## Limitations

- OCR is not 100% accurate. Line breaks, emoji, stickers, images, and voice messages may be lost or appear as placeholder noise; treat the original WeChat messages as authoritative.
- If WeChat's auto-translate is enabled, translated bubbles may be read as extra lines. The default English OCR drops most Chinese translations, but this is not guaranteed to be clean.
- `chat_backfill` only supports **popped-out chat windows** (double-click a conversation to open one). Arrow keys in the main window can switch conversations, so main-window backfill is refused unless `allow_main_window=true`.
- The archive is designed as a continuous timeline. If you start from the middle of a chat, rebuild with `reset=true`, otherwise gaps may remain.
- Media messages (images, voice, video, files) only keep whatever text OCR can read; nothing is downloaded or transcribed.
- Only the currently open chat is captured; the server never iterates the conversation list on its own.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `WECHAT_CHAT_DB_PATH` | `<data>/chat.db` (`./data/chat.db`) | SQLite database path. |
| `WECHAT_CHAT_DATA` | `./data` (next to `server.py`) | Directory for the database, exports, and logs. |
| `WECHAT_CHAT_DB` | — | Legacy alias for `WECHAT_CHAT_DB_PATH`. |
| `WECHAT_OCR_LANGUAGE` | `en` | OCR language: `en` or `zh`. |
| `GUIPILOT_URL` | `http://127.0.0.1:38420` | GuiPilot HTTP endpoint. |
| `WECHAT_GUI_HOST` | — | Legacy alias for `GUIPILOT_URL`. |
| `GUIPILOT_TOKEN` | token file | Overrides the bearer token (else reads `%LOCALAPPDATA%\GuiPilot\token`). |
| `WECHAT_GUI_TOKEN` | — | Legacy alias for `GUIPILOT_TOKEN`. |
| `GUIPILOT_TASK` | `GUI Pilot Host` | Default falls back to `GuiPilot Host` on launch failure. Explicit settings take precedence. |

Files created at runtime:

- Database: `data/chat.db` (plus SQLite WAL files while running)
- Exports: `data/exports/`
- Log: `data/server.log`

`data/` and `*.db*` are git-ignored.

## Smoke test

```powershell
python -B -m unittest -v test_offline
python test_mcp.py
```

The test starts `server.py` over stdio using the current Python interpreter and a temporary data directory. It checks `initialize`, `tools/list`, and `chat_status`. No WeChat window or GuiPilot host is needed for the smoke test; `chat_status` simply reports `pilot: false` when GuiPilot is offline.

## Troubleshooting

- **GuiPilot host is not running**: start the GuiPilot host service (scheduled task `GUIPILOT_TASK` or its executable) and ensure `GUIPILOT_URL` and the token are reachable.
- **Backfill does not move**: make sure you are in a popped-out chat window; click once inside the message area and retry. If it still does not move, restart the GuiPilot host.
- **Unmerged screen**: the screen does not align with the existing archive (OCR jitter or skipped lines). Retry with a smaller `keys_per_step`, or rebuild with `reset=true`.
- **Stuck at the top**: WeChat loads older pages asynchronously near the top. The server retries once after a 2-second wait; if needed, call `chat_backfill(start_at_bottom=false, restore=false)` again to continue from the current position.
- **Wrong contact**: `chat_capture` matches the window title against `contact`. Popped-out windows are titled with the contact name; the main window is titled "WeChat"/"微信", so capturing from the main window requires an explicit `hwnd` and `contact` and only captures the currently selected conversation.

## Privacy and disclaimer

This is an unofficial community tool and is not affiliated with or endorsed by Tencent. Only archive chats you own or have permission to record, and follow the laws and regulations that apply to you. All captured data stays on your machine in the SQLite file you configure.

## License

MIT — see [LICENSE](LICENSE).

---

# 中文说明

[English](#wechat-chat-mcp) | 中文

一个**只读**的 MCP 小工具：用后台截图 + OCR 抓取当前打开的微信（Windows 4.x）聊天，存进本地 SQLite，并让 AI 搜索或导出历史记录。

- **不抢鼠标、不抢前台**：截图走 GuiPilot 的后台 `PrintWindow`，翻页/滚动走投递到窗口的按键消息，物理鼠标和键盘都不占用。
- **只读**：不会发消息、不会点输入框、不会改微信设置。
- **本地存储**：数据放在 SQLite（默认 `./data/chat.db`），查询不经过任何外部服务。
- **适合谁**：想让 AI 直接读“当前打开的微信聊天”，并把历史攒成可搜索档案的场景。

## 依赖

- Windows，已安装**微信 4.x**（进程 `Weixin.exe`）。
- 可用的 **GuiPilot** 宿主，提供本工具调用的 HTTP API（默认 `http://127.0.0.1:38420`）。Bearer Token 默认从 `%LOCALAPPDATA%\GuiPilot\token` 读取，也可用 `GUIPILOT_TOKEN` 指定。宿主未运行时，工具会尝试启动 `GUIPILOT_TASK` 指定的计划任务（默认 `GUI Pilot Host`），仍连不上会报错。
- 建议用 Python 3.11 或更新版本，以便安装 [Pillow](https://python-pillow.org/) 13 及以上版本。Python 3.10 仅兼容较旧版本。安装命令为 `pip install -r requirements.txt`。

> GuiPilot 是独立配套服务，提供后台窗口截图、Windows OCR 和按键/点击投递（`gui_windows`、`gui_snapshot`、`gui_click`、`gui_keys`）。本仓库只包含 MCP 服务端，请用 `GUIPILOT_URL` 指向你自己的 GuiPilot 宿主。

## 安装

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## MCP stdio 配置

任何支持 stdio 服务的 MCP 宿主都可以接入。下面是通用的 `mcpServers` 格式示例（请把路径换成你的实际路径和 Python）：

```json
{
  "mcpServers": {
    "wechat-chat": {
      "command": "python",
      "args": ["C:\\path\\to\\wechat-chat-mcp\\server.py"],
      "env": {
        "WECHAT_CHAT_DB_PATH": "C:\\path\\to\\wechat-chat-mcp\\data\\chat.db",
        "GUIPILOT_URL": "http://127.0.0.1:38420"
      }
    }
  }
}
```

## 各宿主适配配置

[`adapters/`](adapters) 下提供了各客户端的现成配置，使用前请把示例里的占位路径换成你自己的仓库和 Python 路径。

| 宿主 | 文件 | 用法 |
| --- | --- | --- |
| DSH | [`adapters/dsh/`](adapters/dsh) | 仅配置的 `@deepseek-ai/dsh-mcp-client` stdio bundle。修改 `cordis.patch.yml` 里的 `command`、`args`、`env`，再用 DSH 的 `plugin_manager`（`install_bundle`）安装该目录。 |
| Codex | [`adapters/codex/config.toml.example`](adapters/codex/config.toml.example)、[`adapters/codex/SKILL.md`](adapters/codex/SKILL.md) | 把 `[mcp_servers.wechat-chat]` 合并进 `~/.codex/config.toml`；把 `SKILL.md` 复制到 `~/.codex/skills/wechat-chat/`。 |
| Claude Code | [`adapters/claude-code/`](adapters/claude-code) | 插件目录，包含 `.mcp.json`、`.claude-plugin/plugin.json` 和 `skills/wechat-chat/SKILL.md`；按插件加载，或把 `.mcp.json` 合并到项目里。 |
| OpenCode | [`adapters/opencode/opencode.example.json`](adapters/opencode/opencode.example.json)、[`adapters/opencode/skills/wechat-chat/SKILL.md`](adapters/opencode/skills/wechat-chat/SKILL.md) | 把 `mcp.wechat-chat` 合并进 `opencode.json`；把技能目录复制到 OpenCode 的 skills 目录。 |
| Cursor | [`adapters/cursor/mcp.example.json`](adapters/cursor/mcp.example.json) | 把 `mcpServers.wechat-chat` 合并进 `.cursor/mcp.json`。 |

## 工具

| 工具 | 作用 |
| --- | --- |
| `chat_status` | 查看归档统计和当前打开的微信窗口。建议先调这个。 |
| `chat_capture` | 抓当前聊天窗口一屏，解析气泡、去重、入库。只读。 |
| `chat_backfill` | 在**独立聊天窗口**里向上翻，逐步抓取历史；默认抓完回到底部。 |
| `chat_watch` | `start` / `stop` / `status`：每 N 秒自动抓一屏（MCP 服务进程存活期间）。 |
| `chat_recent` | 按时间顺序读取最近 N 条消息。 |
| `chat_search` | 关键词全文搜索，带上下文。 |
| `chat_contacts` | 列出归档中的联系人、消息数和时间范围。 |
| `chat_export` | 导出 Markdown / JSON。 |

### 典型用法

```text
chat_status()
chat_capture(contact="Alice")
chat_backfill(contact="Alice", max_screens=40, keys_per_step=6)
chat_search(contact="Alice", query="晚饭")
chat_export(contact="Alice", format="md")
```

第一次建档建议用 `chat_backfill(..., reset=true, start_at_bottom=true)` 从底部往上连续抓，避免从半截开始导致中间空洞。开启 `reset=true` 后，解析结果先暂存内存，抓取结束后再用一个事务替换该联系人的消息和抓取记录。任何一屏为空、无法合并或运行出错都会保留原档，恢复到底部的那一屏也算在内。**即使因屏数上限没抓到顶部，成功后也会替换该联系人的全部旧记录。** 重建期间如果有其他抓取写入同一会话，重建会中止并保留并发写入的记录。请先停止监听再试。

自动选窗按完整标题匹配，忽略空白和大小写，必须唯一命中。归档名和窗口标题不同可指定 `hwnd`。回填时显式传入 `allow_main_window=true` 且没有匹配标题时，可使用唯一主窗口。这两种情况都请自行核对当前会话。停止监听返回 `stopping: true` 时，等 `running: false` 再重启。

## 工作方式

1. `gui_snapshot`（GuiPilot）后台截当前目标窗口并跑 Windows OCR，返回带坐标的文字块。
2. 根据文字块周围像素颜色判断左右：绿色气泡 = 我（`right`），灰白气泡 = 对方（`left`）。
3. 按纵向间距把 OCR 行合并成消息；识别居中时间/日期分隔线并解析成时间。
4. 新截图与 SQLite 已有消息做模糊序列对齐：底部新消息追加、上方旧消息前插；重复内容按相似度去重。
5. 翻页用 `PageUp` / `PageDown` / `Up` 投递到窗口。微信 4.x 是 Qt 自绘界面，后台滚轮经常无效，投递按键有效。

## 限制

- OCR 不是 100% 准确，断词、表情、贴纸、图片、语音可能丢失或变成占位噪声；重要内容请以微信原文为准。
- 微信的“自动翻译”如果开着，翻译气泡可能被 OCR 读成额外一行；默认英文 OCR 多数情况下会丢弃中文翻译，但不能保证完全干净。
- `chat_backfill` 只支持**独立聊天窗口**（双击会话弹出）。主窗口里按方向键可能切换会话列表，所以默认拒绝（除非显式传 `allow_main_window=true`）。
- 归档按“连续时间线”设计；如果从半截开始抓，建议 `reset=true` 重抓，否则中间可能留洞。
- 媒体消息（图片、语音、视频、文件）只保留文字能读到的部分，不做下载或转写。
- 只抓“当前打开的聊天”，不会自动遍历会话列表，避免误切聊天。

## 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WECHAT_CHAT_DB_PATH` | `<data>/chat.db`（`./data/chat.db`） | SQLite 数据库路径。 |
| `WECHAT_CHAT_DATA` | 与 `server.py` 同级的 `./data` | 数据库、导出和日志所在目录。 |
| `WECHAT_CHAT_DB` | — | `WECHAT_CHAT_DB_PATH` 的旧别名。 |
| `WECHAT_OCR_LANGUAGE` | `en` | OCR 语言：`en` 或 `zh`。 |
| `GUIPILOT_URL` | `http://127.0.0.1:38420` | GuiPilot HTTP 地址。 |
| `WECHAT_GUI_HOST` | — | `GUIPILOT_URL` 的旧别名。 |
| `GUIPILOT_TOKEN` | 读取 token 文件 | 覆盖 Bearer Token（否则读 `%LOCALAPPDATA%\GuiPilot\token`）。 |
| `WECHAT_GUI_TOKEN` | — | `GUIPILOT_TOKEN` 的旧别名。 |
| `GUIPILOT_TASK` | `GUI Pilot Host` | 默认任务启动失败再试旧名 `GuiPilot Host`，显式配置时只用指定名称。 |

运行时生成的文件：

- 数据库：`data/chat.db`（运行期间还有 SQLite WAL 临时文件）
- 导出：`data/exports/`
- 日志：`data/server.log`

`data/` 与 `*.db*` 已加入 `.gitignore`。

## 冒烟测试

```powershell
python -B -m unittest -v test_offline
python test_mcp.py
```

测试会用当前 Python 解释器通过 stdio 启动 `server.py`，并使用临时数据目录，检查 `initialize`、`tools/list` 与 `chat_status`。不需要打开微信或启动 GuiPilot；GuiPilot 不在线时 `chat_status` 会返回 `pilot: false`。

## 排错

- **GuiPilot host is not running**：启动 GuiPilot 宿主（计划任务 `GUIPILOT_TASK` 或宿主程序），并确认 `GUIPILOT_URL` 和 Token 可访问。
- **backfill 不动**：确认当前是独立聊天窗口；先在窗口消息区点一下再试。仍不动就重启 GuiPilot 宿主。
- **unmerged 屏幕**：该屏和已有归档对不上（OCR 波动或跳屏）。用更小的 `keys_per_step` 重跑，必要时 `reset=true` 重建。
- **翻到顶部不动**：微信到顶时会异步加载更早的页。工具会自动等 2 秒重试一次；仍不动就再调一次 `chat_backfill(start_at_bottom=false, restore=false)` 从当前位置继续。
- **抓错人**：`chat_capture` 按 `contact` 匹配窗口标题。独立窗口标题就是联系人名；主窗口标题是“微信 / WeChat”，所以主窗口抓取必须显式传 `hwnd` 和 `contact`，且只抓当前选中的会话。

## 隐私与免责声明

本项目是非官方社区工具，与腾讯无关，也未获其认可。请只归档你本人拥有或已获许可记录的聊天，并遵守你所在地区的法律法规。所有抓取的数据都只保存在你配置的本地 SQLite 文件中。

## 许可证

MIT，详见 [LICENSE](LICENSE)。
