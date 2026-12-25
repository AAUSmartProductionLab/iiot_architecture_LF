// Run with `npm test` (Node 22+, no extra dependencies).
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { test } from "node:test";
import { defaultSink, formatValueMap, fromMappings, isIdentity, parseValueMap, preview, problems, toMappings } from "../src/mapping.ts";

const DPS = [
  { name: "torque_raw", unit: "", local_topic: "devices/cell/torque_raw" },
  { name: "oil_temp", unit: "°F", local_topic: "devices/cell/oil_temp" },
  { name: "load-left", unit: "%", local_topic: "devices/cell/load-left" },
  { name: "load_right", unit: "%", local_topic: "devices/cell/load_right" },
];
const identity = () => ({ sinks: DPS.map(defaultSink), computed: [] });

test("untouched draft is the identity and sends no mappings", () => {
  assert.ok(isIdentity(identity(), DPS));
  assert.deepEqual(toMappings(identity(), DPS, "cell"), []);
  assert.equal(toMappings(identity(), DPS, "cell", true).length, 4);
});

test("scaling, renaming, unit conversion and a computed value", () => {
  const d = identity();
  d.sinks[0] = { ...d.sinks[0], name: "torque", unit: "Nm", scale: "0.01", round: "2" };
  d.sinks[1] = { ...d.sinks[1], name: "oil_temp_c", unit: "°C" };
  d.computed.push({ name: "motor_load", unit: "%", sources: ["load-left", "load_right"],
    expression: "(s.load_left + s.load_right) / 2", cast: "integer", round: "" });
  assert.deepEqual(problems(d, DPS), []);
  const m = toMappings(d, DPS, "cell");
  assert.equal(m.length, 5);
  assert.deepEqual(m[0].sinks[0], { sink_id: "torque", name: "torque", local_topic: "devices/cell/torque",
    unit: "Nm", payload: "value-ts", transform: { scale: 0.01, round: 2 } });
  assert.deepEqual(m[1].sinks[0].transform, { source_unit: "°F", sink_unit: "°C" });
  assert.equal(m[2].sinks[0].transform, null);
  assert.deepEqual(m[4].sources, { load_left: "load-left", load_right: "load_right" });
  assert.match(m[4].transformation!, /^function aimc_main\(s\)/);
  // Editing it again gives the same draft back.
  const back = fromMappings(m, DPS);
  assert.deepEqual(back.foreign, []);
  assert.deepEqual(toMappings(back.draft, DPS, "cell"), m);
});

test("range, averaging, value names, heartbeat and semantic id survive editing", () => {
  const d = identity();
  d.sinks[0] = { ...d.sinks[0], min: "0", max: "50", out_of_range: "clamp", window: "10", aggregate: "mean",
    heartbeat: "60", semantic_id: "0173-1#02-BAA120#008" };
  d.sinks[1] = { ...d.sinks[1], value_map: '0 = idle, 1 = "2", 3 = 4, * = "a, b"' };
  assert.deepEqual(problems(d, DPS), []);
  const m = toMappings(d, DPS, "cell");
  assert.deepEqual(m[0].sinks[0].transform,
    { min: 0, max: 50, out_of_range: "clamp", window: 10, aggregate: "mean", heartbeat: 60 });
  assert.equal(m[0].sinks[0].semantic_id, "0173-1#02-BAA120#008");
  assert.deepEqual(m[1].sinks[0].transform, { value_map: { "0": "idle", "1": "2", "3": 4, "*": "a, b" } });
  assert.deepEqual(toMappings(fromMappings(m, DPS).draft, DPS, "cell"), m);
  // A computed value with settings its editor does not have is kept whole.
  const computed = { id: "c", sources: { a: "torque_raw" }, transformation: 'function aimc_main(s)\n  return { ["c"] = (s.a) }\nend\n',
    sinks: [{ sink_id: "c", name: "c", local_topic: "devices/cell/c", transform: { min: 1 } }] };
  assert.deepEqual(fromMappings([computed], DPS).foreign, [computed]);
});

test("value names and their problems", () => {
  for (const text of ["idle", "0 =", "= x", "0 = a, 0 = b", '0 = "a', ""]) assert.equal(parseValueMap(text), null, text);
  assert.deepEqual(parseValueMap("true = open,false=closed,"), { true: "open", false: "closed" });
  assert.equal(formatValueMap({ "0": "1", "1": 1, "2": true, "3": "x=y" }), '0 = "1", 1 = 1, 2 = true, 3 = "x=y"');
  const d = identity();
  d.sinks[0] = { ...d.sinks[0], min: "5", max: "1", window: "3", value_map: "nonsense" };
  assert.equal(problems(d, DPS).length, 3);
  assert.equal(preview({ ...defaultSink(DPS[0]), value_map: "1 = on" }, "", 1), "1 → on");
  assert.equal(preview({ ...defaultSink(DPS[0]), max: "50" }, "", 100), "100 → not published");
});

test("hand-written Lua is kept as foreign", () => {
  const foreign = { id: "x", sources: { a: "torque_raw" }, transformation: "function aimc_main(s) return {y=1} end",
    sinks: [{ sink_id: "y", name: "y", local_topic: "devices/cell/y" }] };
  const { draft, foreign: kept } = fromMappings([foreign], DPS);
  assert.deepEqual(kept, [foreign]);
  assert.equal(draft.sinks.length, 0);
});

test("problems and preview", () => {
  const d = identity();
  d.sinks[1] = { ...d.sinks[1], name: "torque_raw", scale: "abc" };
  assert.deepEqual(problems(d, DPS), ['"torque_raw" is published twice', '"torque_raw": scale must be a number']);
  assert.equal(preview({ ...defaultSink(DPS[1]), unit: "°C", round: "1" }, "°F", 212), "212 → 100 °C");
  assert.equal(preview({ ...defaultSink(DPS[0]), scale: "0.01" }, "", 1234), "1234 → 12.34");
});

test("emit fixture for the Python cross-check", () => {
  if (!process.env.MAPPING_FIXTURE) return;
  const d = identity();
  d.sinks[0] = { ...d.sinks[0], name: "torque", unit: "Nm", scale: "0.01", round: "2", deadband: "0.05" };
  d.sinks[1] = { ...d.sinks[1], name: "oil_temp_c", unit: "°C", round: "1" };
  d.sinks.push({ ...defaultSink(DPS[1]), name: "oil_raw", payload: "value" });
  d.computed.push({ name: "motor_load", unit: "%", sources: ["load-left", "load_right"],
    expression: "(s.load_left + s.load_right) / 2", cast: "integer", round: "" });
  writeFileSync(process.env.MAPPING_FIXTURE, JSON.stringify(toMappings(d, DPS, "cell")));
});
