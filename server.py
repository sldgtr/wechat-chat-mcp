#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wechat-chat MCP server.

OCR-based WeChat (Windows 4.x) chat capture + archive + query.

Design notes:
- WeChat 4.x draws its own UI; the UIA tree is empty. We use the local
  GuiPilot host (background PrintWindow + Windows OCR) via its HTTP API.
- Screenshots/OCR never steal focus and never send messages.
- Messages are stored in SQLite with fuzzy overlap merging, so repeated
  captures (polling or scrolling back) do not duplicate chat lines.

Tools are exposed over MCP stdio (JSON-RPC 2.0, protocol 2024-11-05).
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("WECHAT_CHAT_DATA", ROOT / "data"))
DB_PATH = Path(
    os.environ.get("WECHAT_CHAT_DB_PATH")
    or os.environ.get("WECHAT_CHAT_DB")
    or (DATA / "chat.db")
)
LOG_PATH = DATA / "server.log"
EXPORT_DIR = DATA / "exports"
HOST_URL = (
    os.environ.get("GUIPILOT_URL")
    or os.environ.get("WECHAT_GUI_HOST")
    or "http://127.0.0.1:38420"
)
HOST_TASK = os.environ.get("GUIPILOT_TASK", "GUI Pilot Host")
DEFAULT_LANGUAGE = os.environ.get("WECHAT_OCR_LANGUAGE", "en")

DATA.mkdir(parents=True, exist_ok=True)
EXPORT_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------
_log_lock = threading.Lock()


def log(msg: str) -> None:
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}\n"
    try:
        with _log_lock:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


# --------------------------------------------------------------------------
# GuiPilot host client
# --------------------------------------------------------------------------
class PilotError(RuntimeError):
    pass


def _token() -> str:
    override = os.environ.get("GUIPILOT_TOKEN") or os.environ.get("WECHAT_GUI_TOKEN")
    if override:
        return override.strip()
    local = os.environ.get("LOCALAPPDATA", "")
    path = Path(local) / "GuiPilot" / "token"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PilotError(f"GuiPilot token not found: {path} ({exc})") from exc


def _request(path: str, payload: dict[str, Any] | None = None,
             timeout: float = 60.0) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        HOST_URL.rstrip("/") + path,
        data=data,
        headers={
            "Authorization": "Bearer " + _token(),
            "Content-Type": "application/json",
        },
        method="GET" if payload is None else "POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise PilotError(f"GuiPilot HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise PilotError(f"GuiPilot unreachable: {exc}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise PilotError(f"GuiPilot returned invalid JSON: {body[:200]}") from exc


def pilot_healthy() -> bool:
    try:
        return _request("/health", timeout=2.0).get("host") in {"gui-pilot", "t3-gui-pilot"}
    except Exception:
        return False


def ensure_pilot() -> None:
    if pilot_healthy():
        return
    log("GuiPilot host down, trying to start it")
    try:
        tasks = [HOST_TASK]
        if "GUIPILOT_TASK" not in os.environ:
            tasks.append("GuiPilot Host")  # legacy installation
        for task in tasks:
            result = subprocess.run(
                ["schtasks.exe", "/Run", "/TN", task],
                capture_output=True, timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode == 0:
                break
    except Exception as exc:  # noqa: BLE001
        log(f"schtasks failed: {exc}")
    deadline = time.time() + 15
    while time.time() < deadline:
        if pilot_healthy():
            return
        time.sleep(0.3)
    raise PilotError(
        "GuiPilot host is not running. Start the GuiPilot host service "
        f"(scheduled task '{HOST_TASK}' or the host executable) and retry. "
        f"Expected HTTP endpoint: {HOST_URL}"
    )


def pilot_call(tool: str, args: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
    ensure_pilot()
    return _request("/api/" + tool, args, timeout=timeout)


# --------------------------------------------------------------------------
# window discovery
# --------------------------------------------------------------------------
def list_wechat_windows(query: str | None = None) -> list[dict[str, Any]]:
    args: dict[str, Any] = {"query": query} if query else {}
    resp = pilot_call("gui_windows", args)
    out = []
    for win in resp.get("windows") or []:
        if str(win.get("processName", "")).lower() not in {"weixin", "wechat", "wechatapp"}:
            continue
        if win.get("minimized"):
            continue
        rect = win.get("rect") or {}
        if int(rect.get("width") or 0) < 200 or int(rect.get("height") or 0) < 200:
            continue
        out.append(win)
    out.sort(key=lambda w: int((w.get("rect") or {}).get("width", 0)) *
             int((w.get("rect") or {}).get("height", 0)), reverse=True)
    return out


MAIN_TITLES = {"微信", "weixin", "wechat"}


def resolve_window(hwnd: int | str | None = None,
                   contact: str | None = None, *,
                   allow_main_window: bool = False) -> dict[str, Any]:
    windows = list_wechat_windows()
    if not windows:
        raise PilotError("No open WeChat window found. Open a chat in WeChat first.")
    if hwnd is not None:
        for win in windows:
            if str(win.get("hwnd")) == str(hwnd):
                return win
        raise PilotError(f"WeChat window hwnd={hwnd} not found. Candidates: "
                         + ", ".join(str(w.get("hwnd")) for w in windows))
    if contact is not None:
        wanted = _norm_contact(contact)
        if not wanted:
            raise PilotError("Empty contact name.")
        matches = [w for w in windows if wanted not in MAIN_TITLES
                   and _norm_contact(w.get("title")) == wanted]
        if not matches and allow_main_window:
            matches = [w for w in windows if _norm_contact(w.get("title")) in MAIN_TITLES]
        if len(matches) != 1:
            raise PilotError("No unique matching chat. Open it separately or specify hwnd.")
        return matches[0]
    return windows[0]


def _norm_contact(value: str) -> str:
    return re.sub(r"\s+", "", value or "").lower()


def _pane_left(win: dict[str, Any]) -> int:
    """Main WeChat window: width of the conversation list; 0 for popped-out chats."""
    title = _norm_contact(str(win.get("title") or ""))
    width = int((win.get("rect") or {}).get("width") or 0)
    if title in MAIN_TITLES and width >= 700:
        return int(width * 0.255)
    return 0


# --------------------------------------------------------------------------
# OCR / parse
# --------------------------------------------------------------------------
UI_PATTERNS = [
    r"微信提供翻译支持", r"开启自动翻译", r"关闭自动翻译", r"自动翻译",
    r"以下为新消息", r"查看更多消息", r"查看更早", r"已加载全部",
    r"按住\s*说话", r"松开\s*发送", r"输入", r"^发送$", r"^翻译$",
]
UI_RE = re.compile("|".join(UI_PATTERNS))

CLOCK = r"(?:(上午|下午|凌晨|晚上|中午)\s*)?(\d{1,2})[:：](\d{2})(am|pm)?$"
TIME_ONLY_RE = re.compile("^" + CLOCK, re.I)
YESTERDAY_RE = re.compile(r"^(昨天|前天)" + CLOCK, re.I)
WEEKDAY_RE = re.compile(r"^(?:星期|周)([一二三四五六日天])" + CLOCK, re.I)
DATE_TIME_RE = re.compile(r"^(\d{1,2})月(\d{1,2})日" + CLOCK, re.I)
FULL_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日" + CLOCK, re.I)
SHORT_DATE_RE = re.compile(r"^(\d{1,2})月(\d{1,2})日$")
WEEKDAY_NAMES = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5,
                 "日": 6, "天": 6}


def _clean_text(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = re.sub(r"\s+", " ", text).strip()
    # repair OCR splits around apostrophes: "I ' m" -> "I'm"
    text = re.sub(r"\b([A-Za-z]) '\s*([A-Za-z]{1,2})\b", r"\1'\2", text)
    text = re.sub(r"\s+([,.;:!?%])", r"\1", text)
    text = text.strip(" |_~`^")
    return text.strip()


def _is_timestamp(text: str) -> bool:
    t = re.sub(r"\s+", "", text)
    return bool(TIME_ONLY_RE.match(t) or YESTERDAY_RE.match(t) or
                WEEKDAY_RE.match(t) or DATE_TIME_RE.match(t) or
                FULL_DATE_RE.match(t) or SHORT_DATE_RE.match(t))


def _is_ui_text(text: str) -> bool:
    return bool(UI_RE.search(text))


def _has_content(text: str) -> bool:
    if not text:
        return False
    meaningful = re.findall(r"[0-9A-Za-z\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", text)
    if len(meaningful) < 2:
        return False
    if len(meaningful) / max(1, len(text)) < 0.45:
        return False
    return True


def _looks_like_noise(text: str) -> bool:
    """Drop OCR garbage from stickers / translated Chinese rendered under English OCR."""
    if re.search(r"[\u4e00-\u9fff]", text):
        return False
    if len(text) <= 4:
        return False
    letters = len(re.findall(r"[A-Za-z]", text))
    digits = len(re.findall(r"\d", text))
    weird = len(re.findall(r"[^\w\s.,!?\'\"()\[\]{}:;+\-/%$&@#*~]", text))
    if weird >= 2 and weird / len(text) > 0.12:
        return True
    if " " not in text and digits >= 2 and letters >= 2 and weird >= 1:
        return True
    return False


def _detect_side(img, x: int, y: int, w: int, h: int) -> str:
    """Right (self/green) bubble detection from pixel samples around text."""
    points = [
        (x - 6, y + h // 2), (x + w + 6, y + h // 2),
        (x + w // 2, y - 6), (x + w // 2, y + h + 6),
        (x + 2, y + h // 2), (x + w - 2, y + h // 2),
    ]
    for px, py in points:
        if not (0 <= px < img.width and 0 <= py < img.height):
            continue
        r, g, b = img.getpixel((px, py))[:3]
        if g >= 135 and g - r >= 25 and g - b >= 25:
            return "right"
    return "left"


def _join_lines(lines: list[str]) -> str:
    out = ""
    for part in lines:
        part = part.strip()
        if not part:
            continue
        if not out:
            out = part
            continue
        prev, nxt = out[-1], part[0]
        ascii_prev = bool(re.match(r"[0-9A-Za-z]", prev))
        ascii_next = bool(re.match(r"[0-9A-Za-z]", nxt))
        if ascii_prev and ascii_next:
            out += " " + part
        elif prev in ",.;:!?" or nxt in ",.;:!?":
            out += (" " if nxt in "([{" else "") + part
        else:
            out += part
    return out


def _resolve_ts(label: str | None, now: datetime | None = None) -> str | None:
    if not label:
        return None
    now = now or datetime.now()
    t = re.sub(r"\s+", "", label).replace("：", ":")
    for pattern in (TIME_ONLY_RE, YESTERDAY_RE, WEEKDAY_RE, DATE_TIME_RE, FULL_DATE_RE):
        match = pattern.match(t)
        if not match:
            continue
        *date, prefix, hour, minute, suffix = match.groups()
        if prefix and suffix:
            return None
        marker = prefix or (suffix or "").lower()
        hh = int(hour)
        if marker and not 1 <= hh <= 12:
            return None
        hh = _apply_ampm(hh, marker)
        try:
            dt = now.replace(hour=hh, minute=int(minute), second=0, microsecond=0)
            if pattern is TIME_ONLY_RE:
                if dt > now + timedelta(minutes=1):
                    dt -= timedelta(days=1)
            elif pattern is YESTERDAY_RE:
                dt -= timedelta(days=1 if date[0] == "昨天" else 2)
            elif pattern is WEEKDAY_RE:
                back = (now.weekday() - WEEKDAY_NAMES[date[0]]) % 7
                dt -= timedelta(days=back or 7)
            elif pattern is DATE_TIME_RE:
                dt = dt.replace(month=int(date[0]), day=int(date[1]))
                if dt > now + timedelta(days=1):
                    dt = dt.replace(year=now.year - 1)
            else:
                dt = dt.replace(year=int(date[0]), month=int(date[1]), day=int(date[2]))
        except (ValueError, OverflowError):
            return None
        return dt.isoformat(timespec="minutes")
    return None


def _apply_ampm(hour: int, suffix: str) -> int:
    if suffix in {"pm", "下午", "晚上"} and hour < 12:
        return hour + 12
    if suffix == "中午" and hour < 11:
        return hour + 12
    if suffix in {"am", "上午", "凌晨"} and hour == 12:
        return 0
    return hour


def parse_screen(ocr: list[dict[str, Any]], img, width: int,
                 height: int) -> dict[str, Any]:
    """Turn OCR blocks into messages with side / time label / system lines."""
    top = 66
    bottom = max(top + 80, height - 150)
    header_parts: list[str] = []
    seps: list[dict[str, Any]] = []
    msgs: list[dict[str, Any]] = []

    blocks = []
    for item in ocr:
        text = _clean_text(str(item.get("text") or ""))
        if not text:
            continue
        rect = item.get("rect") or {}
        x = int(rect.get("x") or 0)
        y = int(rect.get("y") or 0)
        w = int(rect.get("width") or 0)
        h = int(rect.get("height") or 0)
        if w <= 0 or h <= 0:
            continue
        blocks.append({"text": text, "x": x, "y": y, "w": w, "h": h,
                       "bottom": y + h})
    blocks.sort(key=lambda b: (b["y"], b["x"]))

    for b in blocks:
        if b["x"] < 0 or b["x"] >= width:
            continue
        if b["bottom"] <= top and 45 <= b["x"] < width - 20:
            if b["text"] not in {"<", "‹"} and _norm_contact(b["text"]) not in MAIN_TITLES:
                header_parts.append(b["text"])
            continue
        if b["y"] < top or b["y"] + b["h"] > bottom:
            continue
        if _is_ui_text(b["text"]):
            continue

        center = b["x"] + b["w"] / 2
        centered = abs(center - width / 2) <= max(18, width * 0.16)

        if _is_timestamp(b["text"]) and centered:
            seps.append({"text": b["text"], "y": b["y"], "ts": _resolve_ts(b["text"])})
            continue
        if SHORT_DATE_RE.match(re.sub(r"\s+", "", b["text"])) and centered:
            seps.append({"text": b["text"], "y": b["y"], "ts": None})
            continue
        if centered and len(b["text"]) >= 6 and not _has_content(b["text"]):
            continue
        if len(b["text"]) <= 2 and not re.search(r"[\u4e00-\u9fff]", b["text"]):
            continue
        if _looks_like_noise(b["text"]):
            continue

        side = _detect_side(img, b["x"], b["y"], b["w"], b["h"])
        kind = "msg"
        if centered and len(b["text"]) >= 4 and (
                "撤回" in b["text"] or "消息" in b["text"] or "加入了" in b["text"]):
            kind = "system"
            side = "system"
        msgs.append({"text": b["text"], "x": b["x"], "y": b["y"], "w": b["w"],
                     "h": b["h"], "bottom": b["bottom"], "side": side, "kind": kind})

    # group OCR lines into message blocks
    groups: list[dict[str, Any]] = []
    for m in msgs:
        if groups and m["kind"] == groups[-1]["kind"] and m["side"] == groups[-1]["side"] \
                and m["y"] - groups[-1]["bottom"] <= 13 \
                and abs(m["x"] - groups[-1]["x"]) <= 28:
            g = groups[-1]
            g["lines"].append(m["text"])
            g["bottom"] = max(g["bottom"], m["bottom"])
        else:
            groups.append({"lines": [m["text"]], "side": m["side"], "kind": m["kind"],
                           "y": m["y"], "bottom": m["bottom"], "x": m["x"],
                           "w": m["w"], "h": m["h"]})

    out: list[dict[str, Any]] = []
    for g in groups:
        text = _join_lines(g["lines"])
        if not text:
            continue
        # attach the closest separator above this message
        label = None
        ts = None
        for sep in seps:
            if sep["y"] < g["y"]:
                label, ts = sep["text"], sep["ts"]
            else:
                break
        out.append({"side": g["side"], "kind": g["kind"], "text": text,
                    "ts_label": label, "ts": ts})

    header = _clean_text(" ".join(header_parts))
    header = re.sub(r"^[<‹\s]+", "", header)
    return {"header": header[:80], "messages": out,
            "separators": [s["text"] for s in seps]}


# --------------------------------------------------------------------------
# screen capture
# --------------------------------------------------------------------------
def capture_screen(hwnd: int | str | None, contact: str | None,
                   language: str | None = None) -> dict[str, Any]:
    win = resolve_window(hwnd, contact)
    hwnd_val = win.get("hwnd")
    rect = win.get("rect") or {}
    width = int(rect.get("width") or 0)
    height = int(rect.get("height") or 0)
    if width <= 0 or height <= 0:
        raise PilotError(f"Invalid WeChat window rect: {rect}")
    args = {
        "target": {"hwnd": hwnd_val},
        "includeImage": True,
        "ocr": True,
        "language": language or DEFAULT_LANGUAGE,
        "maxDepth": 3,
        "maxElements": 30,
        "region": {"x": 0, "y": 0, "width": width, "height": height,
                   "space": "window"},
    }
    resp = None
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            resp = pilot_call("gui_snapshot", args, timeout=90.0)
            break
        except PilotError as exc:
            last_error = exc
            if "timeout" not in str(exc).lower() or attempt >= 2:
                raise
            log(f"snapshot timeout, retry {attempt + 1}: {exc}")
            time.sleep(1.0)
    if resp is None:
        raise PilotError(str(last_error or "snapshot failed"))
    actual = resp.get("window") or {}
    if (str(actual.get("hwnd", hwnd_val)) != str(hwnd_val)
            or _norm_contact(actual.get("title", win.get("title"))) != _norm_contact(win.get("title"))):
        raise PilotError("Chat window changed during capture.")
    ocr = resp.get("ocr") or []
    img = None
    b64 = resp.get("imageBase64")
    if b64:
        try:
            from PIL import Image  # noqa: PLC0415
            img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
        except Exception as exc:  # noqa: BLE001
            log(f"image decode failed: {exc}")
    if img is None:
        try:
            from PIL import Image  # noqa: PLC0415
            raw = resp.get("rawPath") or resp.get("path")
            if raw and os.path.exists(raw):
                img = Image.open(raw).convert("RGB")
        except Exception as exc:  # noqa: BLE001
            log(f"image load failed: {exc}")
    if img is None:
        raise PilotError("Screenshot payload missing; cannot detect bubble sides.")
    pane = _pane_left(win)
    if pane and img.width > pane:
        img = img.crop((pane, 0, img.width, img.height))
        for item in ocr:
            rect = item.get("rect") or {}
            rect["x"] = int(rect.get("x") or 0) - pane
    parsed = parse_screen(ocr, img, img.width, img.height)
    parsed.update({"hwnd": hwnd_val, "title": win.get("title"),
                   "width": img.width, "height": img.height,
                   "captured_at": datetime.now().isoformat(timespec="seconds")})
    return parsed


def focus_chat(hwnd: int | str, width: int, height: int,
               pane_left: int = 0) -> None:
    """Focus the message list with a posted click on the blank left margin.

    WeChat 4.x is Qt-based; wheel messages often do nothing in the background,
    while arrow keys work once the message view has focus. PostMessage clicks
    do not move the physical cursor.
    """
    x = (pane_left + 10) if pane_left else max(36, int(width * 0.045))
    y = int(height * 0.45)
    pilot_call("gui_click", {"target": {"hwnd": hwnd}, "x": x, "y": y,
                             "space": "window"}, timeout=15.0)


def press_key(hwnd: int | str, key: str, times: int = 1, *, check_target) -> None:
    for _ in range(max(1, int(times))):
        check_target()
        pilot_call("gui_keys", {"target": {"hwnd": hwnd}, "keys": key}, timeout=15.0)
        time.sleep(0.03)


# --------------------------------------------------------------------------
# DB
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    header TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL,
    captured_at TEXT NOT NULL,
    hwnd INTEGER,
    screen_messages INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0,
    mode TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    side TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'msg',
    text TEXT NOT NULL,
    ts TEXT,
    ts_label TEXT,
    approx INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    fingerprint TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_pos ON messages(contact_id, position);
CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages(contact_id, ts);
CREATE INDEX IF NOT EXISTS idx_msg_text ON messages(contact_id, text);
"""


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)


def _fingerprint(side: str, text: str) -> str:
    norm = re.sub(r"\s+", "", text).lower()
    return hashlib.sha1(f"{side}|{norm}".encode("utf-8")).hexdigest()


def get_contact(conn: sqlite3.Connection, name: str, header: str | None = None) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM contacts WHERE name = ?", (name,)).fetchone()
    now = datetime.now().isoformat(timespec="seconds")
    if row:
        if header:
            conn.execute("UPDATE contacts SET header=?, updated_at=? WHERE id=?",
                         (header, now, row["id"]))
        return conn.execute("SELECT * FROM contacts WHERE id=?", (row["id"],)).fetchone()
    cur = conn.execute(
        "INSERT INTO contacts(name, header, created_at, updated_at) VALUES (?,?,?,?)",
        (name, header, now, now))
    return conn.execute("SELECT * FROM contacts WHERE id=?", (cur.lastrowid,)).fetchone()


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip().lower()


def _text_sim(a: str, b: str) -> float:
    """Fuzzy similarity that survives OCR line drops/merges."""
    a, b = _norm_text(a), _norm_text(b)  # pylint: disable=redefined-outer-name
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    if min(len(a), len(b)) >= 25:
        wa = set(re.findall(r"[a-z0-9]+", a))
        wb = set(re.findall(r"[a-z0-9]+", b))
        if wa and wb:
            ratio = max(ratio, len(wa & wb) / len(wa | wb))
    if min(len(a), len(b)) >= 12 and (a in b or b in a):
        ratio = max(ratio, 0.92)
    return ratio


def _similar(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("side") != b.get("side"):
        return False
    return _text_sim(a.get("text") or "", b.get("text") or "") >= 0.8


def _find_anchor(new: list[dict[str, Any]], anchor: dict[str, Any],
                 neighbor: dict[str, Any] | None, reverse: bool = False) -> int | None:
    """Find where a known stored message sits inside the new screen.

    Screens often straddle the archive edge: they contain older messages on top
    *and* already-stored messages below. Locating the anchor anywhere (instead of
    only at the very start/end) keeps merges contiguous.
    """
    order = range(len(new) - 1, -1, -1) if reverse else range(len(new))
    for j in order:
        if not _similar(anchor, new[j]):
            continue
        if neighbor is None:
            return j
        if reverse:
            if j - 1 >= 0 and _similar(neighbor, new[j - 1]):
                return j
        else:
            if j + 1 < len(new) and _similar(neighbor, new[j + 1]):
                return j
    return None


def merge_into_db(conn: sqlite3.Connection, contact_id: int,
                  parsed: dict[str, Any], hwnd: int | None,
                  direction: str = "auto") -> dict[str, Any]:
    now = datetime.now().isoformat(timespec="seconds")
    msgs = [m for m in parsed["messages"] if m.get("text")]
    cap = conn.execute(
        "INSERT INTO captures(contact_id, captured_at, hwnd, screen_messages) VALUES (?,?,?,?)",
        (contact_id, now, hwnd, len(msgs)))
    cap_id = cap.lastrowid

    if not msgs:
        conn.execute("UPDATE captures SET added=0, mode='empty' WHERE id=?", (cap_id,))
        return {"added": 0, "mode": "empty", "screen_messages": 0,
                "added_messages": [], "total": _count(conn, contact_id)}

    total = _count(conn, contact_id)
    tail_rows = conn.execute(
        "SELECT * FROM messages WHERE contact_id=? ORDER BY position DESC LIMIT 40",
        (contact_id,)).fetchall()
    head_rows = conn.execute(
        "SELECT * FROM messages WHERE contact_id=? ORDER BY position ASC LIMIT 40",
        (contact_id,)).fetchall()
    tail = [dict(r) for r in reversed(tail_rows)]
    head = [dict(r) for r in head_rows]

    mode = None
    to_insert: list[dict[str, Any]] = []
    if total == 0:
        mode = "initial"
        to_insert = msgs
    else:
        anchor_prev = tail[-2] if len(tail) >= 2 else None
        anchor_next = head[1] if len(head) >= 2 else None
        j_tail = _find_anchor(msgs, tail[-1], anchor_prev, reverse=True) if tail else None
        j_head = _find_anchor(msgs, head[0], anchor_next, reverse=False) if head else None
        old_last = conn.execute(
            "SELECT ts FROM messages WHERE contact_id=? AND ts IS NOT NULL "
            "ORDER BY position DESC LIMIT 1", (contact_id,)).fetchone()
        old_first = conn.execute(
            "SELECT ts FROM messages WHERE contact_id=? AND ts IS NOT NULL "
            "ORDER BY position ASC LIMIT 1", (contact_id,)).fetchone()
        new_ts = [m["ts"] for m in msgs if m.get("ts")]

        if direction == "up":
            if j_head is not None:
                if j_head == 0:
                    mode = "no-progress"
                else:
                    mode = "prepend"
                    to_insert = msgs[:j_head]
            elif new_ts and old_first and max(new_ts) <= old_first["ts"]:
                mode = "prepend-unverified"
                to_insert = msgs
            else:
                mode = "unmerged"
        elif direction == "down":
            if j_tail is not None:
                mode = "append"
                to_insert = msgs[j_tail + 1:]
            elif new_ts and old_last and min(new_ts) >= old_last["ts"]:
                mode = "append-unverified"
                to_insert = msgs
            else:
                mode = "unmerged"
        else:
            if j_head is not None and j_head > 0:
                mode = "prepend"
                to_insert = msgs[:j_head]
            elif j_tail is not None:
                mode = "append"
                to_insert = msgs[j_tail + 1:]
            elif j_head is not None:
                mode = "no-progress"
            elif new_ts and old_last and min(new_ts) >= old_last["ts"]:
                mode = "append-unverified"
                to_insert = msgs
            elif new_ts and old_first and max(new_ts) <= old_first["ts"]:
                mode = "prepend-unverified"
                to_insert = msgs
            else:
                mode = "unmerged"

    deduped = 0
    added_msgs: list[dict[str, Any]] = []
    if to_insert:
        if mode.startswith("append"):
            row = conn.execute("SELECT MAX(position) AS p FROM messages WHERE contact_id=?",
                               (contact_id,)).fetchone()
            start = (row["p"] + 1) if row["p"] is not None else 0
            check_start, check_end = start - 80, start + len(to_insert)
        elif mode.startswith("prepend"):
            row = conn.execute("SELECT MIN(position) AS p FROM messages WHERE contact_id=?",
                               (contact_id,)).fetchone()
            start = ((row["p"] if row["p"] is not None else 0) - len(to_insert))
            check_start, check_end = start, start + len(to_insert) + 80
        else:
            start = 0
            check_start, check_end = -80, 80
        existing = [dict(r) for r in conn.execute(
            "SELECT side, text FROM messages WHERE contact_id=? AND position BETWEEN ? AND ?",
            (contact_id, check_start, check_end))]
        filtered: list[dict[str, Any]] = []
        for m in to_insert:
            if any(e["side"] == m["side"] and
                   _text_sim(e["text"], m["text"]) >= 0.9 for e in existing):
                deduped += 1
                continue
            filtered.append(m)
        for i, m in enumerate(filtered):
            conn.execute(
                "INSERT INTO messages(contact_id, position, side, kind, text, ts, "
                "ts_label, approx, created_at, fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (contact_id, start + i, m["side"], m.get("kind", "msg"),
                 m["text"], m.get("ts"), m.get("ts_label"),
                 1, now, _fingerprint(m["side"], m["text"])))
            added_msgs.append(m)

    conn.execute("UPDATE captures SET added=?, mode=?, note=? WHERE id=?",
                 (len(added_msgs), mode,
                  f"deduped={deduped}" if deduped else None, cap_id))
    conn.execute("UPDATE contacts SET updated_at=? WHERE id=?", (now, contact_id))
    return {"added": len(added_msgs), "mode": mode,
            "screen_messages": len(msgs),
            "added_messages": added_msgs[-40:],
            "total": _count(conn, contact_id)}


def _count(conn: sqlite3.Connection, contact_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM messages WHERE contact_id=?",
                       (contact_id,)).fetchone()
    return int(row["c"]) if row else 0


def default_contact(conn: sqlite3.Connection, requested: str | None) -> str:
    if requested:
        return requested.strip()
    rows = conn.execute("SELECT name, COUNT(*) AS c FROM contacts c "
                        "JOIN messages m ON m.contact_id=c.id GROUP BY c.id "
                        "ORDER BY c DESC").fetchall()
    if len(rows) == 1:
        return rows[0]["name"]
    if not rows:
        raise ValueError("No archive yet. Call chat_capture with contact (e.g. 'Alice').")
    raise ValueError("Multiple contacts in archive; pass contact= one of: " +
                     ", ".join(r["name"] for r in rows))


# --------------------------------------------------------------------------
# operations
# --------------------------------------------------------------------------
def _screen_hash(parsed: dict[str, Any]) -> str:
    payload = {
        "separators": parsed.get("separators"),
        "messages": [(m.get("side"), m.get("text"), m.get("ts_label"))
                     for m in parsed.get("messages") or []],
    }
    return hashlib.sha1(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def op_capture(contact: str | None, hwnd: int | str | None,
               language: str | None = None,
               direction: str = "auto") -> dict[str, Any]:
    with db() as conn:
        name = default_contact(conn, contact)
    parsed = capture_screen(hwnd, name, language)
    return _save_capture(name, parsed, direction)


def _save_capture(name: str, parsed: dict[str, Any], direction: str) -> dict[str, Any]:
    with db() as conn:
        contact_row = get_contact(conn, name, parsed.get("header"))
        result = merge_into_db(conn, contact_row["id"], parsed, parsed.get("hwnd"),
                               direction)
        result.update({"contact": name, "header": parsed.get("header"),
                       "hwnd": parsed.get("hwnd"),
                       "window": f"{parsed.get('width')}x{parsed.get('height')}",
                       "separators": parsed.get("separators"),
                       "screen_signature": _screen_hash(parsed)})
        return result


def op_backfill(contact: str | None, hwnd: int | str | None,
                max_screens: int = 20, keys_per_step: int = 8,
                restore: bool = True, allow_main_window: bool = False,
                start_at_bottom: bool = True, reset: bool = False) -> dict[str, Any]:
    if type(reset) is not bool or type(allow_main_window) is not bool:
        raise ValueError("reset and allow_main_window must be booleans")

    def latest_capture(conn, name):
        # Each merge appends a capture with an AUTOINCREMENT id, even for a
        # watch update. Only changes to the target chat should block a reset.
        return conn.execute(
            "SELECT MAX(id) FROM captures WHERE contact_id = "
            "(SELECT id FROM contacts WHERE name = ?)", (name,)).fetchone()[0]

    with db() as conn:
        name = default_contact(conn, contact)
        if reset:
            baseline = latest_capture(conn, name)
    win = resolve_window(hwnd, name, allow_main_window=allow_main_window)
    hwnd_val = win.get("hwnd")
    rect = win.get("rect") or {}
    width, height = int(rect.get("width") or 0), int(rect.get("height") or 0)
    pane = _pane_left(win)
    title = _norm_contact(str(win.get("title") or ""))
    if title in MAIN_TITLES and not allow_main_window:
        raise PilotError(
            "Backfill needs a popped-out chat window (the main window uses the "
            "same keys for the conversation list). Double-click the chat to open "
            "it in its own window, or pass allow_main_window=true after clicking "
            "the message area once."
        )

    if not hwnd_val or not title or width <= 0 or height <= 0:
        raise PilotError("Invalid backfill window.")
    staged = []

    def check_target():
        current = resolve_window(hwnd_val)
        if (_norm_contact(current.get("title")) != title
                or current.get("pid") != win.get("pid")):
            raise PilotError("Chat window changed during backfill.")

    def capture(direction):
        check_target()
        parsed = capture_screen(hwnd_val, name)
        if str(parsed.get("hwnd")) != str(hwnd_val) or _norm_contact(parsed.get("title")) != title:
            raise PilotError("Chat window changed during backfill.")
        if not reset:
            return _save_capture(name, parsed, direction)
        if not any((m.get("text") or "").strip() for m in parsed["messages"]):
            raise PilotError("Empty screen during reset. Archive unchanged.")
        staged.append((parsed, direction))
        return {"screen_signature": _screen_hash(parsed)}

    screens = 0
    reached_top = False
    prev_sig = None
    details: list[dict[str, Any]] = []

    check_target()
    focus_chat(hwnd_val, width, height, pane)
    if start_at_bottom:
        press_key(hwnd_val, "pagedown", 40, check_target=check_target)
        time.sleep(0.6)
        check_target()
        focus_chat(hwnd_val, width, height, pane)  # paging can drop the list focus
        time.sleep(0.4)

    for i in range(max(1, min(max_screens, 300))):
        cap = capture("up")
        sig = cap.get("screen_signature")
        details.append(cap)
        screens += 1
        if i > 0 and sig == prev_sig:
            # the first key batch after a click is sometimes swallowed by Qt;
            # re-focus and try once more before calling it the top
            check_target()
            focus_chat(hwnd_val, width, height, pane)
            time.sleep(0.35)
            press_key(hwnd_val, "up", keys_per_step, check_target=check_target)
            time.sleep(2.2)  # WeChat may load older pages asynchronously
            cap = capture("up")
            sig = cap.get("screen_signature")
            details.append(cap)
            screens += 1
            if sig == prev_sig:
                reached_top = True
                break
        prev_sig = sig
        press_key(hwnd_val, "up", keys_per_step, check_target=check_target)
        time.sleep(0.45)

    if restore:
        press_key(hwnd_val, "pagedown", min(300, screens + 12), check_target=check_target)
        time.sleep(0.7)
        details.append(capture("down"))

    if reset:
        # No write lock during GUI calls. Roll back all changes on a failed merge.
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if latest_capture(conn, name) != baseline:
                raise PilotError("Archive changed during reset. Stop watching and retry.")
            cid = get_contact(conn, name)["id"]
            conn.execute("DELETE FROM messages WHERE contact_id=?", (cid,))
            conn.execute("DELETE FROM captures WHERE contact_id=?", (cid,))
            for index, (parsed, direction) in enumerate(staged):
                get_contact(conn, name, parsed.get("header"))
                result = merge_into_db(conn, cid, parsed, hwnd_val, direction)
                if result["mode"] in {"empty", "unmerged"} or not result["total"]:
                    raise PilotError("Reset could not merge all screens. Archive unchanged.")
                details[index] = result

    summary = [{"screen": i + 1, "added": cap["added"], "mode": cap["mode"],
                "total": cap["total"]} for i, cap in enumerate(details[:screens])]
    return {"contact": name, "screens": screens, "added": sum(c["added"] for c in details),
            "reached_top": reached_top, "details": summary[-12:]}


def op_status() -> dict[str, Any]:
    init_db()
    info: dict[str, Any] = {"db": str(DB_PATH), "pilot": pilot_healthy()}
    if info["pilot"]:
        try:
            info["windows"] = [
                {"hwnd": w.get("hwnd"), "title": w.get("title"),
                 "width": (w.get("rect") or {}).get("width"),
                 "height": (w.get("rect") or {}).get("height")}
                for w in list_wechat_windows()
            ]
        except Exception as exc:  # noqa: BLE001
            info["windows_error"] = str(exc)
    with db() as conn:
        contacts = conn.execute(
            "SELECT c.name, c.header, COUNT(m.id) AS messages, "
            "MIN(m.ts) AS first_ts, MAX(m.ts) AS last_ts, "
            "MIN(m.position) AS first_pos, MAX(m.position) AS last_pos "
            "FROM contacts c LEFT JOIN messages m ON m.contact_id=c.id "
            "GROUP BY c.id ORDER BY messages DESC").fetchall()
        info["contacts"] = [dict(r) for r in contacts]
    return info


def op_recent(contact: str | None, limit: int = 40,
              before_position: int | None = None) -> dict[str, Any]:
    with db() as conn:
        name = default_contact(conn, contact)
        cid = get_contact(conn, name)["id"]
        sql = "SELECT position, side, kind, text, ts, ts_label, approx FROM messages WHERE contact_id=?"
        args: list[Any] = [cid]
        if before_position is not None:
            sql += " AND position < ?"
            args.append(before_position)
        sql += " ORDER BY position DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        rows.reverse()
        return {"contact": name, "count": len(rows), "messages": rows}


def op_search(query: str, contact: str | None = None, limit: int = 30,
              context: int = 2) -> dict[str, Any]:
    if not query or not query.strip():
        raise ValueError("query is required")
    with db() as conn:
        name = default_contact(conn, contact)
        cid = get_contact(conn, name)["id"]
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = conn.execute(
            "SELECT position FROM messages WHERE contact_id=? AND text LIKE ? ESCAPE '\\' "
            "ORDER BY position DESC LIMIT ?", (cid, like, max(1, min(limit, 200)))).fetchall()
        out = []
        for r in rows:
            start = max(0, r["position"] - max(0, context))
            end = r["position"] + max(0, context)
            ctx = [dict(x) for x in conn.execute(
                "SELECT position, side, kind, text, ts, ts_label FROM messages "
                "WHERE contact_id=? AND position BETWEEN ? AND ? ORDER BY position",
                (cid, start, end))]
            out.append({"position": r["position"], "context": ctx})
        return {"contact": name, "query": query, "matches": len(out), "results": out}


def op_contacts() -> dict[str, Any]:
    init_db()
    with db() as conn:
        rows = conn.execute(
            "SELECT c.name, c.header, COUNT(m.id) AS messages, "
            "MIN(m.ts) AS first_ts, MAX(m.ts) AS last_ts, MAX(c.updated_at) AS updated_at "
            "FROM contacts c LEFT JOIN messages m ON m.contact_id=c.id "
            "GROUP BY c.id ORDER BY messages DESC").fetchall()
    return {"contacts": [dict(r) for r in rows]}


def _is_continuation(prev: str, cur: str) -> bool:
    if not prev or not cur:
        return False
    if prev[-1] in ".!?…。！？;":
        return False
    if len(prev) > 240:
        return False
    if cur[0].islower() or cur[0].isdigit():
        return True
    return bool(re.search(
        r"(,| and| to| of| the| a| my| is| it| for| so| but| with| that| like| put| next to)$",
        prev, re.I))


def _clean_export_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop reply-quote duplicates / OCR noise and glue split fragments."""
    out: list[dict[str, Any]] = []
    for row in rows:
        text = (row.get("text") or "").strip()
        if not text:
            continue
        if re.match(r"^(me|我)\s*[:：]", text, re.I):
            continue
        if _looks_like_noise(text):
            continue
        if len(text) <= 2 and not re.search(r"[\u4e00-\u9fff]", text):
            continue
        item = dict(row)
        item["text"] = text
        if out and item["side"] == out[-1]["side"] and \
                (item.get("ts_label") or None) == (out[-1].get("ts_label") or None) and \
                _is_continuation(out[-1]["text"], text):
            out[-1]["text"] = out[-1]["text"].rstrip() + " " + text
            continue
        out.append(item)
    return out


def op_export(contact: str | None, format: str = "md",
              path: str | None = None) -> dict[str, Any]:
    with db() as conn:
        name = default_contact(conn, contact)
        cid = get_contact(conn, name)["id"]
        rows = [dict(r) for r in conn.execute(
            "SELECT position, side, text, ts, ts_label FROM messages "
            "WHERE contact_id=? ORDER BY position", (cid,))]
    safe = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", name)[:40]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = Path(path) if path else EXPORT_DIR / f"{safe}-{stamp}.{format}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if format == "json":
        target.write_text(json.dumps({"contact": name, "messages": rows},
                                     ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        raw_count = len(rows)
        rows = _clean_export_rows(rows)
        lines = [f"# WeChat chat with {name}", "",
                 f"> OCR 归档：{len(rows)} 条（原始 {raw_count} 条）。"
                 "时间标签来自微信界面，日期可能不精确；顺序按抓取位置。", ""]
        for r in rows:
            who = "Me" if r["side"] == "right" else (name if r["side"] == "left" else r["side"])
            label = re.sub(r"\s+", "", r.get("ts_label") or "")
            stamp_txt = label or r.get("ts") or "≈"
            lines.append(f"[{stamp_txt}] {who}: {r['text']}")
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"contact": name, "path": str(target), "messages": len(rows)}


# watch mode ---------------------------------------------------------------
_watch_lock = threading.Lock()
_watch_stop = threading.Event()
_watch_thread: threading.Thread | None = None
_watch_state: dict[str, Any] = {"running": False, "last": None, "error": None}


def watch_loop(contact: str, interval: float) -> None:
    _watch_state.update({"running": True, "contact": contact, "error": None})
    while not _watch_stop.wait(interval):
        try:
            # Windows can reuse a closed chat's handle for a different contact.
            res = op_capture(contact, None, direction="down")
            _watch_state["last"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "added": res.get("added"), "total": res.get("total")}
        except Exception as exc:  # noqa: BLE001
            _watch_state["error"] = str(exc)
            log(f"watch error: {exc}")
    _watch_state["running"] = False


def op_watch(action: str, contact: str | None = None,
             interval: float = 15.0) -> dict[str, Any]:
    with _watch_lock:
        return _watch_action((action or "status").lower(), contact, interval)


def _watch_action(action, contact, interval):
    global _watch_thread
    if action == "stop" and _watch_thread:
        _watch_stop.set()
        _watch_thread.join(timeout=3)
    if _watch_thread and _watch_thread.is_alive():
        state = {**_watch_state, "running": True}
        if _watch_stop.is_set():
            state.update(stopping=True, note="waiting for capture to finish")
        elif action == "start":
            state["note"] = "already running"
        return state
    _watch_thread = None
    if action == "start":
        with db() as conn:
            name = default_contact(conn, contact)
        resolve_window(None, name)
        _watch_stop.clear()
        _watch_thread = threading.Thread(
            target=watch_loop, args=(name, max(3.0, float(interval))),
            daemon=True, name="wechat-chat-watch")
        _watch_thread.start()
        return {"running": True, "contact": name, "interval_s": interval}
    return {**_watch_state, "running": False}


# --------------------------------------------------------------------------
# MCP schema
# --------------------------------------------------------------------------
CONTACT_DESC = "Contact key in the local archive, e.g. 'Alice'. Optional if the archive has exactly one contact."
TOOLS = [
    {
        "name": "chat_status",
        "description": "Show archive stats and open WeChat windows. Start here.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "chat_capture",
        "description": ("Capture the currently open WeChat chat via background screenshot+OCR, "
                        "parse bubbles and append new messages to the archive. Read-only: never "
                        "sends or types anything."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "contact": {"type": "string", "description": CONTACT_DESC},
                "hwnd": {"type": ["integer", "string"], "description": "WeChat window hwnd (optional)."},
                "language": {"type": "string", "description": "OCR language: en (default) or zh."},
            },
        },
    },
    {
        "name": "chat_backfill",
        "description": ("Scroll a popped-out WeChat chat upward in the background (posted keys, "
                        "no physical mouse) and capture older screens into the archive. "
                        "Returns to the newest message afterwards by default."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "contact": {"type": "string", "description": CONTACT_DESC},
                "hwnd": {"type": ["integer", "string"]},
                "max_screens": {"type": "integer", "default": 20, "description": "Max capture steps (1-300)."},
                "keys_per_step": {"type": "integer", "default": 8, "description": "Arrow-up presses per step; smaller = more overlap."},
                "restore": {"type": "boolean", "default": True, "description": "Scroll back to newest at the end."},
                "allow_main_window": {"type": "boolean", "default": False, "description": "Allow main-window backfill (focus the message area first)."},
                "start_at_bottom": {"type": "boolean", "default": True, "description": "Jump to newest before walking up; false continues from the current view."},
                "reset": {"type": "boolean", "default": False, "description": "Replace only this archive after a nonempty rebuild with no unmerged screens."},
            },
        },
    },
    {
        "name": "chat_watch",
        "description": ("Continuously capture the open chat on an interval (default 15s) while the "
                        "MCP server runs. Actions: start | stop | status."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "status"], "default": "status"},
                "contact": {"type": "string", "description": CONTACT_DESC},
                "interval": {"type": "number", "default": 15, "description": "Seconds between captures."},
            },
        },
    },
    {
        "name": "chat_recent",
        "description": "Read the most recent archived messages for a contact (oldest→newest).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "contact": {"type": "string", "description": CONTACT_DESC},
                "limit": {"type": "integer", "default": 40},
                "before_position": {"type": "integer", "description": "Page backwards: return messages before this position."},
            },
        },
    },
    {
        "name": "chat_search",
        "description": "Full-text search archived messages by keyword, with context lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "contact": {"type": "string", "description": CONTACT_DESC},
                "limit": {"type": "integer", "default": 30},
                "context": {"type": "integer", "default": 2},
            },
            "required": ["query"],
        },
    },
    {
        "name": "chat_contacts",
        "description": "List archived contacts with message counts and time ranges.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "chat_export",
        "description": "Export an archived chat to Markdown or JSON.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "contact": {"type": "string", "description": CONTACT_DESC},
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
                "path": {"type": "string", "description": "Optional output path."},
            },
        },
    },
]


def call_tool(name: str, args: dict[str, Any]) -> Any:
    if name == "chat_status":
        return op_status()
    if name == "chat_capture":
        return op_capture(args.get("contact"), args.get("hwnd"), args.get("language"))
    if name == "chat_backfill":
        return op_backfill(args.get("contact"), args.get("hwnd"),
                           int(args.get("max_screens", 20)),
                           int(args.get("keys_per_step", 8)),
                           bool(args.get("restore", True)),
                           args.get("allow_main_window", False),
                           bool(args.get("start_at_bottom", True)),
                           args.get("reset", False))
    if name == "chat_watch":
        return op_watch(args.get("action", "status"), args.get("contact"),
                        float(args.get("interval", 15)))
    if name == "chat_recent":
        return op_recent(args.get("contact"), int(args.get("limit", 40)),
                         args.get("before_position"))
    if name == "chat_search":
        return op_search(str(args.get("query") or ""), args.get("contact"),
                         int(args.get("limit", 30)), int(args.get("context", 2)))
    if name == "chat_contacts":
        return op_contacts()
    if name == "chat_export":
        return op_export(args.get("contact"), str(args.get("format", "md")),
                         args.get("path"))
    raise ValueError(f"unknown tool: {name}")


# --------------------------------------------------------------------------
# MCP stdio
# --------------------------------------------------------------------------
def _emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(req_id: Any, value: Any) -> None:
    _emit({"jsonrpc": "2.0", "id": req_id, "result": value})


def _error(req_id: Any, code: int, message: str) -> None:
    _emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def handle(request: dict[str, Any]) -> None:
    method = request.get("method")
    req_id = request.get("id")
    if "id" not in request:
        return
    if method == "initialize":
        params = request.get("params") or {}
        version = params.get("protocolVersion") or "2024-11-05"
        _result(req_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "wechat-chat", "version": "0.1.0"},
        })
    elif method == "tools/list":
        _result(req_id, {"tools": TOOLS})
    elif method == "ping":
        _result(req_id, {})
    elif method == "tools/call":
        params = request.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            value = call_tool(name, args if isinstance(args, dict) else {})
            text = json.dumps(value, ensure_ascii=False, default=str)
            _result(req_id, {"content": [{"type": "text", "text": text}]})
        except Exception as exc:  # noqa: BLE001
            log(f"tool {name} failed: {exc}")
            _result(req_id, {"isError": True,
                             "content": [{"type": "text",
                                          "text": json.dumps({"error": str(exc)},
                                                             ensure_ascii=False)}]})
    else:
        _error(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    init_db()
    log("server starting")
    if "--call" in sys.argv:
        idx = sys.argv.index("--call")
        tool = sys.argv[idx + 1]
        raw = sys.argv[idx + 2] if len(sys.argv) > idx + 2 else "{}"
        print(json.dumps(call_tool(tool, json.loads(raw)), ensure_ascii=False, indent=2))
        return
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            _emit({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "Parse error"}})
            continue
        try:
            handle(request)
        except Exception as exc:  # noqa: BLE001
            log(f"handle error: {exc}")
            if isinstance(request, dict) and "id" in request:
                _result(request["id"], {"isError": True, "content": [
                    {"type": "text", "text": json.dumps({"error": str(exc)})}]})


if __name__ == "__main__":
    main()

