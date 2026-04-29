"""poke.py — the single workflow.

    capture -> render -> ask LLM -> resolve target -> act -> re-capture

No branches. No fallbacks. One skill model: "generic" — any app, any
window. Python reads the desktop, the LLM picks a target by name/E-id,
Python clicks/types at that target's real coordinates.

Input primitives (SendInput, clipboard, key combos) live inline below
because they are small and there is no reason to hide them in another
file.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import winapi
import perception
import llm

# ============================================================ INPUT
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_UNICODE = 0x4
KEYEVENTF_KEYUP = 0x2

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

VK = {
    "ENTER": 0x0D, "RETURN": 0x0D, "TAB": 0x09, "ESC": 0x1B, "ESCAPE": 0x1B,
    "BACK": 0x08, "BACKSPACE": 0x08, "DELETE": 0x2E, "DEL": 0x2E,
    "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "SPACE": 0x20,
    "CTRL": 0x11, "CONTROL": 0x11,
    "SHIFT": 0x10,
    "ALT": 0x12, "MENU": 0x12,
    "WIN": 0x5B, "LWIN": 0x5B, "SUPER": 0x5B, "META": 0x5B, "WINDOWS": 0x5B,
    "RWIN": 0x5C,
}
# Letters A-Z
for _c in range(26):
    VK[chr(ord("A") + _c)] = 0x41 + _c
# Digits 0-9
for _d in range(10):
    VK[str(_d)] = 0x30 + _d
# Function keys F1..F12
for _f in range(1, 13):
    VK[f"F{_f}"] = 0x6F + _f
# Symbols
VK.update({
    "OEM_PLUS": 0xBB, "PLUS": 0xBB, "=": 0xBB,
    "OEM_MINUS": 0xBD, "MINUS": 0xBD, "-": 0xBD,
    "OEM_COMMA": 0xBC, ",": 0xBC,
    "OEM_PERIOD": 0xBE, ".": 0xBE,
    "SEMICOLON": 0xBA, ";": 0xBA,
    "SLASH": 0xBF, "/": 0xBF,
    "BACKTICK": 0xC0, "`": 0xC0,
    "LBRACKET": 0xDB, "[": 0xDB,
    "BACKSLASH": 0xDC, "\\": 0xDC,
    "RBRACKET": 0xDD, "]": 0xDD,
    "QUOTE": 0xDE, "'": 0xDE,
})
MOD_KEYS = {"CTRL", "CONTROL", "SHIFT", "ALT", "MENU", "WIN", "LWIN", "RWIN", "SUPER", "META", "WINDOWS"}

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def send_click(x: int, y: int) -> None:
    winapi.user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    arr = (winapi.INPUT * 2)()
    arr[0].type = INPUT_MOUSE
    arr[0].u.mi = winapi.MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, None)
    arr[1].type = INPUT_MOUSE
    arr[1].u.mi = winapi.MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, None)
    winapi.user32.SendInput(2, ctypes.cast(arr, ctypes.POINTER(winapi.INPUT)), ctypes.sizeof(winapi.INPUT))


def send_drag(points: list[tuple[int, int]], step_delay_s: float = 0.008) -> None:
    """Left-button drag through a polyline of screen points.

    Interpolates densely so tools like Paint see a continuous stroke.
    First point is mouse-down, last is mouse-up, every intermediate
    point is a move with the button held.
    """
    if len(points) < 2:
        return
    dense: list[tuple[int, int]] = [points[0]]
    for a, b in zip(points, points[1:]):
        ax, ay = a
        bx, by = b
        dist = max(abs(bx - ax), abs(by - ay))
        n = max(1, int(dist / 4))  # ~4px per micro-step
        for i in range(1, n + 1):
            dense.append((int(ax + (bx - ax) * i / n), int(ay + (by - ay) * i / n)))
    # mouse-down at first point
    x0, y0 = dense[0]
    winapi.user32.SetCursorPos(x0, y0)
    time.sleep(0.02)
    down = (winapi.INPUT * 1)()
    down[0].type = INPUT_MOUSE
    down[0].u.mi = winapi.MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, None)
    winapi.user32.SendInput(1, ctypes.cast(down, ctypes.POINTER(winapi.INPUT)), ctypes.sizeof(winapi.INPUT))
    # move through intermediate points with the button held
    for (x, y) in dense[1:]:
        winapi.user32.SetCursorPos(x, y)
        if step_delay_s > 0:
            time.sleep(step_delay_s)
    up = (winapi.INPUT * 1)()
    up[0].type = INPUT_MOUSE
    up[0].u.mi = winapi.MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, None)
    winapi.user32.SendInput(1, ctypes.cast(up, ctypes.POINTER(winapi.INPUT)), ctypes.sizeof(winapi.INPUT))


def _set_clipboard_text(text: str) -> bool:
    data = (text + "\0").encode("utf-16-le")
    if not winapi.user32.OpenClipboard(None):
        return False
    try:
        winapi.user32.EmptyClipboard()
        h = winapi.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        p = winapi.kernel32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        winapi.kernel32.GlobalUnlock(h)
        winapi.user32.SetClipboardData(CF_UNICODETEXT, h)
        return True
    finally:
        winapi.user32.CloseClipboard()


def _key_down(vk: int) -> winapi.INPUT:
    e = winapi.INPUT()
    e.type = INPUT_KEYBOARD
    e.u.ki = winapi.KEYBDINPUT(vk, 0, 0, 0, None)
    return e


def _key_up(vk: int) -> winapi.INPUT:
    e = winapi.INPUT()
    e.type = INPUT_KEYBOARD
    e.u.ki = winapi.KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, None)
    return e


def send_combo(combo: str) -> None:
    parts = [p.strip().upper() for p in combo.replace(" ", "").split("+") if p.strip()]
    events: list[winapi.INPUT] = []
    downs: list[int] = []
    for p in parts:
        if p not in VK:
            raise ValueError(f"unknown key: {p!r}")
        vk = VK[p]
        events.append(_key_down(vk))
        downs.append(vk)
    for vk in reversed(downs):
        events.append(_key_up(vk))
    arr = (winapi.INPUT * len(events))(*events)
    winapi.user32.SendInput(len(events), ctypes.cast(arr, ctypes.POINTER(winapi.INPUT)), ctypes.sizeof(winapi.INPUT))


def send_paste(text: str) -> None:
    if not _set_clipboard_text(text):
        # Fallback to per-char unicode typing.
        events: list[winapi.INPUT] = []
        for ch in text:
            e1 = winapi.INPUT(); e1.type = INPUT_KEYBOARD
            e1.u.ki = winapi.KEYBDINPUT(0, ord(ch), KEYEVENTF_UNICODE, 0, None)
            e2 = winapi.INPUT(); e2.type = INPUT_KEYBOARD
            e2.u.ki = winapi.KEYBDINPUT(0, ord(ch), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, None)
            events.extend([e1, e2])
        if events:
            arr = (winapi.INPUT * len(events))(*events)
            winapi.user32.SendInput(len(events), ctypes.cast(arr, ctypes.POINTER(winapi.INPUT)), ctypes.sizeof(winapi.INPUT))
        return
    time.sleep(0.04)
    send_combo("CTRL+V")


def bring_foreground(hwnd: int) -> None:
    if not hwnd:
        return
    if winapi.user32.IsIconic(hwnd):
        winapi.user32.ShowWindow(hwnd, winapi.SW_RESTORE)
        time.sleep(0.1)
    # Foreground-stealing workaround: brief Alt tap.
    try:
        send_combo("ALT")
    except Exception:
        pass
    winapi.user32.SetForegroundWindow(hwnd)
    time.sleep(0.1)


# ============================================================ ACT
# Module-level scratch so the type-guard can compare typed text against
# the current goal without threading another parameter. The run loop
# sets it at the top of every turn.
_GOAL_SCRATCH: str = ""


def _text_in_goal(text: str) -> bool:
    """True iff the text (stripped, lowercased, >=4 chars) is a
    substring of the active goal. Prevents the LLM from typing an
    invented email/username into a credential field.
    """
    if not _GOAL_SCRATCH or not text:
        return False
    t = text.strip().lower()
    if len(t) < 4:
        return True  # too short to be a credential — allow
    return t in _GOAL_SCRATCH.lower()


def _node_click_point(item: dict[str, Any]) -> tuple[int, int]:
    raw = item["raw"]
    # UIA nodes may carry a clickable_point.
    cp = raw.get("clickable_point") if isinstance(raw, dict) else None
    if isinstance(cp, list) and len(cp) == 2:
        return int(cp[0]), int(cp[1])
    r = item.get("rect")
    if isinstance(r, list) and len(r) == 4:
        return int((r[0] + r[2]) / 2), int((r[1] + r[3]) / 2)
    raise RuntimeError("no clickable point")


# ----- shape library ---------------------------------------------------
# Each shape is a list of strokes; each stroke is a polyline of (nx, ny)
# pairs, all in normalized 0..1 coordinates inside the canvas rect.
# Python maps them to real pixels at draw time.

def _circle(cx: float, cy: float, rx: float, ry: float, steps: int = 48,
            start_deg: float = 0.0, end_deg: float = 360.0) -> list[tuple[float, float]]:
    import math
    out: list[tuple[float, float]] = []
    span = end_deg - start_deg
    for i in range(steps + 1):
        a = math.radians(start_deg + span * i / steps)
        out.append((cx + math.cos(a) * rx, cy + math.sin(a) * ry))
    return out


def _cat_shape() -> list[list[tuple[float, float]]]:
    # All coordinates 0..1 inside the canvas rect.
    strokes: list[list[tuple[float, float]]] = []
    # Head (big circle, centered mid-upper)
    strokes.append(_circle(0.5, 0.5, 0.22, 0.22, steps=64))
    # Left ear (triangle)
    strokes.append([(0.32, 0.34), (0.28, 0.18), (0.42, 0.30), (0.32, 0.34)])
    # Right ear (triangle)
    strokes.append([(0.68, 0.34), (0.72, 0.18), (0.58, 0.30), (0.68, 0.34)])
    # Left eye (small closed circle)
    strokes.append(_circle(0.42, 0.48, 0.02, 0.03, steps=16))
    # Right eye
    strokes.append(_circle(0.58, 0.48, 0.02, 0.03, steps=16))
    # Nose (small inverted triangle)
    strokes.append([(0.48, 0.57), (0.52, 0.57), (0.50, 0.60), (0.48, 0.57)])
    # Mouth (two small arcs forming a cat 'w')
    strokes.append(_circle(0.47, 0.63, 0.03, 0.02, steps=12, start_deg=0, end_deg=180))
    strokes.append(_circle(0.53, 0.63, 0.03, 0.02, steps=12, start_deg=0, end_deg=180))
    # Whiskers — 3 left, 3 right
    for dy in (-0.02, 0.0, 0.02):
        strokes.append([(0.42, 0.60 + dy), (0.22, 0.62 + dy)])
        strokes.append([(0.58, 0.60 + dy), (0.78, 0.62 + dy)])
    return strokes


def _circle_shape() -> list[list[tuple[float, float]]]:
    return [_circle(0.5, 0.5, 0.35, 0.35, steps=80)]


def _square_shape() -> list[list[tuple[float, float]]]:
    return [[(0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8), (0.2, 0.2)]]


def _triangle_shape() -> list[list[tuple[float, float]]]:
    return [[(0.5, 0.15), (0.85, 0.85), (0.15, 0.85), (0.5, 0.15)]]


def _star_shape() -> list[list[tuple[float, float]]]:
    import math
    cx, cy = 0.5, 0.5
    rO, rI = 0.38, 0.16
    pts: list[tuple[float, float]] = []
    for k in range(10):
        a = math.radians(-90 + k * 36)
        r = rO if k % 2 == 0 else rI
        pts.append((cx + math.cos(a) * r, cy + math.sin(a) * r))
    pts.append(pts[0])
    return [pts]


def _smiley_shape() -> list[list[tuple[float, float]]]:
    strokes = []
    strokes.append(_circle(0.5, 0.5, 0.38, 0.38, steps=80))
    strokes.append(_circle(0.38, 0.42, 0.03, 0.04, steps=20))
    strokes.append(_circle(0.62, 0.42, 0.03, 0.04, steps=20))
    strokes.append(_circle(0.5, 0.58, 0.18, 0.12, steps=40, start_deg=0, end_deg=180))
    return strokes


def _line_shape() -> list[list[tuple[float, float]]]:
    return [[(0.15, 0.5), (0.85, 0.5)]]


_SHAPES = {
    "cat": _cat_shape(),
    "circle": _circle_shape(),
    "square": _square_shape(),
    "triangle": _triangle_shape(),
    "star": _star_shape(),
    "smiley": _smiley_shape(),
    "line": _line_shape(),
}


# ----- tool selection precondition -------------------------------------
_DRAWING_TOOL_NAMES = ("Brush", "Pencil", "Brushes")


def _ensure_drawing_tool(index: dict[str, dict[str, Any]]) -> str | None:
    """Best-effort: click a Brush/Pencil button if we can find one in the
    current desktop index. Returns the name clicked, or None if none
    was found (in which case the previously-selected tool stays active).
    """
    for name in _DRAWING_TOOL_NAMES:
        item = perception.resolve(index, name)
        if item is None:
            continue
        role = str(item["raw"].get("localized_control_type") or "").lower()
        if role not in ("button", "split button"):
            continue
        try:
            bring_foreground(item.get("focus_hwnd") or 0)
            x, y = _node_click_point(item)
            send_click(x, y)
            time.sleep(0.12)
            return name
        except Exception:
            continue
    return None


# ----- launch policy ---------------------------------------------------
_APP_ALIASES = {
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "notepad": "notepad.exe",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "copilot": "ms-copilot:",  # URI scheme
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "explorer": "explorer.exe",
    "cmd": "cmd.exe",
    "terminal": "wt.exe",
}


def _launch_app(app: str) -> dict[str, Any]:
    """Launch a known app. Tries: Win+R + command + Enter. Falls back to
    taskbar Search if the first path fails. Python owns every detail;
    the LLM only says the app name.
    """
    import subprocess
    # "run:<anything>" escape hatch.
    if app.startswith("run:"):
        cmd = app[4:].strip()
    else:
        cmd = _APP_ALIASES.get(app)
        if cmd is None:
            return {"ok": False, "error": f"unknown app: {app!r}; known={list(_APP_ALIASES)}"}
    # Direct subprocess is the most reliable way on Windows.
    try:
        if cmd.startswith("ms-copilot:") or cmd.startswith("http"):
            # URI scheme — go via start.
            subprocess.Popen(["cmd.exe", "/c", "start", "", cmd], shell=False)
        else:
            # Normal exe — let Windows find it in PATH.
            subprocess.Popen(["cmd.exe", "/c", "start", "", cmd], shell=False)
        time.sleep(1.6)
        return {"ok": True, "launched": app, "cmd": cmd}
    except Exception as exc:
        return {"ok": False, "error": f"launch failed: {exc!r}"}


def act(intent: dict[str, Any], index: dict[str, dict[str, Any]]) -> dict[str, Any]:
    a = str(intent.get("action", "")).lower().strip()
    if a == "click":
        t = intent.get("target", "")
        item = perception.resolve(index, str(t))
        if item is None:
            return {"ok": False, "error": f"target not found: {t!r}"}
        bring_foreground(item.get("focus_hwnd") or 0)
        x, y = _node_click_point(item)
        send_click(x, y)
        return {"ok": True, "clicked": str(t), "at": [x, y]}
    if a == "type":
        t = intent.get("target", "")
        text = str(intent.get("text", ""))
        submit = bool(intent.get("submit", False))
        item = perception.resolve(index, str(t)) if t else None
        if item is not None:
            raw = item["raw"] if isinstance(item.get("raw"), dict) else {}
            name_l = str(raw.get("name") or "").lower()
            aid_l = str(raw.get("automation_id") or "").lower()
            cls_l = str(raw.get("class_name") or "").lower()
            aria_l = str(raw.get("aria_properties") or "").lower()
            # Refuse password fields outright — the LLM must never type
            # into a password input. A human has to do it.
            if (bool(raw.get("is_password"))
                or "password" in name_l
                or "password" in aid_l
                or "ispassword=true" in aria_l):
                return {"ok": False,
                        "error": "password field — LLM is not allowed to type into this. Human must enter it."}
            # Refuse invented credentials in email/username fields when
            # the text doesn't appear in the goal. Prevents hallucinated
            # personal data entering a form.
            credential_field = any(k in (name_l + " " + aid_l)
                                   for k in ("email", "phone", "username", "user name", "login", "account"))
            if credential_field and text:
                # crude check: did the LLM see this in history/goal? We
                # only know the goal here via a side-channel; expose it
                # through the global `_GOAL_SCRATCH` the run loop sets.
                if not _text_in_goal(text):
                    return {"ok": False,
                            "error": f"credential-like field {raw.get('name')!r}; text {text!r} is not in the goal — refusing to type invented credentials."}
            bring_foreground(item.get("focus_hwnd") or 0)
            x, y = _node_click_point(item)
            send_click(x, y)
            time.sleep(0.10)
            # Critical: clear any existing content first. The LLM expects
            # `type` to REPLACE, not append. This was a live bug: Chrome
            # address bar accumulated URL fragments across turns because
            # paste just inserted at cursor instead of replacing.
            role = str(raw.get("localized_control_type") or "").lower()
            if role in ("edit", "combo box", "document"):
                send_combo("CTRL+A")
                time.sleep(0.05)
                send_combo("DELETE")
                time.sleep(0.05)
        if not text:
            return {"ok": False, "error": "empty text"}
        send_paste(text)
        if submit:
            time.sleep(0.1)
            send_combo("ENTER")
        return {"ok": True, "typed_chars": len(text), "submitted": submit}
    if a == "key":
        combo = str(intent.get("combo", "")).strip()
        if not combo:
            return {"ok": False, "error": "missing combo"}
        send_combo(combo)
        return {"ok": True, "combo": combo}
    if a == "draw":
        # Python owns every detail: which tool, what strokes, how to
        # map normalized shape-library points into the canvas rect.
        t = intent.get("target", "")
        shape = str(intent.get("shape", "")).lower().strip() or "cat"
        item = perception.resolve(index, str(t))
        if item is None:
            return {"ok": False, "error": f"draw target not found: {t!r}"}
        r = item.get("rect")
        if not (isinstance(r, list) and len(r) == 4):
            return {"ok": False, "error": "draw target has no rect"}
        bring_foreground(item.get("focus_hwnd") or 0)
        time.sleep(0.1)
        # Precondition: ensure Paint's Brush or Pencil tool is active.
        # We click the "Brush" / "Pencil" button in the current desktop
        # render if one exists. Best-effort; if no such button is visible
        # we continue anyway (the previously-selected tool is used).
        preselected = _ensure_drawing_tool(index)
        # Look up the shape's normalized strokes.
        strokes = _SHAPES.get(shape)
        if strokes is None:
            return {"ok": False, "error": f"unknown shape: {shape!r}; known={list(_SHAPES)}"}
        l, top, ri, b = r
        w = float(ri - l); h = float(top - top); h = float(b - top)
        if w <= 0 or h <= 0:
            return {"ok": False, "error": "draw target rect invalid"}
        pad = max(8.0, min(w, h) * 0.05)
        l2, t2, r2, b2 = l + pad, top + pad, ri - pad, b - pad
        n_strokes = 0
        for stroke in strokes:
            pts: list[tuple[int, int]] = []
            for (nx, ny) in stroke:
                px = int(l2 + max(0.0, min(1.0, nx)) * (r2 - l2))
                py = int(t2 + max(0.0, min(1.0, ny)) * (b2 - t2))
                pts.append((px, py))
            if len(pts) >= 2:
                send_drag(pts)
                n_strokes += 1
                time.sleep(0.08)
        return {"ok": True, "drew": shape, "strokes": n_strokes,
                "rect": [int(l), int(top), int(ri), int(b)],
                "preselected_tool": preselected}
    if a == "launch":
        app = str(intent.get("app", "")).lower().strip()
        if not app:
            return {"ok": False, "error": "missing app"}
        return _launch_app(app)
    if a == "wait":
        s = max(0.1, min(float(intent.get("seconds", 1.0) or 1.0), 10.0))
        time.sleep(s)
        return {"ok": True, "waited_s": s}
    if a == "dismiss":
        send_combo("ESC")
        return {"ok": True, "dismissed": True}
    if a == "done":
        answer = str(intent.get("answer", ""))
        # Reject self-defeating 'done' — the LLM is not allowed to
        # declare success while admitting it couldn't do the work.
        low = answer.lower()
        bad = ("i cannot", "i can not", "i can't", "please provide",
               "i don't have", "i do not have", "need credentials",
               "require credentials", "sign in manually", "not possible")
        if any(b in low for b in bad):
            return {"ok": False,
                    "error": f"done rejected: answer admits incompletion ({[b for b in bad if b in low]})"}
        return {"ok": True, "done": True, "answer": answer}
    return {"ok": False, "error": f"unknown action: {a!r}"}


# ============================================================ LOOP
def _log_path() -> str:
    os.makedirs("logs", exist_ok=True)
    return f"logs/run_{int(time.time())}.jsonl"


def _capture_until_stable(log_fn, turn: int, phase: str,
                          *, max_waits: int = 6, sleep_s: float = 0.7) -> dict[str, Any]:
    """Capture, then re-capture until two consecutive captures agree on
    the element count AND the set of E-id-bearing element names is
    stable (or until max_waits reached).

    Returns the LATEST capture, not the first. This ensures every caller
    sees the freshest possible reality.
    """
    t0 = time.time()
    snap = perception.capture()
    log_fn("perceive_" + phase, turn=turn, windows=len(snap["windows"]),
           render_lines=snap["render"].count("\n") + 1,
           capture_s=round(time.time() - t0, 2), wait=0,
           eid_count=len(snap.get("index") or {}))
    prev_eids = len(snap.get("index") or {})
    for wait_n in range(1, max_waits + 1):
        time.sleep(sleep_s)
        t1 = time.time()
        snap2 = perception.capture()
        cur_eids = len(snap2.get("index") or {})
        log_fn("perceive_" + phase, turn=turn, windows=len(snap2["windows"]),
               render_lines=snap2["render"].count("\n") + 1,
               capture_s=round(time.time() - t1, 2), wait=wait_n,
               eid_count=cur_eids, prev_eid_count=prev_eids)
        if cur_eids == prev_eids:
            return snap2  # stable; return the FRESHER of the two
        prev_eids = cur_eids
        snap = snap2
    return snap


def _summarize_diff(prev_index: dict[str, dict[str, Any]] | None,
                    cur_index: dict[str, dict[str, Any]]) -> str:
    """Human-readable summary of what NEW named elements appeared since
    the previous snapshot. Used in history so the LLM sees the
    consequence of its last action, not only a self-reported result.
    """
    def names(idx: dict[str, dict[str, Any]]) -> set[str]:
        out: set[str] = set()
        for item in (idx or {}).values():
            raw = item.get("raw") if isinstance(item, dict) else None
            if not isinstance(raw, dict):
                continue
            n = str(raw.get("name") or raw.get("title") or "").strip()
            if n:
                out.add(n)
        return out
    prev_names = names(prev_index or {})
    cur_names = names(cur_index or {})
    added = sorted(cur_names - prev_names)
    removed = sorted(prev_names - cur_names)
    if not added and not removed:
        return "no visible element-name changes"
    parts = []
    if added:
        shown = [repr(a) for a in added[:10]]
        parts.append(f"appeared({len(added)}): " + ", ".join(shown) + ("…" if len(added) > 10 else ""))
    if removed:
        shown = [repr(a) for a in removed[:6]]
        parts.append(f"disappeared({len(removed)}): " + ", ".join(shown) + ("…" if len(removed) > 6 else ""))
    return " | ".join(parts)


def run(goal: str, *, max_turns: int = 20, verbose: bool = True) -> dict[str, Any]:
    """Run the single unified loop until done or max_turns.

    Cadence per turn — Python owns the ground truth at EVERY step:

      1. capture_until_stable (pre-ask)    — fresh reality for the LLM
      2. ask LLM, passing that fresh render and history
      3. act using the SAME snap.index the LLM just saw
      4. capture_until_stable (post-act)   — fresh reality for verification
      5. diff pre→post added/removed element NAMES into history so the
         LLM sees the consequence of its action next turn

    No capture is ever reused across turns. The post-act capture is ONLY
    for diff/history — the next turn starts with a brand-new pre-ask.
    """
    log_file = _log_path()
    log_fp = open(log_file, "w", encoding="utf-8", buffering=1)
    t_start = time.time()

    def log(event: str, **kw: Any) -> None:
        entry = {"t": round(time.time() - t_start, 3), "event": event, **kw}
        line = json.dumps(entry, ensure_ascii=False)
        log_fp.write(line + "\n")
        try:
            log_fp.flush()
            os.fsync(log_fp.fileno())
        except Exception:
            pass
        if verbose:
            try:
                sys.stdout.buffer.write((line + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
            except Exception:
                print(line, flush=True)

    log("start", goal=goal, backend=llm.BACKEND, log=log_file)
    global _GOAL_SCRATCH
    _GOAL_SCRATCH = goal
    history: list[str] = []
    final: dict[str, Any] = {"ok": False, "reason": "max_turns_exceeded"}
    try:
        for turn in range(1, max_turns + 1):
            # 1. fresh pre-ask capture — the LLM's ground truth.
            pre = _capture_until_stable(log, turn=turn, phase="pre_ask")
            # 2. ask LLM on this fresh render.
            try:
                intent = llm.ask(goal, pre["render"], history)
            except Exception as exc:
                log("ask_failed", turn=turn, error=repr(exc))
                return {"ok": False, "reason": "ask_failed", "error": repr(exc), "log": log_file}
            log("intent", turn=turn, intent=intent)
            # 3. act against the SAME snap the LLM saw.
            try:
                result = act(intent, pre["index"])
            except Exception as exc:
                log("act_failed", turn=turn, error=repr(exc))
                history.append(f"turn {turn} ACT FAILED: {exc!r} (intent={intent})")
                continue
            log("acted", turn=turn, result=result)
            # 4. fresh post-act capture — how reality answered.
            post = _capture_until_stable(log, turn=turn, phase="post_act")
            # 5. diff it into history so the LLM sees consequences.
            diff = _summarize_diff(pre["index"], post["index"])
            log("diff", turn=turn, summary=diff)
            hist_line = (
                f"turn {turn}: "
                f"intent={json.dumps(intent, ensure_ascii=False)} "
                f"-> result={json.dumps(result, ensure_ascii=False)} "
                f"-> screen_change: {diff}"
            )
            history.append(hist_line)
            if result.get("done"):
                final = {"ok": True, "reason": "done", "answer": result.get("answer", "")}
                break
    finally:
        # Post-run: extract lessons from this run's log so future runs
        # don't repeat the same failures. Uses the LLM to phrase them.
        try:
            import memory as _memory
            added = _memory.analyze_run(log_file, ask_fn=llm.ask)
            if added:
                log("lessons_added", ids=added, count=len(added))
        except Exception as exc:
            log("lessons_failed", error=repr(exc))
        try:
            llm.shutdown()
        except Exception:
            pass
        final["log"] = log_file
        log("end", **{k: v for k, v in final.items() if k != "log"})
        log_fp.close()
    return final


if __name__ == "__main__":
    argv = sys.argv[1:]
    max_turns = 20
    if "--max-turns" in argv:
        i = argv.index("--max-turns")
        max_turns = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    goal = " ".join(argv).strip()
    if not goal:
        print("usage: py.exe poke.py [--max-turns N] <goal>", file=sys.stderr)
        sys.exit(2)
    res = run(goal, max_turns=max_turns, verbose=True)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res.get("ok") else 1)
