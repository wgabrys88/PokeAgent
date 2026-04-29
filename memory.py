"""memory.py — persistent institutional memory.

The agent has no cross-run memory by default. Every run starts cold and
re-learns the same quirks (Chromium eats clicks on autofill popups,
LinkedIn uses a specific element for the Post button, etc.).

This module gives it one: an append-only `memory.jsonl` at the project
root where each line is a single "lesson" — a short natural-language
rule with matching keywords. Before every LLM call, relevant lessons
are injected into the prompt. After every run, a post-run analyzer
extracts new lessons from the run's log.

Schema (one JSON object per line in memory.jsonl):

    {
        "id": "acp-20260429-01",        # unique, short
        "when": "1745880000",            # unix timestamp of creation
        "keywords": ["chromium", "autofill", "opera", "password"],
        "lesson": "When Opera/Chromium shows an 'Autofill pop-up' ...",
        "source_run": "logs/run_1777419546.jsonl"
    }

Everything stays human-readable and hand-editable. No embeddings, no
database, no pip. This is institutional memory at its simplest.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any

MEMORY_PATH = "memory.jsonl"


def _load() -> list[dict[str, Any]]:
    if not os.path.exists(MEMORY_PATH):
        return []
    out: list[dict[str, Any]] = []
    with open(MEMORY_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and isinstance(obj.get("lesson"), str):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
    return out


def _keywords_from_text(text: str, *, limit: int = 40) -> set[str]:
    """Return the set of lowercase alphanumeric tokens >=3 chars in text."""
    return {t.lower() for t in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text or "")}


def relevant_lessons(desktop_render: str, goal: str, *, top_n: int = 6) -> list[str]:
    """Return up to top_n lesson strings most relevant to the current
    context. Relevance = number of the lesson's keywords that appear in
    the current desktop render or goal. Ties broken by recency.
    """
    entries = _load()
    if not entries:
        return []
    ctx_tokens = _keywords_from_text(desktop_render) | _keywords_from_text(goal)
    scored: list[tuple[int, float, str]] = []
    for e in entries:
        kws = [str(k).lower() for k in (e.get("keywords") or []) if isinstance(k, str)]
        if not kws:
            # No keywords — fall back to whole-lesson matching.
            lesson_tokens = _keywords_from_text(e.get("lesson", ""))
            hits = len(lesson_tokens & ctx_tokens)
        else:
            hits = sum(1 for k in kws if k in ctx_tokens)
        if hits <= 0:
            continue
        when = float(e.get("when") or 0.0)
        scored.append((hits, when, str(e.get("lesson", ""))))
    # Highest hits first, then most-recent first.
    scored.sort(key=lambda t: (-t[0], -t[1]))
    return [s[2] for s in scored[:top_n]]


def add_lesson(lesson: str, keywords: list[str], source_run: str = "") -> str:
    """Append one lesson to memory.jsonl. Returns the assigned id."""
    lesson = (lesson or "").strip()
    if not lesson:
        return ""
    entries = _load()
    lid = f"L{len(entries)+1:04d}"
    obj = {
        "id": lid,
        "when": int(time.time()),
        "keywords": [k.lower().strip() for k in keywords if isinstance(k, str) and k.strip()],
        "lesson": lesson,
        "source_run": source_run,
    }
    with open(MEMORY_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    return lid


# --------------------------------------------------------------------
# Post-run analyzer.
# --------------------------------------------------------------------

def _read_log(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    out: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
    return out


def _detect_repeat_failures(log: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find turns where the same action+target was emitted three or more
    times without the diff showing meaningful progress (same element-name
    set modulo clock ticks).
    """
    intents_by_turn: dict[int, dict] = {}
    diffs_by_turn: dict[int, str] = {}
    for e in log:
        if e.get("event") == "intent":
            intents_by_turn[int(e.get("turn") or 0)] = e.get("intent") or {}
        elif e.get("event") == "diff":
            diffs_by_turn[int(e.get("turn") or 0)] = str(e.get("summary") or "")
    findings: list[dict] = []
    # Run of identical {action, target} triples.
    seq: list[tuple[int, tuple]] = []
    for turn in sorted(intents_by_turn):
        it = intents_by_turn[turn]
        key = (str(it.get("action") or ""), str(it.get("target") or it.get("combo") or ""))
        seq.append((turn, key))
    i = 0
    while i < len(seq):
        j = i + 1
        while j < len(seq) and seq[j][1] == seq[i][1]:
            j += 1
        run_len = j - i
        if run_len >= 3:
            # Gather the diffs during this run.
            diffs = [diffs_by_turn.get(t, "") for (t, _k) in seq[i:j]]
            # Strip clock-tick chatter from diffs so "no progress" is
            # clearer.
            stripped = [re.sub(r"'Clock \d+:\d+:\d+[^']+'", "", d) for d in diffs]
            if all(("appeared(" not in s) or ("no visible element-name changes" in s) or
                   (len(re.findall(r"appeared\((\d+)\)", s) or ["0"]) and
                    all(int(x) <= 2 for x in re.findall(r"appeared\((\d+)\)", s)))
                   for s in stripped):
                findings.append({
                    "kind": "repeated_no_progress",
                    "action": seq[i][1][0],
                    "target": seq[i][1][1],
                    "turns": [t for (t, _k) in seq[i:j]],
                    "diffs": diffs,
                })
        i = j
    return findings


def _detect_guard_blocks(log: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find turns where Python's safety guards blocked an action (credential
    guard, password guard, done rejected). These are always worth a lesson
    so future runs know what the guard does.
    """
    findings: list[dict] = []
    for e in log:
        if e.get("event") != "acted":
            continue
        res = e.get("result") or {}
        if res.get("ok"):
            continue
        err = str(res.get("error") or "")
        if ("refusing to type invented credentials" in err
                or "password field" in err
                or "done rejected" in err):
            findings.append({
                "kind": "guard_block",
                "error": err,
                "turn": int(e.get("turn") or 0),
            })
    return findings


def analyze_run(log_path: str, ask_fn) -> list[str]:
    """Post-run analysis. Returns the list of lesson IDs added.

    ask_fn is a callable with signature (goal:str, desktop:str,
    history:list[str]) -> dict[str,Any] — same shape as llm.ask. We
    (ab)use it to ask the LLM for a one-line lesson about each detected
    pattern.
    """
    log = _read_log(log_path)
    if not log:
        return []
    findings: list[dict] = []
    findings.extend(_detect_repeat_failures(log))
    findings.extend(_detect_guard_blocks(log))
    if not findings:
        return []

    # Gather a short context string from the log for each finding.
    goal = ""
    for e in log:
        if e.get("event") == "start":
            goal = str(e.get("goal") or "")
            break

    added: list[str] = []
    for f in findings[:8]:  # cap per-run lesson ingestion
        prompt = (
            f"RUN GOAL: {goal}\n\n"
            f"DETECTED PATTERN: {json.dumps(f, ensure_ascii=False)[:1200]}\n\n"
            "Write ONE lesson (1-3 sentences, plain text) that a future run "
            "of PokeAgent should know to avoid repeating this pattern. Also "
            "propose 3-8 lowercase keywords that identify when this lesson "
            "applies (app names, UI widget names, roles, class prefixes).\n\n"
            "Reply as a JSON object:\n"
            '  {"lesson":"...", "keywords":["kw1","kw2",...]}\n'
        )
        try:
            obj = ask_fn(goal="derive lesson", desktop=prompt, history=[])
            if isinstance(obj, dict):
                lesson = str(obj.get("lesson") or "").strip()
                kws = obj.get("keywords") or []
                if lesson:
                    lid = add_lesson(lesson, kws if isinstance(kws, list) else [],
                                     source_run=log_path)
                    if lid:
                        added.append(lid)
        except Exception:
            continue
    return added
