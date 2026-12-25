// Interface mapping (PIMC, docs/interface-mapping.md) as the dashboard edits it.
// Pure functions only, so they run under `node --test` without a browser.

/** One published value derived from one datapoint. */
export interface SinkDraft {
  source: string;        // datapoint name
  name: string;          // published name (topic leaf); defaults to the datapoint name
  unit: string;          // published unit; a different unit than the datapoint's converts
  scale: string;
  offset: string;
  round: string;
  cast: string;          // "" | number | integer | boolean | string
  deadband: string;
  payload: "value-ts" | "value";
  min: string;           // valid range, in the published unit
  max: string;
  out_of_range: "drop" | "clamp";
  window: string;        // seconds; one aggregated value per window
  aggregate: string;     // "" | mean | min | max | sum | count | last
  value_map: string;     // "0 = idle, 1 = running, * = unknown"
  heartbeat: string;     // seconds; repeat an unchanged value
  semantic_id: string;   // ECLASS / IEC CDD IRDI or an IRI
}

/** A value computed from several datapoints with a Lua expression. */
export interface ComputedDraft {
  name: string;
  unit: string;
  sources: string[];     // datapoint names; in the expression as s.<name>
  expression: string;    // Lua expression, e.g. "(s.load_left + s.load_right) / 2"
  cast: string;
  round: string;
}

export interface MappingDraft {
  sinks: SinkDraft[];
  computed: ComputedDraft[];
}

export interface DatapointLike {
  name: string;
  unit?: string;
  local_topic?: string;
}

export interface Transform {
  scale?: number;
  offset?: number;
  source_unit?: string;
  sink_unit?: string;
  min?: number;
  max?: number;
  out_of_range?: string;
  window?: number;
  aggregate?: string;
  round?: number;
  value_map?: Record<string, ValueMapResult>;
  cast?: string;
  deadband?: number;
  heartbeat?: number;
}

export type ValueMapResult = string | number | boolean;

export interface MappingSink {
  sink_id: string;
  name: string;
  local_topic: string;
  unit?: string;
  payload?: string;
  semantic_id?: string;
  transform?: Transform | null;
}

export interface Mapping {
  id: string;
  sources: Record<string, string>;
  transformation?: string | null;
  sinks: MappingSink[];
}

export const CASTS = ["", "number", "integer", "boolean", "string"];
export const AGGREGATES = ["", "mean", "min", "max", "sum", "count", "last"];

/** Unit symbols the gateway converts between (connectors/connector_components/units.py).
 *  Only suggestions for the input; the gateway validates. */
export const UNIT_SUGGESTIONS = [
  "°C", "K", "°F", "m", "mm", "cm", "km", "in", "ft", "kg", "g", "t", "lb", "s", "ms", "min", "h",
  "Pa", "hPa", "kPa", "MPa", "bar", "mbar", "psi", "N", "kN", "Nm", "mNm", "kNm", "J", "kJ", "MJ",
  "Wh", "kWh", "MWh", "W", "kW", "MW", "V", "mV", "A", "mA", "Hz", "kHz", "rpm", "m/s", "mm/s",
  "m/min", "km/h", "l", "ml", "m3", "l/min", "l/h", "m3/h", "rad", "deg", "%", "ppm", "1",
];

const num = (v: string): number | undefined => (v.trim() === "" ? undefined : Number(v));

/** Lua-safe identifier for a datapoint name in a computed expression (s.<id>). */
export const luaId = (name: string): string => {
  const s = name.replace(/[^A-Za-z0-9_]/g, "_");
  return /^[A-Za-z_]/.test(s) ? s : `_${s}`;
};

export function defaultSink(dp: DatapointLike): SinkDraft {
  return { source: dp.name, name: dp.name, unit: dp.unit ?? "", scale: "", offset: "", round: "", cast: "",
    deadband: "", payload: "value-ts", min: "", max: "", out_of_range: "drop", window: "", aggregate: "",
    value_map: "", heartbeat: "", semantic_id: "" };
}

const PAIR = /\s*("(?:[^"\\]|\\.)*"|[^,="]+?)\s*=\s*("(?:[^"\\]|\\.)*"|[^,"]+?)\s*(?:,|$)/y;
const NUMBER = /^-?\d+(\.\d+)?$/;

/** "0 = idle, 1 = running" -> { "0": "idle", "1": "running" }; null when it cannot be read.
 *  Results that look like numbers or true/false are those types; quotes make them text. */
export function parseValueMap(text: string): Record<string, ValueMapResult> | null {
  const out: Record<string, ValueMapResult> = {};
  PAIR.lastIndex = 0;
  const source = text.trim().replace(/,$/, "");
  while (PAIR.lastIndex < source.length) {
    const m = PAIR.exec(source);
    if (!m) return null;
    try {
      const key = m[1].startsWith('"') ? String(JSON.parse(m[1])) : m[1];
      if (Object.keys(out).includes(key)) return null;
      out[key] = m[2].startsWith('"') ? String(JSON.parse(m[2])) : NUMBER.test(m[2]) ? Number(m[2])
        : m[2] === "true" || m[2] === "false" ? m[2] === "true" : m[2];
    } catch {
      return null;
    }
  }
  return Object.keys(out).length ? out : null;
}

export function formatValueMap(map: Record<string, ValueMapResult> | null | undefined): string {
  const text = (s: string, ambiguous: boolean) =>
    ambiguous || s === "" || s !== s.trim() || /[,="]/.test(s) ? JSON.stringify(s) : s;
  return Object.entries(map ?? {}).map(([k, v]) =>
    `${text(k, false)} = ${typeof v === "string" ? text(v, NUMBER.test(v) || v === "true" || v === "false") : v}`).join(", ");
}

/** The topic a published value goes to: the datapoint's own topic for an unrenamed
 *  value, otherwise its topic with the last segment replaced by the new name. */
export function sinkTopic(dp: DatapointLike | undefined, name: string, deviceId: string): string {
  const topic = dp?.local_topic?.trim();
  if (dp && topic && name === dp.name) return topic;
  if (topic && topic.includes("/")) return `${topic.slice(0, topic.lastIndexOf("/"))}/${name}`;
  return `devices/${deviceId}/${name}`;
}

function transformOf(s: SinkDraft, sourceUnit: string): Transform | null {
  const t: Transform = {};
  const scale = num(s.scale), offset = num(s.offset), round = num(s.round), deadband = num(s.deadband);
  if (scale !== undefined) t.scale = scale;
  if (offset !== undefined) t.offset = offset;
  if (s.unit.trim() && sourceUnit.trim() && s.unit.trim() !== sourceUnit.trim()) {
    t.source_unit = sourceUnit.trim();
    t.sink_unit = s.unit.trim();
  }
  if (round !== undefined) t.round = round;
  if (s.cast) t.cast = s.cast;
  if (deadband !== undefined) t.deadband = deadband;
  const min = num(s.min), max = num(s.max), window = num(s.window), heartbeat = num(s.heartbeat);
  if (min !== undefined) t.min = min;
  if (max !== undefined) t.max = max;
  if (s.out_of_range === "clamp" && (min !== undefined || max !== undefined)) t.out_of_range = "clamp";
  if (window !== undefined) t.window = window;
  if (s.aggregate) t.aggregate = s.aggregate;
  const valueMap = s.value_map.trim() ? parseValueMap(s.value_map) : null;
  if (valueMap) t.value_map = valueMap;
  if (heartbeat !== undefined) t.heartbeat = heartbeat;
  return Object.keys(t).length ? t : null;
}

/** True when the draft only publishes every datapoint as read (no mapping needed). */
export function isIdentity(draft: MappingDraft, datapoints: DatapointLike[]): boolean {
  if (draft.computed.length) return false;
  if (draft.sinks.length !== datapoints.length) return false;
  return draft.sinks.every((s, i) => {
    const dp = datapoints[i];
    return s.source === dp.name && s.name === dp.name && s.payload === "value-ts" && !s.semantic_id.trim()
      && s.unit.trim() === (dp.unit ?? "").trim() && transformOf(s, dp.unit ?? "") === null;
  });
}

/** Problems that would make the gateway reject the mapping, by sink/computed index. */
export function problems(draft: MappingDraft, datapoints: DatapointLike[]): string[] {
  const out: string[] = [];
  const names = new Set<string>();
  const dpNames = new Set(datapoints.map((d) => d.name));
  const check = (name: string) => {
    if (!name.trim()) out.push("a published value has no name");
    else if (names.has(name.trim())) out.push(`"${name}" is published twice`);
    names.add(name.trim());
  };
  for (const s of draft.sinks) {
    check(s.name);
    if (!dpNames.has(s.source)) out.push(`"${s.name}" reads unknown datapoint "${s.source}"`);
    for (const [k, v] of [["scale", s.scale], ["offset", s.offset], ["round", s.round], ["deadband", s.deadband],
      ["minimum", s.min], ["maximum", s.max], ["window", s.window], ["heartbeat", s.heartbeat]])
      if (v.trim() && !Number.isFinite(Number(v))) out.push(`"${s.name}": ${k} must be a number`);
    if (s.round.trim() && !/^\d+$/.test(s.round.trim())) out.push(`"${s.name}": round must be a whole number`);
    if (s.min.trim() && s.max.trim() && Number(s.min) > Number(s.max)) out.push(`"${s.name}": minimum is above maximum`);
    if (!!s.window.trim() !== !!s.aggregate) out.push(`"${s.name}": averaging needs both a window and a method`);
    for (const [k, v] of [["window", s.window], ["heartbeat", s.heartbeat]])
      if (v.trim() && Number(v) <= 0) out.push(`"${s.name}": ${k} must be above 0`);
    if (s.value_map.trim() && !parseValueMap(s.value_map))
      out.push(`"${s.name}": write value names as 0 = idle, 1 = running`);
  }
  for (const c of draft.computed) {
    check(c.name);
    if (!c.sources.length) out.push(`"${c.name}" uses no datapoints`);
    if (!c.expression.trim()) out.push(`"${c.name}" has no expression`);
    if (c.round.trim() && !/^\d+$/.test(c.round.trim())) out.push(`"${c.name}": round must be a whole number`);
  }
  return out;
}

/** Draft -> connector `mappings`. Empty when the draft is the identity, unless
 *  `explicit` (needed when other mappings are kept beside the draft's). */
export function toMappings(draft: MappingDraft, datapoints: DatapointLike[], deviceId: string,
                           explicit = false): Mapping[] {
  if (!explicit && isIdentity(draft, datapoints)) return [];
  const byName = new Map(datapoints.map((d) => [d.name, d]));
  const out: Mapping[] = draft.sinks.map((s) => {
    const dp = byName.get(s.source);
    const name = s.name.trim();
    return {
      id: name,
      sources: { [name]: s.source },
      sinks: [{ sink_id: name, name, local_topic: sinkTopic(dp, name, deviceId), unit: s.unit.trim(),
        payload: s.payload, ...(s.semantic_id.trim() ? { semantic_id: s.semantic_id.trim() } : {}),
        transform: transformOf(s, dp?.unit ?? "") }],
    };
  });
  for (const c of draft.computed) {
    const name = c.name.trim();
    const transform: Transform = {};
    if (c.round.trim()) transform.round = Number(c.round);
    if (c.cast) transform.cast = c.cast;
    out.push({
      id: name,
      sources: Object.fromEntries(c.sources.map((dp) => [luaId(dp), dp])),
      transformation: `function aimc_main(s)\n  return { [${JSON.stringify(name)}] = (${c.expression.trim()}) }\nend\n`,
      // Next to the datapoints it is computed from (same topic folder as the first one).
      sinks: [{ sink_id: name, name, local_topic: sinkTopic(byName.get(c.sources[0]), name, deviceId), unit: c.unit.trim(),
        payload: "value-ts", transform: Object.keys(transform).length ? transform : null }],
    });
  }
  return out;
}

const EXPR = /^function aimc_main\(s\)\n {2}return \{ \[(".*")\] = \(([\s\S]*)\) \}\nend\n?$/;

/** Connector `mappings` -> draft, for editing a provisioned device. Lua that the
 *  dashboard did not write is kept as is and shown read-only (returned in `foreign`). */
export function fromMappings(mappings: Mapping[] | undefined, datapoints: DatapointLike[]):
    { draft: MappingDraft; foreign: Mapping[] } {
  if (!mappings?.length) return { draft: { sinks: datapoints.map(defaultSink), computed: [] }, foreign: [] };
  const sinks: SinkDraft[] = [], computed: ComputedDraft[] = [], foreign: Mapping[] = [];
  const str = (v: number | undefined) => (v === undefined || v === null ? "" : String(v));
  // The editor for computed values only has these; anything more is kept as it is.
  const simple = (s: MappingSink) => !s.semantic_id && (s.payload ?? "value-ts") === "value-ts"
    && Object.entries(s.transform ?? {}).every(([k, v]) => v === null || v === undefined || k === "round" || k === "cast");
  for (const m of mappings) {
    const match = m.transformation ? EXPR.exec(m.transformation) : null;
    if (m.transformation && match && m.sinks.length === 1 && simple(m.sinks[0])) {
      const t = m.sinks[0].transform ?? {};
      computed.push({ name: m.sinks[0].name, unit: m.sinks[0].unit ?? "", sources: Object.values(m.sources),
        expression: match[2], cast: t.cast ?? "", round: str(t.round) });
    } else if (!m.transformation && Object.keys(m.sources).length === 1 && m.sinks.length === 1) {
      const s = m.sinks[0], t = s.transform ?? {};
      sinks.push({ source: Object.values(m.sources)[0], name: s.name, unit: s.unit ?? t.sink_unit ?? "",
        scale: str(t.scale), offset: str(t.offset), round: str(t.round), cast: t.cast ?? "",
        deadband: str(t.deadband), payload: (s.payload as SinkDraft["payload"]) ?? "value-ts",
        min: str(t.min), max: str(t.max), out_of_range: t.out_of_range === "clamp" ? "clamp" : "drop",
        window: str(t.window), aggregate: t.aggregate ?? "", value_map: formatValueMap(t.value_map),
        heartbeat: str(t.heartbeat), semantic_id: s.semantic_id ?? "" });
    } else {
      foreign.push(m);
    }
  }
  return { draft: { sinks, computed }, foreign };
}

/** What a sink publishes for one example input, for the live preview. Mirrors the
 *  gateway's order (scale/offset, unit, range, round, value names, cast) for the units it can see. */
export function preview(s: SinkDraft, sourceUnit: string, input: number): string {
  let v = input;
  const scale = num(s.scale), offset = num(s.offset), round = num(s.round);
  if (scale !== undefined) v *= scale;
  if (offset !== undefined) v += offset;
  const conv = linear(sourceUnit.trim(), s.unit.trim());
  if (conv === null) return "unit conversion checked by the gateway";
  v = v * conv[0] + conv[1];
  const min = num(s.min), max = num(s.max);
  if ((min !== undefined && v < min) || (max !== undefined && v > max)) {
    if (s.out_of_range === "drop") return `${input} → not published`;
    v = min !== undefined && v < min ? min : max!;
  }
  if (round !== undefined) v = Number(v.toFixed(round));
  const valueMap = parseValueMap(s.value_map);
  if (valueMap) {
    const named = valueMap[String(v)] ?? valueMap["*"];
    return `${input} → ${named === undefined ? "not published" : named}`;
  }
  if (s.cast === "integer") v = Math.round(v);
  const shown = s.cast === "boolean" ? String(v !== 0) : String(Number(v.toPrecision(6)));
  return `${input} → ${shown}${s.unit ? " " + s.unit : ""}`;
}

// Common conversions for the preview only (factor, offset); the gateway has the full table.
const SI: Record<string, [string, number, number]> = {
  "°C": ["T", 1, 273.15], K: ["T", 1, 0], "°F": ["T", 5 / 9, 273.15 - 32 * 5 / 9],
  bar: ["p", 1e5, 0], mbar: ["p", 100, 0], kPa: ["p", 1e3, 0], Pa: ["p", 1, 0], MPa: ["p", 1e6, 0], psi: ["p", 6894.757293168, 0],
  mm: ["l", 1e-3, 0], m: ["l", 1, 0], cm: ["l", 1e-2, 0], in: ["l", 0.0254, 0],
  Wh: ["E", 3600, 0], kWh: ["E", 3.6e6, 0], J: ["E", 1, 0], kJ: ["E", 1e3, 0], MJ: ["E", 1e6, 0],
  W: ["P", 1, 0], kW: ["P", 1e3, 0], rpm: ["f", 1 / 60, 0], Hz: ["f", 1, 0],
  s: ["t", 1, 0], ms: ["t", 1e-3, 0], min: ["t", 60, 0], h: ["t", 3600, 0],
  "%": ["r", 0.01, 0], "1": ["r", 1, 0], Nm: ["M", 1, 0], kNm: ["M", 1e3, 0],
};

function linear(a: string, b: string): [number, number] | null {
  if (!a || !b || a === b) return [1, 0];
  const x = SI[a], y = SI[b];
  if (!x || !y || x[0] !== y[0]) return null;
  return [x[1] / y[1], (x[2] - y[2]) / y[1]];
}
