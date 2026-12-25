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

import re
from typing import Annotated, Literal, Union
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from .connector_components.decoding import (
    ads_canonical, json_datatype, modbus_register_count, parse_pointer, s7_read_size,
)
from .connector_components.mapping import AGGREGATES, CASTS, OUT_OF_RANGE, PAYLOADS, TransformError, compile_transform, lua_function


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
    # What the value means: an ECLASS/IEC CDD IRDI or an IRI. Documentation in the AAS
    # (AID valueSemantics); the adapter does not use it.
    semantic_id: str = ""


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


# --- Beckhoff ADS (TwinCAT) ----------------------------------------------------
_AMS_NET_ID = re.compile(r"^\d{1,3}(\.\d{1,3}){5}$")
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


class AdsConnection(BaseModel):
    host: str = Field(min_length=1)
    ams_net_id: str = ""  # of the PLC; empty = <host>.1.1
    ams_port: int = Field(default=851, ge=1, le=65535)  # 851 = first TwinCAT 3 runtime, 801 = TwinCAT 2
    local_ams_net_id: str = ""  # of this gateway; empty = <gateway IP>.1.1

    @model_validator(mode="after")
    def _check(self):
        for name in ("ams_net_id", "local_ams_net_id"):
            value = getattr(self, name)
            if value and not (_AMS_NET_ID.match(value) and all(int(x) <= 255 for x in value.split("."))):
                raise ValueError(f"{name} must be six numbers such as 192.168.0.10.1.1")
        if not self.ams_net_id and not _IPV4.match(self.host):
            raise ValueError("ams_net_id is required when host is a name")
        return self


class AdsAddress(BaseModel):
    symbol: str = ""  # PLC variable, e.g. MAIN.fTemperature or GVL.aValues[3]
    # Alternative to the symbol, for the process image and devices without symbols.
    index_group: int | None = Field(default=None, ge=0)
    index_offset: int | None = Field(default=None, ge=0)
    length: int = Field(default=80, ge=1, le=65535)  # declared length of STRING/WSTRING

    @model_validator(mode="after")
    def _check(self):
        by_index = self.index_group is not None and self.index_offset is not None
        if bool(self.symbol) == by_index or (self.index_group is None) != (self.index_offset is None):
            raise ValueError("give either a symbol or both index_group and index_offset")
        return self


class AdsDataPoint(DataPoint):
    datatype: str = "real"
    address: AdsAddress

    @field_validator("datatype")
    @classmethod
    def _check_datatype(cls, value):
        ads_canonical(value)
        return value


# --- payload protocols (HTTP, MQTT): a JSON document and a pointer into it -------
class _PayloadDataPoint(DataPoint):
    datatype: str = "float64"

    @field_validator("datatype")
    @classmethod
    def _check_datatype(cls, value):
        json_datatype(value)
        return value


class _PayloadAddress(BaseModel):
    value_path: str = ""  # JSON Pointer (RFC 6901), e.g. /data/temperature; "" = whole payload

    @field_validator("value_path")
    @classmethod
    def _check_pointer(cls, value):
        parse_pointer(value)
        return value


class HttpConnection(BaseModel):
    base_url: str
    verify_tls: bool = True  # false only for devices with a self-signed certificate

    @field_validator("base_url")
    @classmethod
    def _check_url(cls, value):
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("base_url must be http://host[:port][/path] or https://...")
        if url.username or url.password:
            # Connector settings are readable through the manifest and the AAS.
            raise ValueError("base_url must not contain credentials")
        if url.query or url.fragment:
            raise ValueError("put the query in the datapoint's path, not in base_url")
        return value


class HttpAddress(_PayloadAddress):
    path: str = ""  # relative to base_url


class HttpDataPoint(_PayloadDataPoint):
    address: HttpAddress


class MqttSourceConnection(BaseModel):
    host: str = Field(min_length=1)
    port: int = Field(default=1883, ge=1, le=65535)


class MqttSourceAddress(_PayloadAddress):
    topic: str = Field(min_length=1)
    qos: Literal[0, 1, 2] = 0

    @field_validator("topic")
    @classmethod
    def _check_topic(cls, value):
        if "+" in value or "#" in value:
            raise ValueError("a datapoint reads one topic: wildcards (+, #) are not allowed")
        return value


class MqttSourceDataPoint(_PayloadDataPoint):
    address: MqttSourceAddress


# --- interface mapping (compiled from the PIMC submodel) ----------------------
class Transform(BaseModel):
    """Declarative value transform of one sink, applied in this order:
    scale/offset, unit conversion source_unit -> sink_unit, valid range, aggregation,
    round, value map, cast, then deadband/heartbeat."""

    model_config = ConfigDict(extra="forbid")

    scale: float | None = None
    offset: float | None = None
    source_unit: str | None = None
    sink_unit: str | None = None
    # Valid range in the sink's unit; values outside are dropped or limited to it.
    min: float | None = None
    max: float | None = None
    out_of_range: Literal[OUT_OF_RANGE] | None = None  # default: drop
    # One value per window of this many seconds instead of every sample.
    window: float | None = Field(default=None, gt=0)
    aggregate: Literal[AGGREGATES] | None = None
    round: int | None = Field(default=None, ge=0, le=12)
    # Code -> meaning, e.g. {"0": "idle", "1": "running", "*": "unknown"}; "*" = any other.
    value_map: dict[str, bool | int | float | str] | None = None
    cast: Literal[CASTS] | None = None  # WoT type of the published value
    deadband: float | None = Field(default=None, ge=0)  # absolute; report-by-exception
    # Publish an unchanged value again after this many seconds, so silence means a fault.
    heartbeat: float | None = Field(default=None, gt=0)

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
    semantic_id: str = ""  # as DataPoint.semantic_id, for the published value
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


class AdsConnector(_BaseConnector):
    protocol: Literal["ads"]
    connection: AdsConnection
    datapoints: list[AdsDataPoint] = Field(default_factory=list)


class HttpConnector(_BaseConnector):
    protocol: Literal["http"]
    connection: HttpConnection
    datapoints: list[HttpDataPoint] = Field(default_factory=list)


class MqttSourceConnector(_BaseConnector):
    protocol: Literal["mqtt"]
    connection: MqttSourceConnection
    datapoints: list[MqttSourceDataPoint] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_loop(self):
        """Reading a topic this adapter publishes on would feed its own output back."""
        published = {dp.local_topic for dp in self.datapoints} if not self.mappings else \
            {s.local_topic for m in self.mappings for s in m.sinks}
        looped = sorted({dp.address.topic for dp in self.datapoints} & published)
        if looped:
            raise ValueError(f"source topics {looped} are also published by this connector; "
                             "use another local topic")
        return self


ConnectorConfig = Annotated[
    Union[ModbusConnector, OpcUaConnector, S7Connector, AdsConnector, HttpConnector, MqttSourceConnector],
    Field(discriminator="protocol"),
]

_ADAPTER = TypeAdapter(ConnectorConfig)


def parse_connector(data: dict | str | bytes) -> ConnectorConfig:
    """Deserialize + validate a connector config (dict or JSON text) into its
    protocol-specific model. Raises pydantic.ValidationError on bad input."""
    if isinstance(data, (str, bytes, bytearray)):
        return _ADAPTER.validate_json(data)
    return _ADAPTER.validate_python(data)
