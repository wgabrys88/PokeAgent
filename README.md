# PokeAgent

A Windows 11 computer-use agent in four Python files. No pip, no
per-app SDK, no screenshots. Reads the OS's own UI Automation tree,
hands the LLM a hierarchical text of it, receives a single atomic
intent like `{"action":"click","target":"Message Copilot"}`, executes
it via `SendInput`, re-captures.

## Bootstrap for anyone picking this up cold

Read this paragraph carefully. If you are a human or another AI
taking over this project, what matters is not the feature list but
**the division of labor**:

- **Windows UI Automation** exposes, free of charge, a tree of every
  visible element in every window. Names, roles, rectangles. Pure
  ctypes via `IUIAutomation` COM. This is the perception channel.
- **The LLM is kept deliberately stupid.** It sees a text hierarchy
  of what's visible and emits one intent per turn, naming an element
  and picking a verb. It does not emit coordinates, polylines,
  drag paths, or geometric math. Ever.
- **Python owns every "how."** When the LLM says `draw a cat in the
  canvas`, Python has a shape library that maps `cat` to normalized
  polylines and translates them into screen pixels inside the
  canvas's UIA rect. When the LLM says `launch paint`, Python runs
  the command. When the LLM says `click Start`, Python brings the
  window to foreground, finds real coordinates, sends the click.
- **Every turn is independent.** Capture → ask → act → re-capture.
  No state is carried between turns except the short intent history
  fed back into the prompt.

This design was reached by iteration, not up-front planning. Earlier
versions let the LLM emit pixel coordinates, normalized polylines,
multi-step plans, and self-declared completion. Each of those
produced a failure mode. The current surface is the smallest one
that worked end-to-end on real Windows 11.

## The four files

```
winapi.py         Pure ctypes for User32 / kernel32 / ole32 /
                  oleaut32 and the UIAutomation COM vtable. The
                  crown jewel. Never filtered.
perception.py     One function: capture(). Returns the full raw
                  snapshot AND a hierarchical text render of every
                  visible interactable element grouped under its
                  parent window, plus an index that resolves E-ids
                  and names to real UIA/HWND nodes.
llm.py            One function: ask(goal, desktop_text, history).
                  Two backends selectable by module constant:
                  "acp" (kiro-cli ACP over JSON-RPC stdio in WSL2,
                  claude-opus-4.7) or "openai" (LM Studio /
                  OpenAI-compatible HTTP). Argv-scoped zombie guard
                  for ACP — cannot kill `kiro-cli chat` sessions.
poke.py           The single loop and every policy Python owns:
                  capture -> render -> ask -> validate -> execute
                  -> re-capture. Contains the shape library, the
                  tool-selection precondition, the launch policy,
                  SendInput / clipboard / key combos / polyline
                  drag (used internally by `draw`). CLI entry point.
```

~1800 lines of Python 3.10+ stdlib + ctypes. Zero pip.

## The LLM's vocabulary (entire surface)

```
{"action":"click",   "target":"<E-id or name>"}
{"action":"type",    "target":"<E-id or name>", "text":"...", "submit":false}
{"action":"key",     "combo":"CTRL+S"}
{"action":"draw",    "target":"<canvas E-id or name>", "shape":"cat|circle|square|triangle|smiley|star|line"}
{"action":"launch",  "app":"paint|notepad|chrome|edge|copilot|calculator|explorer|terminal|run:<exe>"}
{"action":"wait",    "seconds":1.0}
{"action":"dismiss"}
{"action":"done",    "answer":"..."}
```

No coordinates anywhere. No paths. No polylines. No per-step plans.
The LLM's job is narrow on purpose.

Key combos support A-Z, 0-9, F1-F12, arrows, ENTER, TAB, ESC, HOME,
END, PAGEUP, PAGEDOWN, BACKSPACE, DELETE, SPACE, common symbols, and
modifiers CTRL / SHIFT / ALT / WIN (aliases SUPER / META / WINDOWS).

## What Python knows that the LLM doesn't

- **Shapes** — a cat is a circle + two triangles + two eyes + a nose +
  a mouth + whiskers, expressed as normalized polylines inside a
  canvas rect. New shapes are added by writing a function that
  returns `list[list[(nx, ny)]]`.
- **Drawing preconditions** — before executing `draw`, Python
  best-effort clicks a Brush or Pencil button if one is visible in
  the current desktop render.
- **App launch** — Python runs the actual executable via
  `cmd.exe /c start`. No Win+R brittleness.
- **Coordinate math** — every UIA rect, every window rect, every
  click-point, every drag polyline. The LLM sees names; Python does
  geometry.

## The five principles

1. **Perception is maximal.** Every turn captures the entire desktop
   via pure ctypes + UIA COM. No filtering at capture time.
2. **Filter is a lens, not scissors.** The render shows only visible
   + interactable elements; raw data stays intact for `resolve()`.
3. **The LLM is kept simple.** One intent per turn. Names, not math.
4. **Python owns every "how".** Coordinates, shapes, launch, tool
   selection. The LLM names the "what."
5. **Scan → act → scan.** Every action is bracketed by a fresh full
   capture. No deltas. No cross-frame state assumptions.

## Run

```bash
cd /path/to/pokeagent
py.exe poke.py "your goal"
py.exe poke.py --max-turns 40 "your harder goal"
```

Configuration lives as module-level constants at the top of `llm.py`.
No environment variables in the core path.

## Proven live

Single autonomous run, real Windows 11 desktop, ACP backend with
`claude-opus-4.7` in WSL2, measured via `logs/run_*.jsonl`:

- Clicked the Windows Start button (4 turns, 38 s).
- Opened YouTube Shakira — Loca, opened Paint, drew a cat on the
  canvas, opened Copilot and held a short conversation about 2030,
  emitted `done` when all three were visible on the desktop
  (15 turns, 98 s, previous architecture where the LLM still emitted
  normalized polylines — now Python owns the shapes).

## Not yet proven

- Runs longer than 5 minutes.
- UAC, login flows, admin elevation.
- Multi-monitor setups.
- Anything not recorded in `logs/run_*.jsonl`.

## Verification philosophy

No unit tests. No mocks. The system is verified by running it on a
real Windows 11 desktop. The JSONL log is the authoritative record.
A failure is a real signal to fix something, not a test regression.

## Straggler safety

`kiro-cli acp` children that survive a crash are killed on the next
start via argv-scoped process-group termination. `kiro-cli chat`
sessions have different argv and are never touched. There is no
process kept alive across runs; the supervisor is Python itself.

## Conclusion

The smallest possible computer-use agent that could possibly work.
It does not negotiate protocols with apps; it reads what the OS
already tells it and sends the keyboard, mouse and drag events the
OS already accepts. The only novelty is the refusal to complicate.
