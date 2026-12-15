---
name: wechat-chat
description: Read and archive the currently open WeChat (Windows 4.x) chat with the wechat-chat MCP tools. Use when the user asks to capture, backfill, search, list contacts from, or export a WeChat conversation stored by this server.
---

# WeChat Chat MCP

The `wechat-chat` MCP server is read-only: it captures the currently open WeChat chat via background screenshot + OCR into a local SQLite archive and lets you search or export it. It never sends messages or changes WeChat settings.

## Workflow

1. Call `chat_status` first to confirm the server is reachable, check GuiPilot availability (`pilot`), and see open WeChat windows and archive counts.
2. To archive the open chat, call `chat_capture(contact="<name>")`. Match the window title; the main WeChat window requires an explicit contact and only captures the selected conversation.
3. To pull older history, open a **popped-out** chat window (double-click the conversation in WeChat) and call `chat_backfill(contact="<name>", max_screens=40, keys_per_step=6)`. For a fresh archive use `reset=true, start_at_bottom=true` to avoid gaps; `reset=true` only clears that contact's local archive.
4. Use `chat_watch(action="start" | "stop" | "status", ...)` for periodic capture while the MCP server process stays alive.
5. Read with `chat_recent`, search with `chat_search(contact=..., query=...)`, list via `chat_contacts`, and export with `chat_export(contact=..., format="md" | "json")`.

## Notes

- OCR is imperfect: emoji, stickers, images, voice, and line breaks may be lost or noisy. Treat the original WeChat messages as authoritative.
- `chat_backfill` refuses the main window unless `allow_main_window=true`; prefer popped-out windows so arrow keys do not switch conversations.
- If GuiPilot is not running, ask the user to start their GuiPilot host or check `GUIPILOT_URL` / `GUIPILOT_TASK`; capture tools need it.
- Only archive chats the user owns or has permission to record.
