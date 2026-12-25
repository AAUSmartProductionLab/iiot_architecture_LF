# Protocol Interface Mapping Configuration (PIMC)

The AID ([aid-bindings.md](aid-bindings.md)) describes the two ends of a device's data
path: the **source interface** the gateway reads (Modbus TCP, OPC UA, S7, ADS, HTTP, MQTT) and the
**MQTT interface** it publishes on. What the gateway does in between, which source
value becomes which topic, with what scaling, unit, type and payload, was so far
only in the gateway's code. The PIMC submodel describes it in the AAS:

```text
AID InterfaceS7 / torque_raw ──► PIMC MappingConfiguration ──► AID InterfaceMQTT / torque
  %DB1.DBW0:INT                     × 0.01, round 2               uns/.../devices/cell/torque
                                    payload {value, ts}           number, Nm
```

Every device AAS gets one. It is generated from the connector (identity mappings
when the connector has none, which documents the default behaviour), and a PIMC
can also be given to `POST /api/provision/from-aid` to configure the gateway: the
AAS then drives the source side, the transformation and the published side.

## Relation to AIMC (IDTA 02027)

The Asset Interfaces Mapping Configuration 2.0 maps *sources* (AID properties or
submodel elements) through an optional Lua *transformation* to *sinks*, which are
submodel elements of an AAS. Writing to an asset interface is listed there as an
upcoming use case, because AID 1.1 describes reading only.

Source interfaces use the AID bindings in [aid-bindings.md](aid-bindings.md): IDTA's
for Modbus TCP, OPC UA, HTTP and MQTT, and for S7 and ADS this project's AAS-native
bindings, whose terms, base URI and address syntax are aligned with the W3C WoT drafts. The
mapping only references the AID's properties, so it does not depend on the binding.

The PIMC is an AIMC 2.0 profile for the gateway case, where the sink is itself an
AID interface (here MQTT): the gateway is the AIMC "Data Mapping Processor" and
publishes the result instead of writing it into a submodel.

- Every AIMC 2.0 element keeps its idShort, semanticId, cardinality and meaning:
  `MappingConfigurations`, `MappingConfiguration`, `DefaultPollingInterval`,
  `Transformation` (Lua `aimc_main`), `Sources`/`Source`/`SourceId`/`PollingInterval`,
  `Sinks`/`Sink`/`SinkId`. The submodel carries the AIMC 2.0 submodel IRI as
  supplementalSemanticId, so AIMC tooling reads it as an AIMC.
- The PIMC adds a few optional elements under its own namespace. AIMC readers can
  ignore them; the gateway falls back to AIMC semantics without them.
- The orchestrator also accepts a plain AIMC 2.0 document (as in the IDTA template)
  whose sources reference an AID source interface.

Namespace: `https://smart-production.aau.dk/idta/ProtocolInterfaceMappingConfiguration/1/0/`
(below `PIMC:`), defined in `edge_server/orchestrator/aas/interface_mapping.py`.
AIMC 2.0 IRIs are below `AIMC:` = `https://admin-shell.io/idta/AssetInterfacesMappingConfiguration/2/0/`.

## Structure

```text
Submodel ProtocolInterfaceMappingConfiguration     semanticId PIMC:Submodel, supplemental AIMC:Submodel
└─ MappingConfigurations (SML)                     AIMC .../1/0/MappingConfigurations
   └─ [MappingConfiguration] (SMC, 0..*)           AIMC:MappingConfiguration, supplemental PIMC:MappingConfiguration
      ├─ SourceInterface   Ref 0..1   PIMC   -> AID Interface SMC the sources belong to (e.g. InterfaceS7)
      ├─ SinkInterface     Ref 0..1   PIMC   -> AID Interface SMC the sinks belong to (InterfaceMQTT)
      ├─ Executor          Ref 0..1   PIMC   -> AAS of the gateway that runs the mapping
      ├─ DefaultPollingInterval  double 0..1  AIMC   seconds
      ├─ Transformation    Blob 0..1  AIMC   text/plain, Lua defining aimc_main(sources)
      ├─ Sources (SML, 1)                    AIMC
      │  └─ [Source] (SMC, 1..*)
      │     ├─ Source          Ref 1         -> AID property (Interface/InteractionMetadata/properties/<p>)
      │     ├─ PollingInterval double 0..1   seconds, overrides DefaultPollingInterval
      │     └─ SourceId        string 1
      └─ Sinks (SML, 1)                      AIMC
         └─ [Sink] (SMC, 1..*)
            ├─ Sink            Ref 1         -> AID MQTT property (InterfaceMQTT/.../properties/<p>)
            ├─ SinkId          string 1
            ├─ PayloadFormat   string 0..1   PIMC   value-ts (default) | value
            └─ ValueTransform  SMC 0..1      PIMC
               ├─ Scale       double 0..1
               ├─ Offset      double 0..1
               ├─ SourceUnit  string 0..1
               ├─ SinkUnit    string 0..1
               ├─ Min         double 0..1   valid range, in the sink's unit
               ├─ Max         double 0..1
               ├─ OutOfRange  string 0..1   drop (default) | clamp
               ├─ Window      double 0..1   seconds
               ├─ Aggregate   string 0..1   mean | min | max | sum | count | last
               ├─ Round       int 0..1      decimal places
               ├─ ValueMap    SML 0..1      of SMC entries: SourceValue (string), SinkValue
               ├─ Cast        string 0..1   number | integer | boolean | string
               ├─ Deadband    double 0..1   absolute, for report-by-exception
               └─ Heartbeat   double 0..1   seconds
```

Elements of SubmodelElementLists have no idShort (AASd-120). References are
ModelReferences whose first key is the AID submodel id. The generated submodel
passes the IDTA AAS test engine (metamodel and constraints).

## Semantics

For each MappingConfiguration the gateway keeps the latest value of every source.

1. **Evaluation.** When a source value arrives and every source of the configuration
   has a value, the configuration is evaluated (AIMC 1.3).
2. **Transformation.** With a `Transformation`, `aimc_main(sources)` gets a table
   `SourceId -> value` and returns `SinkId -> value`. Without one, each sink takes
   the source with the same id (AIMC 1.4). One source can feed several sinks through
   several MappingConfigurations.
3. **ValueTransform**, per sink, in this order:
   `Scale` and `Offset` (`v * Scale + Offset`, e.g. raw counts to engineering units),
   unit conversion `SourceUnit -> SinkUnit`, valid range, aggregation, `Round`,
   `ValueMap`, `Cast`.
   Unit conversion is linear and limited to known symbols of the same dimension
   (temperature, length, mass, time, pressure, force, torque, energy, power, voltage,
   current, frequency/rpm, velocity, volume, flow, angle, ratio); an unknown symbol or
   a dimension mismatch is rejected when the connector is validated, not at runtime.
   - *Valid range.* A value below `Min` or above `Max` is not published, or is limited
     to the range with `OutOfRange` = `clamp`. A sensor's fault code thus does not end up
     as a reading.
   - *Aggregation.* With `Window` and `Aggregate` (always together), one value is published
     per window instead of every sample. A window starts at its first sample and is
     published, with the time of its last sample, when the first sample after it arrives.
   - *Value map.* Codes become names, for example `0` = `idle`, `1` = `running`.
     `SourceValue` is `true`, `false`, or the number without superfluous decimals; `*`
     stands for every other value. Without `*`, an unknown code is logged as
     `MAPPING_ERROR` and not published.
4. **Deadband and heartbeat.** A sink is published only when its value changed, and for
   numbers only when it changed by at least `Deadband`. With `Heartbeat`, an unchanged
   value is published again once that much time has passed, so a silent topic means a
   fault. It is checked when a sample arrives, so it cannot be shorter than the polling
   interval.
5. **Payload.** `value-ts` publishes `{"value": v, "ts": <unix seconds>}`, the object
   schema of the AID MQTT interface. `value` publishes the bare JSON value.

Lua scripts run without `os`, `io`, `require`, `load`, `package` and `debug`, and
should be stateless (AIMC 2.0). A script error is logged as `MAPPING_ERROR` and
skips that evaluation; the adapter keeps running.

## How the system uses it

| Component | Reads | Does |
| --- | --- | --- |
| Orchestrator (`registration_service`) | connector `mappings` | builds the PIMC; builds the AID MQTT interface and TimeSeries links from the sinks (name, unit, type after the cast) |
| Orchestrator (`POST /api/provision/from-aid` with `mapping`) | AID + PIMC (or plain AIMC 2.0) | compiles the connector: only mapped properties are read, polling = smallest interval, sinks publish on `devices/<device>/<sink name>` |
| Gateway agent | connector `mappings` | validates them (units, Lua, references, topics) before starting an adapter |
| Adapter (`connector_components/mapping.py`) | connector `mappings` | runs sources -> Lua -> ValueTransform -> payload |
| Ingestor (`mapping_parser.py`) | PIMC events from BaSyx | stores lineage per topic in `topic_map.lineage`: source properties, transform, Lua yes/no, payload |
| Dashboard (Add connector, step "Mapping"; device card, "Mapping") | connector `mappings` | creates and edits mappings: per datapoint a published name, unit (converted from the datapoint's), scale, offset, round, type, deadband and payload, and under "Valid range, averaging, value names, meaning" the other steps and a semantic ID; computed values from several datapoints as a Lua expression. Saving re-provisions the device |
| Dashboard (AAS Explorer) | PIMC | shows the "Interface mapping" table |

A sink's name is the `key` of the MQTT property it references when that property is
in the given AID, otherwise the last idShort of the reference. The orchestrator then
regenerates the device AID, so its MQTT interface matches what the gateway publishes.

## Connector form (`mappings`)

```json
{
  "device_id": "cell", "protocol": "s7", "connection": {"host": "192.168.0.10"},
  "datapoints": [{"name": "torque_raw", "datatype": "int", "address": {"area": "DB", "db_number": 1, "start": 0}}],
  "mappings": [{
    "id": "torque",
    "sources": {"torque": "torque_raw"},
    "sinks": [{"sink_id": "torque", "name": "torque", "local_topic": "devices/cell/torque", "unit": "Nm",
               "semantic_id": "", "transform": {"scale": 0.01, "round": 2, "deadband": 0.05}}]
  }]
}
```

The other transform fields are `min`, `max`, `out_of_range`, `window`, `aggregate`,
`heartbeat` and `value_map` (`{"0": "idle", "1": "running", "*": "unknown"}`). The range and
the map's values are also written to the AID (`min_max`, `enum`), and `semantic_id` as
`valueSemantics`.

`POST /api/provision` accepts this as is, and the dashboard sends it. A computed
value from the dashboard becomes
`function aimc_main(s) return { ["<name>"] = (<expression>) } end`, with each
datapoint as `s.<name>` (non-identifier characters replaced by `_`). Mappings the
dashboard did not write, such as multi-sink Lua, are listed and kept unchanged when
a device's mapping is edited there. Without `mappings`, each datapoint is
published as read on its own topic (identity), and the PIMC records that.

## Example: one MappingConfiguration in the AAS

```text
[MappingConfiguration]
  SourceInterface -> (Submodel .../GW1_cell/AssetInterfacesDescription)(InterfaceS7)
  SinkInterface   -> (Submodel .../GW1_cell/AssetInterfacesDescription)(InterfaceMQTT)
  Executor        -> (AssetAdministrationShell .../aas/GW1)
  DefaultPollingInterval = 0.5
  Sources
    [Source]  Source -> ...(InterfaceS7)(InteractionMetadata)(properties)(torque_raw);  SourceId = torque
  Sinks
    [Sink]    Sink -> ...(InterfaceMQTT)(InteractionMetadata)(properties)(torque);  SinkId = torque
              PayloadFormat = value-ts
              ValueTransform: Scale = 0.01, Round = 2, Deadband = 0.05
```

A Lua configuration averaging two motor loads:

```lua
function aimc_main(sources)
  return { load = (sources["left"] + sources["right"]) / 2 }
end
```

## Limits

- One source interface per device (as the gateway runs one adapter per device).
- Sinks are MQTT. Values are written into submodels by a separate mapping, see
  [live-values.md](live-values.md). Writing to the source interface (setpoints) is not covered, in line
  with AID 1.x.
- Units are plain symbols, as AID 1.x `unit` is free text; there is no UCUM parser.
- Lua needs the `lupa` package on the gateway (in both requirement files).

Code: `edge_server/orchestrator/aas/interface_mapping.py` (build and import),
`edge_gateway/connectors/connector_components/mapping.py` and `units.py` (runtime),
`edge_server/ingestor/mapping_parser.py` (lineage). Tests:
`tests/unit/test_interface_mapping.py` and `tests/integration/test_interface_mapping_live.py`,
which runs a mapping compiled from the AAS against a snap7 PLC simulator.
