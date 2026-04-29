"""llm.py — ONE function: ask(goal, desktop, history) -> intent dict.

Two backends selectable by module constant BACKEND:
    "acp"    -> kiro-cli acp over JSON-RPC stdio via WSL (claude-opus-4.7)
    "openai" -> OpenAI-compatible HTTP (LM Studio etc)

Only ONE call per turn. The LLM receives the full hierarchical desktop
render as user content. It returns one intent JSON. Python acts.

ACP zombie safety: argv-scoped process-group cleanup on every start.
Cannot touch `kiro-cli chat` sessions.
"""
from __future__ import annotations

import atexit
import collections
import json
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

# ============================================================ CONFIG
BACKEND: str = "acp"            # "acp" or "openai"

# ACP configuration (no env vars).
ACP_MODEL: str = "claude-opus-4.7"
ACP_DISTRO: str = "Ubuntu-24.04"
ACP_KIRO_CLI: str = "/usr/bin/kiro-cli"
ACP_WORKSPACE: str = "/tmp/poke-acp"

# OpenAI-compatible defaults (LM Studio).
OPENAI_BASE_URL: str = "http://127.0.0.1:1234/v1"
OPENAI_API_KEY: str = "lm-studio"
OPENAI_MODEL: str = "qwen/qwen3.5-9b"

# Universal.
TIMEOUT_S: float = 300.0
TEMPERATURE: float = 0.0
MAX_TOKENS: int = 1200
SEED: int = 1

# ============================================================ SYSTEM PROMPT
SYSTEM = """You are PokeAgent, a Windows computer-use agent. You read a \
hierarchical text of the visible desktop and emit ONE atomic intent.

You NEVER emit coordinates, pixels, paths, drag polylines, or geometric \
math of any kind. Python does all that. You name ELEMENTS (by E-id or \
visible name) and pick a VERB.

Input each turn:
  GOAL: what the user wants.
  DESKTOP: a tree of windows and their visible, interactable elements. \
Each line is prefixed with an E-id like E042. Indentation shows nesting. \
Foreground window is marked with `*`.
  HISTORY: the last few intents you emitted and what happened.

Reply with a single JSON object, one of these shapes:

  {"action":"click",   "target":"<E-id or name>",                 "reason":"..."}
  {"action":"type",    "target":"<E-id or name>",  "text":"...",  "submit":false, "reason":"..."}
  {"action":"key",     "combo":"CTRL+S",                           "reason":"..."}
  {"action":"draw",    "target":"<canvas E-id or name>", "shape":"cat"|"circle"|"square"|"triangle"|"smiley"|"star"|"line", "reason":"..."}
  {"action":"launch",  "app":"paint"|"notepad"|"chrome"|"edge"|"copilot"|"run:<exe>", "reason":"..."}
  {"action":"wait",    "seconds":1.0,                              "reason":"..."}
  {"action":"dismiss",                                             "reason":"..."}
  {"action":"done",    "answer":"...",                             "reason":"..."}

Rules:
  - Target MUST be an exact E-id from the current DESKTOP or the exact \
visible name of an element in it.
  - For `draw`, name the canvas/container; Python knows the shape \
library and handles the tool-selection and strokes itself.
  - For `launch`, name the app by keyword; Python handles the details \
(taskbar search, Win+R, direct exec).
  - Key combos use '+', e.g. CTRL+S, WIN+R, ALT+TAB. Letters A-Z, \
digits 0-9, F1-F12, modifiers CTRL/SHIFT/ALT/WIN are supported.
  - If the goal looks achieved in the DESKTOP, emit `done`.
  - If a popup/dialog blocks you, emit `dismiss` (Python presses Esc).
  - ONE action per turn. Python re-captures and asks again.
"""


# ============================================================ ACP CLIENT
PROTOCOL_VERSION = 1
READ_CHUNK = 65536
POLL_SLEEP = 0.02
CLOSE_JOIN = 3.0
PIN_RETRIES = 2
PIN_BACKOFF = 1
WSL_CMD_TIMEOUT = 15
PIDFILE = "acp.pid"
ACP_ARGV = (ACP_KIRO_CLI, "acp")


class ACPError(RuntimeError):
    pass


def _wsl(*args: str, timeout: float = WSL_CMD_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(["wsl.exe", "-d", ACP_DISTRO, *args], capture_output=True, timeout=timeout)


def _ps_argv(pid: int) -> list[str]:
    r = _wsl("--exec", "/bin/bash", "-lc", f"cat /proc/{int(pid)}/cmdline 2>/dev/null | tr '\\0' '\\n'")
    if r.returncode != 0:
        return []
    return [s for s in r.stdout.decode("utf-8", "replace").split("\n") if s]


def _alive(pid: int) -> bool:
    r = _wsl("--exec", "/bin/bash", "-lc", f"kill -0 {int(pid)} 2>/dev/null && echo y || echo n")
    return r.stdout.strip() == b"y"


def _pgid(pid: int) -> int | None:
    r = _wsl("--exec", "/bin/bash", "-lc", f"ps -o pgid= -p {int(pid)} 2>/dev/null | tr -d ' \\t'")
    raw = r.stdout.decode("utf-8", "replace").strip()
    return int(raw) if raw.isdigit() else None


def _kill_group(pgid: int, sig: str = "TERM") -> None:
    if pgid <= 1:
        return
    _wsl("--exec", "/bin/bash", "-lc", f"kill -{sig} -- -{int(pgid)} 2>/dev/null || true")


def _read_pidfile() -> list[dict]:
    path = f"{ACP_WORKSPACE}/{PIDFILE}"
    r = _wsl("--exec", "/bin/bash", "-lc", f"cat {path} 2>/dev/null || true")
    raw = r.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [e for e in (data if isinstance(data, list) else [data]) if isinstance(e, dict)]


def _write_pidfile(entries: list[dict]) -> None:
    path = f"{ACP_WORKSPACE}/{PIDFILE}"
    blob = json.dumps(entries, separators=(",", ":")).replace("'", "'\\''")
    _wsl("--exec", "/bin/bash", "-lc", f"printf '%s' '{blob}' > {path}.tmp && mv {path}.tmp {path}")


def _delete_pidfile() -> None:
    _wsl("--exec", "/bin/bash", "-lc", f"rm -f {ACP_WORKSPACE}/{PIDFILE}")


def _find_all_acp_pids() -> list[int]:
    script = (
        "for p in $(ls /proc 2>/dev/null | grep -E '^[0-9]+$'); do "
        f"  cmdline=$(tr '\\0' '|' < /proc/$p/cmdline 2>/dev/null); "
        f"  if [ \"$cmdline\" = \"{ACP_KIRO_CLI}|acp|\" ]; then "
        "    stat=$(stat -c '%Y' /proc/$p 2>/dev/null || echo 0); "
        "    printf '%s %s\\n' \"$stat\" \"$p\"; "
        "  fi; "
        "done | sort -n"
    )
    r = _wsl("--exec", "/bin/bash", "-lc", script)
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        p = line.strip().split()
        if len(p) == 2 and p[1].isdigit():
            out.append(int(p[1]))
    return out


class ACPClient:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._reader_t: threading.Thread | None = None
        self._stderr_t: threading.Thread | None = None
        self._stderr_ring: collections.deque = collections.deque(maxlen=4096)
        self._next_id = 0
        self._lock = threading.Lock()
        self._pending: dict[int, queue.Queue] = {}
        self._chunks: list[str] = []
        self._done = threading.Event()
        self._prompt_id: int | None = None
        self._session_id: str | None = None
        self._initialized = False
        self._wsl_pid: int | None = None
        atexit.register(self.close)

    def _cleanup_stragglers(self) -> list[int]:
        entries = _read_pidfile()
        tracked_live: set[int] = set()
        remaining: list[dict] = []
        for e in entries:
            pid = e.get("wsl_pid")
            if isinstance(pid, int) and _alive(pid) and tuple(_ps_argv(pid)[:2]) == ACP_ARGV:
                tracked_live.add(pid)
                remaining.append(e)
        killed: list[int] = []
        for pid in _find_all_acp_pids():
            if pid in tracked_live:
                continue
            if tuple(_ps_argv(pid)[:2]) != ACP_ARGV:
                continue
            pg = _pgid(pid)
            if pg and pg > 1:
                _kill_group(pg, "TERM")
                for _ in range(15):
                    if not _alive(pid):
                        break
                    time.sleep(0.2)
                if _alive(pid):
                    _kill_group(pg, "KILL")
                    time.sleep(0.3)
            killed.append(pid)
        if remaining:
            _write_pidfile(remaining)
        else:
            _delete_pidfile()
        return killed

    def _pin_model(self) -> None:
        args = ("--cd", ACP_WORKSPACE, "--exec", ACP_KIRO_CLI,
                "settings", "chat.defaultModel", ACP_MODEL, "--workspace")
        last = None
        for attempt in range(1, PIN_RETRIES + 1):
            last = _wsl(*args)
            if last.returncode == 0:
                return
            time.sleep(PIN_BACKOFF)
        err = (last.stderr or b"").decode("utf-8", "replace")[:300] if last else ""
        raise ACPError(f"pin model failed rc={last.returncode if last else '?'}: {err}")

    def ensure_started(self) -> None:
        if self._initialized:
            return
        _wsl("--exec", "mkdir", "-p", ACP_WORKSPACE)
        self._cleanup_stragglers()
        pre = set(_find_all_acp_pids())
        self._pin_model()
        self._proc = subprocess.Popen(
            ["wsl.exe", "-d", ACP_DISTRO, "--cd", ACP_WORKSPACE, "--exec", ACP_KIRO_CLI, "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self._reader_t = threading.Thread(target=self._reader, daemon=True, name="acp-read")
        self._reader_t.start()
        self._stderr_t = threading.Thread(target=self._stderr, daemon=True, name="acp-err")
        self._stderr_t.start()
        # Discover new pid.
        for _ in range(20):
            fresh = [p for p in _find_all_acp_pids() if p not in pre]
            if fresh:
                self._wsl_pid = fresh[-1]
                break
            time.sleep(0.1)
        if self._wsl_pid:
            pg = _pgid(self._wsl_pid)
            entries = _read_pidfile()
            entries = [e for e in entries if e.get("wsl_pid") != self._wsl_pid]
            entries.append({"wsl_pid": self._wsl_pid, "pgid": pg, "t": time.time()})
            _write_pidfile(entries)

        resp = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True},
        })
        if resp.get("protocolVersion") != PROTOCOL_VERSION:
            raise ACPError("protocol mismatch")
        self._initialized = True

    def close(self) -> None:
        p = self._proc
        if p is None:
            return
        self._proc = None
        try:
            if p.stdin:
                try: p.stdin.close()
                except Exception: pass
            if p.poll() is None:
                try: p.terminate()
                except Exception: pass
            try: p.wait(timeout=CLOSE_JOIN)
            except Exception: pass
            for pipe in (p.stdout, p.stderr):
                if pipe:
                    try: pipe.close()
                    except Exception: pass
        finally:
            if self._reader_t: self._reader_t.join(timeout=CLOSE_JOIN)
            if self._stderr_t: self._stderr_t.join(timeout=CLOSE_JOIN)
            if self._wsl_pid is not None:
                for _ in range(10):
                    if not _alive(self._wsl_pid): break
                    time.sleep(0.2)
                if _alive(self._wsl_pid) and tuple(_ps_argv(self._wsl_pid)[:2]) == ACP_ARGV:
                    pg = _pgid(self._wsl_pid)
                    if pg and pg > 1:
                        _kill_group(pg, "TERM")
                        time.sleep(0.3)
                        if _alive(self._wsl_pid):
                            _kill_group(pg, "KILL")
            # Deregister from pidfile.
            entries = _read_pidfile()
            entries = [e for e in entries if e.get("wsl_pid") != self._wsl_pid]
            if entries: _write_pidfile(entries)
            else: _delete_pidfile()
            self._initialized = False
            self._wsl_pid = None

    def prompt(self, text: str, timeout: float = TIMEOUT_S) -> str:
        self.ensure_started()
        self._new_session()
        return self._send_prompt(text, timeout)

    def _new_session(self) -> None:
        resp = self._request("session/new", {"cwd": ACP_WORKSPACE, "mcpServers": []})
        sid = resp.get("sessionId")
        if not isinstance(sid, str):
            raise ACPError("no sessionId")
        self._session_id = sid

    def _send_prompt(self, text: str, timeout: float) -> str:
        with self._lock:
            self._chunks.clear()
            self._done.clear()
            rid = self._send("session/prompt", {
                "sessionId": self._session_id,
                "prompt": [{"type": "text", "text": text}],
            })
            self._prompt_id = rid
        deadline = time.monotonic() + timeout
        while not self._done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ACPError(f"prompt timeout after {timeout}s")
            if self._proc and self._proc.poll() is not None:
                raise ACPError(f"kiro-cli exited; stderr={bytes(self._stderr_ring).decode('utf-8','replace')[:200]!r}")
            self._done.wait(timeout=min(1.0, remaining))
        q = self._pending.pop(rid, None)
        if q and not q.empty():
            resp = q.get_nowait()
            if "error" in resp:
                raise ACPError(json.dumps(resp["error"]))
        return "".join(self._chunks)

    def _send(self, method: str, params: dict) -> int:
        self._next_id += 1
        rid = self._next_id
        self._pending[rid] = queue.Queue()
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return rid

    def _request(self, method: str, params: dict, timeout: float = TIMEOUT_S) -> dict:
        with self._lock:
            rid = self._send(method, params)
        q = self._pending[rid]
        deadline = time.monotonic() + timeout
        while True:
            if not q.empty():
                msg = q.get_nowait()
                break
            if time.monotonic() >= deadline:
                raise ACPError(f"request {method} timed out")
            if self._proc and self._proc.poll() is not None:
                raise ACPError("kiro-cli exited")
            time.sleep(POLL_SLEEP)
        self._pending.pop(rid, None)
        if "error" in msg:
            raise ACPError(json.dumps(msg["error"]))
        return msg.get("result") or {}

    def _write(self, msg: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ACPError("process not started")
        self._proc.stdin.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")
        self._proc.stdin.flush()

    def _reader(self) -> None:
        assert self._proc and self._proc.stdout
        buf = b""
        while self._proc and self._proc.poll() is None:
            chunk = self._proc.stdout.read1(READ_CHUNK)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._dispatch(msg)
        self._done.set()

    def _stderr(self) -> None:
        assert self._proc and self._proc.stderr
        while self._proc and self._proc.poll() is None:
            chunk = self._proc.stderr.read1(READ_CHUNK)
            if not chunk:
                break
            self._stderr_ring.extend(chunk)

    def _dispatch(self, msg: dict) -> None:
        method, mid = msg.get("method"), msg.get("id")
        if method == "session/update" and mid is None:
            up = (msg.get("params") or {}).get("update") or {}
            if up.get("sessionUpdate") == "agent_message_chunk":
                c = up.get("content") or {}
                if c.get("type") == "text":
                    self._chunks.append(c.get("text", ""))
            return
        if mid is not None and method is None:
            result = msg.get("result") or {}
            if mid == self._prompt_id and result.get("stopReason"):
                self._prompt_id = None
                self._done.set()
            q = self._pending.get(mid)
            if q is not None:
                q.put(msg)
            return
        if method == "session/request_permission" and mid is not None:
            opts = (msg.get("params") or {}).get("options") or []
            chosen = next(
                (o.get("optionId") for o in opts if o.get("kind") == "allow_always"),
                (opts[0].get("optionId") if opts else None),
            )
            self._write({"jsonrpc": "2.0", "id": mid,
                         "result": {"outcome": {"outcome": "selected", "optionId": chosen}}})
            return
        if mid is not None and method is not None:
            self._write({"jsonrpc": "2.0", "id": mid,
                         "error": {"code": -32601, "message": "not implemented"}})


_acp_client: ACPClient | None = None
_acp_lock = threading.Lock()


def _acp() -> ACPClient:
    global _acp_client
    with _acp_lock:
        if _acp_client is None:
            _acp_client = ACPClient()
        return _acp_client


# ============================================================ OPENAI
def _openai_chat(prompt: str) -> str:
    url = OPENAI_BASE_URL.rstrip("/") + "/chat/completions"
    payload = {
        "model": OPENAI_MODEL,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        "temperature": TEMPERATURE,
        "max_tokens": MAX_TOKENS,
        "seed": SEED,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {OPENAI_API_KEY}"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    raw = json.loads(body)
    return str(raw["choices"][0]["message"]["content"])


# ============================================================ JSON EXTRACT
def _extract_json_object(text: str) -> dict:
    # Strip <think> blocks.
    s = text
    lower = s.lower()
    while "<think>" in lower:
        i = lower.index("<think>")
        j = lower.find("</think>", i)
        if j < 0:
            s = s[:i]
            break
        s = s[:i] + s[j + len("</think>"):]
        lower = s.lower()
    # Bracket-balanced first {...}.
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                obj = json.loads(s[start:i + 1])
                if isinstance(obj, dict):
                    return obj
                raise ValueError("top-level JSON was not an object")
    raise ValueError(f"no JSON object in model reply: {text[:300]!r}")


# ============================================================ PUBLIC API
def ask(goal: str, desktop: str, history: list[str]) -> dict[str, Any]:
    """Ask the LLM for the next intent. Returns the parsed intent dict."""
    # Inject institutional memory relevant to this desktop + goal.
    lessons_block = ""
    try:
        import memory as _memory
        lessons = _memory.relevant_lessons(desktop, goal, top_n=6)
        if lessons:
            lessons_block = "LESSONS (apply when relevant):\n" + "\n".join(
                f"- {l}" for l in lessons
            ) + "\n\n"
    except Exception:
        pass
    user = f"GOAL: {goal}\n\n{lessons_block}DESKTOP:\n{desktop}\n\nHISTORY (most recent last):\n"
    if history:
        user += "\n".join(history[-6:])
    else:
        user += "(none)"
    user += "\n\nEmit ONE intent JSON now."
    if BACKEND == "acp":
        prompt = SYSTEM + "\n\n---\n\n" + user
        reply = _acp().prompt(prompt, timeout=TIMEOUT_S)
    elif BACKEND == "openai":
        reply = _openai_chat(user)
    else:
        raise RuntimeError(f"unknown BACKEND: {BACKEND!r}")
    return _extract_json_object(reply)


def shutdown() -> None:
    """Close the ACP child cleanly (called at end of run)."""
    if _acp_client is not None:
        _acp_client.close()
