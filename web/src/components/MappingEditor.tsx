import {
  AGGREGATES, CASTS, type ComputedDraft, type DatapointLike, defaultSink, luaId, type MappingDraft, preview,
  problems, sinkTopic, type SinkDraft, UNIT_SUGGESTIONS,
} from "../mapping";
import { Button } from "./ui";

/** Edits what the gateway publishes for a device: per datapoint a name, unit
 *  conversion, scaling, rounding, cast, deadband and payload; plus values computed
 *  from several datapoints. Saved as the device's interface mapping (PIMC). */
export function MappingEditor({
  draft,
  onChange,
  datapoints,
  deviceId,
}: {
  draft: MappingDraft;
  onChange: (d: MappingDraft) => void;
  datapoints: DatapointLike[];
  deviceId: string;
}) {
  const byName = new Map(datapoints.map((d) => [d.name, d]));
  const setSink = (i: number, patch: Partial<SinkDraft>) =>
    onChange({ ...draft, sinks: draft.sinks.map((s, j) => (j === i ? { ...s, ...patch } : s)) });
  const addSink = (source: string) => {
    const dp = byName.get(source);
    if (!dp) return;
    const base = `${dp.name}_2`;
    onChange({ ...draft, sinks: [...draft.sinks, { ...defaultSink(dp), name: base }] });
  };
  const removeSink = (i: number) => onChange({ ...draft, sinks: draft.sinks.filter((_, j) => j !== i) });
  const setComputed = (i: number, patch: Partial<ComputedDraft>) =>
    onChange({ ...draft, computed: draft.computed.map((c, j) => (j === i ? { ...c, ...patch } : c)) });
  const addComputed = () =>
    onChange({ ...draft, computed: [...draft.computed, { name: "", unit: "", sources: [], expression: "",
      cast: "", round: "" }] });
  const issues = problems(draft, datapoints);

  return (
    <div className="dp-list">
      <datalist id="unit-suggestions">
        {UNIT_SUGGESTIONS.map((u) => <option key={u} value={u} />)}
      </datalist>
      <p className="muted mapping-intro">
        What the gateway publishes. Leave everything as it is to publish each datapoint as read.
        Changes are applied in this order: scale and offset, unit conversion, valid
        range, averaging, rounding, value names, type, deadband.
      </p>
      {draft.sinks.map((s, i) => {
        const dp = byName.get(s.source);
        const sourceUnit = dp?.unit ?? "";
        const first = draft.sinks.findIndex((o) => o.source === s.source) === i;
        return (
          <div className="dp-card" key={`${s.source}-${i}`}>
            <div className="dp-card-head">
              <span className="step-no">From <code>{s.source}</code>{sourceUnit ? ` (${sourceUnit})` : ""}</span>
              {changes(s, sourceUnit) && (
                <span className="muted">e.g. {preview(s, sourceUnit, s.value_map.trim() ? 1 : 100)}</span>
              )}
              {first ? (
                <Button variant="ghost" className="dp-remove" onClick={() => addSink(s.source)}>
                  + Another value
                </Button>
              ) : (
                <Button variant="ghost" className="dp-remove" onClick={() => removeSink(i)}>Remove</Button>
              )}
            </div>
            <div className="field-grid mapping-grid">
              <Text label="Publish as" value={s.name} onChange={(v) => setSink(i, { name: v })} />
              <Text label="Unit" value={s.unit} list="unit-suggestions" onChange={(v) => setSink(i, { unit: v })}
                hint={sourceUnit && s.unit && s.unit !== sourceUnit ? `converted from ${sourceUnit}` : undefined} />
              <Text label="Scale" value={s.scale} placeholder="1" onChange={(v) => setSink(i, { scale: v })} />
              <Text label="Offset" value={s.offset} placeholder="0" onChange={(v) => setSink(i, { offset: v })} />
              <Text label="Round (decimals)" value={s.round} onChange={(v) => setSink(i, { round: v })} />
              <Select label="Type" value={s.cast} options={CASTS} onChange={(v) => setSink(i, { cast: v })} />
              <Text label="Deadband" value={s.deadband} placeholder="any change"
                onChange={(v) => setSink(i, { deadband: v })} />
              <Select label="Payload" value={s.payload} options={["value-ts", "value"]}
                labels={{ "value-ts": "{value, ts}", value: "bare value" }}
                onChange={(v) => setSink(i, { payload: v as SinkDraft["payload"] })} />
            </div>
            <details className="mapping-more" open={hasMore(s) || undefined}>
              <summary>Valid range, averaging, value names, meaning</summary>
              <div className="field-grid mapping-grid">
                <Text label="Minimum" value={s.min} onChange={(v) => setSink(i, { min: v })} />
                <Text label="Maximum" value={s.max} onChange={(v) => setSink(i, { max: v })} />
                <Select label="Outside the range" value={s.out_of_range} options={["drop", "clamp"]}
                  labels={{ drop: "do not publish", clamp: "limit to the range" }}
                  onChange={(v) => setSink(i, { out_of_range: v as SinkDraft["out_of_range"] })} />
                <Text label="Repeat after (s)" value={s.heartbeat} placeholder="never"
                  onChange={(v) => setSink(i, { heartbeat: v })} hint="also when unchanged" />
                <Select label="Aggregate" value={s.aggregate} options={AGGREGATES} labels={{ "": "every value" }}
                  onChange={(v) => setSink(i, { aggregate: v })} />
                <Text label="Window (s)" value={s.window} onChange={(v) => setSink(i, { window: v })} />
                <div className="mapping-wide">
                  <Text label="Value names" value={s.value_map} placeholder="0 = idle, 1 = running, * = unknown"
                    onChange={(v) => setSink(i, { value_map: v })} />
                </div>
                <div className="mapping-wide">
                  <Text label="Semantic ID" value={s.semantic_id} placeholder="0173-1#02-…"
                    onChange={(v) => setSink(i, { semantic_id: v })} hint="ECLASS or IEC CDD identifier, or a web address" />
                </div>
              </div>
            </details>
            <span className="mapping-topic">Topic <code>{sinkTopic(dp, s.name.trim(), deviceId)}</code></span>
          </div>
        );
      })}

      {draft.computed.map((c, i) => (
        <div className="dp-card" key={`computed-${i}`}>
          <div className="dp-card-head">
            <span className="step-no">Computed value</span>
            <Button variant="ghost" className="dp-remove"
              onClick={() => onChange({ ...draft, computed: draft.computed.filter((_, j) => j !== i) })}>
              Remove
            </Button>
          </div>
          <div className="field-grid mapping-grid">
            <Text label="Publish as" value={c.name} onChange={(v) => setComputed(i, { name: v })} />
            <Text label="Unit" value={c.unit} list="unit-suggestions" onChange={(v) => setComputed(i, { unit: v })} />
            <Text label="Round (decimals)" value={c.round} onChange={(v) => setComputed(i, { round: v })} />
            <Select label="Type" value={c.cast} options={CASTS} onChange={(v) => setComputed(i, { cast: v })} />
          </div>
          <div className="field">
            <label>Uses</label>
            <div className="chip-row">
              {datapoints.map((d) => (
                <label key={d.name} className="chip">
                  <input type="checkbox" checked={c.sources.includes(d.name)}
                    onChange={(e) => setComputed(i, { sources: e.target.checked
                      ? [...c.sources, d.name] : c.sources.filter((n) => n !== d.name) })} />
                  {d.name}
                </label>
              ))}
            </div>
          </div>
          <div className="field">
            <label>Expression (Lua)</label>
            <input value={c.expression} onChange={(e) => setComputed(i, { expression: e.target.value })}
              placeholder={c.sources.length >= 2
                ? `(s.${luaId(c.sources[0])} + s.${luaId(c.sources[1])}) / 2` : "s.a * 2"} />
            <span className="hint">
              Datapoints are <code>{c.sources.map((n) => `s.${luaId(n)}`).join(", ") || "s.<name>"}</code>.
              Evaluated each time one of them changes, once all have a value. The gateway checks the expression.
            </span>
          </div>
          <span className="mapping-topic">
            Topic <code>{sinkTopic(byName.get(c.sources[0]), c.name.trim(), deviceId)}</code>
          </span>
        </div>
      ))}

      <Button variant="ghost" onClick={addComputed}>+ Computed value</Button>
      {issues.length > 0 && <div className="msg err">{issues.join("; ")}</div>}
    </div>
  );
}

/** True when the sink changes the value, so a preview is worth showing. */
function changes(s: SinkDraft, sourceUnit: string): boolean {
  return [s.scale, s.offset, s.round, s.min, s.max, s.value_map].some((v) => v.trim() !== "") || s.cast !== ""
    || (s.unit.trim() !== "" && s.unit.trim() !== sourceUnit.trim());
}

function hasMore(s: SinkDraft): boolean {
  return [s.min, s.max, s.window, s.aggregate, s.value_map, s.heartbeat, s.semantic_id].some((v) => v.trim() !== "");
}

function Text({ label, value, onChange, placeholder, hint, list }: {
  label: string; value: string; onChange: (v: string) => void; placeholder?: string; hint?: string; list?: string;
}) {
  return (
    <div className="field">
      <label>{label}</label>
      <input value={value} placeholder={placeholder} list={list} onChange={(e) => onChange(e.target.value)} />
      {hint && <span className="hint">{hint}</span>}
    </div>
  );
}

function Select({ label, value, options, onChange, labels }: {
  label: string; value: string; options: string[]; onChange: (v: string) => void; labels?: Record<string, string>;
}) {
  return (
    <div className="field">
      <label>{label}</label>
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((o) => <option key={o} value={o}>{labels?.[o] ?? (o || "as read")}</option>)}
      </select>
    </div>
  );
}
