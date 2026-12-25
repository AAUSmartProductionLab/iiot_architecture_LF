// Per-protocol form schemas. Adding a protocol = adding an entry here; the
// AddConnectorForm renders the fields and the backend stores/documents them
// generically (no backend change needed for a new protocol).

export interface Field {
  key: string;
  label: string;
  default?: string;
  type?: "text" | "number";
  options?: string[];
  required?: boolean;
  /** Short help text shown under the input. */
  hint?: string;
}

export interface ProtocolSchema {
  id: string;
  label: string;
  datatypes: string[];  // supported datatypes for this protocol
  connection: Field[];
  datapoint: Field[];
}

/** Datatypes common across all protocols. */
export const COMMON_DATATYPES = [
  "float32", "float64",
  "int16", "int32", "uint8", "uint16", "uint32",
  "real", "dint", "bytes",
  "bool", "string",
];

export const PROTOCOLS: ProtocolSchema[] = [
  {
    id: "modbus-tcp",
    label: "Modbus TCP",
    // The register count is derived from the datatype (float32/int32 = 2, float64 = 4, ...).
    datatypes: ["float32", "float64", "int16", "uint16", "int32", "uint32", "int64", "uint64", "bool"],
    connection: [
      { key: "host", label: "Host", required: true },
      { key: "port", label: "Port", default: "502", type: "number" },
      { key: "unit_id", label: "Unit ID", default: "1", type: "number" },
    ],
    datapoint: [
      {
        key: "register", label: "Register address", default: "0", type: "number", required: true,
        hint: "0-based. Modicon 40001 = holding 0, 30001 = input 0",
      },
      {
        key: "register_type", label: "Register type", default: "holding",
        options: ["holding", "input", "coil", "discrete"],
        hint: "coil / discrete hold bits: use datatype bool",
      },
      {
        key: "word_order", label: "Word order", default: "big", options: ["big", "little"],
        hint: "little = word-swapped 32/64-bit values (common on meters)",
      },
    ],
  },
  {
    id: "opcua",
    label: "OPC UA",
    datatypes: ["float32", "float64", "int8", "int16", "int32", "int64", "uint8", "uint16", "uint32", "uint64", "bool", "string"],
    connection: [{ key: "endpoint_url", label: "Endpoint URL", default: "opc.tcp://host:4840", required: true }],
    datapoint: [{ key: "node_id", label: "Node ID", default: "ns=2;s=", required: true }],
  },
  {
    id: "s7",
    label: "Siemens S7 (snap7)",
    datatypes: ["real", "lreal", "int", "uint", "dint", "udint", "sint", "usint", "word", "dword", "bool", "bytes"],
    connection: [
      { key: "host", label: "Host", required: true },
      { key: "port", label: "Port", default: "102", type: "number" },
      { key: "rack", label: "Rack", default: "0", type: "number" },
      { key: "slot", label: "Slot", default: "1", type: "number" },
    ],
    datapoint: [
      { key: "area", label: "Area", default: "DB", options: ["DB", "MK", "PE", "PA"], hint: "DB, markers (M), inputs (I/PE), outputs (Q/PA)" },
      { key: "db_number", label: "DB number", default: "1", type: "number", hint: "Only used for area DB" },
      { key: "start", label: "Start byte", default: "0", type: "number" },
      { key: "bit", label: "Bit", default: "0", type: "number", hint: "0-7, only used for bool" },
      { key: "size", label: "Size (bytes)", default: "0", type: "number", hint: "Only used for bytes; other types have a fixed size" },
    ],
  },
  {
    id: "ads",
    label: "Beckhoff ADS (TwinCAT)",
    datatypes: ["real", "lreal", "sint", "usint", "int", "uint", "dint", "udint", "lint", "ulint",
      "byte", "word", "dword", "lword", "bool", "string", "wstring"],
    connection: [
      { key: "host", label: "Host", required: true, hint: "The PLC needs a route to this gateway (TwinCAT: SYSTEM > Routes)" },
      { key: "ams_net_id", label: "AMS Net ID of the PLC", hint: "Empty = <host>.1.1" },
      { key: "ams_port", label: "AMS port", default: "851", type: "number", hint: "851 = first TwinCAT 3 runtime, 801 = TwinCAT 2" },
      { key: "local_ams_net_id", label: "AMS Net ID of the gateway", hint: "Empty = <gateway IP>.1.1. Use the one in the PLC's route" },
    ],
    datapoint: [
      { key: "symbol", label: "Symbol", hint: "PLC variable, e.g. MAIN.fTemperature or GVL.aValues[3]" },
      { key: "index_group", label: "Index group", type: "number", hint: "Only without a symbol" },
      { key: "index_offset", label: "Index offset", type: "number", hint: "Only without a symbol" },
      { key: "length", label: "String length", default: "80", type: "number", hint: "Only used for string / wstring" },
    ],
  },
  {
    id: "http",
    label: "HTTP / REST (JSON)",
    datatypes: ["float64", "int64", "bool", "string"],
    connection: [
      { key: "base_url", label: "Base URL", default: "http://host", required: true, hint: "Devices that need a login are not supported" },
      { key: "verify_tls", label: "Check certificate", default: "true", options: ["true", "false"], hint: "false only for https with a self-signed certificate" },
    ],
    datapoint: [
      { key: "path", label: "Path", hint: "Relative to the base URL, e.g. api/status" },
      { key: "value_path", label: "Value in the JSON", hint: "e.g. /meters/0/power. Empty = the whole response" },
    ],
  },
  {
    id: "mqtt",
    label: "MQTT (device publishes itself)",
    datatypes: ["float64", "int64", "bool", "string"],
    connection: [
      { key: "host", label: "Broker host", required: true, hint: "The broker the device publishes to" },
      { key: "port", label: "Port", default: "1883", type: "number" },
    ],
    datapoint: [
      { key: "topic", label: "Device topic", required: true, hint: "The topic the device uses, without wildcards" },
      { key: "value_path", label: "Value in the JSON", hint: "e.g. /power/total. Empty = the whole message" },
      { key: "qos", label: "QoS", default: "0", type: "number", options: ["0", "1", "2"] },
    ],
  },
];

/** Values arrive when the device sends them, so a polling interval has no effect. */
export const isPushed = (protocol: string | null | undefined): boolean => protocol === "mqtt";

export function schemaFor(id: string): ProtocolSchema {
  return PROTOCOLS.find((p) => p.id === id) ?? PROTOCOLS[0];
}

export function defaults(fields: Field[]): Record<string, string> {
  return Object.fromEntries(fields.map((f) => [f.key, f.default ?? ""]));
}
