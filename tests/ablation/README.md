# Ablation study

Measures how long one operator needs to store the Festo module's five signals in
TimescaleDB with correct metadata, as framework features are removed one at a time.

| Level | Removed | The operator |
| --- | --- | --- |
| L0 | nothing | selects the discovered gateway, configures the bridge, browses tags, provisions |
| L1 | auto-discovery | registers the gateway by IP first |
| L2 | + tag browsing | types NodeIds, types and names from the [device sheet](materials/device_sheet.md) |
| L3 | + automatic mapping | also writes the `topic_map` rows in SQL and restarts the ingestor |
| L4 | the whole framework | builds OPC UA -> MQTT -> PostgreSQL in Node-RED by hand |

The task cards are in [materials/tasks.md](materials/tasks.md). The runner prints
them with this lab's values when a trial starts, and `study.py cards` writes the
filled-in set to [materials/task_cards.md](materials/task_cards.md) to keep open
during trials. Lab settings are in [config.json](config.json).

## Quick start (Windows lab)

Double-click `tests\ablation\run_study.bat`. It opens a menu:

1. **Check the lab**: every line must say OK.
2. **Test the action recorder**: 20 s in which you click, type and switch windows;
   it prints what it counted. Do this once per PC (and after Windows updates).
3. / 4. **Full round** for one operator, L0 to L4 or L4 to L0. Each level is reset,
   the task card is printed, and you press Enter to start the clock. Between levels
   you can continue, skip a level or stop.
5. **One level**, e.g. to repeat a failed trial.
6. **Report**: `results/summary.md` with Table I (time, clicks, inputs, look-ups).

The same commands without the menu: `study.py round martin [--down]`,
`study.py trial L2 --operator martin`, `study.py report`.

## Before the first trial

From the root of the development checkout (the one containing `tests/ablation` and
the `.venv` used for the tests), not the server install folder:

```powershell
.\.venv\Scripts\python.exe tests\ablation\study.py check
```

Every line must say OK. The study tool starts and stops the orchestrator itself,
so do not run `run-orchestrator.ps1` during the study.

## One trial

```powershell
.\.venv\Scripts\python.exe tests\ablation\study.py trial L2
```

1. The tool resets everything (about 40 s) and prints the task card and a trial ID.
2. Optionally start a screen recording, then press Enter. The clock starts.
3. Do the task. Type `m tags found` (or any text) for milestones, `n <text>` for
   notes, `s` for status, `q` to give up.
4. The clock stops by itself once all five signals are stored correctly. The
   results go to `results/trials/<trial ID>/`.

Run at least three rounds of all levels and alternate the order (L0 to L4, then
L4 to L0) to balance learning effects.

## Recorded automatically

- Time to the first stored row and to valid data; milestones and notes.
- Dashboard actions from the orchestrator log: gateway registrations, bridge
  configurations, browse and provisioning calls, deletions, API errors.
- L3: whether the ingestor was restarted. L2 and L3: a warning if Browse was used.
- L4: Node-RED deploys, errors, number of nodes, lines of function code and the
  final `flows.json`.
- The gateway's final connector configuration, `topic_map` and every row stored
  during the trial (`rows.csv`).

- Operator actions (Windows, `actions.py`): every click, every key press (only its
  kind: character, Enter, Tab, paste, ...; never the character) and every change of
  the foreground window or browser tab, in `actions.jsonl`. From these, each trial
  gets the Table I counts in `trial.json` and `counts.json`, and `timeline.md` lists
  every window visit with its time, so a count can be checked without a video.

### How actions are counted

These follow the paper's definitions (clicks; inputs = fields typed or pasted and
terminal commands; look-ups = switches to another window to look up or enter
information).

- **Clicks**: mouse button presses. A double-click counts once, a drag (placing or
  wiring Node-RED nodes) counts once. Clicks in the harness terminal are left out.
- **Inputs**: a field input starts with the first typed character or paste and ends
  with a click, Tab or window change, so several lines of function code typed in one
  editor are one input. In a terminal, each Enter after some keys is one command.
- **Look-ups**: each arrival in a window that is not a work window (the dashboard,
  `IIoT Control Board`, or Node-RED), including another browser tab, a terminal,
  or the task card in the harness terminal. A window must stay in front for 0.5 s,
  so passing windows with Alt+Tab does not count, nor does the taskbar. Going back
  to the harness terminal to type `m`/`n`/`s` is a harness command, not a look-up.
  Look-ups are labelled by source (device sheet, PDF, PLC program, terminal, ...)
  from the window title.

Window titles decide what is a work window and what a look-up source is. To change
the patterns, add them to `config.json`, for example:

```json
"action_log": {"work_windows": {"pgAdmin": "pgAdmin"}, "sources": {"PLC program": "CODESYS"}}
```

`study.py report` recounts every trial from its `actions.jsonl`, so changed rules
apply to earlier trials too (`actions.py count <trial folder>` recounts one).

Notes: Windows only (on Linux the trial runs without action counts). If a tool runs
as administrator, Windows hides its input from a recorder that is not, so start
`run_study.bat` as administrator in that case. Typed text is not recorded, but
window titles are.

## Pilot runs and the report

```powershell
.\.venv\Scripts\python.exe tests\ablation\study.py pilot L3   # the same task via the API
.\.venv\Scripts\python.exe tests\ablation\study.py report     # results/trials.csv, results/summary.md
```

Pilot times measure system latency (bridge restart, adapter start-up), not human
effort; the report lists them separately from operator trials.

After the study, `study.py prepare L0` leaves the system in normal operation with
the orchestrator running in the background. Running `redeploy.ps1` in the server's
`edge_server` folder stops it.

## Festo simulator on the gateway

The simulator runs on the gateway device as the container `festo-sim` (host
network, port 4840). To recreate it there:

```bash
docker build -t iiot/festo-sim -f - ~/iiot_architecture_LF/tests/simulators <<'EOF'
FROM python:3.11-slim
RUN pip install --no-cache-dir "asyncua>=1.1,<3"
WORKDIR /app
COPY festo_module.py .
CMD ["python", "-u", "festo_module.py", "--host", "0.0.0.0", "--port", "4840"]
EOF
docker run -d --name festo-sim --restart unless-stopped --network host iiot/festo-sim
```

## Validity notes

- The operator built the framework and knows the signals, so times are an expert
  best case. Report action counts alongside times.
- The simulator's Browse view is one flat folder with readable names. A real
  CODESYS tree is deeper and uses PLC symbol names, so browsing it takes longer.
- The Node-RED palette (OPC UA and PostgreSQL nodes) is preinstalled; installing it
  is not timed. Node-RED runs on the server PC and publishes straight to the server
  broker, so L4 compares configuration effort, not runtime behaviour.
- The wizard sets the topic `devices/<device>/<name>` for browsed tags but
  `devices/<name>` for typed ones. Success is judged on stored metadata, not topics.
