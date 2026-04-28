"""Low-level Win32 + UI Automation COM layer.

This module is the only place that talks to ``user32``, ``gdi32``,
``kernel32``, ``ole32``, and ``oleaut32``. Everything above it consumes plain
Python dicts.

On non-Windows platforms importing this module is safe (the actual syscalls
only happen when functions are called), which matters for CI where tests may
run on Linux.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as W
import os
import typing

# ----- Win32 constants ------------------------------------------------------
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH_EXE_FILE = 260
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
IMAGE_NAME_BUFFER_CHARS = 32768
CLASS_NAME_BUFFER_CHARS = 256

GW_OWNER = 4
GWL_STYLE = -16
# GetAncestor flags
GA_PARENT = 1
GA_ROOT = 2
GA_ROOTOWNER = 3
GWL_EXSTYLE = -20
UINT32_MASK = 0xFFFFFFFF

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

CO_INIT_APARTMENTTHREADED = 0
CLSCTX_INPROC_SERVER = 1

SW_RESTORE = 9

# ----- UIA property IDs -----------------------------------------------------
UIA_RUNTIME_ID = 30000
UIA_BOUNDING_RECT = 30001
UIA_PROCESS_ID = 30002
UIA_CONTROL_TYPE = 30003
UIA_LOCALIZED_CONTROL_TYPE = 30004
UIA_NAME = 30005
UIA_ACCELERATOR_KEY = 30006
UIA_ACCESS_KEY = 30007
UIA_HAS_KEYBOARD_FOCUS = 30008
UIA_IS_KEYBOARD_FOCUSABLE = 30009
UIA_IS_ENABLED = 30010
UIA_AUTOMATION_ID = 30011
UIA_CLASS_NAME = 30012
UIA_HELP_TEXT = 30013
UIA_CLICKABLE_POINT = 30014
UIA_CULTURE = 30015
UIA_IS_CONTROL_ELEMENT = 30016
UIA_IS_CONTENT_ELEMENT = 30017
UIA_IS_PASSWORD = 30019
UIA_NATIVE_WINDOW_HANDLE = 30020
UIA_ITEM_TYPE = 30021
UIA_IS_OFFSCREEN = 30022
UIA_ORIENTATION = 30023
UIA_FRAMEWORK_ID = 30024
UIA_IS_REQUIRED_FOR_FORM = 30025
UIA_ITEM_STATUS = 30026
UIA_IS_INVOKE_AVAILABLE = 30031
UIA_ARIA_ROLE = 30101
UIA_ARIA_PROPERTIES = 30102
UIA_IS_DATA_VALID_FOR_FORM = 30103
UIA_POSITION_IN_SET = 30152
UIA_SIZE_OF_SET = 30153
UIA_LEVEL = 30154
UIA_LANDMARK_TYPE = 30157
UIA_LOCALIZED_LANDMARK_TYPE = 30158
UIA_FULL_DESCRIPTION = 30159
UIA_IS_DIALOG = 30174

UIA_PID_NAME: dict[int, str] = {
    UIA_RUNTIME_ID: "runtime_id",
    UIA_BOUNDING_RECT: "bounding_rect",
    UIA_PROCESS_ID: "process_id",
    UIA_CONTROL_TYPE: "control_type_id",
    UIA_LOCALIZED_CONTROL_TYPE: "localized_control_type",
    UIA_NAME: "name",
    UIA_ACCELERATOR_KEY: "accelerator_key",
    UIA_ACCESS_KEY: "access_key",
    UIA_HAS_KEYBOARD_FOCUS: "has_keyboard_focus",
    UIA_IS_KEYBOARD_FOCUSABLE: "is_keyboard_focusable",
    UIA_IS_ENABLED: "is_enabled",
    UIA_AUTOMATION_ID: "automation_id",
    UIA_CLASS_NAME: "class_name",
    UIA_HELP_TEXT: "help_text",
    UIA_CLICKABLE_POINT: "clickable_point",
    UIA_CULTURE: "culture",
    UIA_IS_CONTROL_ELEMENT: "is_control_element",
    UIA_IS_CONTENT_ELEMENT: "is_content_element",
    UIA_IS_PASSWORD: "is_password",
    UIA_NATIVE_WINDOW_HANDLE: "native_window_handle",
    UIA_ITEM_TYPE: "item_type",
    UIA_IS_OFFSCREEN: "is_offscreen",
    UIA_ORIENTATION: "orientation",
    UIA_FRAMEWORK_ID: "framework_id",
    UIA_IS_REQUIRED_FOR_FORM: "is_required_for_form",
    UIA_ITEM_STATUS: "item_status",
    UIA_IS_INVOKE_AVAILABLE: "is_invoke_available",
    UIA_ARIA_ROLE: "aria_role",
    UIA_ARIA_PROPERTIES: "aria_properties",
    UIA_IS_DATA_VALID_FOR_FORM: "is_data_valid_for_form",
    UIA_POSITION_IN_SET: "position_in_set",
    UIA_SIZE_OF_SET: "size_of_set",
    UIA_LEVEL: "level",
    UIA_LANDMARK_TYPE: "landmark_type",
    UIA_LOCALIZED_LANDMARK_TYPE: "localized_landmark_type",
    UIA_FULL_DESCRIPTION: "full_description",
    UIA_IS_DIALOG: "is_dialog",
}
UIA_CACHED_PIDS: tuple[int, ...] = tuple(UIA_PID_NAME.keys())

# UIA vtable indices (IUIAutomation)
IUNK_RELEASE = 2
IUIA_CACHE_ADD_PROP = 3
IUIA_CACHE_SET_AUTO = 7
IUIA_ARR_GET_LEN = 3
IUIA_ARR_GET_AT = 4
IUIA_ELEM_FIND_ALL_BC = 8
IUIA_GET_ROOT_BC = 9
IUIA_ELEM_FROM_HWND_BC = 10
IUIA_ELEM_GET_CACHED_VAL = 12
IUIA_RAWVIEW_COND = 17
IUIA_CREATE_CACHE = 20

SCOPE_CHILDREN = 0x2
SCOPE_SUBTREE = 0x7

VT_EMPTY = 0
VT_NULL = 1
VT_I2 = 2
VT_I4 = 3
VT_R4 = 4
VT_R8 = 5
VT_BSTR = 8
VT_BOOL = 11
VT_UNKNOWN = 13
VT_ARRAY = 0x2000

GUID_CLSID_CUIAUTOMATION = "ff48dba4-60ef-4201-aa87-54103eef594e"
GUID_IID_IUIAUTOMATION = "30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"

# ----- Input constants ------------------------------------------------------
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1


_IS_WINDOWS = os.name == "nt"


# ----- Structs --------------------------------------------------------------
class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", W.DWORD), ("cntUsage", W.DWORD), ("th32ProcessID", W.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", W.DWORD),
        ("cntThreads", W.DWORD), ("th32ParentProcessID", W.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", W.DWORD),
        ("szExeFile", ctypes.c_wchar * MAX_PATH_EXE_FILE),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class POINT(ctypes.Structure):
    _fields_ = [("x", W.LONG), ("y", W.LONG)]


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
        ("ptMinPosition", ctypes.c_long * 2), ("ptMaxPosition", ctypes.c_long * 2),
        ("rcNormalPosition", ctypes.c_long * 4),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", W.LONG), ("dy", W.LONG), ("mouseData", W.DWORD),
        ("dwFlags", W.DWORD), ("time", W.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", W.WORD), ("wScan", W.WORD), ("dwFlags", W.DWORD),
        ("time", W.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", W.DWORD), ("u", INPUT_UNION)]


class GUID(ctypes.Structure):
    _fields_ = [("D1", W.DWORD), ("D2", W.WORD), ("D3", W.WORD), ("D4", W.BYTE * 8)]


class VAR(ctypes.Structure):
    _fields_ = [("vt", W.WORD), ("_r", W.WORD * 3), ("val", ctypes.c_longlong)]


# ----- DLL bindings ---------------------------------------------------------
if _IS_WINDOWS:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32")
    oleaut32 = ctypes.WinDLL("oleaut32")
else:  # pragma: no cover - non-Windows import shim for tests / tooling
    kernel32 = user32 = gdi32 = ole32 = oleaut32 = None  # type: ignore[assignment]


def _configure_bindings() -> None:
    if not _IS_WINDOWS:
        return
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = W.BOOL
    user32.SendInput.argtypes = [W.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = W.UINT
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = W.BOOL
    user32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = W.BOOL
    user32.GetClientRect.argtypes = [W.HWND, ctypes.POINTER(RECT)]
    user32.GetClientRect.restype = W.BOOL
    user32.IsWindow.argtypes = [W.HWND]
    user32.IsWindow.restype = W.BOOL
    user32.SetForegroundWindow.argtypes = [W.HWND]
    user32.SetForegroundWindow.restype = W.BOOL
    user32.IsIconic.argtypes = [W.HWND]
    user32.IsIconic.restype = W.BOOL
    user32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
    user32.ShowWindow.restype = W.BOOL
    # GetAncestor — used to find the effective root of modern UWP/WebView2
    # windows, whose GetParent() returns an ApplicationFrameHost rather
    # than 0. GA_ROOT is the right flag for "the topmost window in this
    # thread's window hierarchy" as the user perceives it.
    user32.GetAncestor.argtypes = [W.HWND, W.UINT]
    user32.GetAncestor.restype = W.HWND
    user32.GetShellWindow.argtypes = []
    user32.GetShellWindow.restype = W.HWND
    # Clipboard
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool

    # oleaut32 / SafeArray
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    oleaut32.SysFreeString.restype = None
    oleaut32.SafeArrayGetDim.argtypes = [ctypes.c_void_p]
    oleaut32.SafeArrayGetDim.restype = ctypes.c_uint
    oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_long)]
    oleaut32.SafeArrayGetLBound.restype = ctypes.c_long
    oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_long)]
    oleaut32.SafeArrayGetUBound.restype = ctypes.c_long
    oleaut32.SafeArrayGetElement.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_long), ctypes.c_void_p]
    oleaut32.SafeArrayGetElement.restype = ctypes.c_long

    # ole32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, W.DWORD]
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(ctypes.c_byte * 16), ctypes.c_void_p, W.DWORD,
        ctypes.POINTER(ctypes.c_byte * 16), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long


_configure_bindings()


def guid_bytes(s: str) -> ctypes.Array[ctypes.c_byte]:
    b = bytes.fromhex(s.replace("-", "").replace("{", "").replace("}", ""))
    g = GUID(
        int.from_bytes(b[0:4], "big"),
        int.from_bytes(b[4:6], "big"),
        int.from_bytes(b[6:8], "big"),
        (W.BYTE * 8)(*b[8:16]),
    )
    return (ctypes.c_byte * 16).from_buffer_copy(g)


# ----- UIA singletons --------------------------------------------------------
UIA: ctypes.c_void_p | None = None
UIA_CACHE: ctypes.c_void_p | None = None
UIA_COND: ctypes.c_void_p | None = None


def ensure_com() -> None:
    """Initialize COM + UIA singletons on first use."""
    global UIA, UIA_CACHE, UIA_COND
    if not _IS_WINDOWS or UIA is not None:
        return
    ole32.CoInitializeEx(None, CO_INIT_APARTMENTTHREADED)
    uia = ctypes.c_void_p()
    ole32.CoCreateInstance(
        guid_bytes(GUID_CLSID_CUIAUTOMATION), None, CLSCTX_INPROC_SERVER,
        guid_bytes(GUID_IID_IUIAUTOMATION), ctypes.byref(uia),
    )
    UIA = uia
    cache = ctypes.c_void_p()
    vcall(UIA, IUIA_CREATE_CACHE, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p), ctypes.byref(cache))
    for pid in UIA_CACHED_PIDS:
        vcall(cache, IUIA_CACHE_ADD_PROP, ctypes.c_long, ctypes.c_int, pid)
    vcall(cache, IUIA_CACHE_SET_AUTO, ctypes.c_long, ctypes.c_int, 1)
    UIA_CACHE = cache
    cond = ctypes.c_void_p()
    vcall(UIA, IUIA_RAWVIEW_COND, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p), ctypes.byref(cond))
    UIA_COND = cond


def vcall(p: object, idx: int, rt: type, *args: object) -> object:
    at: list[type] = [x for x in args if isinstance(x, type)]
    vals: list[object] = [x for x in args if not isinstance(x, type)]
    p_int = typing.cast(int, p)
    pp = ctypes.cast(p_int, ctypes.POINTER(ctypes.c_void_p))
    vt = pp.contents.value or 0
    fn = ctypes.cast(vt, ctypes.POINTER(ctypes.c_void_p * (idx + 1))).contents[idx] or 0
    return ctypes.WINFUNCTYPE(rt, ctypes.c_void_p, *at)(fn)(p_int, *vals)


SAFEARRAY_ELEM_C_TYPE: dict[int, type] = {
    VT_I2: ctypes.c_short,
    VT_I4: ctypes.c_int,
    VT_R4: ctypes.c_float,
    VT_R8: ctypes.c_double,
}


def unpack_safearray(psa: int, elem_vt: int) -> list[object]:
    if not psa:
        return []
    dims = oleaut32.SafeArrayGetDim(psa)
    if dims != 1:
        return []
    c_type = SAFEARRAY_ELEM_C_TYPE.get(elem_vt)
    if c_type is None:
        return []
    lo = ctypes.c_long(0)
    hi = ctypes.c_long(0)
    oleaut32.SafeArrayGetLBound(psa, 1, ctypes.byref(lo))
    oleaut32.SafeArrayGetUBound(psa, 1, ctypes.byref(hi))
    out: list[object] = []
    for i in range(lo.value, hi.value + 1):
        elem = c_type()
        idx = ctypes.c_long(i)
        oleaut32.SafeArrayGetElement(psa, ctypes.byref(idx), ctypes.byref(elem))
        out.append(elem.value if elem_vt in (VT_R4, VT_R8) else int(elem.value))
    return out


def variant_value(v: VAR) -> object:
    vt = v.vt
    if vt == VT_EMPTY or vt == VT_NULL:
        return None
    if vt == VT_BSTR:
        s = ctypes.wstring_at(v.val) if v.val else ""
        if v.val:
            oleaut32.SysFreeString(v.val)
        return s
    if vt == VT_BOOL:
        return v.val != 0
    if vt == VT_I2:
        return int(v.val & 0xFFFF)
    if vt == VT_I4:
        return int(v.val & 0xFFFFFFFF)
    if vt in (VT_R4, VT_R8):
        return float(v.val)
    if vt == VT_UNKNOWN:
        return None
    if vt & VT_ARRAY:
        elem_vt = vt & ~VT_ARRAY
        return unpack_safearray(v.val, elem_vt)
    return None


def uia_cached(elem: ctypes.c_void_p, pid: int) -> object:
    v = VAR()
    vcall(elem, IUIA_ELEM_GET_CACHED_VAL, ctypes.c_long, ctypes.c_int, ctypes.POINTER(VAR), pid, ctypes.byref(v))
    return variant_value(v)


def uia_read(elem: ctypes.c_void_p) -> dict[str, object]:
    return {key: uia_cached(elem, pid) for pid, key in UIA_PID_NAME.items()}


def uia_release(elem: ctypes.c_void_p) -> None:
    if elem:
        vcall(elem, IUNK_RELEASE, ctypes.c_ulong)


def uia_find_all(root: ctypes.c_void_p, scope: int) -> list[dict[str, object]]:
    ensure_com()
    arr = ctypes.c_void_p()
    vcall(
        root, IUIA_ELEM_FIND_ALL_BC, ctypes.c_long, ctypes.c_int, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        scope, UIA_COND, UIA_CACHE, ctypes.byref(arr),
    )
    if not arr:
        return []
    n = ctypes.c_int(0)
    vcall(arr, IUIA_ARR_GET_LEN, ctypes.c_long, ctypes.POINTER(ctypes.c_int), ctypes.byref(n))
    out: list[dict[str, object]] = []
    for i in range(n.value):
        e = ctypes.c_void_p()
        vcall(
            arr, IUIA_ARR_GET_AT, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
            i, ctypes.byref(e),
        )
        if e:
            out.append(uia_read(e))
            uia_release(e)
    uia_release(arr)
    return out


def uia_root_children() -> list[dict[str, object]]:
    ensure_com()
    root = ctypes.c_void_p()
    vcall(
        UIA, IUIA_GET_ROOT_BC, ctypes.c_long, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), UIA_CACHE, ctypes.byref(root),
    )
    if not root:
        return []
    out = uia_find_all(root, SCOPE_CHILDREN)
    uia_release(root)
    return out


def uia_hwnd_subtree(hwnd: int) -> list[dict[str, object]]:
    ensure_com()
    root = ctypes.c_void_p()
    vcall(
        UIA, IUIA_ELEM_FROM_HWND_BC, ctypes.c_long, W.HWND, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), hwnd, UIA_CACHE, ctypes.byref(root),
    )
    if not root:
        return []
    out = uia_find_all(root, SCOPE_SUBTREE)
    uia_release(root)
    return out


def screen_size() -> tuple[int, int]:
    if not _IS_WINDOWS:
        return (1920, 1080)
    return int(user32.GetSystemMetrics(SM_CXSCREEN)), int(user32.GetSystemMetrics(SM_CYSCREEN))


def foreground_hwnd() -> int:
    if not _IS_WINDOWS:
        return 0
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0
