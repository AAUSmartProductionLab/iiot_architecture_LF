import { useEffect, useMemo, useRef, useState } from "react";
import { api, type ImportedDevice, type OpcuaNode } from "../api";
import { OpcuaBrowser } from "./OpcuaBrowser";
import { COMMON_DATATYPES, defaults, type Field, isPushed, PROTOCOLS, schemaFor } from "../protocols";
import { Modal } from "./Modal";
import { MappingEditor } from "./MappingEditor";
import { Button } from "./ui";
import { defaultSink, fromMappings, type Mapping, type MappingDraft, problems as mappingProblems, toMappings } from "../mapping";

const STEPS = ["Device", "Connection", "Datapoints", "Mapping", "Review"];

/** Matches the adapter's default (config_model._BaseConnector.interval = 2.0 s). */
const DEFAULT_INTERVAL_MS = 2000;
/** Lower bound to protect resource-constrained PLCs from being polled too hard. */
const MIN_INTERVAL_MS = 50;

/** One datapoint row in the wizard. `address` holds the protocol-specific fields. */
interface DpDraft {
  uid: number;
  name: string;
  datatype: string;
  unit: string;
  local_topic: string;
  /** True once the user typed a topic themselves, so renaming stops auto-filling it. */
  topicEdited: boolean;
  address: Record<string, string>;
  semantic_id: string;
  /** From an imported file, e.g. the comment of a PLC variable. */
  description?: string;
}

let nextUid = 1;

function newDatapoint(datatype: string, address: Record<string, string>): DpDraft {
  return { uid: nextUid++, name: "", datatype, unit: "", local_topic: "", topicEdited: false, address: { ...address },
    semantic_id: "" };
}

/** Validation message for one datapoint, or null when it is complete. */
function datapointProblem(dp: DpDraft, fields: Field[], all: DpDraft[]): string | null {
  const name = dp.name.trim();
  if (!name) return "name is required";
  if (all.some((o) => o.uid !== dp.uid && o.name.trim() === name)) return `duplicate name "${name}"`;
  const topic = dp.local_topic.trim();
  if (topic && all.some((o) => o.uid !== dp.uid && o.local_topic.trim() === topic))
    return `duplicate topic "${topic}"`;
  const missing = fields.find((f) => f.required && !(dp.address[f.key] ?? "").trim());
  if (missing) return `${missing.label} is required`;
  if ("symbol" in dp.address && !dp.address.symbol.trim() && !(dp.address.index_group && dp.address.index_offset))
    return "enter a symbol, or an index group and offset";
  return null;
}

const text = (v: unknown): string => (v === undefined || v === null ? "" : String(v));

/** Protocol fields of an imported connector as the form's strings. */
function fieldValues(fields: Field[], values: Record<string, unknown>): Record<string, string> {
  return Object.fromEntries(fields.map((f) => [f.key, f.key in values ? text(values[f.key]) : f.default ?? ""]));
}

async function toBase64(file: File): Promise<string> {
  const url = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
  return url.slice(url.indexOf(",") + 1);
}

const FORMATS: Record<ImportedDevice["format"], string> = {
  aas: "AAS", aasx: "AASX package", td: "Thing Description", "s7-db": "data block source", "s7-tags": "PLC tag table", csv: "CSV",
};

function FieldInput({
  field,
  value,
  onChange,
}: {
  field: Field;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div className="field">
      <label>
        {field.label}
        {field.required && <span className="req">*</span>}
      </label>
      {field.options ? (
        <select value={value} onChange={(e) => onChange(e.target.value)}>
          {field.options.map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
        </select>
      ) : (
        <input
          type={field.type === "number" ? "number" : "text"}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
      {field.hint && <span className="hint">{field.hint}</span>}
    </div>
  );
}

function coerce(fields: Field[], values: Record<string, string>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const f of fields) {
    const v = values[f.key];
    if (v === "" || v === undefined) continue;
    out[f.key] = f.type === "number" ? Number(v) : v;
  }
  return out;
}

/** True if any required field in the set is still blank. */
function missingRequired(fields: Field[], values: Record<string, string>): boolean {
  return fields.some((f) => f.required && !(values[f.key] ?? "").trim());
}

/** Auto device id tied to the gateway, e.g. "gw_901b0e_s7_a1b2c3".
 *  Must start with a letter (AAS id_short / AASd-002), hence the "gw_" prefix. */
function autoDeviceId(gatewayId: string, protocol: string): string {
  const gwToken = (gatewayId.split("-").pop() || gatewayId).replace(/[^A-Za-z0-9]/g, "");
  const proto = protocol.replace(/[^A-Za-z0-9]/g, "");
  const rand = Math.random().toString(36).slice(2, 8);
  return `gw_${gwToken}_${proto}_${rand}`;
}

/** Button that opens the add-connector wizard. */
export function AddConnectorForm({
  gatewayId,
  onDone,
}: {
  gatewayId: string;
  onDone: () => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button onClick={() => setOpen(true)}>+ Add connector</Button>
      {open && (
        <ConnectorWizard
          gatewayId={gatewayId}
          onClose={() => setOpen(false)}
          onDone={onDone}
        />
      )}
    </>
  );
}

function ConnectorWizard({
  gatewayId,
  onClose,
  onDone,
}: {
  gatewayId: string;
  onClose: () => void;
  onDone: () => void;
}) {
  const [step, setStep] = useState(0);
  const [protocol, setProtocol] = useState(PROTOCOLS[0].id);
  const schema = useMemo(() => schemaFor(protocol), [protocol]);

  const [ident, setIdent] = useState({ device_id: "", manufacturer: "", model: "", serial_number: "" });
  const [conn, setConn] = useState<Record<string, string>>(defaults(schema.connection));
  // Polling interval in ms (the adapter polls every datapoint once per interval).
  const [intervalMs, setIntervalMs] = useState(String(DEFAULT_INTERVAL_MS));
  const intervalNum = Number(intervalMs);
  const intervalOk = intervalMs.trim() !== "" && Number.isFinite(intervalNum) && intervalNum >= MIN_INTERVAL_MS;
  const datatypes = schema.datatypes.length ? schema.datatypes : COMMON_DATATYPES;
  const [dps, setDps] = useState<DpDraft[]>(() => [newDatapoint(datatypes[0], defaults(schema.datapoint))]);

  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  // After provisioning we poll the connector's status to give a surface-level
  // connect verdict instead of optimistically claiming success.
  const [phase, setPhase] = useState<"form" | "checking" | "done">("form");
  const [verdict, setVerdict] = useState<{ state: string; reason?: string | null } | null>(null);

  // Another protocol has other fields: start over with its defaults.
  const changeProtocol = (id: string) => {
    const next = schemaFor(id);
    setProtocol(id);
    setConn(defaults(next.connection));
    setDps([newDatapoint((next.datatypes.length ? next.datatypes : COMMON_DATATYPES)[0], defaults(next.datapoint))]);
    setMapping({ sinks: [], computed: [] });
    setKept([]);
    known.current.clear();
    setImported(null);
  };

  // Device id is optional: when left blank it is auto-named, tied to the gateway.
  const autoId = useMemo(() => autoDeviceId(gatewayId, protocol), [gatewayId, protocol]);
  const effectiveDeviceId = ident.device_id.trim() || autoId;

  const setIdentF = (k: keyof typeof ident) => (e: React.ChangeEvent<HTMLInputElement>) =>
    setIdent({ ...ident, [k]: e.target.value });
  const updateDp = (uid: number, patch: Partial<DpDraft>) =>
    setDps((list) =>
      list.map((d) => {
        if (d.uid !== uid) return d;
        const next = { ...d, ...patch };
        // Auto-fill local_topic from the name until the user edits the topic.
        if (patch.name !== undefined && !d.topicEdited) {
          next.local_topic = patch.name.trim() ? `devices/${patch.name.trim()}` : "";
        }
        return next;
      })
    );
  const updateAddr = (uid: number, key: string, v: string) =>
    setDps((list) => list.map((d) => (d.uid === uid ? { ...d, address: { ...d.address, [key]: v } } : d)));
  // A new datapoint starts from the previous one's datatype and address, since
  // consecutive datapoints on a device usually differ only in register/offset/node.
  const addDp = () =>
    setDps((list) => {
      const last = list[list.length - 1];
      return [...list, newDatapoint(last?.datatype ?? datatypes[0], last?.address ?? defaults(schema.datapoint))];
    });
  const removeDp = (uid: number) => setDps((list) => (list.length > 1 ? list.filter((d) => d.uid !== uid) : list));

  const addBrowsed = (node: OpcuaNode) => setDps(list => {
    if (!node.datatype || list.some(d => d.address.node_id === node.node_id)) return list;
    const base = node.name.replace(/[^A-Za-z0-9_]/g, "_") || "datapoint";
    let name = base;
    let suffix = 2;
    while (list.some(d => d.name === name)) name = `${base}_${suffix++}`;
    const dp = newDatapoint(node.datatype, { node_id: node.node_id });
    dp.name = name;
    dp.local_topic = `devices/${effectiveDeviceId}/${name}`;
    dp.topicEdited = true;
    const blank = list.findIndex(d => !d.name && !d.local_topic && (!d.address.node_id || d.address.node_id === "ns=2;s="));
    return blank >= 0 ? list.map((d, i) => i === blank ? dp : d) : [...list, dp];
  });

  // Import: a file fills in the whole form, which can then be edited as usual.
  const [imported, setImported] = useState<{ file: string; result: ImportedDevice } | null>(null);
  const [importing, setImporting] = useState(false);
  const [dbNumber, setDbNumber] = useState("");

  async function importFile(file: File) {
    setImporting(true);
    setMsg(null);
    try {
      const result = await api.importFile(effectiveDeviceId, await toBase64(file),
        dbNumber.trim() ? { db_number: Number(dbNumber) } : {});
      // An automatic id names the protocol, which only the file told us.
      const id = ident.device_id.trim() || autoDeviceId(gatewayId, result.connector.protocol);
      const c: ImportedDevice["connector"] = JSON.parse(
        JSON.stringify(result.connector).split(`"devices/${effectiveDeviceId}/`).join(`"devices/${id}/`));
      const next = schemaFor(c.protocol);
      setProtocol(c.protocol);
      setIdent({ device_id: id, manufacturer: result.identity.manufacturer ?? ident.manufacturer,
        model: result.identity.model ?? ident.model, serial_number: result.identity.serial_number ?? ident.serial_number });
      setConn(fieldValues(next.connection, c.connection));
      if (c.interval) setIntervalMs(String(Math.max(MIN_INTERVAL_MS, Math.round(c.interval * 1000))));
      setDps(c.datapoints.map((d) => ({ uid: nextUid++, name: d.name, datatype: d.datatype ?? next.datatypes[0],
        unit: d.unit ?? "", local_topic: d.local_topic ?? "", topicEdited: true,
        address: fieldValues(next.datapoint, d.address), semantic_id: d.semantic_id ?? "", description: d.description })));
      known.current.clear();
      if (c.mappings?.length) {
        const { draft, foreign } = fromMappings(c.mappings, c.datapoints);
        setMapping(draft);
        setKept(foreign);
        // A datapoint the file's mapping does not publish stays unpublished.
        c.datapoints.forEach((d) => known.current.add(d.name));
      } else {
        setMapping({ sinks: [], computed: [] });
        setKept([]);
      }
      setImported({ file: file.name, result });
    } catch (err) {
      setMsg({ kind: "err", text: String(err).replace(/^Error: \d+ [^—]*— /, "") });
    } finally {
      setImporting(false);
    }
  }

  const problems = dps.map((d) => datapointProblem(d, schema.datapoint, dps));

  // Each step starts at the top of the dialog, not where the previous one was scrolled to.
  useEffect(() => {
    document.querySelector(".modal-body")?.scrollTo({ top: 0 });
  }, [step]);

  // Interface mapping: one published value per datapoint by default (identity).
  const [mapping, setMapping] = useState<MappingDraft>({ sinks: [], computed: [] });
  // Mappings from an imported file that the editor cannot show (hand-written Lua).
  const [kept, setKept] = useState<Mapping[]>([]);
  const known = useRef(new Set<string>());
  const [liveValues, setLiveValues] = useState(false);
  const dpLike = dps.map((d) => ({ name: d.name.trim(), unit: d.unit.trim(), local_topic: d.local_topic.trim() }));
  // Keep the mapping in step with the datapoints: new ones get a default value,
  // removed ones lose theirs, edits to existing ones are kept.
  const syncMapping = () =>
    setMapping((m) => {
      const names = new Set(dpLike.map((d) => d.name));
      const current = m.sinks.filter((s) => names.has(s.source));
      const added = dpLike.filter((d) => !known.current.has(d.name) && !current.some((s) => s.source === d.name))
        .map(defaultSink);
      return { sinks: [...current, ...added],
        computed: m.computed.map((c) => ({ ...c, sources: c.sources.filter((n) => names.has(n)) })) };
    });
  const mappings = [...toMappings(mapping, dpLike, effectiveDeviceId, kept.length > 0), ...kept];

  const canNext =
    step === 1
      ? !missingRequired(schema.connection, conn) && intervalOk
      : step === 2
      ? problems.every((p) => p === null)
      : step === 3
      ? mappingProblems(mapping, dpLike).length === 0
      : true;
  const isLast = step === STEPS.length - 1;

  async function submit() {
    setBusy(true);
    setMsg(null);
    try {
      const res = (await api.provision({
        gateway_id: gatewayId,
        device_id: effectiveDeviceId,
        protocol,
        manufacturer: ident.manufacturer || undefined,
        model: ident.model || undefined,
        serial_number: ident.serial_number || undefined,
        connection: coerce(schema.connection, conn),
        interval: intervalNum / 1000, // backend/adapter use seconds
        datapoints: dps.map((d) => ({
          name: d.name.trim(),
          datatype: d.datatype,
          unit: d.unit.trim(),
          local_topic: d.local_topic.trim(),
          address: coerce(schema.datapoint, d.address),
          ...(d.semantic_id.trim() ? { semantic_id: d.semantic_id.trim() } : {}),
          ...(d.description ? { description: d.description } : {}),
        })),
        mappings,
        live_values: liveValues,
      })) as { connector?: { device_key?: string } };
      onDone();
      setPhase("checking");
      await pollConnection(res?.connector?.device_key ?? effectiveDeviceId);
    } catch (err) {
      setMsg({ kind: "err", text: String(err) });
      setBusy(false);
    }
  }

  // Poll the connector's live status for a few seconds for a connect verdict.
  async function pollConnection(deviceKey: string) {
    for (let i = 0; i < 8; i++) {
      await new Promise((r) => setTimeout(r, 1500));
      try {
        const all = await api.connectorStatus();
        const s = all.find((x) => x.gateway_id === gatewayId && x.device_key === deviceKey);
        if (s && (s.state === "connected" || s.state === "error")) {
          setVerdict({ state: s.state, reason: s.reason });
          setPhase("done");
          setBusy(false);
          return;
        }
      } catch {
        /* keep polling; transient errors are fine */
      }
    }
    setVerdict({ state: "pending" });
    setPhase("done");
    setBusy(false);
  }

  const footer =
    phase === "form" ? (
      <>
        <Button variant="ghost" onClick={step === 0 ? onClose : () => setStep(step - 1)} disabled={busy}>
          {step === 0 ? "Cancel" : "Back"}
        </Button>
        {isLast ? (
          <Button onClick={submit} disabled={busy}>
            {busy ? "Provisioning…" : "Provision"}
          </Button>
        ) : (
          <Button onClick={() => { if (step === 2) syncMapping(); setStep(step + 1); }} disabled={!canNext}>
            Next
          </Button>
        )}
      </>
    ) : (
      <Button onClick={onClose} disabled={phase === "checking"}>
        {phase === "checking" ? "Testing…" : "Close"}
      </Button>
    );

  if (phase !== "form") {
    return (
      <Modal title="Add connector" open onClose={onClose} footer={footer} width={620}>
        <ConnectionResult phase={phase} verdict={verdict} deviceId={effectiveDeviceId} />
      </Modal>
    );
  }

  return (
    <Modal title="Add connector" open onClose={onClose} footer={footer} width={620}>
      <div className="steps">
        {STEPS.map((s, i) => (
          <div key={s} className={`step ${i === step ? "active" : i < step ? "done" : ""}`}>
            <span className="step-no">Step {i + 1}</span>
            <span>{s}</span>
          </div>
        ))}
      </div>

      {step === 0 && (
        <div className="import-box">
          <p className="muted">
            Fill in the form from a file: an AAS (.aasx, .json), a W3C Thing Description, a TIA Portal data block
            source or tag table, or a CSV. Or continue without one.
          </p>
          <div className="field-grid">
            <div className="field">
              <label>File</label>
              <input type="file" accept=".aasx,.json,.jsonld,.db,.scl,.xlsx,.csv,.sdf,.txt" disabled={importing}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  e.target.value = ""; // the same file can be chosen again, e.g. with a DB number
                  if (file) void importFile(file);
                }} />
            </div>
            <div className="field">
              <label>DB number</label>
              <input type="number" value={dbNumber} onChange={(e) => setDbNumber(e.target.value)} />
              <span className="hint">Only for a data block source, which does not contain it. Enter it first.</span>
            </div>
          </div>
          {importing && <p className="muted">Reading the file…</p>}
          {imported && (
            <div className="msg ok">
              Read {imported.result.connector.datapoints.length} datapoint(s) from {imported.file} ({FORMATS[imported.result.format]}).
              {Object.keys(imported.result.connector.connection).length === 0 && " The file does not say where the device is: enter it in the next step."}
              {imported.result.warnings.map((w) => <div key={w}>Note: {w}</div>)}
            </div>
          )}
        </div>
      )}
      {step === 0 && (
        <div className="field-grid">
          <div className="field">
            <label>Protocol</label>
            <select value={protocol} onChange={(e) => changeProtocol(e.target.value)}>
              {PROTOCOLS.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
          </div>
          <div className="field">
            <label>Device id</label>
            <input value={ident.device_id} onChange={setIdentF("device_id")} placeholder={autoId} />
            <span className="hint">Optional — auto-named <code>{autoId}</code> if left blank</span>
          </div>
          <div className="field">
            <label>Manufacturer</label>
            <input value={ident.manufacturer} onChange={setIdentF("manufacturer")} />
          </div>
          <div className="field">
            <label>Model</label>
            <input value={ident.model} onChange={setIdentF("model")} />
          </div>
          <div className="field">
            <label>Serial</label>
            <input value={ident.serial_number} onChange={setIdentF("serial_number")} />
          </div>
        </div>
      )}

      {step === 1 && (
        <div className="field-grid">
          {schema.connection.map((f) => (
            <FieldInput key={f.key} field={f} value={conn[f.key] ?? ""} onChange={(v) => setConn({ ...conn, [f.key]: v })} />
          ))}
          {!isPushed(protocol) && <div className="field">
            <label>Polling interval (ms)</label>
            <input
              type="number"
              min={MIN_INTERVAL_MS}
              step={50}
              value={intervalMs}
              onChange={(e) => setIntervalMs(e.target.value)}
            />
            <span className={intervalOk ? "hint" : "hint dp-problem"}>
              {intervalOk
                ? "How often every datapoint is read. Shorter catches faster changes but loads the device more."
                : `Must be at least ${MIN_INTERVAL_MS} ms`}
            </span>
          </div>}
        </div>
      )}

      {step === 2 && (
        <div className="dp-list">
          {protocol === "opcua" && <OpcuaBrowser key={`${gatewayId}:${conn.endpoint_url}`}
            gatewayId={gatewayId} endpoint={conn.endpoint_url}
            selected={new Set(dps.map(d => d.address.node_id))} onAdd={addBrowsed} />}
          {dps.map((d, i) => (
            <div className="dp-card" key={d.uid}>
              <div className="dp-card-head">
                <span className="step-no">Datapoint {i + 1}</span>
                {/* Don't nag about a blank name on a fresh row; flag everything else. */}
                {problems[i] && d.name.trim() && <span className="dp-problem">{problems[i]}</span>}
                {dps.length > 1 && (
                  <Button variant="ghost" className="dp-remove" onClick={() => removeDp(d.uid)}>
                    Remove
                  </Button>
                )}
              </div>
              <div className="field-grid">
                <div className="field">
                  <label>Name<span className="req">*</span></label>
                  <input
                    value={d.name}
                    onChange={(e) => updateDp(d.uid, { name: e.target.value })}
                    placeholder="flow_rate"
                    autoFocus={i === dps.length - 1 && i > 0}
                  />
                </div>
                <div className="field">
                  <label>Datatype</label>
                  <select value={d.datatype} onChange={(e) => updateDp(d.uid, { datatype: e.target.value })}>
                    {(datatypes.includes(d.datatype) ? datatypes : [d.datatype, ...datatypes]).map((dt) => (
                      <option key={dt} value={dt}>{dt}</option>
                    ))}
                  </select>
                </div>
                <div className="field">
                  <label>Unit</label>
                  <input value={d.unit} onChange={(e) => updateDp(d.uid, { unit: e.target.value })} placeholder="m3/h" />
                </div>
                <div className="field">
                  <label>Local topic</label>
                  <input
                    value={d.local_topic}
                    onChange={(e) => updateDp(d.uid, { local_topic: e.target.value, topicEdited: true })}
                    placeholder="devices/zone1/flow"
                  />
                </div>
                {schema.datapoint.map((f) => (
                  <FieldInput key={f.key} field={f} value={d.address[f.key] ?? ""} onChange={(v) => updateAddr(d.uid, f.key, v)} />
                ))}
                <div className="field">
                  <label>Semantic ID</label>
                  <input value={d.semantic_id} onChange={(e) => updateDp(d.uid, { semantic_id: e.target.value })}
                    placeholder="0173-1#02-…" />
                  <span className="hint">What the value means: ECLASS, IEC CDD or a web address. Optional</span>
                </div>
              </div>
            </div>
          ))}
          <Button variant="ghost" onClick={addDp}>
            + Add datapoint
          </Button>
        </div>
      )}

      {step === 3 && (
        <>
          <MappingEditor draft={mapping} onChange={setMapping} datapoints={dpLike} deviceId={effectiveDeviceId} />
          {kept.length > 0 && (
            <p className="muted">
              Also from the file, unchanged: {kept.flatMap((m) => m.sinks.map((sk) => sk.name)).join(", ")}.
            </p>
          )}
          <label className="check-row">
            <input type="checkbox" checked={liveValues} onChange={(e) => setLiveValues(e.target.checked)} />
            Also write the values into the device's AAS, for clients that only read submodels
          </label>
        </>
      )}

      {step === 4 && (
        <div className="wizard-review">
          <dl className="kv">
            <dt>Protocol</dt><dd>{schema.label}</dd>
            <dt>Device id</dt>
            <dd>
              {effectiveDeviceId}
              {!ident.device_id.trim() && <span className="muted"> (auto)</span>}
            </dd>
            {ident.manufacturer && (<><dt>Manufacturer</dt><dd>{ident.manufacturer}</dd></>)}
            {ident.model && (<><dt>Model</dt><dd>{ident.model}</dd></>)}
            {ident.serial_number && (<><dt>Serial</dt><dd>{ident.serial_number}</dd></>)}
            {schema.connection.map((f) => (
              <DtDd key={f.key} k={f.label} v={conn[f.key]} />
            ))}
            {!isPushed(protocol) && <><dt>Polling interval</dt><dd>{intervalNum} ms</dd></>}
            {liveValues && <><dt>Live values in the AAS</dt><dd>yes</dd></>}
          </dl>
          <table className="dp-review">
            <thead>
              <tr>
                <th>Datapoint</th>
                <th>Type</th>
                <th>Unit</th>
                <th>Local topic</th>
                <th>Address</th>
              </tr>
            </thead>
            <tbody>
              {dps.map((d) => (
                <tr key={d.uid}>
                  <td>{d.name}</td>
                  <td>{d.datatype}</td>
                  <td>{d.unit || "—"}</td>
                  <td><code>{d.local_topic || "—"}</code></td>
                  <td>
                    {schema.datapoint
                      .filter((f) => d.address[f.key])
                      .map((f) => `${f.label}: ${d.address[f.key]}`)
                      .join(", ")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {mappings.length > 0 ? (
            <table className="dp-review">
              <thead><tr><th>Published</th><th>From</th><th>Unit</th><th>Topic</th></tr></thead>
              <tbody>
                {mappings.flatMap((m) => m.sinks.map((sk) => (
                  <tr key={sk.local_topic}>
                    <td>{sk.name}</td>
                    <td>{m.transformation ? "computed: " : ""}{Object.values(m.sources).join(", ")}</td>
                    <td>{sk.unit || "—"}</td>
                    <td><code>{sk.local_topic}</code></td>
                  </tr>
                )))}
              </tbody>
            </table>
          ) : (
            <p className="muted">Every datapoint is published as read.</p>
          )}
        </div>
      )}

      {msg && <div className={`msg ${msg.kind}`}>{msg.text}</div>}
    </Modal>
  );
}

function DtDd({ k, v }: { k: string; v: string }) {
  if (!v) return null;
  return (
    <>
      <dt>{k}</dt>
      <dd>{v}</dd>
    </>
  );
}

function ConnectionResult({
  phase,
  verdict,
  deviceId,
}: {
  phase: "checking" | "done";
  verdict: { state: string; reason?: string | null } | null;
  deviceId: string;
}) {
  if (phase === "checking") {
    return (
      <p>
        Provisioned <strong>{deviceId}</strong>. Testing connection to the endpoint…
      </p>
    );
  }
  if (verdict?.state === "connected") {
    return (
      <div className="msg ok">
        Connected ✓ — <strong>{deviceId}</strong> reached its endpoint.
      </div>
    );
  }
  if (verdict?.state === "error") {
    return (
      <div className="msg err">
        Provisioned, but failed to connect: <strong>{verdict.reason || "unknown error"}</strong>. See
        the Logs tab for details.
      </div>
    );
  }
  return (
    <div className="msg">
      Provisioned <strong>{deviceId}</strong>. Connection status isn't available yet — check the Logs
      tab.
    </div>
  );
}
