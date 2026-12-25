"""Protocol Interface Mapping Configuration (PIMC): the gateway's mapping as a submodel.

The AID (IDTA 02017) of a device describes two interfaces: the source interface the
gateway reads (S7, Modbus TCP, OPC UA, ADS, HTTP or MQTT) and the MQTT interface it publishes on. What
happens in between (which source feeds which topic, scaling, unit conversion, type
casts, the {value, ts} payload) was so far only in the gateway's code. The PIMC
describes it in the AAS, so the AAS holds the whole data path:

    AID source interface  --PIMC (sources -> transformation -> sinks)-->  AID MQTT interface

Structure: an AIMC 2.0 (IDTA 02027) profile. MappingConfigurations, Sources, Sinks,
SourceId, SinkId, DefaultPollingInterval, PollingInterval and the Lua Transformation
Blob keep their AIMC semanticIds and meaning; a Sink here references a property of an
AID interface (a protocol endpoint) rather than a submodel property, which AIMC 2.0
lists as future work. The PIMC adds, in its own namespace:

  MappingConfiguration/SourceInterface, SinkInterface   references to the AID interfaces
  MappingConfiguration/Executor                         the gateway AAS that runs the mapping
  Sink/ValueTransform                                   Scale, Offset, SourceUnit, SinkUnit,
                                                        Min, Max, OutOfRange, Window, Aggregate,
                                                        Round, ValueMap, Cast, Deadband,
                                                        Heartbeat (declarative)
  Sink/PayloadFormat                                    value-ts | value

Specification: docs/interface-mapping.md. This module builds the submodel from a
connector (`build`), and compiles a PIMC (plus the AID it references) back into the
connector the gateway runs (`mappings_from_pimc`).
"""

from __future__ import annotations

import base64

from basyx.aas import model

from . import ids
from .aid_import import _child, _children, _flat, _leaves, _semantic_ref, connector_and_refs
from .bindings import BindingError, json_type

AIMC = "https://admin-shell.io/idta/AssetInterfacesMappingConfiguration/2/0/"
AIMC_LIST = "https://admin-shell.io/idta/AssetInterfacesMappingConfiguration/1/0/MappingConfigurations"
PIMC = "https://smart-production.aau.dk/idta/ProtocolInterfaceMappingConfiguration/1/0/"
ID_SHORT = "ProtocolInterfaceMappingConfiguration"

# ValueTransform properties: idShort -> (connector key, AAS value type)
TRANSFORM_TERMS = {
    "Scale": ("scale", model.datatypes.Double),
    "Offset": ("offset", model.datatypes.Double),
    "SourceUnit": ("source_unit", model.datatypes.String),
    "SinkUnit": ("sink_unit", model.datatypes.String),
    "Min": ("min", model.datatypes.Double),
    "Max": ("max", model.datatypes.Double),
    "OutOfRange": ("out_of_range", model.datatypes.String),
    "Window": ("window", model.datatypes.Double),
    "Aggregate": ("aggregate", model.datatypes.String),
    "Round": ("round", model.datatypes.Int),
    "Cast": ("cast", model.datatypes.String),
    "Deadband": ("deadband", model.datatypes.Double),
    "Heartbeat": ("heartbeat", model.datatypes.Double),
}
# Next to them, ValueMap: a list of SourceValue -> SinkValue pairs (connector key `value_map`).
VALUE_MAP = "ValueMap"

MC = AIMC + "MappingConfiguration"


def _ext(iri: str) -> model.ExternalReference:
    return model.ExternalReference((model.Key(model.KeyTypes.GLOBAL_REFERENCE, iri),))


def _affordance_ref(aid_id: str, interface: str, prop: str) -> model.ModelReference:
    smc = model.KeyTypes.SUBMODEL_ELEMENT_COLLECTION
    return model.ModelReference((
        model.Key(model.KeyTypes.SUBMODEL, aid_id),
        model.Key(smc, interface),
        model.Key(smc, "InteractionMetadata"),
        model.Key(smc, "properties"),
        model.Key(smc, ids.id_short(prop)),
    ), model.SubmodelElementCollection)


def _interface_ref(aid_id: str, interface: str) -> model.ModelReference:
    return model.ModelReference((
        model.Key(model.KeyTypes.SUBMODEL, aid_id),
        model.Key(model.KeyTypes.SUBMODEL_ELEMENT_COLLECTION, interface),
    ), model.SubmodelElementCollection)


# --- connector helpers ------------------------------------------------------------

def identity_mappings(datapoints: list[dict]) -> list[dict]:
    """What the gateway does without a mapping: each datapoint is published as read."""
    return [{
        "id": dp["name"],
        "sources": {dp["name"]: dp["name"]},
        "sinks": [{"sink_id": dp["name"], "name": dp["name"], "local_topic": dp.get("local_topic", ""),
                   "unit": dp.get("unit", ""), "payload": "value-ts"}],
    } for dp in datapoints]


def _mapped_type(values: list) -> str:
    """Datatype of a value map's results."""
    if all(isinstance(v, bool) for v in values):
        return "boolean"
    if any(isinstance(v, (str, bool)) for v in values):
        return "string"
    return "integer" if all(isinstance(v, int) for v in values) else "number"


def published_points(connector: dict) -> list[dict]:
    """The values the gateway publishes, as datapoint dicts for the AID MQTT interface.

    Identity (no mappings): the datapoints themselves. With mappings: one per sink, with
    the sink's unit and the type after its cast.
    """
    datapoints = connector.get("datapoints") or []
    mappings = connector.get("mappings") or []
    if not mappings:
        return list(datapoints)
    by_name = {dp["name"]: dp for dp in datapoints}
    out = []
    for m in mappings:
        for s in m.get("sinks") or []:
            tr = s.get("transform") or {}
            source = by_name.get((m.get("sources") or {}).get(s["sink_id"], ""), {})
            value_map = tr.get("value_map")
            if tr.get("cast"):
                datatype = tr["cast"]
            elif value_map:
                datatype = _mapped_type(list(value_map.values()))
            elif tr.get("aggregate") == "count":
                datatype = "integer"
            elif tr.get("aggregate") == "mean":
                datatype = "number"
            elif m.get("transformation") or tr.get("scale") is not None or tr.get("offset") is not None \
                    or tr.get("sink_unit"):
                datatype = "number"
            else:
                datatype = json_type(source.get("datatype", "")) if source else "number"
            point = {
                "name": s["name"],
                "datatype": datatype,
                "unit": s.get("unit") or tr.get("sink_unit") or source.get("unit", ""),
                "local_topic": s.get("local_topic", ""),
                "description": s.get("description") or s["name"],
            }
            # Which values a consumer can expect, for the AID schema (min_max, enum).
            if value_map:
                point["enum"] = list(dict.fromkeys(value_map.values()))
            elif tr.get("aggregate") not in ("sum", "count"):
                point.update({k: tr[k] for k in ("min", "max") if tr.get(k) is not None})
            if (s.get("payload") or "value-ts") != "value-ts":
                point["payload"] = s["payload"]
            # A value passed on as measured keeps its source's meaning.
            semantic = s.get("semantic_id") or ("" if value_map or m.get("transformation")
                                                else source.get("semantic_id"))
            if semantic:
                point["semantic_id"] = semantic
            out.append(point)
    return out


# --- builder ------------------------------------------------------------------------

class InterfaceMappingBuilder:
    def __init__(self, semantic_factory, element_factory):
        self.sf, self.ef = semantic_factory, element_factory

    def _prop(self, id_short, value, iri, value_type=None):
        return model.Property(id_short=id_short, value_type=value_type or model.datatypes.String,
                              value=value, semantic_id=_ext(iri))

    def _source(self, aid_id, interface, source_id, dp_name, polling):
        items = [model.ReferenceElement(id_short="Source", value=_affordance_ref(aid_id, interface, dp_name),
                                        semantic_id=_ext(MC + "/Source/Source"))]
        if polling:
            items.append(self._prop("PollingInterval", float(polling), MC + "/Source/PollingInterval",
                                    model.datatypes.Double))
        items.append(self._prop("SourceId", source_id, MC + "/Source/SourceId"))
        return model.SubmodelElementCollection(id_short=None, value=items, semantic_id=_ext(MC + "/Source"))

    def _value_map(self, value_map: dict):
        def pair(source, value):
            vt = (model.datatypes.Boolean if isinstance(value, bool) else model.datatypes.Int
                  if isinstance(value, int) else model.datatypes.Double if isinstance(value, float)
                  else model.datatypes.String)
            return model.SubmodelElementCollection(id_short=None, semantic_id=_ext(PIMC + "ValueTransform/ValueMap/Entry"), value=[
                self._prop("SourceValue", str(source), PIMC + "ValueTransform/ValueMap/SourceValue"),
                self._prop("SinkValue", value, PIMC + "ValueTransform/ValueMap/SinkValue", vt)])
        return model.SubmodelElementList(
            id_short=VALUE_MAP, type_value_list_element=model.SubmodelElementCollection, order_relevant=False,
            semantic_id=_ext(PIMC + "ValueTransform/ValueMap"),
            semantic_id_list_element=_ext(PIMC + "ValueTransform/ValueMap/Entry"),
            value=[pair(k, v) for k, v in value_map.items()])

    def _sink(self, aid_id, sink):
        items = [
            model.ReferenceElement(id_short="Sink", value=_affordance_ref(aid_id, "InterfaceMQTT", sink["name"]),
                                   semantic_id=_ext(MC + "/Sink/Sink")),
            self._prop("SinkId", sink["sink_id"], MC + "/Sink/SinkId"),
            self._prop("PayloadFormat", sink.get("payload") or "value-ts", PIMC + "Sink/PayloadFormat"),
        ]
        tr = {k: v for k, v in (sink.get("transform") or {}).items() if v is not None}
        if tr:
            terms = []
            for id_short, (key, vt) in TRANSFORM_TERMS.items():
                if key in tr:
                    value = tr[key]
                    value = float(value) if vt is model.datatypes.Double else value
                    terms.append(self._prop(id_short, value, PIMC + "ValueTransform/" + id_short, vt))
            if tr.get("value_map"):
                terms.append(self._value_map(tr["value_map"]))
            items.append(model.SubmodelElementCollection(id_short="ValueTransform", value=terms,
                                                         semantic_id=_ext(PIMC + "ValueTransform")))
        return model.SubmodelElementCollection(id_short=None, value=items, semantic_id=_ext(MC + "/Sink"))

    def _configuration(self, m, *, aid_id, source_interface, interval, executor):
        items = [
            model.ReferenceElement(id_short="SourceInterface", value=_interface_ref(aid_id, source_interface),
                                   semantic_id=_ext(PIMC + "MappingConfiguration/SourceInterface")),
            model.ReferenceElement(id_short="SinkInterface", value=_interface_ref(aid_id, "InterfaceMQTT"),
                                   semantic_id=_ext(PIMC + "MappingConfiguration/SinkInterface")),
        ]
        if executor:
            items.append(model.ReferenceElement(
                id_short="Executor",
                value=model.ModelReference((model.Key(model.KeyTypes.ASSET_ADMINISTRATION_SHELL, executor),),
                                           model.AssetAdministrationShell),
                semantic_id=_ext(PIMC + "MappingConfiguration/Executor")))
        if interval:
            items.append(self._prop("DefaultPollingInterval", float(interval), MC + "/DefaultPollingInterval",
                                    model.datatypes.Double))
        if m.get("transformation"):
            items.append(model.Blob(id_short="Transformation", content_type="text/plain",
                                    value=m["transformation"].encode("utf-8"),
                                    semantic_id=_ext(MC + "/Transformation")))
        items.append(model.SubmodelElementList(
            id_short="Sources", type_value_list_element=model.SubmodelElementCollection,
            semantic_id_list_element=_ext(MC + "/Source"), order_relevant=False,
            semantic_id=_ext(MC + "/Sources"),
            value=[self._source(aid_id, source_interface, sid, dp, None) for sid, dp in m["sources"].items()]))
        items.append(model.SubmodelElementList(
            id_short="Sinks", type_value_list_element=model.SubmodelElementCollection,
            semantic_id_list_element=_ext(MC + "/Sink"), order_relevant=False,
            semantic_id=_ext(MC + "/Sinks"),
            value=[self._sink(aid_id, s) for s in m["sinks"]]))
        return model.SubmodelElementCollection(
            id_short=None, value=items, semantic_id=_ext(MC),
            supplemental_semantic_id=[_ext(PIMC + "MappingConfiguration")])

    def build(self, system_id: str, *, connector: dict, source_interface: str,
              executor_aas_id: str | None = None) -> model.Submodel:
        """PIMC of one device: its connector's mappings (identity when it has none)."""
        aid_id = ids.submodel_id(system_id, "AssetInterfacesDescription")
        mappings = connector.get("mappings") or identity_mappings(connector.get("datapoints") or [])
        configurations = [
            self._configuration(m, aid_id=aid_id, source_interface=source_interface,
                                interval=connector.get("interval"), executor=executor_aas_id)
            for m in mappings
        ]
        return model.Submodel(
            id_=ids.submodel_id(system_id, ID_SHORT),
            id_short=ID_SHORT,
            kind=model.ModellingKind.INSTANCE,
            semantic_id=_ext(PIMC + "Submodel"),
            supplemental_semantic_id=[_ext(AIMC + "Submodel")],
            submodel_element=[model.SubmodelElementList(
                id_short="MappingConfigurations", type_value_list_element=model.SubmodelElementCollection,
                semantic_id_list_element=_ext(MC), order_relevant=False,
                semantic_id=_ext(AIMC_LIST), value=configurations)],
        )


# --- import: PIMC (+ AID) -> connector -------------------------------------------------

def _keys(ref_element: dict | None) -> list[dict]:
    return ((ref_element or {}).get("value") or {}).get("keys") or []


def _resolve(aid: dict | None, keys: list[dict]) -> dict | None:
    """Walk an AAS reference's keys inside the given submodel JSON."""
    if not aid or not keys or keys[0].get("type") != "Submodel" or keys[0].get("value") != aid.get("id"):
        return None
    node = aid
    for k in keys[1:]:
        node = _child(node, k.get("value"))
        if node is None:
            return None
    return node


def _blob_text(blob: dict | None) -> str | None:
    if not blob or not blob.get("value"):
        return None
    try:
        return base64.b64decode(blob["value"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return blob["value"]  # some tools store the script as plain text


def _transform(sink: dict) -> dict | None:
    collection = _child(sink, "ValueTransform")
    terms = _flat(collection)
    out = {}
    for id_short, (key, vt) in TRANSFORM_TERMS.items():
        v = terms.get(id_short)
        if v in (None, ""):
            continue
        out[key] = float(v) if vt is model.datatypes.Double else (int(v) if vt is model.datatypes.Int else v)
    pairs = {}
    for entry in _children(_child(collection, VALUE_MAP)):
        flat = _flat(entry)
        if flat.get("SourceValue") is None or flat.get("SinkValue") is None:
            raise BindingError("a ValueMap entry needs SourceValue and SinkValue")
        value_type = str((_child(entry, "SinkValue") or {}).get("valueType", "")).lower()
        value = flat["SinkValue"]
        pairs[str(flat["SourceValue"])] = float(value) if value_type.endswith(("double", "float", "decimal")) else value
    if pairs:
        out["value_map"] = pairs
    return out or None


def _affordance_path(keys: list[dict]) -> tuple[str, ...]:
    """idShort path of a reference below InteractionMetadata/properties."""
    values = [str(k.get("value")) for k in keys]
    return tuple(values[4:]) if values[2:4] == ["InteractionMetadata", "properties"] else tuple(values[-1:])


def mappings_from_pimc(pimc: dict, aid: dict, device_key: str, *,
                       local_topic_prefix: str = "devices") -> dict:
    """Compile a PIMC and the source AID it references into a gateway connector.

    The AID's source interface gives connection and datapoint addresses (only the
    properties a mapping uses are read); the PIMC gives the mappings. A sink's name is
    the `key` of the MQTT property it references when that property is in `aid`, else
    the last idShort of the reference; its gateway topic is <prefix>/<device>/<name>.
    Raises BindingError with a readable reason.
    """
    semantics = {k.get("value") for r in [(pimc or {}).get("semanticId") or {},
                                           *((pimc or {}).get("supplementalSemanticIds") or [])]
                 for k in r.get("keys", [])}
    if not pimc or (pimc.get("idShort") != ID_SHORT and not semantics & {PIMC + "Submodel", AIMC + "Submodel"}):
        raise BindingError("not a ProtocolInterfaceMappingConfiguration (or AIMC 2.0) submodel")
    configurations = _children(_child(pimc, "MappingConfigurations"))
    if not configurations:
        raise BindingError("the mapping has no MappingConfigurations")

    interfaces = {k[1].get("value") for c in configurations
                  for s in _children(_child(c, "Sources"))
                  if len(k := _keys(_child(s, "Source"))) > 1}
    if len(interfaces) != 1:
        raise BindingError(f"the sources must all come from one AID interface (found {sorted(interfaces) or 'none'})")
    interface = interfaces.pop()
    connector, by_affordance = connector_and_refs(aid, device_key, interface=interface,
                                                  local_topic_prefix=local_topic_prefix)

    mappings, used, polling = [], set(), []
    for i, c in enumerate(configurations):
        flat = _flat(c)
        if flat.get("DefaultPollingInterval"):
            polling.append(float(flat["DefaultPollingInterval"]))
        sources = {}
        for s in _children(_child(c, "Sources")):
            keys = _keys(_child(s, "Source"))
            sid = _flat(s).get("SourceId")
            if not sid or not keys:
                raise BindingError(f"MappingConfiguration {i}: a source has no SourceId or reference")
            if keys[0].get("value") != aid.get("id"):
                raise BindingError(f"source {sid} refers to {keys[0].get('value')}, not to the given AID")
            name = by_affordance.get(_affordance_path(keys))
            if not name:
                raise BindingError(f"source {sid}: {keys[-1].get('value')} is not a property of {interface}")
            if _flat(s).get("PollingInterval"):
                polling.append(float(_flat(s)["PollingInterval"]))
            sources[str(sid)] = name
            used.add(name)
        sinks = []
        for s in _children(_child(c, "Sinks")):
            keys = _keys(_child(s, "Sink"))
            sid = _flat(s).get("SinkId")
            if not sid or not keys:
                raise BindingError(f"MappingConfiguration {i}: a sink has no SinkId or reference")
            target = _resolve(aid, keys)
            name = str((_flat(target).get("key") if target else None) or keys[-1].get("value"))
            sink = {"sink_id": str(sid), "name": name,
                    "local_topic": f"{local_topic_prefix}/{device_key}/{name}",
                    "payload": _flat(s).get("PayloadFormat") or "value-ts"}
            # What the AID says about the published value: its unit and meaning.
            schema = next((leaf[2] for leaf in _leaves(target) if leaf[0] in ((), ("value",))), None) if target else None
            if schema and _flat(schema).get("unit"):
                sink["unit"] = _flat(schema)["unit"]
            if schema and _semantic_ref(schema):
                sink["semantic_id"] = _semantic_ref(schema)
            tr = _transform(s)
            if tr:
                sink["transform"] = tr
            sinks.append(sink)
        if not sources or not sinks:
            raise BindingError(f"MappingConfiguration {i} needs at least one source and one sink")
        m = {"id": "+".join(s["name"] for s in sinks), "sources": sources, "sinks": sinks}
        script = _blob_text(_child(c, "Transformation"))
        if script:
            m["transformation"] = script
        mappings.append(m)

    connector["datapoints"] = [dp for dp in connector["datapoints"] if dp["name"] in used]
    connector["mappings"] = mappings
    if polling:
        connector["interval"] = min(polling + ([connector["interval"]] if "interval" in connector else []))
    return connector
