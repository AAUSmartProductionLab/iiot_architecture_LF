"""Counting rules of tests/ablation/actions.py on scripted operator sessions."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ablation"))
import actions  # noqa: E402

HARNESS = {"hwnd": 1, "title": "Windows PowerShell", "cls": "CASCADIA_HOSTING_WINDOW_CLASS",
           "exe": "WindowsTerminal.exe"}
DASH = {"hwnd": 2, "title": "IIoT Control Board - Microsoft Edge", "cls": "Chrome_WidgetWin_1", "exe": "msedge.exe"}
SHEET = dict(DASH, title="device_sheet.md - Microsoft Edge")  # another tab in the same browser window
NODERED = dict(DASH, title="Node-RED : 127.0.0.1 - Microsoft Edge")
TERM = {"hwnd": 3, "title": "psql", "cls": "ConsoleWindowClass", "exe": "powershell.exe"}
NOTEPAD = {"hwnd": 4, "title": "device_sheet.md - Notepad", "cls": "Notepad", "exe": "notepad.exe"}
TASKBAR = {"hwnd": 5, "title": "", "cls": "Shell_TrayWnd", "exe": "explorer.exe"}
PDF = {"hwnd": 6, "title": "CECC-LK manual.pdf - Adobe Acrobat", "cls": "AcrobatSDIWindow", "exe": "Acrobat.exe"}

T0 = 1000.0


class Script:
    """Builds the recorder's event stream for an operator session (times in s after T0)."""

    def __init__(self):
        self.events, self.fg = [], None
        self.focus(-5, HARNESS)

    def focus(self, at, win):
        self.events.append({"t": T0 + at, "e": "focus", **win})
        self.fg = win["hwnd"]

    def click(self, at, x=100, y=100, button="left", to=None, target=None):
        target = target or self.fg
        self.events.append({"t": T0 + at, "e": "down", "b": button, "x": x, "y": y, "fg": self.fg,
                            "target": target})
        tx, ty = to or (x, y)
        self.events.append({"t": T0 + at + 0.08, "e": "up", "b": button, "x": tx, "y": ty, "fg": self.fg})

    def keys(self, at, *kinds):
        for i, k in enumerate(kinds):
            self.events.append({"t": T0 + at + 0.05 * i, "e": "key", "k": k, "fg": self.fg})

    def type(self, at, n=5):
        self.keys(at, *["char"] * n)

    def count(self, end):
        return actions.count(self.events, T0, T0 + end)


def test_l0_like_session():
    s = Script()
    s.focus(1, DASH)
    s.click(2)                      # gateway
    s.click(3)                      # configure bridge
    s.click(4)                      # save
    s.click(5)                      # add connector
    s.click(6); s.type(6.2, 8)      # device id
    s.click(8); s.keys(8.2, "paste")  # endpoint, pasted
    s.keys(9, "tab"); s.type(9.1, 4)  # polling interval
    s.focus(12, SHEET)              # looks something up in another tab
    s.focus(16, DASH)
    s.click(17); s.click(17.2)      # double-click opens the folder
    for i in range(5):
        s.click(20 + i)             # five signals
    s.click(26)                     # provision
    r = s.count(50)
    assert r["clicks"] == 13
    assert r["detail"]["double_clicks"] == 1
    assert r["inputs"] == 3
    assert r["detail"]["field_inputs_pasted"] == 1
    assert r["lookups"] == 1
    assert r["detail"]["lookups_by_source"] == {"Device sheet": 1}


def test_alt_tab_and_taskbar_are_not_lookups():
    s = Script()
    s.focus(1, DASH)
    s.focus(5, TASKBAR)             # taskbar takes the foreground for a moment
    s.focus(5.3, TERM)              # alt-tab passes the terminal
    s.focus(5.5, NOTEPAD)           # ... and stops at the device sheet
    s.focus(10, DASH)
    s.focus(12, TERM)               # stays in the terminal: a look-up
    s.focus(20, PDF)                # straight on to the manual: another look-up
    s.focus(25, DASH)
    r = s.count(30)
    assert r["lookups"] == 3
    assert r["detail"]["lookups_by_source"] == {"Device sheet": 1, "Terminal": 1, "Datasheet (PDF)": 1}


def test_harness_commands_are_not_counted():
    s = Script()
    s.focus(1, DASH)
    s.click(2)
    s.focus(5, HARNESS)
    s.click(5.1, target=HARNESS["hwnd"])
    s.keys(5.5, "char", "char", "char", "enter")   # m tags found
    s.focus(7, DASH)
    s.focus(10, HARNESS)                           # reads the task card again: a look-up
    s.focus(14, DASH)
    r = s.count(20)
    assert r["clicks"] == 1
    assert r["inputs"] == 0
    assert r["lookups"] == 1
    assert r["detail"]["harness_commands"] == 1
    assert r["detail"]["lookups_by_source"] == {"Harness terminal": 1}


def test_terminal_commands():
    s = Script()
    s.focus(1, DASH)
    s.focus(3, TERM)
    s.type(4, 30); s.keys(6, "enter")              # docker exec -it timescale psql
    s.keys(7, "paste", "enter")                    # INSERT ... pasted
    s.keys(8, "enter")                             # empty line: no command
    s.keys(9, "navigate", "enter")                 # Up + Enter repeats a command
    s.type(10, 4); s.keys(10.5, "enter")           # \q
    s.focus(12, DASH)
    r = s.count(20)
    assert r["detail"]["terminal_commands"] == 4
    assert r["inputs"] == 4
    assert r["lookups"] == 1


def test_node_red_drags_and_code():
    s = Script()
    s.focus(1, NODERED)
    s.click(2, 50, 300, to=(400, 200))             # drag a node from the palette
    s.click(3, 400, 200); s.click(3.2, 400, 200)   # double-click opens its editor
    s.click(4); s.type(4.1, 12)                    # name field
    s.click(5); s.type(5.1, 40); s.keys(6, "enter"); s.type(6.1, 30)  # function code: one input
    s.click(8, 420, 200, to=(600, 200))            # wire two nodes
    s.click(9, button="right")
    r = s.count(15)
    assert r["clicks"] == 6
    assert r["detail"]["drags"] == 2
    assert r["detail"]["double_clicks"] == 1
    assert r["detail"]["right_clicks"] == 1
    assert r["inputs"] == 2
    assert r["lookups"] == 0


def test_events_outside_the_trial_are_ignored():
    s = Script()
    s.keys(-1, "enter")                            # the Enter that starts the clock
    s.focus(1, DASH)
    s.click(2)
    s.click(31)                                    # after valid data
    assert s.count(30)["clicks"] == 1


def test_count_trial_writes_files(tmp_path):
    s = Script()
    s.focus(1, DASH)
    s.click(2)
    s.focus(3, SHEET)
    s.focus(6, DASH)
    (tmp_path / "actions.jsonl").write_text("\n".join(json.dumps(e) for e in s.events) + "\n{\"t\": 12", "utf-8")
    from datetime import datetime, timezone
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds")
    (tmp_path / "trial.json").write_text(json.dumps({"trial_id": "x", "started_at": iso(T0),
                                                     "ended_at": iso(T0 + 10)}), "utf-8")
    r = actions.count_trial(tmp_path)
    assert (r["clicks"], r["inputs"], r["lookups"]) == (1, 0, 1)
    assert "Device sheet" in (tmp_path / "timeline.md").read_text("utf-8")
    assert json.loads((tmp_path / "counts.json").read_text("utf-8"))["lookups"] == 1


def test_config_override_adds_a_work_window():
    s = Script()
    s.focus(1, DASH)
    s.focus(3, TERM)
    s.focus(8, DASH)
    assert s.count(10)["lookups"] == 1
    assert actions.count(s.events, T0, T0 + 10, {"work_windows": {"psql": "psql"}})["lookups"] == 0


def test_key_kinds_hide_the_characters():
    assert actions.key_kind(0x41, False, False, False) == "char"          # A
    assert actions.key_kind(0x56, True, False, False) == "paste"          # Ctrl+V
    assert actions.key_kind(0x2D, False, True, False) == "paste"          # Shift+Insert
    assert actions.key_kind(0x0D, False, False, False) == "enter"
    assert actions.key_kind(0x09, False, False, False) == "tab"
    assert actions.key_kind(0x26, False, False, False) == "navigate"      # Up
    assert actions.key_kind(0xA2, True, False, False) == "modifier"
