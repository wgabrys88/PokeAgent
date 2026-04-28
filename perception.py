"""perception.py — ONE function: capture the full desktop as a
hierarchical text the LLM can read.

Uses winapi.py for ctypes + UIA COM. Returns both:
    - raw: the full unfiltered capture (crown jewel, never truncated)
    - text: the hierarchical render for the LLM (lens, not scissors)
    - index: {eid: raw_node} for resolve()

PRINCIPLE:
    - Capture all top-level root windows.
    - For each window, walk its full UIA subtree (all ~40 properties
      per element) via winapi.uia_hwnd_subtree.
    - Keep everything in RAW. Never drop at capture time.
    - For RENDER, filter to: visible + (interactable OR has a name and
      useful role). Project as nested text via rect containment.
"""
from __future__ import annotations

import ctypes
from typing import Any

import winapi

# UIA role names we treat as interactive.
INTERACTIVE = {
    "button", "split button", "hyperlink", "edit", "combo box",
    "check box", "radio button", "list item", "menu item", "tab item",
    "tree item", "slider", "spinner",
}
# Container roles worth showing when they have rendered descendants.
CONTAINER = {
    "window", "dialog", "pane", "group", "region", "document",
    "tab", "list", "tree", "table", "data grid", "tool bar", "menu bar",
    "menu", "status bar", "title bar", "header", "custom",
}
# Text roles worth showing when they have a non-empty name.
TEXT = {"text", "heading", "paragraph", "cell", "row", "data item", "image"}

# Shell classes that are always noise at top level.
CLASS_DROP = {
    "ForegroundStaging",
    "ThumbnailDeviceHelperWnd",
    "Windows.UI.Input.InputSite.WindowClass",
}


def _hwnd_info(hwnd: int) -> dict[str, Any]:
    r = winapi.RECT()
    winapi.user32.GetWindowRect(hwnd, ctypes.byref(r))
    tlen = int(winapi.user32.GetWindowTextLengthW(hwnd))
    tbuf = ctypes.create_unicode_buffer(tlen + 1 if tlen > 0 else 1)
    if tlen > 0:
        winapi.user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
    cbuf = ctypes.create_unicode_buffer(winapi.CLASS_NAME_BUFFER_CHARS)
    winapi.user32.GetClassNameW(hwnd, cbuf, len(cbuf))
    root = int(winapi.user32.GetAncestor(hwnd, winapi.GA_ROOT) or 0)
    return {
        "hwnd": int(hwnd),
        "title": tbuf.value,
        "class": cbuf.value,
        "rect": [int(r.l), int(r.t), int(r.r), int(r.b)],
        "visible": bool(winapi.user32.IsWindowVisible(hwnd)),
        "iconic": bool(winapi.user32.IsIconic(hwnd)),
        "is_root": root == hwnd,
    }


def _enum_top() -> list[int]:
    out: list[int] = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, winapi.W.HWND, winapi.W.LPARAM)
    def keep(h, _l):
        out.append(int(h))
        return True
    winapi.user32.EnumWindows(proto(keep), 0)
    return out


def _rect_valid(r: list[int] | None, screen: list[int]) -> bool:
    if not isinstance(r, list) or len(r) != 4:
        return False
    l, t, ri, b = r
    if ri <= l or b <= t:
        return False
    if ri < 0 or b < 0:
        return False
    if l >= screen[0] or t >= screen[1]:
        return False
    return True


def _uia_rect_ltrb(br: object) -> list[float] | None:
    if not isinstance(br, list) or len(br) != 4:
        return None
    x, y, w, h = br
    try:
        x, y, w, h = float(x), float(y), float(w), float(h)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    return [x, y, x + w, y + h]


def _area(r: list[float] | None) -> float:
    if not r:
        return 0.0
    return max(0.0, (r[2] - r[0]) * (r[3] - r[1]))


def _contains(outer: list[float] | None, inner: list[float] | None) -> bool:
    if not outer or not inner:
        return False
    return (outer[0] <= inner[0] and outer[1] <= inner[1]
            and outer[2] >= inner[2] and outer[3] >= inner[3])


def _label(n: dict[str, Any]) -> str:
    for k in ("name", "help_text", "automation_id"):
        v = str(n.get(k) or "").strip()
        if v:
            return v
    return ""


def _role(n: dict[str, Any]) -> str:
    return str(n.get("localized_control_type") or "").strip().lower()


def capture() -> dict[str, Any]:
    """Capture the whole desktop, one turn.

    Returns a dict with:
        screen: [w,h]
        foreground: hwnd of the foreground window
        windows: list of visible top-level root windows, each with:
            hwnd, title, class, rect, is_foreground, uia: [raw nodes]
        render: hierarchical LLM-facing text
        index: {eid: {kind, raw_node, rect, focus_hwnd}}
    """
    sw, sh = winapi.screen_size()
    screen = [sw, sh]
    fg = winapi.foreground_hwnd()
    infos = [_hwnd_info(h) for h in _enum_top()]
    raw_windows: list[dict[str, Any]] = []
    for i in infos:
        if not i["visible"] or i["iconic"]:
            continue
        if not i["is_root"]:
            continue
        if i["class"] in CLASS_DROP:
            continue
        if not _rect_valid(i["rect"], screen):
            continue
        hwnd = i["hwnd"]
        try:
            uia = winapi.uia_hwnd_subtree(hwnd)
        except Exception:
            uia = []
        i["uia"] = uia
        i["is_foreground"] = (hwnd == fg)
        raw_windows.append(i)

    lines: list[str] = []
    index: dict[str, dict[str, Any]] = {}
    seq = [0]

    def next_eid() -> str:
        seq[0] += 1
        return f"E{seq[0]:03d}"

    # Sort: foreground first, then by y, x.
    raw_windows.sort(key=lambda w: (0 if w["is_foreground"] else 1, w["rect"][1], w["rect"][0]))

    for w in raw_windows:
        eid = next_eid()
        index[eid] = {"kind": "hwnd", "raw": w, "rect": w["rect"], "focus_hwnd": w["hwnd"]}
        marker = " *" if w["is_foreground"] else ""
        title = w["title"] or w["class"] or f"hwnd#{w['hwnd']}"
        lines.append(f"{eid} WINDOW{marker}  hwnd={w['hwnd']}  title={title!r}")

        # Build UIA visibility-filtered list + rect containment parentage.
        with_rect: list[tuple[dict[str, Any], list[float]]] = []
        for n in w["uia"]:
            if bool(n.get("is_offscreen", False)):
                continue
            r = _uia_rect_ltrb(n.get("bounding_rect"))
            if r is None:
                continue
            # Skip nodes outside screen.
            if not _rect_valid([int(r[0]), int(r[1]), int(r[2]), int(r[3])], screen):
                continue
            with_rect.append((n, r))
        # Largest area first, so parents come before children in parent_of
        # lookup.
        with_rect.sort(key=lambda x: -_area(x[1]))

        # For each node, find its smallest-area strict container.
        parent_of: dict[int, int] = {}
        for ci, (_cn, cr) in enumerate(with_rect):
            best = -1
            best_area = float("inf")
            for pi, (_pn, pr) in enumerate(with_rect):
                if pi == ci:
                    continue
                if not _contains(pr, cr):
                    continue
                pa = _area(pr)
                if pa <= _area(cr):
                    continue
                if pa < best_area:
                    best_area = pa
                    best = pi
            if best >= 0:
                parent_of[ci] = best

        # RENDER EVERYTHING that is on-screen. No role gating. No name
        # gating. No container promotion logic. If UIA sees it and the
        # rect is valid, the LLM gets to see it. Any filtering we do
        # here is data the LLM cannot recover.
        render_set: set[int] = set(range(len(with_rect)))

        # Build children lists.
        children: dict[int, list[int]] = {}
        roots: list[int] = []
        for i2 in render_set:
            p = parent_of.get(i2, -1)
            if p >= 0 and p in render_set:
                children.setdefault(p, []).append(i2)
            else:
                roots.append(i2)

        def _short_class(raw: dict[str, Any]) -> str:
            c = str(raw.get("class_name") or "").strip()
            if not c:
                return ""
            # Chromium splats huge utility-CSS class lists. Keep the first
            # few short tokens that are probably semantic.
            tokens = c.split()
            keep = [t for t in tokens if len(t) <= 40][:4]
            return " ".join(keep)[:80]

        def _aria_short(raw: dict[str, Any]) -> str:
            ar = str(raw.get("aria_role") or "").strip().lower()
            role = _role(raw)
            return ar if ar and ar != role else ""

        def emit(i2: int, depth: int) -> None:
            n, r = with_rect[i2]
            role = _role(n) or "(unknown)"
            name = _label(n)
            val = str(n.get("value") or "").strip() if n.get("value") is not None else ""
            eid2 = next_eid()
            index[eid2] = {"kind": "uia", "raw": n, "rect": r, "focus_hwnd": w["hwnd"]}
            indent = "  " * (depth + 1)
            flags = []
            if n.get("is_enabled") is False:
                flags.append("disabled")
            cls = _short_class(n)
            if cls:
                flags.append(f"class={cls}")
            aria = _aria_short(n)
            if aria:
                flags.append(f"aria={aria}")
            flag_s = f"  [{', '.join(flags)}]" if flags else ""
            if name or val:
                suf = f"  {name!r}"
                if val:
                    suf += f"  value={val!r}"
                lines.append(f"{indent}{eid2} {role.upper()}{suf}{flag_s}")
            else:
                lines.append(f"{indent}{eid2} {role.upper()}{flag_s}")
            def childsort(k: int) -> tuple:
                rr = with_rect[k][1]
                return (rr[1], rr[0])
            for c in sorted(children.get(i2, []), key=childsort):
                emit(c, depth + 1)

        def rootsort(k: int) -> tuple:
            rr = with_rect[k][1]
            return (rr[1], rr[0])
        for r_i in sorted(roots, key=rootsort):
            emit(r_i, 0)

    text = "\n".join(lines)
    return {
        "screen": screen,
        "foreground": fg,
        "windows": raw_windows,
        "render": text,
        "index": index,
    }


def resolve(index: dict[str, dict[str, Any]], target: str) -> dict[str, Any] | None:
    """Find a node by E-id (exact) or by name (case-insensitive)."""
    t = (target or "").strip()
    if not t:
        return None
    if t.upper() in index:
        return index[t.upper()]
    tl = t.casefold()
    # exact-name match first, prefer interactable UIA over windows.
    exact = [
        (eid, item) for eid, item in index.items()
        if str(_label(item["raw"])).casefold() == tl
        or str(item["raw"].get("title") or "").casefold() == tl
    ]
    if exact:
        # prefer non-window
        for eid, item in exact:
            if item["kind"] == "uia" and _role(item["raw"]) in INTERACTIVE:
                return item
        return exact[0][1]
    # substring, must be unique
    subs = [
        item for eid, item in index.items()
        if tl in str(_label(item["raw"])).casefold()
        or tl in str(item["raw"].get("title") or "").casefold()
    ]
    if len(subs) == 1:
        return subs[0]
    # prefer interactable
    inter = [s for s in subs if s["kind"] == "uia" and _role(s["raw"]) in INTERACTIVE]
    if len(inter) == 1:
        return inter[0]
    return None
