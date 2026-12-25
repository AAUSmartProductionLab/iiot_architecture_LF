# AID protocol bindings, the S7 and ADS extensions, and imports

The Asset Interfaces Description (AID, IDTA 02017) is the data contract of this
architecture. Each device AAS has one AID with two interfaces:

- a **source interface** that says how the gateway reads the asset (Modbus TCP, OPC UA, S7, ADS, HTTP or MQTT), and
- an **MQTT interface** that says where the readings are published.

The ingestor configures storage from the MQTT interface. With
`POST /api/provision/from-aid`, the gateway adapter can also be configured from the
source interface, so one AID drives both ends of the pipeline.

| Protocol | Covered by AID 1.2? | Binding used here |
| --- | --- | --- |
| Modbus TCP | yes, section 2.24.2 | `modv_*` terms, `href = <register>?quantity=<n>` |
| OPC UA | yes, section 2.24.4 | `href = /?id=<NodeId>`, interface IRI `http://opcfoundation.org/UA/WoT-Binding/` |
| MQTT | yes, section 2.24.3 | `href = <UNS topic>`, `mqv_controlPacket`, object payload (see below) |
| MQTT as a source | yes, section 2.24.3 | `href = <device topic>`, interface `InterfaceMQTTSource` (see [HTTP and MQTT sources](#http-and-mqtt-sources)) |
| HTTP | yes, section 2.24.1 | `href = <path>`, `htv_methodName = GET` |
| **Siemens S7** | **no** | **`s7v_*` extension, specified below** |
| **Beckhoff ADS** | **no** | **`adsv_*` extension, [specified below](#ads-binding)** |

AID 1.2 (October 2026) covers Modbus, HTTP, MQTT, OPC UA, BACnet, IO-Link, SNMP and
CAN. S7comm, the protocol of most installed Siemens S7-300/400/1200/1500 controllers
in SMEs, is not covered. The extension below follows the pattern IDTA used to add SNMP
and CAN in AID 1.2 (Annex E): a prefixed form vocabulary, a URI scheme and a
supplementalSemanticId on the interface.

The W3C WoT Working Group is drafting an S7Comm protocol binding
([Editor's Draft](https://w3c.github.io/wot-binding-templates/bindings/protocols/s7comm/index.html),
work in progress, provisional namespace `https://www.w3.org/2026/wot/s7comm`). It is not
yet in the [WoT Binding Registry](https://www.w3.org/TR/wot-binding-registry/), which
replaced the retired WoT Binding Templates note in November 2025, and it says nothing
about the AAS. This binding brings S7 into the AID:

- **Term names, base URI and address syntax are aligned with the W3C draft**, so an S7
  AID maps one-to-one to a WoT Thing Description (IDTA 02017 Annex D) and back.
- **The terms' semanticIds are in an AAS namespace**, structured like IDTA's
  (`.../AssetInterfacesDescription/1/2/CAN/<term>`), until IDTA or W3C publish a stable
  one. It is a single constant, and AIDs that use the draft's interface IRI are accepted
  on import.

## S7 binding

### Introduction

S7comm is Siemens' ISO-on-TCP protocol for reading and writing controller memory
(data blocks, markers, inputs and outputs). It has no address space browsing for
optimised blocks; a datapoint is a memory location plus a data type. This binding
describes such datapoints in the AID so that a client can read them without the
engineering project.

### Binding version

1.0 (this project). Initial scope: reading variables (`ReadVariable`). Writing is not
described yet, in line with AID 1.2, which covers monitoring only.

### Interface identification

| Element | Value |
| --- | --- |
| Interface `semanticId` | `https://admin-shell.io/idta/AssetInterfacesDescription/1/0/Interface` |
| Interface `supplementalSemanticId` | `https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0` and `https://www.w3.org/2019/wot/td` |
| Term namespace (semanticId of each `s7v_*` element) | `https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0/<term>` |

The namespace is this project's (version 1.0). It is a single constant (`S7_NS` in
`edge_server/orchestrator/aas/bindings.py`) and changes in one place if IDTA adopts the
binding under an `admin-shell.io` IRI, or to the W3C namespace once that is stable. The
W3C draft's interface IRI `https://www.w3.org/2026/wot/s7comm` is recognised when an AID
is imported.

### URI format (`EndpointMetadata.base`)

```
s7://{host}[:{port}][/{rack},{slot}]/
```

Port defaults to 102; rack and slot default to 0 and 1. Example: `s7://192.168.0.10:102/0,1/`.

### Address format (`forms.href`)

A relative href starting with `./` and the percent-encoded address: Siemens' absolute
address notation (as in TIA Portal and STEP 7) followed by the data type, as in the W3C draft:

```
%DB{n}.DB{X|B|W|D}{byte}[.{bit}]:{TYPE}[({length})]     data block
%{I|Q|M}{X|B|W|D}{byte}[.{bit}]:{TYPE}[({length})]      inputs, outputs, markers
```

`X` is used for BOOL, `W` for 2-byte, `D` for 4-byte and `B` for all other types (the
start byte of an 8-byte or variable-length value). Examples: `./%25DB1.DBD20:REAL`,
`./%25DB1.DBX0.3:BOOL`, `./%25MW10:INT`, `./%25IX0.3:BOOL`.

### Form terms (`forms`)

| idShort | semanticId | valueType | Card. | Description |
| --- | --- | --- | --- | --- |
| `s7v_type` | `…/S7/1/0/type` | string | 1 | S7 data type: `BOOL`, `BYTE`, `USINT`, `SINT`, `INT`, `UINT`, `WORD`, `DINT`, `UDINT`, `DWORD`, `REAL`, `LREAL` |
| `s7v_area` | `…/S7/1/0/area` | string | 0..1 | Memory area: `DB`, `M`, `I`, `Q` |
| `s7v_dbNumber` | `…/S7/1/0/dbNumber` | integer | 0..1 | Data block number; required when `s7v_area` is `DB` |
| `s7v_byteOffset` | `…/S7/1/0/byteOffset` | integer | 0..1 | Byte offset in the area; required when `s7v_area` is present |
| `s7v_bitOffset` | `…/S7/1/0/bitOffset` | integer 0..7 | 0..1 | Bit in the byte; required for BOOL |
| `s7v_length` | `…/S7/1/0/length` | integer | 0..1 | Length of variable-size values (bytes) |
| `s7v_service` | `…/S7/1/0/service` | string | 0..1 | `ReadVariable` (default for read and observe) |
| `s7v_pollingTime` | `…/S7/1/0/pollingTime` | integer (ms) | 0..1 | Requested polling interval |

### Endpoint terms (`EndpointMetadata`)

| idShort | valueType | Card. | Description |
| --- | --- | --- | --- |
| `s7v_controller` | string | 0..1 (should be set) | `ANY`, `S7_200`, `S7_200_SMART`, `S7_300`, `S7_400`, `S7_1200`, `S7_1500`, `LOGO` |
| `s7v_localTsap`, `s7v_remoteTsap` | integer | 0..1 | Required for S7-200 and LOGO, which are not addressed by rack and slot |
| `s7v_pduSize` | integer | 0..1 | Maximum PDU size |

### Rules for consumers

- Every form carries an address in `href`, explicit terms, or both.
- Explicit terms take precedence over the href address. A form whose href and terms
  describe different locations is rejected.
- `s7v_dbNumber` is required for area `DB`, and `s7v_bitOffset` for type BOOL.
- `contentType` is `application/octet-stream`; the property `type` is the JSON-schema
  type of the decoded value (`number`, `integer`, `boolean`, `string`), as for every
  AID binding, and `s7v_type` is the wire type.

### Example (AID, as generated by the orchestrator)

```
InterfaceS7                       supplementalSemanticId: …/AssetInterfacesDescription/S7/1/0, …/wot/td
  title = Device source (s7)
  EndpointMetadata
    base = s7://192.168.0.10:102/0,1/
    contentType = application/octet-stream
    s7v_controller = ANY
    security -> nosec_sc
    securityDefinitions / nosec_sc / scheme = nosec
  InteractionMetadata / properties
    torque
      key = torque, type = number, unit = Nm, observable = true
      forms
        href = ./%25DB1.DBD0:REAL
        contentType = application/octet-stream
        s7v_service = ReadVariable
        s7v_type = REAL
        s7v_area = DB
        s7v_dbNumber = 1
        s7v_byteOffset = 0
        s7v_pollingTime = 1000
```

### Example (the same interface as a WoT Thing Description)

`orchestrator/aas/td_export.py` produces this; it validates against the W3C TD 1.1 JSON schema.

```json
{
  "@context": ["https://www.w3.org/2022/wot/td/v1.1", {"s7v": "https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0/"}],
  "id": "urn:example:screwing_cell#InterfaceS7",
  "securityDefinitions": {"nosec_sc": {"scheme": "nosec"}},
  "security": ["nosec_sc"],
  "base": "s7://192.168.0.10:102/0,1/",
  "s7v:controller": "ANY",
  "properties": {
    "torque": {
      "type": "number", "unit": "Nm", "readOnly": true, "observable": true,
      "forms": [{
        "href": "./%25DB1.DBD0:REAL", "contentType": "application/octet-stream",
        "s7v:service": "ReadVariable", "s7v:type": "REAL",
        "s7v:area": "DB", "s7v:dbNumber": 1, "s7v:byteOffset": 0, "s7v:pollingTime": 1000,
        "op": ["readproperty", "observeproperty"]
      }]
    }
  }
}
```

### Mapping to the snap7 adapter

| AID | Adapter (`connector.address`) |
| --- | --- |
| `s7v_area` `DB` / `M` / `I` / `Q` | `area` `DB` / `MK` / `PE` / `PA` |
| `s7v_dbNumber` | `db_number` |
| `s7v_byteOffset` | `start` |
| `s7v_bitOffset` | `bit` |
| `s7v_type` | `datatype` (`REAL` -> `real`, `DINT` -> `dint`, `BYTE` + `s7v_length` -> `bytes`, …) |
| base host, port, rack, slot | `connection.host`, `port`, `rack`, `slot` |

## ADS binding

ADS is the protocol of Beckhoff TwinCAT controllers. AID 1.2 does not cover it, so it is
brought into the AID in the same way as S7. The W3C WoT Working Group has an ADS binding
draft (work in progress, provisional namespace `https://www.w3.org/2026/wot/ads`); term
names, base URI and address syntax are aligned with it, and its interface IRI is accepted
on import. The terms' semanticIds are in this project's AAS namespace,
`https://smart-production.aau.dk/idta/AssetInterfacesDescription/ADS/1/0/<term>`
(`ADS_NS` in `bindings.py`). Scope of version 1.0: reading single values.

`EndpointMetadata.base` is `ads://{host}/`. The href is the percent-encoded symbol name
(`MAIN.fbPress.fForce`) or `{indexGroup}/{indexOffset}`.

| idShort | In | valueType | Card. | Description |
| --- | --- | --- | --- | --- |
| `adsv_amsNetId` | endpoint | string | 0..1 | AMS Net ID of the controller; default `<ip>.1.1`, required when the host is a name |
| `adsv_amsPort` | endpoint | integer | 0..1 | Default 851 (first TwinCAT 3 runtime) |
| `adsv_type` | forms | string | 1 | IEC 61131-3 type: `BOOL`, `BYTE`, `WORD`, `DWORD`, `LWORD`, `SINT`, `USINT`, `INT`, `UINT`, `DINT`, `UDINT`, `LINT`, `ULINT`, `REAL`, `LREAL`, `STRING`, `WSTRING` |
| `adsv_indexGroup`, `adsv_indexOffset` | forms | integer | 0..1 | Address of a value without a symbol; both or neither |
| `adsv_length` | forms | integer | 0..1 | Declared length of a string, default 80 |
| `adsv_service` | forms | string | 0..1 | `Read` |
| `adsv_pollingTime` | forms | integer (ms) | 0..1 | Requested polling interval |

The gateway's own AMS Net ID is not in the AID, because it belongs to the client. It is
the connector setting `local_ams_net_id` (default `<gateway IP>.1.1`). **The controller only
answers a gateway it has a route for**: add one in TwinCAT (SYSTEM > Routes) with that
Net ID. An import that uses `adsv_scale`, `adsv_offset`, `adsv_elementCount` or
`adsv_structureDefinition` is rejected: scaling belongs in the
[interface mapping](interface-mapping.md), and each array element or structure member is
described as its own property.

## HTTP and MQTT sources

An HTTP device is polled with GET. An MQTT source is a device that publishes itself; the
adapter subscribes to its topics, so the polling interval does not apply. Its interface is
called `InterfaceMQTTSource`, because `InterfaceMQTT` is what the gateway publishes.

Both send JSON documents, and one document can hold several datapoints. Where a value is
in the document is not a form term: the AID describes the payload with nested
`properties` (IDTA 02017 section 2.14). In a connector it is a JSON Pointer:

```json
{"name": "power", "datatype": "float64", "unit": "W",
 "address": {"path": "api/status", "value_path": "/meters/0/power"}}
```

```text
power
  type = object
  properties / meters
    type = array
    items
      key = 0                       <- this project's addition, see below
      type = object
      properties / power
        type = number, unit = W
  forms
    href = api/status, htv_methodName = GET
```

AID 1.2 describes all elements of an array alike. The `key` inside `items` says which
element the datapoint is. It is an addition of this project; other AID readers see an
array whose elements are described. In the exported Thing Description the element is
expressed in the standard way, as a list of schemas in `items`.

Importing an interface gives one datapoint per value its payload schema describes.

## Meaning and range of a value

| Element of a property | Connector field | Use |
| --- | --- | --- |
| `valueSemantics` (AID 1.2) | datapoint or sink `semantic_id` | What the value means, for example an ECLASS IRDI |
| `min_max` | mapping `min`, `max` | Range the published value stays in |
| `enum` | mapping `value_map` | The values that can occur |

`min_max` and `enum` are on the MQTT interface, because the mapping produces them.

## MQTT interface: the payload is an object

Adapters publish `{"value": <reading>, "ts": <unix seconds>}`. The MQTT datapoint is
therefore described with the object schema (IDTA 02017 section 2.14) and two nested
properties, `value` (with the datapoint's type and unit) and `ts` (number, unit `s`),
instead of a bare number. A generic AID consumer subscribing to the topic then gets
the structure it was promised. The ingestor reads type and unit from the nested `value`
and still accepts AIDs that describe a scalar.

## Provisioning from an AID

```http
POST /api/provision/from-aid
{"gateway_id": "...", "device_id": "screwing_cell", "aid": { <AssetInterfacesDescription as AAS JSON> }}
```

The source interface is decoded into a connector, validated by the gateway and
deployed; the device AAS is then generated as for any other device. `"dry_run": true`
returns the decoded connector without provisioning, and `"interface"` selects one
interface when the AID has several. A machine builder or integrator who ships an AID
with the S7 binding thus removes the address typing that S7 otherwise needs, because
S7 has no tag browsing.

`POST /api/aid/check` with an AID as the body lists, per interface, the datapoints a
gateway can read and every problem that keeps it from reading the others. Interfaces that
need authentication are reported as not usable: connector settings are readable through
the gateway's manifest and the AAS, so there is no place for credentials yet.

## Importing a device from a file

`POST /api/import` turns a file into a connector without provisioning it. The dashboard
uses it in the first step of **Add connector** and fills in the form, which can then be
edited. The format is recognised from the content:

| File | What is used |
| --- | --- |
| AASX package, AAS environment or single AID submodel (JSON) | AID; a PIMC (or an AIMC whose sinks are interface properties) for the mapping; the Nameplate for manufacturer, model and serial number |
| W3C Thing Description (JSON-LD) | Properties with a readable form in a supported protocol |
| TIA Portal source of a data block (`.db`, `.scl`) | Names, types, byte offsets, comments; the unit from a comment such as `[Nm] tightening torque` |
| TIA Portal PLC tag table (`.xlsx`, or as `.csv`, `.sdf`) | Name, Data Type, Logical Address, Comment |
| CSV | One datapoint per row. Columns are connector fields: `name`, `datatype`, `unit`, `description`, `semantic_id`, and the protocol's address fields, e.g. `register` or `node_id` |

```http
POST /api/import
{"device_id": "screwing_cell", "content_base64": "...", "db_number": 7}
```

- S7 has no tag browsing, so a data block source replaces typing every address. The
  offsets follow from the declaration order, which only holds for blocks **without**
  optimised access; a block with optimised access is rejected. The file has the block's
  name but not its number, so `db_number` is needed.
- PLC exports and CSV files do not say where the device is. Its address is entered by hand.
- What cannot be read (strings, times, timers) is listed in `warnings`.
- `interface` selects one interface when an AID or Thing Description has several.

`GET /api/aas/td?id=<AAS id>` returns the interfaces of an AAS as Thing Descriptions, for
WoT clients that do not read AAS.

## Limits

- Reading only, in line with AID 1.x.
- No credentials or client certificates for HTTP and MQTT sources, and no MQTT over TLS.
- ADS values are polled; there are no device notifications.
- ADS was tested against the test server of `pyads`, HTTP and MQTT against small local
  devices, and the PLC imports against files written after the documented formats. None of
  them has been run with real hardware or a real TIA Portal export yet.

Code: `edge_server/orchestrator/aas/bindings.py` (encode and decode per protocol),
`aid_import.py` (AID to connector, check), `td_export.py` and `td_import.py` (Thing
Descriptions), `file_import.py` and `plc_import.py` (files). Tests:
`tests/unit/test_aid_bindings.py`, `test_protocols.py` and `test_file_import.py`;
`tests/integration/test_aid_s7_live.py` and `test_new_protocols_live.py` read simulated
devices through connectors decoded from the AID.
