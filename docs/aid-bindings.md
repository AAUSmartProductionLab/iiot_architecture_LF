# AID protocol bindings and the S7 extension

The Asset Interfaces Description (AID, IDTA 02017) is the data contract of this
architecture. Each device AAS has one AID with two interfaces:

- a **source interface** that says how the gateway reads the asset (S7, Modbus TCP or OPC UA), and
- an **MQTT interface** that says where the readings are published.

The ingestor configures storage from the MQTT interface. With
`POST /api/provision/from-aid`, the gateway adapter can also be configured from the
source interface, so one AID drives both ends of the pipeline.

| Protocol | Covered by AID 1.2? | Binding used here |
| --- | --- | --- |
| Modbus TCP | yes, section 2.24.2 | `modv_*` terms, `href = <register>?quantity=<n>` |
| OPC UA | yes, section 2.24.4 | `href = /?id=<NodeId>`, interface IRI `http://opcfoundation.org/UA/WoT-Binding/` |
| MQTT | yes, section 2.24.3 | `href = <UNS topic>`, `mqv_controlPacket`, object payload (see below) |
| **Siemens S7** | **no** | **`s7v_*` extension, specified below** |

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

Code: `edge_server/orchestrator/aas/bindings.py` (encode and decode per protocol),
`aid_import.py` (AID to connector), `td_export.py` (AID to TD). Tests:
`tests/unit/test_aid_bindings.py`, and `tests/integration/test_aid_s7_live.py`, which
reads a snap7 PLC simulator through a connector decoded from the AID.
