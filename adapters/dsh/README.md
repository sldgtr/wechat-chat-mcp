# DSH bundle: wechat-chat MCP

A configuration-only DSH bundle. It inserts the shipped `@deepseek-ai/dsh-mcp-client` plugin as a stdio MCP client for this repository's `server.py`; it ships no JavaScript of its own.

## 1. Install the Python environment

From the repository root (Windows, where WeChat runs):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 2. Point the bundle at your checkout

Edit `cordis.patch.yml` and replace the placeholders:

- `command`: absolute path to **your** Python interpreter in the local venv (`.venv\Scripts\python.exe` on Windows). Do not rely on a bare `python` on `PATH`.
- `args`: absolute path to `server.py` in your checkout.
- `env.WECHAT_CHAT_DB_PATH`: absolute path to the SQLite archive (optional; defaults to `data/chat.db` next to `server.py`).
- `env.GUIPILOT_URL`: your GuiPilot endpoint (default `http://127.0.0.1:38420`).
- Optional: add `WECHAT_OCR_LANGUAGE` (`en` or `zh`), `GUIPILOT_TOKEN`, or `GUIPILOT_TASK`. Do not commit real tokens.

Keep `transport: stdio`, `serverName: wechat-chat`, and `failOnStartupError: true`. `cwd` is optional; `server.py` resolves its own data directory.

## 3. Load it through the DSH plugin manager

Ask DSH to install the bundle from this directory:

```text
plugin_manager(action="install_bundle", target="<absolute path to this adapters/dsh directory>")
```

Or use the DSH Web UI: Plugin Manager → install a local bundle → select this `adapters/dsh` folder. The manager links the package and applies `cordis.patch.yml`; do not copy files into `$DSH_HOME` or run `pnpm` by hand.

## 4. Verify

After the bundle is active, the tools appear as `mcp__wechat-chat__<tool>`:

```text
mcp__wechat-chat__chat_status()
```

`chat_status` reports archive stats and whether GuiPilot is reachable. See the repository README for all tools (`chat_capture`, `chat_backfill`, `chat_watch`, `chat_recent`, `chat_search`, `chat_contacts`, `chat_export`).

If startup fails, check the absolute path in `command`/`args` and that `.venv` has Pillow installed. WeChat and GuiPilot are only required for capture, not for the server to start.
