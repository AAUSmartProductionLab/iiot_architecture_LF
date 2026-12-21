"""Record an operator's clicks, inputs and look-ups during an ablation trial.

Table I of the paper counts, per trial:

  clicks    mouse button presses; a double-click and a drag (e.g. wiring two
            Node-RED nodes) each count once
  inputs    fields typed or pasted into, and terminal commands
  look-ups  switches to another window to look up or enter information

`study.py trial` starts the recorder when it prints the task card and counts the
actions between pressing Enter and valid data. Nothing has to be counted from
the screen recording any more; the recording stays useful as a backup.

The recorder uses Windows low-level mouse and keyboard hooks and polls the
foreground window, with the standard library only (ctypes). It stores which
*kind* of key was pressed (letter or digit, Enter, Tab, paste, ...), never which
character, so passwords and typed text are not recorded. Window titles are
stored, because look-ups are classified by them.

  python tests/ablation/actions.py selftest            # 20 s check of the recorder
  python tests/ablation/actions.py record out.jsonl    # record until Enter
  python tests/ablation/actions.py count <trial dir>   # recount a trial (counts.json, timeline.md)

The counting rules and the window classification are in `count()` and
`DEFAULTS`; config.json can override the patterns under "action_log". Because
the raw events are kept (actions.jsonl), the counts can be recomputed with
changed rules at any time: `study.py report` always recounts.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

# --- window classification --------------------------------------------------

DEFAULTS = {
    # Windows where the task is done. Moving between them is not a look-up.
    # Matched (regex, case-insensitive) against the window title; a browser's
    # title is the active tab's title.
    "work_windows": {
        "Dashboard": r"IIoT Control Board",
        "Node-RED": r"Node-RED",
    },
    # Labels for look-up targets, first match wins (title or program name).
    "sources": {
        "Device sheet": r"device_sheet",
        "Task cards": r"task_cards|tasks\.md",
        "PLC program": r"CODESYS|TIA Portal|STEP ?7|Automation Studio",
        "Datasheet (PDF)": r"\.pdf\b|Acrobat|PDF",
        "pgAdmin / SQL": r"pgAdmin|DBeaver",
        "MQTT client": r"MQTT Explorer|MQTTX|mosquitto",
        "Documentation": r"README|docs?\b|GitHub",
    },
    # A window must stay in front this long to count as a visit (alt-tab
    # passes through windows without visiting them).
    "min_dwell_s": 0.5,
    # Two presses of the same button within this time and distance = double-click.
    "double_click_s": 0.5,
    "double_click_px": 6,
    # Moving the mouse this far with the button down = drag (still one click).
    "drag_px": 10,
}

TERMINAL_EXES = {"windowsterminal.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe",
                 "openconsole.exe", "mintty.exe", "wsl.exe", "putty.exe"}
TERMINAL_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty", "PuTTY"}
# Shell surfaces that take the foreground while switching windows.
SHELL_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "MultitaskingViewFrame", "TaskSwitcherWnd",
                 "XamlExplorerHostIslandWindow", "ForegroundStaging", "TaskListThumbnailWnd",
                 "Windows.UI.Core.CoreWindow", "NotifyIconOverflowWindow", "Progman", "WorkerW",
                 "#32768", "tooltips_class32"}


def settings(overrides: dict | None = None) -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(s.get(key), dict):
            s[key].update(value)
        else:
            s[key] = value
    return s


def is_terminal(win: dict) -> bool:
    return (win.get("exe") or "").lower() in TERMINAL_EXES or win.get("cls") in TERMINAL_CLASSES


def is_shell(win: dict) -> bool:
    return win.get("cls") in SHELL_CLASSES or not (win.get("title") or "").strip()


def classify(win: dict, cfg: dict, harness: int | None) -> tuple[str, str]:
    """(kind, label): kind is work, harness, lookup or shell."""
    title, exe = win.get("title") or "", win.get("exe") or ""
    if harness is not None and win.get("hwnd") == harness:
        return "harness", "Harness terminal"
    if is_shell(win):
        return "shell", "Windows shell"
    for name, pattern in cfg["work_windows"].items():
        if re.search(pattern, title, re.I):
            return "work", name
    if is_terminal(win):
        return "lookup", "Terminal"
    for name, pattern in cfg["sources"].items():
        if re.search(pattern, title, re.I) or re.search(pattern, exe, re.I):
            return "lookup", name
    return "lookup", f"Other ({exe or title[:40]})"


# --- counting ---------------------------------------------------------------

def load_events(path) -> list[dict]:
    events = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass  # a line cut off when the recorder was killed
    events.sort(key=lambda e: e["t"])
    return events


def visits(events: list[dict], t0: float, t1: float, cfg: dict, harness: int | None) -> list[dict]:
    """Foreground windows between t0 and t1, without shell surfaces and brief passes."""
    raw, current = [], None
    for e in events:
        if e["e"] != "focus":
            continue
        if e["t"] <= t0 + 0.01:
            current = e
            continue
        if e["t"] >= t1:
            break
        raw.append(e)
    if current is not None:
        raw.insert(0, dict(current, t=t0))
    segs = []
    for i, e in enumerate(raw):
        end = raw[i + 1]["t"] if i + 1 < len(raw) else t1
        kind, label = classify(e, cfg, harness)
        segs.append({"start": e["t"], "end": end, "hwnd": e.get("hwnd"), "title": e.get("title"),
                     "exe": e.get("exe"), "kind": kind, "label": label})
    # Drop shell surfaces and windows only passed through; then merge neighbours
    # that are the same place (same window and label).
    first = segs[0] if segs else None
    kept = [s for s in segs if s["kind"] != "shell" and
            (s is first or s["end"] - s["start"] >= cfg["min_dwell_s"])]
    merged: list[dict] = []
    for s in kept:
        if merged and (merged[-1]["hwnd"], merged[-1]["label"]) == (s["hwnd"], s["label"]):
            merged[-1]["end"] = s["end"]
        else:
            if merged:
                merged[-1]["end"] = s["start"]
            merged.append(dict(s))
    if merged:
        merged[-1]["end"] = t1
    return merged


def count(events: list[dict], t0: float, t1: float, overrides: dict | None = None) -> dict:
    """Clicks, inputs and look-ups between t0 and t1 (epoch seconds)."""
    cfg = settings(overrides)
    windows: dict[int, dict] = {}
    for e in events:
        if e["e"] in ("focus", "window") and e.get("hwnd") is not None:
            windows[e["hwnd"]] = {k: e.get(k) for k in ("hwnd", "title", "cls", "exe")}
    fg_at_start = None
    for e in events:
        if e["e"] == "focus" and e["t"] <= t0 + 0.01:  # started_at is rounded to milliseconds
            fg_at_start = e
    # The trial starts with Enter in the harness terminal, so that window is the harness.
    harness = fg_at_start.get("hwnd") if fg_at_start else None

    vis = visits(events, t0, t1, cfg, harness)
    span = [e for e in events if t0 <= e["t"] <= t1]

    def visit_at(t):
        for v in vis:
            if v["start"] <= t < v["end"]:
                return v
        return vis[-1] if vis and t >= vis[-1]["start"] else None

    # Look-ups: each arrival in a non-work window. Visits to the harness terminal
    # to type a milestone or note (m/n/s + Enter) are harness commands instead.
    lookups, harness_cmds, timeline = [], 0, []
    for i, v in enumerate(vis):
        v["keys"] = [e for e in span if e["e"] == "key" and v["start"] <= e["t"] < v["end"]]
        if i == 0:
            continue
        if v["kind"] == "harness" and any(k["k"] == "enter" for k in v["keys"]):
            harness_cmds += 1
            v["counted"] = "harness command"
        elif v["kind"] in ("lookup", "harness"):
            lookups.append(v)
            v["counted"] = "look-up"

    # Clicks, attributed to the window under the cursor (the harness's own are left out).
    clicks, doubles, drags, right, scrolls, injected = 0, 0, 0, 0, 0, 0
    by_place: Counter = Counter()
    last_down, last_wheel, pending = None, -9.0, {}
    for e in span:
        if e["e"] == "down":
            target = e.get("target") or e.get("fg")
            if harness is not None and target == harness:
                continue
            injected += bool(e.get("inj"))
            if (last_down and e["b"] == last_down["b"] and e["t"] - last_down["t"] <= cfg["double_click_s"]
                    and abs(e["x"] - last_down["x"]) <= cfg["double_click_px"]
                    and abs(e["y"] - last_down["y"]) <= cfg["double_click_px"] and not last_down.get("_double")):
                doubles += 1
                e = dict(e, _double=True)
            else:
                clicks += 1
                right += e["b"] == "right"
                win = windows.get(target) or {}
                kind, label = classify(win, cfg, harness) if win else ("?", "unknown")
                by_place[label] += 1
            last_down = e
            pending[e["b"]] = e
        elif e["e"] == "up" and e.get("b") in pending:
            d = pending.pop(e["b"])
            if abs(e["x"] - d["x"]) > cfg["drag_px"] or abs(e["y"] - d["y"]) > cfg["drag_px"]:
                drags += 1
        elif e["e"] == "wheel":
            if e["t"] - last_wheel > 1.0:
                scrolls += 1
            last_wheel = e["t"]

    # Inputs: a field input starts with the first typed character or paste and
    # ends at a click, Tab or window change. In a terminal, every Enter after
    # some keys is one command (Up + Enter repeats a command and counts too).
    field_inputs, pasted, commands, keystrokes = 0, 0, 0, Counter()
    by_input_place: Counter = Counter()
    open_field, term_dirty, cur_fg = None, False, None
    for e in span:
        if e["e"] == "focus":
            open_field, term_dirty, cur_fg = None, False, e.get("hwnd")
            continue
        if e["e"] == "down":
            open_field = None
            continue
        if e["e"] != "key":
            continue
        fg = e.get("fg") or cur_fg
        if harness is not None and fg == harness:
            continue
        win = windows.get(fg) or {}
        k = e["k"]
        keystrokes[k] += 1
        if is_terminal(win):
            if k == "enter":
                if term_dirty:
                    commands += 1
                    by_input_place[classify(win, cfg, harness)[1]] += 1
                term_dirty = False
            elif k not in ("modifier",):
                term_dirty = True
            continue
        if k in ("char", "paste"):
            if open_field != fg:
                field_inputs += 1
                open_field = fg
                by_input_place[classify(win, cfg, harness)[1] if win else "unknown"] += 1
                pasted += k == "paste"
        elif k in ("tab",):
            open_field = None

    in_work = sum(v["end"] - v["start"] for v in vis if v["kind"] == "work")
    in_lookup = Counter()
    for v in vis:
        if v["kind"] in ("lookup", "harness") and v.get("counted") == "look-up":
            in_lookup[v["label"]] += v["end"] - v["start"]

    for v in vis:
        timeline.append({"at_s": round(v["start"] - t0, 1), "dwell_s": round(v["end"] - v["start"], 1),
                         "window": v["label"], "title": v["title"], "counted": v.get("counted", "")})
    return {
        "clicks": clicks,
        "inputs": field_inputs + commands,
        "lookups": len(lookups),
        "detail": {
            "field_inputs": field_inputs, "field_inputs_pasted": pasted, "terminal_commands": commands,
            "double_clicks": doubles, "drags": drags, "right_clicks": right, "scroll_gestures": scrolls,
            "harness_commands": harness_cmds, "injected_clicks": injected,
            "keystrokes": dict(keystrokes),
            "clicks_by_window": dict(by_place), "inputs_by_window": dict(by_input_place),
            "lookups_by_source": dict(Counter(v["label"] for v in lookups)),
            "time_in_work_windows_s": round(in_work, 1),
            "time_in_lookups_s": {k: round(v, 1) for k, v in in_lookup.items()},
            "harness_window": (windows.get(harness) or {}).get("title") if harness else None,
            "events_in_trial": len(span),
        },
        "timeline": timeline,
    }


def timeline_md(result: dict, title: str = "") -> str:
    d = result["detail"]
    lines = [f"# Operator actions{(': ' + title) if title else ''}", "",
             f"Clicks **{result['clicks']}**, inputs **{result['inputs']}** "
             f"({d['field_inputs']} fields, {d['terminal_commands']} terminal commands), "
             f"look-ups **{result['lookups']}**.", "",
             f"Double-clicks {d['double_clicks']} and drags {d['drags']} are included in the clicks once; "
             f"scroll gestures {d['scroll_gestures']}; harness commands (m/n/s) {d['harness_commands']} "
             f"are not counted.", "",
             "| At (s) | Time there (s) | Window | Counted | Title |", "| ---: | ---: | --- | --- | --- |"]
    for row in result["timeline"]:
        title_cell = (row["title"] or "").replace("|", "\\|")[:80]
        lines.append(f"| {row['at_s']} | {row['dwell_s']} | {row['window']} | {row['counted']} | {title_cell} |")
    lines += ["", "Look-ups by source: " + (", ".join(f"{k} {v}" for k, v in d["lookups_by_source"].items()) or "none"),
              "Clicks by window: " + (", ".join(f"{k} {v}" for k, v in d["clicks_by_window"].items()) or "none"),
              "Inputs by window: " + (", ".join(f"{k} {v}" for k, v in d["inputs_by_window"].items()) or "none")]
    return "\n".join(lines) + "\n"


def count_trial(tdir: Path, overrides: dict | None = None) -> dict | None:
    """Recount a trial folder from actions.jsonl and trial.json; writes counts.json and timeline.md."""
    tdir = Path(tdir)
    log = tdir / "actions.jsonl"
    if not log.exists():
        return None
    trial = json.loads((tdir / "trial.json").read_text(encoding="utf-8"))
    from datetime import datetime
    t0 = trial.get("started_epoch") or datetime.fromisoformat(trial["started_at"]).timestamp()
    t1 = trial.get("ended_epoch") or datetime.fromisoformat(trial["ended_at"]).timestamp()
    result = count(load_events(log), t0, t1, overrides)
    (tdir / "counts.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (tdir / "timeline.md").write_text(timeline_md(result, trial.get("trial_id", "")), encoding="utf-8")
    return result


# --- Windows recorder -------------------------------------------------------

def key_kind(vk: int, ctrl: bool, shift: bool, alt: bool) -> str:
    """What kind of key, without which character."""
    if vk in (0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C, 0x14):
        return "modifier"
    if ctrl and not alt:
        return {0x56: "paste", 0x43: "copy", 0x58: "cut", 0x41: "select_all", 0x5A: "undo",
                0x59: "redo", 0x53: "save", 0x46: "find"}.get(vk, "shortcut")
    if alt and not ctrl:
        return "shortcut"
    if vk == 0x2D and shift:
        return "paste"
    if vk == 0x0D:
        return "enter"
    if vk == 0x09:
        return "tab"
    if vk in (0x08, 0x2E):
        return "delete"
    if vk == 0x1B:
        return "escape"
    if 0x21 <= vk <= 0x28:
        return "navigate"
    if vk == 0x20 or 0x30 <= vk <= 0x5A or 0x60 <= vk <= 0x6F or 0xBA <= vk <= 0xC0 or 0xDB <= vk <= 0xDF \
            or vk == 0xE2:
        return "char"
    if 0x70 <= vk <= 0x87:
        return "function_key"
    return "other"


class Recorder:
    """Low-level mouse/keyboard hooks plus foreground polling, written as JSON lines."""

    def __init__(self, out_path):
        if os.name != "nt":
            raise RuntimeError("the action recorder needs Windows")
        import ctypes
        from ctypes import wintypes as W
        self.ct, self.W = ctypes, W
        self.out_path = Path(out_path)
        self.raw: queue.Queue = queue.Queue()
        self.stop_flag = threading.Event()
        self.thread_id = None
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        k = self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        LRESULT = ctypes.c_ssize_t
        self.HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, W.WPARAM, W.LPARAM)
        u.SetWindowsHookExW.argtypes = (ctypes.c_int, self.HOOKPROC, W.HINSTANCE, W.DWORD)
        u.SetWindowsHookExW.restype = W.HHOOK
        u.CallNextHookEx.argtypes = (W.HHOOK, ctypes.c_int, W.WPARAM, W.LPARAM)
        u.CallNextHookEx.restype = LRESULT
        u.UnhookWindowsHookEx.argtypes = (W.HHOOK,)
        u.GetMessageW.argtypes = (ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT)
        u.GetMessageW.restype = W.BOOL
        u.PostThreadMessageW.argtypes = (W.DWORD, W.UINT, W.WPARAM, W.LPARAM)
        u.GetForegroundWindow.restype = W.HWND
        u.WindowFromPoint.argtypes = (W.POINT,)
        u.WindowFromPoint.restype = W.HWND
        u.GetAncestor.argtypes = (W.HWND, W.UINT)
        u.GetAncestor.restype = W.HWND
        u.GetWindowTextLengthW.argtypes = (W.HWND,)
        u.GetWindowTextW.argtypes = (W.HWND, W.LPWSTR, ctypes.c_int)
        u.GetClassNameW.argtypes = (W.HWND, W.LPWSTR, ctypes.c_int)
        u.GetWindowThreadProcessId.argtypes = (W.HWND, ctypes.POINTER(W.DWORD))
        u.GetWindowThreadProcessId.restype = W.DWORD
        k.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
        k.OpenProcess.restype = W.HANDLE
        k.QueryFullProcessImageNameW.argtypes = (W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD))
        k.CloseHandle.argtypes = (W.HANDLE,)
        k.GetModuleHandleW.argtypes = (W.LPCWSTR,)
        k.GetModuleHandleW.restype = W.HMODULE
        k.GetCurrentThreadId.restype = W.DWORD

        class MSLL(ctypes.Structure):
            _fields_ = [("pt", W.POINT), ("mouseData", W.DWORD), ("flags", W.DWORD), ("time", W.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class KBDLL(ctypes.Structure):
            _fields_ = [("vkCode", W.DWORD), ("scanCode", W.DWORD), ("flags", W.DWORD), ("time", W.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]
        self.MSLL, self.KBDLL = MSLL, KBDLL
        self.mods = {"ctrl": False, "shift": False, "alt": False}
        self.info_cache: dict[int, tuple] = {}

    # window details
    def _text(self, fn, hwnd, size=None) -> str:
        n = size or 512
        buf = self.ct.create_unicode_buffer(n)
        fn(hwnd, buf, n)
        return buf.value

    def title(self, hwnd) -> str:
        if not hwnd:
            return ""
        n = self.user32.GetWindowTextLengthW(hwnd)
        return self._text(self.user32.GetWindowTextW, hwnd, max(n + 1, 2)) if n > 0 else ""

    def exe(self, hwnd) -> str:
        pid = self.W.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, self.ct.byref(pid))
        h = self.kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            size = self.W.DWORD(1024)
            buf = self.ct.create_unicode_buffer(1024)
            if self.kernel32.QueryFullProcessImageNameW(h, 0, buf, self.ct.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            self.kernel32.CloseHandle(h)

    def info(self, hwnd) -> dict:
        hwnd = int(hwnd or 0)
        if hwnd not in self.info_cache:
            self.info_cache[hwnd] = (self._text(self.user32.GetClassNameW, hwnd, 256) if hwnd else "",
                                     self.exe(hwnd) if hwnd else "")
        cls, exe = self.info_cache[hwnd]
        return {"hwnd": hwnd, "title": self.title(hwnd), "cls": cls, "exe": exe}

    # hooks (keep them fast: Windows drops a hook that is too slow)
    def _mouse(self, code, wparam, lparam):
        try:
            if code == 0 and wparam != 0x200:  # not WM_MOUSEMOVE
                m = self.ct.cast(lparam, self.ct.POINTER(self.MSLL)).contents
                button = {0x201: ("down", "left"), 0x202: ("up", "left"), 0x204: ("down", "right"),
                          0x205: ("up", "right"), 0x207: ("down", "middle"), 0x208: ("up", "middle"),
                          0x20B: ("down", "x"), 0x20C: ("up", "x"),
                          0x20A: ("wheel", None), 0x20E: ("wheel", None)}.get(wparam)
                if button:
                    target = None
                    if button[0] == "down":
                        pt = self.W.POINT(m.pt.x, m.pt.y)
                        target = self.user32.GetAncestor(self.user32.WindowFromPoint(pt), 2)  # GA_ROOT
                    self.raw.put((button[0], time.time(), button[1], m.pt.x, m.pt.y, bool(m.flags & 1),
                                  int(self.user32.GetForegroundWindow() or 0), int(target or 0)))
        except Exception:
            pass
        return self.user32.CallNextHookEx(None, code, wparam, lparam)

    def _keyboard(self, code, wparam, lparam):
        try:
            if code == 0:
                k = self.ct.cast(lparam, self.ct.POINTER(self.KBDLL)).contents
                vk, down = k.vkCode, wparam in (0x100, 0x104)
                for name, vks in (("ctrl", (0x11, 0xA2, 0xA3)), ("shift", (0x10, 0xA0, 0xA1)),
                                  ("alt", (0x12, 0xA4, 0xA5))):
                    if vk in vks:
                        self.mods[name] = down
                if down:
                    kind = key_kind(vk, self.mods["ctrl"], self.mods["shift"], self.mods["alt"])
                    self.raw.put(("key", time.time(), kind, bool(k.flags & 0x10),
                                  int(self.user32.GetForegroundWindow() or 0)))
        except Exception:
            pass
        return self.user32.CallNextHookEx(None, code, wparam, lparam)

    def _poll_foreground(self):
        last = None
        while not self.stop_flag.is_set():
            try:
                hwnd = int(self.user32.GetForegroundWindow() or 0)
                now = (hwnd, self.title(hwnd))
                if now != last:
                    self.raw.put(("focus", time.time(), hwnd))
                    last = now
            except Exception:
                pass
            time.sleep(0.1)

    def _write(self):
        known = set()
        with open(self.out_path, "a", encoding="utf-8") as f:
            def emit(obj):
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                f.flush()

            emit({"t": time.time(), "e": "start", "pid": os.getpid()})
            while True:
                item = self.raw.get()
                if item is None:
                    break
                kind, t = item[0], item[1]
                try:
                    if kind == "focus":
                        emit({"t": t, "e": "focus", **self.info(item[2])})
                        known.add(item[2])
                    elif kind in ("down", "up", "wheel"):
                        _k, _t, b, x, y, inj, fg, target = item
                        for h in (fg, target):
                            if h and h not in known:
                                emit({"t": t, "e": "window", **self.info(h)})
                                known.add(h)
                        ev = {"t": t, "e": kind, "x": x, "y": y, "fg": fg}
                        if b:
                            ev["b"] = b
                        if target:
                            ev["target"] = target
                        if inj:
                            ev["inj"] = True
                        emit(ev)
                    elif kind == "key":
                        _k, _t, k, inj, fg = item
                        ev = {"t": t, "e": "key", "k": k, "fg": fg}
                        if inj:
                            ev["inj"] = True
                        emit(ev)
                except Exception as exc:  # never lose the rest of the log
                    emit({"t": t, "e": "error", "error": repr(exc)})
            emit({"t": time.time(), "e": "stop"})

    def stop(self):
        self.stop_flag.set()
        if self.thread_id:
            self.user32.PostThreadMessageW(self.thread_id, 0x0012, 0, 0)  # WM_QUIT

    def run(self):
        """Blocks in the hook message loop until stop() is called (from any thread)."""
        writer = threading.Thread(target=self._write, daemon=True)
        writer.start()
        threading.Thread(target=self._poll_foreground, daemon=True).start()
        self.thread_id = self.kernel32.GetCurrentThreadId()
        self._mouse_cb, self._kb_cb = self.HOOKPROC(self._mouse), self.HOOKPROC(self._keyboard)
        hmod = self.kernel32.GetModuleHandleW(None)
        hooks = [self.user32.SetWindowsHookExW(14, self._mouse_cb, hmod, 0),   # WH_MOUSE_LL
                 self.user32.SetWindowsHookExW(13, self._kb_cb, hmod, 0)]      # WH_KEYBOARD_LL
        if not all(hooks):
            self.raw.put(None)
            raise RuntimeError(f"could not install the input hooks (error {self.ct.get_last_error()})")
        msg = self.W.MSG()
        try:
            while not self.stop_flag.is_set():
                if self.user32.GetMessageW(self.ct.byref(msg), None, 0, 0) <= 0:
                    break
        finally:
            for h in hooks:
                self.user32.UnhookWindowsHookEx(h)
            self.stop_flag.set()
            self.raw.put(None)
            writer.join(5)


def record_until_stdin(out_path) -> None:
    """Record until a line (or end of input) arrives on stdin."""
    rec = Recorder(out_path)

    def wait():
        try:
            sys.stdin.readline()
        finally:
            rec.stop()
    threading.Thread(target=wait, daemon=True).start()
    rec.run()


class Session:
    """Runs the recorder in its own process, so the trial runner cannot slow the hooks down."""

    def __init__(self, out_path):
        import subprocess
        self.out_path = Path(out_path)
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.proc = None
        self.error = None
        if os.name != "nt":
            self.error = "not Windows: clicks, inputs and look-ups are not recorded"
            return
        flags = 0x08000000  # CREATE_NO_WINDOW
        self.proc = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve()), "record",
                                      str(self.out_path)], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=open(self.out_path.with_suffix(".err"), "w"),
                                     creationflags=flags)
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.error = f"recorder exited ({self.proc.returncode}); see {self.out_path.with_suffix('.err')}"
                return
            if self.out_path.exists() and '"focus"' in self.out_path.read_text(encoding="utf-8", errors="replace"):
                return
            time.sleep(0.1)
        self.error = "recorder did not start within 10 s"

    def stop(self) -> None:
        if not self.proc:
            return
        try:
            self.proc.stdin.write(b"stop\n")
            self.proc.stdin.close()
            self.proc.wait(10)
        except Exception:
            self.proc.kill()


# --- command line -----------------------------------------------------------

def selftest(seconds: float) -> int:
    path = Path(tempfile.gettempdir()) / f"actions_selftest_{os.getpid()}.jsonl"
    print(f"Recording for {seconds:.0f} s. In that time, for example:\n"
          "  1. click into the browser and type a few letters in a text field,\n"
          "  2. click into another field and paste something (Ctrl+V),\n"
          "  3. switch to another window for a second or two (Alt+Tab or the taskbar),\n"
          "  4. come back here and wait.\n")
    sess = Session(path)
    if sess.error:
        print("FAIL:", sess.error)
        return 1
    t0 = time.time()
    for left in range(int(seconds), 0, -1):
        print(f"\r  {left:3d} s left ", end="", flush=True)
        time.sleep(1)
    t1 = time.time()
    sess.stop()
    print()
    events = load_events(path)
    result = count(events, t0, t1)
    print(timeline_md(result, "self-test"))
    kinds = Counter(e["e"] for e in events)
    print(f"raw events: {dict(kinds)}; log: {path}")
    ok = kinds["focus"] > 0 and (kinds["down"] > 0 or kinds["key"] > 0)
    print("OK: the recorder sees clicks, keys and windows" if ok else
          "FAIL: no clicks or keys were recorded (is another program blocking input hooks?)")
    return 0 if ok else 1


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("record", help="record to a JSONL file until Enter")
    p.add_argument("out")
    p = sub.add_parser("selftest", help="record for a few seconds and show the counts")
    p.add_argument("seconds", nargs="?", type=float, default=20)
    p = sub.add_parser("count", help="recount trial folders (writes counts.json and timeline.md)")
    p.add_argument("trial_dirs", nargs="+")
    args = parser.parse_args()
    if args.cmd == "record":
        record_until_stdin(args.out)
    elif args.cmd == "selftest":
        sys.exit(selftest(args.seconds))
    else:
        for d in args.trial_dirs:
            r = count_trial(Path(d))
            print(f"{d}: " + (f"clicks {r['clicks']}, inputs {r['inputs']}, look-ups {r['lookups']}"
                              if r else "no actions.jsonl"))


if __name__ == "__main__":
    main()
