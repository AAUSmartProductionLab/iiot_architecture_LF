import { useState } from "react";
import { api } from "../api";
import type { ConnectorStatus, Device, Measurement } from "../types";
import { fromMappings, type MappingDraft, problems as mappingProblems, toMappings } from "../mapping";
import { isPushed } from "../protocols";
import { MappingEditor } from "./MappingEditor";
import { Modal } from "./Modal";
import { Badge, Button, ConnState } from "./ui";

/** Extract a human-readable value from a JSONB measurement value. */
function fmtValue(v: unknown): string {
  if (v === null || v === undefined) return "—";
  if (typeof v === "object" && !Array.isArray(v)) {
    const obj = v as Record<string, unknown>;
    if ("value" in obj && obj.value !== null && obj.value !== undefined) {
      return String(obj.value);
    }
    return JSON.stringify(v);
  }
  return String(v);
}

export function DeviceList({
  devices,
  measurements = [],
  statuses = [],
  onChanged,
}: {
  devices: Device[];
  measurements?: Measurement[];
  statuses?: ConnectorStatus[];
  onChanged?: () => void;
}) {
  const mIndex = new Map(measurements.map((m) => [`${m.device}|${m.datapoint}`, m]));
  const sIndex = new Map(statuses.map((s) => [`${s.gateway_id}|${s.device_key}`, s]));
  const [pending, setPending] = useState<Device | null>(null);
  const [editing, setEditing] = useState<Device | null>(null);

  return (
    <div className="card">
      <div className="section-head">
        <h2>Connected devices ({devices.length})</h2>
      </div>

      {devices.length === 0 ? (
        <p className="muted">No devices provisioned yet.</p>
      ) : (
        <div className="card-grid">
          {devices.map((d) => {
            const sysId = d.gateway_serial ? `${d.gateway_serial}_${d.device_key}` : null;
            const status = sIndex.get(`${d.gateway_id}|${d.device_key}`);
            return (
              <div className="device-card" key={d.device_aas_id ?? `${d.gateway_id}-${d.device_key}`}>
                <div className="dc-head">
                  <div>
                    <div className="dc-title">{d.device_id ?? d.device_key}</div>
                    <div className="dc-sub muted">{d.gateway_id}</div>
                  </div>
                  <Badge tone="accent">{d.protocol ?? "—"}</Badge>
                </div>
                <div className="row-actions">
                  <ConnState state={status?.state} reason={status?.reason} />
                  <span className="muted">
                    {isPushed(d.protocol) ? "sent by the device" : `polls every ${Math.round((d.interval ?? 2) * 1000)} ms`}
                    {d.live_values ? ", live in the AAS" : ""}
                  </span>
                </div>

                <div className="dc-points">
                  {d.datapoints.length === 0 && <span className="muted">no datapoints</span>}
                  {/* With an interface mapping the stored values are the published ones. */}
                  {(d.mappings?.length
                    ? d.mappings.flatMap((m) => m.sinks.map((sk) => ({ name: sk.name, unit: sk.unit })))
                    : d.datapoints
                  ).map((p) => {
                    const m = sysId ? mIndex.get(`${sysId}|${p.name}`) : undefined;
                    return (
                      <div className="dc-point" key={p.name}>
                        <code>{p.name}{p.unit ? ` (${p.unit})` : ""}</code>
                        {m && m.value !== null ? (
                          <strong>{fmtValue(m.value)}{m.unit ? ` ${m.unit}` : ""}</strong>
                        ) : (
                          <span className="muted">no data</span>
                        )}
                      </div>
                    );
                  })}
                </div>

                <div className="dc-foot">
                  <Button variant="ghost" onClick={() => setEditing(d)}>
                    Mapping{d.mappings?.length ? ` (${d.mappings.length})` : ""}
                  </Button>
                  <Button variant="danger" onClick={() => setPending(d)}>
                    Delete
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {editing && (
        <MappingDialog
          device={editing}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            onChanged?.();
          }}
        />
      )}

      <DeleteDialog
        device={pending}
        onClose={() => setPending(null)}
        onDeleted={() => {
          setPending(null);
          onChanged?.();
        }}
      />
    </div>
  );
}

function DeleteDialog({
  device,
  onClose,
  onDeleted,
}: {
  device: Device | null;
  onClose: () => void;
  onDeleted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  async function confirm() {
    if (!device) return;
    setBusy(true);
    setErr(null);
    try {
      await api.deprovision(device.gateway_id, device.device_key);
      onDeleted();
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(false);
    }
  }

  const footer = (
    <>
      <Button variant="ghost" onClick={onClose} disabled={busy}>
        Cancel
      </Button>
      <Button variant="danger" onClick={confirm} disabled={busy}>
        {busy ? "Deleting…" : "Delete connector"}
      </Button>
    </>
  );

  return (
    <Modal title="Delete connector" open={!!device} onClose={onClose} footer={footer} width={460}>
      {device && (
        <p>
          Remove <strong>{device.device_id ?? device.device_key}</strong> from{" "}
          <code>{device.gateway_id}</code>? This stops its adapter and deletes its
          Asset Administration Shell.
        </p>
      )}
      {err && <div className="msg err">{err}</div>}
    </Modal>
  );
}

/** Edit the interface mapping of a provisioned device and re-provision it. */
function MappingDialog({ device, onClose, onSaved }: { device: Device; onClose: () => void; onSaved: () => void }) {
  const datapoints = device.datapoints.map((p) => ({ name: p.name, unit: p.unit ?? "", local_topic: p.local_topic ?? "" }));
  const initial = fromMappings(device.mappings, datapoints);
  const [draft, setDraft] = useState<MappingDraft>(initial.draft);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [liveValues, setLiveValues] = useState(!!device.live_values);
  const deviceId = device.device_id ?? device.device_key;
  const issues = mappingProblems(draft, datapoints);

  async function save() {
    setBusy(true);
    setErr(null);
    try {
      // Mappings the dashboard can't edit (hand-written Lua, several sinks) are kept as they are.
      const mappings = initial.foreign.length
        ? [...toMappings(draft, datapoints, deviceId, true), ...initial.foreign]
        : toMappings(draft, datapoints, deviceId);
      await api.provision({
        gateway_id: device.gateway_id,
        device_id: deviceId,
        protocol: device.protocol ?? "",
        connection: device.connection ?? {},
        interval: device.interval ?? undefined,
        datapoints: device.datapoints as unknown as Record<string, unknown>[],
        mappings,
        live_values: liveValues,
        manufacturer: device.manufacturer ?? undefined,
        model: device.model ?? undefined,
        serial_number: device.serial_number ?? undefined,
      });
      onSaved();
    } catch (e) {
      setErr(String(e));
    } finally {
      setBusy(false);
    }
  }

  const footer = (
    <>
      <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
      <Button onClick={save} disabled={busy || issues.length > 0}>{busy ? "Saving…" : "Save and restart adapter"}</Button>
    </>
  );
  return (
    <Modal title={`Interface mapping: ${deviceId}`} open onClose={onClose} footer={footer} width={760}>
      <MappingEditor draft={draft} onChange={(d) => { setDraft(d); setErr(null); }}
        datapoints={datapoints} deviceId={deviceId} />
      <label className="check-row">
        <input type="checkbox" checked={liveValues} onChange={(e) => setLiveValues(e.target.checked)} />
        Also write the values into the device's AAS
      </label>
      {initial.foreign.length > 0 && (
        <p className="muted">
          Also kept unchanged: {initial.foreign.map((m) => m.sinks.map((sk) => sk.name).join(", ")).join("; ")}
          {" "}(written outside the dashboard).
        </p>
      )}
      {err && <div className="msg err">{err}</div>}
    </Modal>
  );
}
