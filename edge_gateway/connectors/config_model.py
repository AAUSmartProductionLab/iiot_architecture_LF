"""Pydantic data model for a connector — the deserialized CONNECTOR_CONFIG.

Each protocol declares its own typed `connection` params and per-datapoint
`address` params, so "what parameters do we get for this protocol?" is answered
(and enforced: required fields, allowed options) by these models. The adapter is
handed one connector as JSON — via the CONNECTOR_CONFIG env var the gateway-agent
sets, or a config.json file for local runs. The `protocol` field is the
discriminator: it selects the variant, which fixes the shape of `connection` and
each datapoint's `address`. An unsupported protocol fails validation up front.

Add a protocol = add a *Connection / *Address / *Connector trio and extend the
ConnectorConfig union below.

`mappings` is the compiled Protocol Interface Mapping Configuration (see
docs/interface-mapping.md): which datapoints feed which published values, and how
they are transformed on the way. Without it every datapoint is published as read.
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .connector_components.decoding import modbus_register_count, s7_read_size
from .connector_components.mapping import CASTS, PAYLOADS, TransformError, compile_transform, lua_function


# --- shared ------------------------------------------------------------------
class MqttConfig(BaseModel):
    broker_host: str = "localhost"
    broker_port: int = 1883


class DataPoint(BaseModel):
    """Common datapoint metadata; `address` is typed per protocol in subclasses."""

    name: str
    datatype: str = "float32"
    unit: str = ""
    local_topic: str = ""


# --- Modbus TCP --------------------------------------------------------------
class ModbusConnection(BaseModel):
    host: str
    port: int = 502
    unit_id: int = 1


class ModbusAddress(BaseModel):
    # `register` is a method on pydantic's BaseModel, so the attribute is named
    # register_ and aliased back to the wire/JSON name "register".
    model_config = ConfigDict(populate_by_name=True)

    # 0-based protocol address (what goes on the wire). Modicon notation maps as
    # 40001 -> holding 0, 30001 -> input 0, 00001 -> coil 0, 10001 -> discrete 0.
    register_: int = Field(alias="register", ge=0, le=65535)
    register_type: Literal["holding", "input", "coil", "discrete"] = "holding"
    # Multi-register values: "big" = most-significant word first (spec default),
    # "little" = word-swapped (common on meters/drives).
    word_order: Literal["big", "little"] = "big"
    # Deprecated: the register count is derived from the datatype. Accepted (and
    # ignored) so connectors provisioned before this change still validate.
    quantity: int | None = None


class ModbusDataPoint(DataPoint):
    datatype: str = "float32"
    address: ModbusAddress

    @model_validator(mode="after")
    def _check_datatype(self):
        bit_register = self.address.register_type in ("coil", "discrete")
        if bit_register and self.datatype != "bool":
            raise ValueError(f"{self.address.register_type} registers hold bits: use datatype 'bool'")
        if not bit_register:
            modbus_register_count(self.datatype)  # raises on an unsupported datatype
            if self.datatype == "bool":
                raise ValueError("datatype 'bool' needs register_type 'coil' or 'discrete'")
        return self


# --- OPC UA ------------------------------------------------------------------
class OpcUaConnection(BaseModel):
    endpoint_url: str


class OpcUaAddress(BaseModel):
    node_id: str


class OpcUaDataPoint(DataPoint):
    address: OpcUaAddress


# --- Siemens S7 (snap7) ------------------------------------------------------
class S7Connection(BaseModel):
    host: str
    port: int = Field(default=102, ge=1, le=65535)  # ISO-on-TCP; non-default for simulators/NAT
    rack: int = 0
    slot: int = 1


class S7Address(BaseModel):
    area: Literal["DB", "MK", "PE", "PA"] = "DB"
    db_number: int = 1  # only used for area DB
    start: int = Field(default=0, ge=0)  # byte offset
    bit: int = Field(default=0, ge=0, le=7)  # only used for datatype bool
    # Only used for datatype bytes; every other datatype has a fixed size.
    size: int = Field(default=0, ge=0)


class S7DataPoint(DataPoint):
    datatype: str = "real"
    address: S7Address

    @model_validator(mode="after")
    def _check_datatype(self):
        s7_read_size(self.datatype, self.address.size)  # raises on bad datatype / missing size
        return self


# --- interface mapping (compiled from the PIMC submodel) ----------------------
class Transform(BaseModel):
    """Declarative value transform of one sink, applied in this order:
    scale/offset, unit conversion source_unit -> sink_unit, round, cast, deadband."""

    model_config = ConfigDict(extra="forbid")

    scale: float | None = None
    offset: float | None = None
    source_unit: str | None = None
    sink_unit: str | None = None
    round: int | None = Field(default=None, ge=0, le=12)
    cast: Literal[CASTS] | None = None  # WoT type of the published value
    deadband: float | None = Field(default=None, ge=0)  # absolute; report-by-exception

    @model_validator(mode="after")
    def _check(self):
        try:
            compile_transform(self.model_dump())
        except TransformError as e:
            raise ValueError(str(e)) from None
        return self


class MappingSink(BaseModel):
    sink_id: str = Field(min_length=1)
    name: str = Field(min_length=1)  # datapoint name on the MQTT interface
    local_topic: str = Field(min_length=1)
    unit: str = ""
    payload: Literal[PAYLOADS] = "value-ts"
    transform: Transform | None = None


class Mapping(BaseModel):
    """One AIMC-style MappingConfiguration executed by this adapter."""

    id: str = Field(min_length=1)
    sources: dict[str, str] = Field(min_length=1)  # SourceId -> datapoint name
    transformation: str | None = None  # Lua source defining aimc_main(sources)
    sinks: list[MappingSink] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self):
        ids = [s.sink_id for s in self.sinks]
        if len(set(ids)) != len(ids):
            raise ValueError(f"mapping {self.id}: SinkIds must be unique")
        if not self.transformation:
            # AIMC 2.0: without a transformation each sink takes the source with the same id.
            missing = [i for i in ids if i not in self.sources]
            if missing:
                raise ValueError(f"mapping {self.id}: sinks {missing} have no source with the same id "
                                 "(add a Lua transformation or rename the SinkId)")
        return self


# --- connector variants (discriminated by `protocol`) ------------------------
class _BaseConnector(BaseModel):
    device_key: str
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    interval: float = Field(default=2.0, ge=0.05)  # seconds between polls
    # Empty = identity: every datapoint is published on its own local_topic.
    mappings: list[Mapping] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_mappings(self):
        if not self.mappings:
            return self
        names = {dp.name for dp in self.datapoints}
        topics, sinks = set(), set()
        for m in self.mappings:
            unknown = sorted(set(m.sources.values()) - names)
            if unknown:
                raise ValueError(f"mapping {m.id}: unknown source datapoints {unknown}")
            if m.transformation:
                try:
                    lua_function(m.transformation)
                except TransformError as e:
                    raise ValueError(f"mapping {m.id}: {e}") from None
            for s in m.sinks:
                if s.name in sinks or s.local_topic in topics:
                    raise ValueError(f"mapping {m.id}: sink {s.name!r} / topic {s.local_topic!r} is used twice")
                sinks.add(s.name)
                topics.add(s.local_topic)
        return self


class ModbusConnector(_BaseConnector):
    protocol: Literal["modbus-tcp"]
    connection: ModbusConnection
    datapoints: list[ModbusDataPoint] = Field(default_factory=list)


class OpcUaConnector(_BaseConnector):
    protocol: Literal["opcua"]
    connection: OpcUaConnection
    datapoints: list[OpcUaDataPoint] = Field(default_factory=list)


class S7Connector(_BaseConnector):
    protocol: Literal["s7"]
    connection: S7Connection
    datapoints: list[S7DataPoint] = Field(default_factory=list)


ConnectorConfig = Annotated[
    Union[ModbusConnector, OpcUaConnector, S7Connector],
    Field(discriminator="protocol"),
]

_ADAPTER = TypeAdapter(ConnectorConfig)


def parse_connector(data: dict | str | bytes) -> ConnectorConfig:
    """Deserialize + validate a connector config (dict or JSON text) into its
    protocol-specific model. Raises pydantic.ValidationError on bad input."""
    if isinstance(data, (str, bytes, bytearray)):
        return _ADAPTER.validate_json(data)
    return _ADAPTER.validate_python(data)
