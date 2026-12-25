# Live values in the AAS (AIMC)

A device AAS normally says where its data is, not what it is: readings go over MQTT into
TimescaleDB, and the AAS links to both. Some AAS clients only read submodels. For them, a
connector can ask for **live values** (`"live_values": true`, or the checkbox in the
dashboard's mapping step). The device AAS then gets two more submodels:

- **OperationalData**, with one Property per published value (type, description, unit in
  the description, and the value's semantic ID if it has one), and
- **AssetInterfacesMappingConfiguration**, an AIMC 2.0 (IDTA 02027) that maps each property
  of the AID's MQTT interface to its OperationalData property.

```text
AID InterfaceS7 ──PIMC──► AID InterfaceMQTT ──AIMC──► OperationalData
     source      gateway      uns/.../torque   ingestor      torque = 12.34
                                    └────────► TimescaleDB (always)
```

The [PIMC](interface-mapping.md) describes what the gateway does, the AIMC what the server
does, so the AAS describes the whole path from the source address to the submodel element.
Both pass the IDTA AAS test engine.

## How it runs

The ingestor (`edge_server/ingestor/aimc.py`) is the AIMC's Data Mapping Processor. It
learns AIMC submodels from BaSyx events, like it learns AIDs, and writes with
`PATCH /submodels/{id}/submodel-elements/{path}/$value`.

- **It never delays storage.** Values are queued, and only the latest one per element is
  kept. A worker writes at most once per `LIVE_VALUE_INTERVAL` (seconds, default 1).
- **AAS server down:** the latest values are kept and written when it is back.
- **Device registered again:** this replaces the submodel, so the last values are written again.
- **Switched off:** both submodels are deleted. History is not affected.

An AIMC written by hand works too: sources are properties of an AID's `InterfaceMQTT`,
sinks are elements of any submodel in the same BaSyx, and an optional Lua `Transformation`
combines several sources. Elements must exist already; the ingestor does not create them.

## Limits

- The AAS holds the current value only, without its time. Use the history API or MQTT for
  time series.
- A value that comes from the AAS may be up to the write interval old, and stays when a
  device goes silent. Check the connector status before relying on it.
- Each write is one HTTP request per element, so use it for tens of values, not thousands.
- Sources on interfaces other than MQTT are not run by the ingestor.
- `OperationalData` uses this project's semantic ID, as IDTA has no template for it that
  fits arbitrary devices.

Tests: `tests/unit/test_live_values.py`, and `tests/integration/test_live_values_live.py`
against a real BaSyx server.
