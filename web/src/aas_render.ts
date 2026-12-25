// Parse BaSyx submodel JSON into friendly view models for the AAS Explorer.

type SME = any;

const byId = (elems: SME[] | undefined, id: string): SME | undefined =>
  (elems || []).find((e) => e.idShort === id);

const propVal = (e: SME | undefined): string =>
  e?.value !== undefined && e?.value !== null ? String(e.value) : "";

const mlpVal = (e: SME | undefined): string =>
  Array.isArray(e?.value) ? e.value[0]?.text ?? "" : propVal(e);

const submodel = (submodels: SME[], idShort: string): SME | undefined =>
  (submodels || []).find((s) => s.idShort === idShort);

const formsOf = (aff: SME): Record<string, string> => {
  const forms = byId(aff.value, "forms");
  return Object.fromEntries((forms?.value || []).map((f: SME) => [f.idShort, propVal(f)]));
};

export interface Nameplate {
  manufacturer: string;
  product: string;
  serial: string;
}
export function nameplate(submodels: SME[]): Nameplate | null {
  const sm = submodel(submodels, "Nameplate");
  if (!sm) return null;
  const els = sm.submodelElements;
  return {
    manufacturer: mlpVal(byId(els, "ManufacturerName")),
    product: mlpVal(byId(els, "ManufacturerProductDesignation")),
    serial: propVal(byId(els, "SerialNumber")),
  };
}

export interface Software {
  firmware: string;
  components: { name: string; version: string }[];
}
export function software(submodels: SME[]): Software | null {
  const sm = submodel(submodels, "SoftwareNameplate");
  if (!sm) return null;
  const els: SME[] = sm.submodelElements || [];
  return {
    firmware: propVal(byId(els, "FirmwareVersion")),
    components: els
      .filter((e) => e.idShort?.startsWith("SoftwareNameplateInstance"))
      .map((c) => ({ name: propVal(byId(c.value, "Name")), version: propVal(byId(c.value, "Version")) })),
  };
}

export interface Datapoint {
  name: string;
  type: string;
  unit: string;
  /** Where the value is in a JSON payload, e.g. "/meters/0/power"; empty for {value, ts}. */
  path: string;
  forms: Record<string, string>;
}

/** The schema of the value inside a payload: `value` of {value, ts}, else the one nested value. */
function valueSchema(aff: SME): { schema: SME; path: string } {
  let schema = aff, path = "";
  for (;;) {
    const members: SME[] = byId(schema.value, "properties")?.value || [];
    const own = byId(members, "value");
    if (own && byId(members, "ts")) return { schema: own, path };
    const next = members.length === 1 ? members[0] : members.length ? undefined : byId(schema.value, "items");
    if (!next) return { schema, path };
    path += `/${propVal(byId(next.value, "key")) || (next.idShort === "items" ? "*" : next.idShort)}`;
    schema = next;
  }
}

export interface Interface {
  idShort: string;
  protocol: string;
  title: string;
  base: string;
  datapoints: Datapoint[];
  actions: { name: string; forms: Record<string, string> }[];
}
export function interfaces(submodels: SME[]): Interface[] {
  const sm = submodel(submodels, "AssetInterfacesDescription");
  if (!sm) return [];
  return (sm.submodelElements || []).map((iface: SME) => {
    const ep = byId(iface.value, "EndpointMetadata");
    const im = byId(iface.value, "InteractionMetadata");
    const props = im ? byId(im.value, "properties") : undefined;
    const actions = im ? byId(im.value, "actions") : undefined;
    return {
      idShort: iface.idShort,
      protocol: iface.idShort.replace(/^Interface/, ""),
      title: propVal(byId(iface.value, "title")),
      base: ep ? propVal(byId(ep.value, "base")) : "",
      datapoints: (props?.value || []).map((aff: SME) => {
        const { schema, path } = valueSchema(aff);
        return {
          name: propVal(byId(aff.value, "key")) || aff.idShort,
          type: propVal(byId(schema.value, "type")),
          unit: propVal(byId(schema.value, "unit")),
          path,
          forms: formsOf(aff),
        };
      }),
      actions: (actions?.value || []).map((a: SME) => ({
        name: propVal(byId(a.value, "key")) || a.idShort,
        forms: formsOf(a),
      })),
    };
  });
}

export interface MappingRow {
  sources: string[];   // "InterfaceS7/torque_raw"
  sink: string;        // idShort of the MQTT property
  transform: string;   // "scale 0.01, °F→°C, round 2" or "Lua" or "as read"
  payload: string;
}
// Protocol Interface Mapping Configuration: what the gateway does between the AID's
// source interface and its MQTT interface (docs/interface-mapping.md).
export function mappings(submodels: SME[]): MappingRow[] {
  const sm = submodel(submodels, "ProtocolInterfaceMappingConfiguration");
  const configs = byId(sm?.submodelElements, "MappingConfigurations")?.value || [];
  const keys = (ref: SME): string[] => (ref?.value?.keys || []).map((k: SME) => String(k.value));
  return configs.flatMap((c: SME) => {
    const sources = (byId(c.value, "Sources")?.value || []).map((s: SME) => {
      const k = keys(byId(s.value, "Source"));
      return k.length > 1 ? `${k[1]}/${k[k.length - 1]}` : "?";
    });
    const lua = !!byId(c.value, "Transformation");
    return (byId(c.value, "Sinks")?.value || []).map((s: SME) => {
      const k = keys(byId(s.value, "Sink"));
      const t = Object.fromEntries((byId(s.value, "ValueTransform")?.value || [])
        .map((e: SME) => [e.idShort, Array.isArray(e.value) ? "" : propVal(e)]));
      const names = (byId(byId(s.value, "ValueTransform")?.value, "ValueMap")?.value || [])
        .map((e: SME) => `${propVal(byId(e.value, "SourceValue"))} = ${propVal(byId(e.value, "SinkValue"))}`);
      const parts: string[] = lua ? ["Lua"] : [];
      if (t.Scale) parts.push(`× ${t.Scale}`);
      if (t.Offset) parts.push(`+ ${t.Offset}`);
      if (t.SourceUnit && t.SinkUnit) parts.push(`${t.SourceUnit} → ${t.SinkUnit}`);
      if (t.Min || t.Max) parts.push(`${t.OutOfRange === "clamp" ? "limited to" : "only"} ${t.Min || "…"} to ${t.Max || "…"}`);
      if (t.Window) parts.push(`${t.Aggregate} over ${t.Window} s`);
      if (t.Round) parts.push(`round ${t.Round}`);
      if (t.Cast) parts.push(`as ${t.Cast}`);
      if (names.length) parts.push(names.join("; "));
      if (t.Deadband) parts.push(`deadband ${t.Deadband}`);
      if (t.Heartbeat) parts.push(`repeated after ${t.Heartbeat} s`);
      return { sources, sink: k[k.length - 1] || "?", transform: parts.join(", ") || "as read",
        payload: propVal(byId(s.value, "PayloadFormat")) || "value-ts" };
    });
  });
}

/** OperationalData: the values the server keeps in the AAS (docs/live-values.md). */
export function liveValues(submodels: SME[]): { name: string; value: string; semantic: string }[] {
  return (submodel(submodels, "OperationalData")?.submodelElements || []).map((e: SME) => ({
    name: e.idShort, value: propVal(e), semantic: e.semanticId?.keys?.[0]?.value ?? "" }));
}

export interface Topology {
  archetype: string;
  nodes: { idShort: string; globalAssetId: string }[];
}
export function topology(submodels: SME[]): Topology | null {
  const sm = submodel(submodels, "HierarchicalStructures");
  if (!sm) return null;
  const els = sm.submodelElements;
  const entry = byId(els, "EntryNode");
  return {
    archetype: propVal(byId(els, "ArcheType")),
    nodes: (entry?.statements || [])
      .filter((s: SME) => s.modelType === "Entity")
      .map((n: SME) => ({ idShort: n.idShort, globalAssetId: n.globalAssetId || "" })),
  };
}

export function specificAssetIds(shell: SME): { name: string; value: string }[] {
  return (shell?.assetInformation?.specificAssetIds || []).map((a: SME) => ({
    name: a.name,
    value: a.value,
  }));
}

export function historyLinks(submodels: SME[]): { name: string; datatype: string; unit: string; url: string }[] {
  const sm = submodels.find(s => s.semanticId?.keys?.some((k: SME) => k.value === "https://admin-shell.io/idta/TimeSeries/1/1"));
  const segments = byId(sm?.submodelElements, "Segments");
  return (segments?.value || []).flatMap((segment: SME) => {
    const endpoint = propVal(byId(segment.value, "Endpoint"));
    const query = propVal(byId(segment.value, "Query"));
    try {
      const url = new URL(endpoint);
      if (!["http:", "https:"].includes(url.protocol) || url.username || url.password) return [];
      url.search = query;
      return [{ name: propVal(byId(segment.value, "Datapoint")) || mlpVal(byId(segment.value, "Name")),
        datatype: propVal(byId(segment.value, "Datatype")), unit: propVal(byId(segment.value, "Unit")), url: url.toString() }];
    } catch { return []; }
  });
}
