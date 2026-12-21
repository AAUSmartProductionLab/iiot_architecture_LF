// Run with `npm test` (Node 22+, no extra dependencies).
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { test } from "node:test";
import { defaultSink, fromMappings, isIdentity, preview, problems, toMappings } from "../src/mapping.ts";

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
