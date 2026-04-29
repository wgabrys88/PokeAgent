# PokeAgent

A Windows 11 computer-use agent. Reads the OS's own UI Automation
tree via pure ctypes, projects it into a hierarchical text, asks an
LLM for one atomic intent per turn, executes it through SendInput,
re-captures, appends the diff to history, and remembers what it
learned across runs. No pip dependencies, no per-app SDK, no
screenshots.

This README describes the code as it is right now on disk. Every
claim below is a fact from reading the source, not history.

## Files

```
winapi.py       513 lines  Win32 + UIA COM via pure ctypes.
perception.py   326 lines  capture(): full desktop snapshot and
                           hierarchical text render with an E-id
                           index back to raw nodes.
llm.py          549 lines  ask(goal, desktop, history). Two
                           backends: "acp" (kiro-cli acp JSON-RPC
                           in WSL2) or "openai" (HTTP).
poke.py         716 lines  The run loop plus SendInput / clipboard
                           / drag / shape library / launch policy /
                           act() action handlers / safety guards.
memory.py       246 lines  Persistent lessons: add_lesson,
                           relevant_lessons, analyze_run.
memory.jsonl              Append-only store of lessons (currently 2).
README.md                  This file.
```

## Division of labor, in plain terms

- **Windows UI Automation** gives PokeAgent a tree of every visible
  element in every visible root window, with rects, roles, names,
  class names, ARIA properties. That tree is captured fresh every
  turn through pure ctypes COM calls in `winapi.py`.
- **The LLM** receives a hierarchical text render of that tree plus
  the goal, the last 6 history lines, and any relevant lessons from
  `memory.jsonl`. It emits one JSON object: `{action, target, …}`.
  It never emits coordinates, polylines, or geometric math.
- **Python** resolves the named target against the same snapshot the
  LLM just saw, brings the owning window to foreground, and performs
  the action via SendInput. Python also owns the shape library, the
  app launch policy, the type-field-clearing behaviour, the
  credential safety guards, and the post-run lesson extraction.

## Run loop cadence

Each turn, in order, in `poke.run`:

1. `_capture_until_stable(phase="pre_ask")` — a fresh full-desktop
   capture, repeated until two consecutive captures agree on the
   element count (or 6 tries).
2. `llm.ask(goal, render, history)` — one LLM call with that fresh
   render.
3. `act(intent, pre.index)` — execute against the same snapshot the
   LLM saw.
4. `_capture_until_stable(phase="post_act")` — fresh capture after
   the action.
5. `_summarize_diff(pre.index, post.index)` — what element names
   appeared or disappeared; appended to history so the next turn's
   LLM call sees the consequence.

No snapshot is reused across turns. Every turn starts with a new
pre-ask capture.

## The LLM's vocabulary

```
{"action":"click",   "target":"<E-id or visible name>"}
{"action":"type",    "target":"<E-id or visible name>", "text":"...", "submit":false}
{"action":"key",     "combo":"CTRL+S"}
{"action":"draw",    "target":"<canvas E-id or name>", "shape":"cat|circle|square|triangle|smiley|star|line"}
{"action":"launch",  "app":"paint|notepad|chrome|edge|copilot|calculator|calc|explorer|cmd|terminal|run:<exe>"}
{"action":"wait",    "seconds":1.0}
{"action":"dismiss"}
{"action":"done",    "answer":"..."}
```

Key combos recognized by `poke.py::VK`: A–Z, 0–9, F1–F12, ENTER,
RETURN, TAB, ESC/ESCAPE, BACK/BACKSPACE, DELETE/DEL, HOME, END,
PAGEUP, PAGEDOWN, LEFT, UP, RIGHT, DOWN, SPACE, the common OEM
symbols (= − , . ; / ` [ \ ] '), and modifiers CTRL/CONTROL,
SHIFT, ALT/MENU, WIN/LWIN/RWIN/SUPER/META/WINDOWS.

## Python-owned behaviours (facts about act())

- `click`: resolves target → brings window to foreground → clicks
  center of node rect (or the UIA `clickable_point` if present).
- `type`: resolves target, brings window to foreground, clicks the
  field, and if the field's role is `edit` / `combo box` / `document`
  sends `CTRL+A` then `DELETE` to clear before pasting. Refuses to
  type into a field whose `is_password` is true or whose name /
  automation_id / aria contains "password". Refuses to type text
  into a field named `email` / `phone` / `username` / `login` /
  `account` when that text does not appear in the current goal.
- `key`: parses combo via `+`, sends it via SendInput.
- `draw`: resolves a canvas target, calls `_ensure_drawing_tool`
  (best-effort click on a visible "Brush" / "Pencil" / "Brushes"
  button), looks up the shape in `_SHAPES`, maps each stroke's
  normalized 0..1 points into the canvas rect (with a 5% or 8-px
  padding), and sends each stroke via `send_drag`.
- `launch`: maps the app alias to a command, spawns it via
  `cmd.exe /c start`. Aliases: paint→mspaint.exe,
  notepad→notepad.exe, chrome→chrome.exe, edge/msedge→msedge.exe,
  copilot→ms-copilot:, calculator/calc→calc.exe,
  explorer→explorer.exe, cmd→cmd.exe, terminal→wt.exe. `run:<x>`
  passes the literal through.
- `wait`: sleeps 0.1 to 10.0 seconds.
- `dismiss`: sends `ESC`.
- `done`: rejects the action if the answer contains `i cannot`,
  `i can not`, `i can't`, `please provide`, `i don't have`,
  `i do not have`, `need credentials`, `require credentials`,
  `sign in manually`, or `not possible`.

## Shape library (facts from `_SHAPES`)

`cat` (head circle + 2 ears + 2 eyes + nose + mouth + 3 whiskers
each side), `circle`, `square`, `triangle`, `star`, `smiley`,
`line`. Every shape is a list of strokes of normalized 0..1 (x, y)
pairs inside the target's rect. Python converts them to pixels at
draw time.

## Perception (facts from `perception.capture`)

- Enumerates top-level windows via `EnumWindows`.
- For each window, reads `visible`, `iconic`, title, class name,
  window rect, and whether `GetAncestor(hwnd, GA_ROOT) == hwnd`
  (the "is_root" test — excludes child windows and frame-host
  children).
- Drops windows whose class is in `CLASS_DROP`
  (`ForegroundStaging`, `ThumbnailDeviceHelperWnd`,
  `Windows.UI.Input.InputSite.WindowClass`).
- For each surviving root window, walks its full UIA subtree via
  `winapi.uia_hwnd_subtree`, which returns all ~40 cached UIA
  properties per element.
- Renders every on-screen UIA node with a valid rect, nested via
  rect-containment. Annotates each line with a short class-name
  token and the aria role when different from the localized
  control type. Empty-named interactables still render, marked by
  their role only.
- **Visibility vs. occlusion.** UIA reports a window's full element
  tree regardless of Z-order. A Chrome window hidden behind an
  Opera window is still fully readable — every button, field and
  text node comes through perception with real screen
  coordinates. PokeAgent does not need the target window to be
  on top to observe it. It only needs to call `bring_foreground`
  before `SendInput` acts, because mouse/keyboard events always
  go to whatever window owns the foreground. This separation
  (perception is Z-order-blind, action needs Z-order focus) is
  why the agent can answer questions about windows the user
  cannot see with their own eyes.

## Memory (facts from `memory.py`)

- File format: `memory.jsonl`, one JSON object per line, schema
  `{id, when, keywords, lesson, source_run}`.
- `relevant_lessons(desktop_render, goal, top_n=6)`: counts how
  many of each lesson's keywords appear in the desktop render or
  goal (as lowercase alphanumeric tokens ≥3 chars); returns the
  top-N by hit count, ties broken by recency.
- `llm.ask` calls `relevant_lessons` and prepends a
  `LESSONS (apply when relevant):` block to the user message
  before every LLM call. If `memory.jsonl` is empty or nothing
  matches, the block is omitted.
- `analyze_run(log_path, ask_fn)`: runs two detectors over a
  finished run's JSONL log and turns each finding into one lesson
  via an LLM call:
  - `_detect_repeat_failures`: a run of ≥3 turns with the same
    `(action, target)` pair where the per-turn diffs show no
    meaningful `appeared(...)` progress (ignoring clock-tick
    chatter).
  - `_detect_guard_blocks`: turns where `act()` returned `ok:false`
    with one of the guard error messages (`refusing to type
    invented credentials`, `password field`, `done rejected`).
- `poke.run` calls `analyze_run` in its `finally:` block after every
  run so memory grows without manual intervention.
- Lessons in `memory.jsonl` today: **2** (`L0001`, `L0002`). Their
  contents live in that file; they describe the `done` guard
  behaviour and the Chromium-autofill-click-swallowing quirk.

## Safety guards (facts)

- Password field type-refusal: triggered by UIA `is_password`,
  name containing "password", automation_id containing "password",
  or `aria_properties` containing `ispassword=true`.
- Invented-credential type-refusal: fields whose name or
  automation_id contains `email`, `phone`, `username`, `user name`,
  `login`, or `account` require the typed text to appear
  (case-insensitive) in the current run's goal.
- Self-defeating `done` rejection: listed literal substrings in the
  answer text force act() to return `ok:false` and the loop
  continues.
- ACP zombie guard: `llm._find_all_acp_pids` + `_cleanup_stragglers`
  only kill PIDs whose `/proc/<pid>/cmdline` is exactly
  `/usr/bin/kiro-cli\x00acp\x00`. The running `kiro-cli chat`
  session has different argv and is never killed.

## Configuration (facts)

All configuration is module-level constants at the top of `llm.py`:

```
BACKEND          "acp"  (or "openai")
ACP_MODEL        "claude-opus-4.7"
ACP_DISTRO       "Ubuntu-24.04"
ACP_KIRO_CLI     "/usr/bin/kiro-cli"
ACP_WORKSPACE    "/tmp/poke-acp"
OPENAI_BASE_URL  "http://127.0.0.1:1234/v1"
OPENAI_API_KEY   "lm-studio"
OPENAI_MODEL     "qwen/qwen3.5-9b"
TIMEOUT_S        300.0
TEMPERATURE      0.0
MAX_TOKENS       1200
SEED             1
```

No environment variables in the core path.

## Run

```
cd <project_dir>
py.exe poke.py "your goal"
py.exe poke.py --max-turns 40 "a harder goal"
```

Requires Windows 11 with WSL2 and `kiro-cli` installed inside the
configured WSL distro when `BACKEND == "acp"`. Requires an
OpenAI-compatible server at `OPENAI_BASE_URL` when
`BACKEND == "openai"`.

Every run writes a JSONL log to `logs/run_<timestamp>.jsonl`: one
JSON object per line, events are `start`, `perceive_pre_ask`,
`perceive_post_act`, `intent`, `acted`, `diff`, `lessons_added`,
`lessons_failed`, `ask_failed`, `act_failed`, `end`.

## Verification

There are no unit tests in this codebase. The system is verified
by running it against a real Windows 11 desktop and reading the
JSONL log. A failure is a real-world signal to fix the code or
add a lesson, not a test regression.

## Honesty on limits

- The system is institutionally smarter now, but not infinitely
  so. The analyzer's two detectors only cover two failure
  patterns. More detectors will need to be added as new classes of
  failure surface — click-eaten, wrong-element-clicked,
  page-not-loaded, etc. Each one you or I notice gets codified as
  a detector and a lesson template. Memory is an architectural
  choice; its quality grows with use.
- The `draw` action's `h` computation in `act()` contains a
  harmless redundant assignment (`h = float(top - top); h = float(b - top)`);
  the final value is correct but the intermediate line is a
  leftover.
- The `_capture_until_stable` stability test is count-based, not
  name-set-based, despite its docstring claiming the latter.
- ACP `ensure_started` discovers the new WSL-side PID by polling
  `/proc` up to 20 × 100 ms; under slow WSL boot the pid may not
  be recorded, in which case `_cleanup_stragglers` on the next
  run will still find and kill it by argv match.
- No tests means no automated regression detection. Changes to
  `act()`, the shape library, or the prompt can silently break
  previously-working behaviours until a live run surfaces the
  break.
