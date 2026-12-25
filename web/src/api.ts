import type { AasBundle, ConnectorStatus, Device, Gateway, Measurement } from "./types";
import type { Mapping } from "./mapping";

// The orchestrator runs on the same machine that serves the dashboard, so by
// default talk to the host the page was loaded from. (A fixed localhost only
// worked in a browser on the edge server itself.) VITE_API_BASE overrides it.
export const BASE =
  (import.meta.env.VITE_API_BASE as string | undefined) ||
  `${window.location.protocol}//${window.location.hostname}:8000`;

/** Readable text of a FastAPI error body: its `detail` string, or the messages of a
 *  validation error list (e.g. a rejected unit or Lua expression), else the raw text. */
export function errorDetail(text: string): string {
  try {
    const detail = JSON.parse(text)?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length)
      return detail.map((d) => String(d?.msg ?? JSON.stringify(d)).replace(/^Value error, /, "")).join("; ");
  } catch {
    /* not JSON */
  }
  return text;
}

async function req<T>(path: string, opts?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText}${text ? ` — ${errorDetail(text)}` : ""}`);
  }
  return (await res.json()) as T;
}

export interface ProvisionPayload {
  gateway_id: string;
  device_id: string;
  protocol: string;
  connection: Record<string, unknown>;
  /** Polling interval in seconds (adapter default 2.0). */
  interval?: number;
  datapoints: Record<string, unknown>[];
  /** Interface mapping (docs/interface-mapping.md); empty = publish every datapoint as read. */
  mappings?: Mapping[];
  manufacturer?: string;
  model?: string;
  serial_number?: string;
  /** Also write the published values into the device's AAS (docs/live-values.md). */
  live_values?: boolean;
}

/** What the server made of a file that describes a device. */
export interface ImportedDevice {
  format: "aas" | "aasx" | "td" | "s7-db" | "s7-tags" | "csv";
  connector: {
    device_id: string;
    protocol: string;
    /** Empty for PLC exports, which do not say where the PLC is. */
    connection: Record<string, unknown>;
    interval?: number;
    datapoints: { name: string; datatype?: string; unit?: string; local_topic?: string; description?: string;
      semantic_id?: string; address: Record<string, unknown> }[];
    mappings?: Mapping[];
  };
  identity: { manufacturer?: string; model?: string; serial_number?: string };
  warnings: string[];
}

export interface OpcuaNode {
  node_id: string;
  name: string;
  node_class: string;
  datatype: string | null;
  type_label: string;
  selectable: boolean;
}

export interface OpcuaPage {
  nodes: OpcuaNode[];
  next_offset: number | null;
  limit_reached: boolean;
}

export const api = {
  browseOpcua: (gatewayId: string, endpoint: string, nodeId: string, offset = 0) =>
    req<OpcuaPage>(`/api/gateways/${encodeURIComponent(gatewayId)}/opcua/browse`, {
      method: "POST", body: JSON.stringify({ endpoint_url: endpoint, node_id: nodeId, offset }),
    }),
  serverInfo: () => req<{ server_ip: string }>("/api/server-info"),
  gateways: () => req<Gateway[]>("/api/gateways"),
  devices: () => req<Device[]>("/api/devices"),
  gatewayAas: (id: string) =>
    req<AasBundle>(`/api/gateways/${encodeURIComponent(id)}/aas`),
  aasById: (aasId: string) =>
    req<AasBundle>(`/api/aas?id=${encodeURIComponent(aasId)}`),
  measurementsLatest: () => req<Measurement[]>("/api/measurements/latest"),
  registerGateway: (ip: string, port: number) =>
    req("/api/gateways/register", {
      method: "POST",
      body: JSON.stringify({ ip, port }),
    }),
  configureGateway: (id: string, serverBridgeIp?: string, unsPrefix?: string) =>
    req(`/api/gateways/${encodeURIComponent(id)}/configure`, {
      method: "POST",
      body: JSON.stringify({
        ...(serverBridgeIp ? { server_bridge_ip: serverBridgeIp } : {}),
        ...(unsPrefix ? { uns_prefix: unsPrefix } : {}),
      }),
    }),
  provision: (payload: ProvisionPayload) =>
    req("/api/provision", { method: "POST", body: JSON.stringify(payload) }),
  importFile: (deviceId: string, contentBase64: string, options: { db_number?: number; interface?: string }) =>
    req<ImportedDevice>("/api/import", {
      method: "POST",
      body: JSON.stringify({ device_id: deviceId, content_base64: contentBase64, ...options }),
    }),
  thingDescriptionUrl: (aasId: string) => `${BASE}/api/aas/td?id=${encodeURIComponent(aasId)}`,
  deprovision: (gatewayId: string, deviceKey: string) =>
    req(
      `/api/gateways/${encodeURIComponent(gatewayId)}/connectors/${encodeURIComponent(deviceKey)}`,
      { method: "DELETE" }
    ),
  connectorStatus: () => req<ConnectorStatus[]>("/api/connectors/status"),
  connectorLogs: (gatewayId: string, deviceKey: string, tail = 1000) =>
    req<{ device_key: string; logs: string }>(
      `/api/gateways/${encodeURIComponent(gatewayId)}/connectors/${encodeURIComponent(
        deviceKey
      )}/logs?tail=${tail}`
    ),
  gatewayLogs: (gatewayId: string, target: "agent" | "broker", tail = 1000) =>
    req<{ target: string; logs: string }>(
      `/api/gateways/${encodeURIComponent(gatewayId)}/logs/${target}?tail=${tail}`
    ),
};
