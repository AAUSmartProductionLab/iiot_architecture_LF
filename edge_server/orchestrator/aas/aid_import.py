"""AID -> connector: provision an adapter from an Asset Interfaces Description.

The orchestrator already generates the AID from a connector (asset_interfaces_builder)
and the ingestor configures storage from the AID's MQTT interface (ingestor/aid_parser).
This closes the loop: given an AID, from this system or written by a machine builder
or integrator, the source interface is decoded back into the connector that the
gateway deploys. The AID is then the single data contract for both ends of the
pipeline, the adapter that reads the asset and the ingestor that stores its data.

Input is the AAS JSON serialisation of the submodel (as BaSyx or the AASX Package
Explorer exports it). Only the interface of a protocol the gateway supports is used.
The InterfaceMQTT that this system adds to every device AID describes what the gateway
publishes, so it is a source only when the AID has no other interface, or when asked for.

`check_aid` runs the same decoding without stopping at the first problem, for authors
of AIDs who want to know whether a gateway can use theirs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import bindings
from .bindings import BindingError


def _children(sme: dict | None) -> list[dict]:
    return (sme or {}).get("value") or (sme or {}).get("submodelElements") or []


def _child(sme: dict | None, id_short: str) -> dict | None:
    return next((e for e in _children(sme) if e.get("idShort") == id_short), None)


def _flat(sme: dict | None) -> dict:
    """Property idShort -> value for one SMC (nested collections are skipped)."""
    out = {}
    for e in _children(sme):
        if e.get("modelType") == "Property":
            out[e["idShort"]] = _typed(e)
    return out


def _typed(prop: dict):
    v, t = prop.get("value"), (prop.get("valueType") or "").lower()
    if v is None:
        return None
    if t.endswith("boolean"):
        return str(v).lower() == "true"
    if any(t.endswith(x) for x in ("int", "integer", "long", "short", "byte")) and str(v).lstrip("-").isdigit():
        return int(v)
    return v


def _iris(ref_list: list | None) -> list[str]:
    return [k.get("value", "") for r in ref_list or [] for k in r.get("keys", [])]


def source_interfaces(submodel: dict) -> list[tuple[str, dict]]:
    """[(protocol, Interface SMC)] for the interfaces this gateway can read."""
    if not submodel or submodel.get("idShort") != "AssetInterfacesDescription":
        raise BindingError("not an AssetInterfacesDescription submodel")
    out = []
    for iface in submodel.get("submodelElements", []):
        endpoint = _flat(_child(iface, "EndpointMetadata"))
        protocol = bindings.protocol_of(_iris(iface.get("supplementalSemanticIds")), endpoint.get("base", ""))
        if protocol in bindings.DECODERS:
            out.append((protocol, iface))
    return out


@dataclass
class Decoded:
    """One source interface, decoded property by property."""

    connection: dict | None = None
    datapoints: list[dict] = field(default_factory=list)
    # idShort path below InteractionMetadata/properties -> datapoint name, for mappings.
    refs: dict[tuple[str, ...], str] = field(default_factory=dict)
    polling: list[int] = field(default_factory=list)  # ms
    issues: list[str] = field(default_factory=list)


def _semantic_ref(schema: dict) -> str:
    keys = ((_child(schema, "valueSemantics") or {}).get("value") or {}).get("keys") or []
    return keys[0].get("value", "") if keys else ""


def _leaves(schema: dict, tokens: tuple = (), path: tuple = ()) -> list[tuple[tuple, tuple, dict]]:
    """The single values a payload schema describes: [(JSON Pointer tokens, idShort path, schema)]."""
    members = _children(_child(schema, "properties"))
    if members:
        return [leaf for m in members
                for leaf in _leaves(m, (*tokens, str(_flat(m).get("key") or m.get("idShort"))),
                                    (*path, "properties", m.get("idShort")))]
    items = _child(schema, "items")
    if items is not None:
        index = _flat(items).get("key")
        # Without an index the schema describes every element, not one value.
        return _leaves(items, (*tokens, str(index)), (*path, "items")) if index is not None else []
    return [] if _flat(schema).get("type") in ("object", "array") else [(tokens, path, schema)]


def _affordance(protocol: str, aff: dict, forms: dict, address: dict, datatype: str) -> list[tuple[dict, tuple]]:
    """[(datapoint, idShort path)] for one property affordance."""
    prop = _flat(aff)
    name = str(prop.get("key") or aff.get("idShort"))
    generic = {"boolean": "bool", "integer": "int64", "string": "string"}
    if protocol not in bindings.PAYLOAD_PROTOCOLS:
        if not datatype:  # OPC UA forms carry no protocol type: use the WoT type
            datatype = {**generic, "integer": "int32"}.get(prop.get("type"), "float32")
        dp = {"name": name, "datatype": datatype, "unit": prop.get("unit") or "", "address": address}
        semantic = _semantic_ref(aff)
        return [({**dp, "semantic_id": semantic} if semantic else dp, (aff.get("idShort"),))]
    leaves = _leaves(aff)
    if not leaves:
        raise BindingError("the payload is an object or array whose values are not described in `properties`")
    if {leaf[0] for leaf in leaves} == {("value",), ("ts",)}:
        leaves = [leaf for leaf in leaves if leaf[0] == ("value",)]  # this system's own payload
    out = []
    for tokens, path, schema in leaves:
        flat = _flat(schema)
        dp = {"name": name if len(leaves) == 1 else "_".join((name, *tokens)),
              "datatype": generic.get(flat.get("type"), "float64"), "unit": flat.get("unit") or "",
              "address": {**address, "value_path": bindings.pointer(list(tokens))}}
        if _semantic_ref(schema):
            dp["semantic_id"] = _semantic_ref(schema)
        out.append((dp, (aff.get("idShort"), *path)))
    return out


def _security(iface: dict) -> str | None:
    """The scheme an interface asks for, or None when it is open."""
    endpoint = _child(iface, "EndpointMetadata")
    schemes = [str(_flat(d).get("scheme") or d.get("idShort")) for d in _children(_child(endpoint, "securityDefinitions"))]
    return next((x for x in schemes if x not in ("nosec", "nosec_sc")), None)


def decode_interface(protocol: str, iface: dict) -> Decoded:
    endpoint = _flat(_child(iface, "EndpointMetadata"))
    out = Decoded()
    for aff in _children(_child(_child(iface, "InteractionMetadata"), "properties")):
        forms = _flat(_child(aff, "forms"))
        try:
            conn, address, datatype = bindings.DECODERS[protocol](endpoint.get("base") or "", endpoint, forms)
            if out.connection is not None and conn != out.connection:
                raise BindingError("properties of one interface point at different controllers")
            points = _affordance(protocol, aff, forms, address, datatype)
        except (BindingError, ValueError) as e:
            out.issues.append(f"{aff.get('idShort')}: {e}")
            continue
        out.connection = conn
        for dp, path in points:
            if any(o["name"] == dp["name"] for o in out.datapoints):
                out.issues.append(f"{aff.get('idShort')}: the name {dp['name']!r} is used twice")
                continue
            out.datapoints.append(dp)
            out.refs[path] = dp["name"]
            if len(points) == 1:
                out.refs[path[:1]] = dp["name"]
        for key in ("s7v_pollingTime", "modv_pollingTime", "adsv_pollingTime"):
            if forms.get(key):
                out.polling.append(int(forms[key]))
    if out.connection is not None and protocol == "s7":
        for key in ("controller", "localTsap", "remoteTsap", "pduSize"):
            if endpoint.get(f"s7v_{key}") not in (None, "", "ANY"):
                out.connection[key] = endpoint[f"s7v_{key}"]
    if not out.datapoints and not out.issues:
        out.issues.append("the interface has no properties")
    return out


def select_interface(submodel: dict, interface: str | None = None) -> tuple[str, dict]:
    candidates = source_interfaces(submodel)
    if interface:
        candidates = [c for c in candidates if c[1].get("idShort") == interface]
    elif len(candidates) > 1:
        candidates = [c for c in candidates if c[1].get("idShort") != "InterfaceMQTT"]
    if not candidates:
        raise BindingError("the AID has no interface for a supported protocol "
                           "(Modbus TCP, OPC UA, S7, ADS, HTTP, MQTT)")
    if len(candidates) > 1:
        names = ", ".join(c[1].get("idShort", "?") for c in candidates)
        raise BindingError(f"the AID has several source interfaces ({names}); choose one")
    return candidates[0]


def connector_from_aid(submodel: dict, device_key: str, *, interface: str | None = None,
                       local_topic_prefix: str = "devices") -> dict:
    """Decode one source interface of an AID into a connector (the /provision payload).

    interface: idShort of the Interface SMC to use when the AID has several.
    Raises BindingError with a readable reason when the AID cannot be used.
    """
    return connector_and_refs(submodel, device_key, interface=interface,
                              local_topic_prefix=local_topic_prefix)[0]


def connector_and_refs(submodel: dict, device_key: str, *, interface: str | None = None,
                       local_topic_prefix: str = "devices") -> tuple[dict, dict[tuple[str, ...], str]]:
    """connector_from_aid, plus which AID element (idShort path) each datapoint is."""
    protocol, iface = select_interface(submodel, interface)
    decoded = decode_interface(protocol, iface)
    if decoded.issues:
        raise BindingError("; ".join(decoded.issues))
    scheme = _security(iface)
    if scheme:
        raise BindingError(f"the interface needs {scheme!r} authentication, which connectors do not support")
    for dp in decoded.datapoints:
        dp["local_topic"] = f"{local_topic_prefix}/{device_key}/{dp['name']}"
    out = {"device_id": device_key, "protocol": protocol, "connection": decoded.connection,
           "datapoints": decoded.datapoints}
    if decoded.polling:
        out["interval"] = min(decoded.polling) / 1000.0  # one poll loop per adapter: use the fastest
    return out, decoded.refs


def check_aid(submodel: dict) -> dict:
    """Whether a gateway can read the asset from this AID, per interface, with every problem found."""
    supported = {id(iface): protocol for protocol, iface in source_interfaces(submodel)}
    interfaces = []
    for iface in submodel.get("submodelElements", []):
        protocol = supported.get(id(iface))
        report = {"interface": iface.get("idShort"), "protocol": protocol, "datapoints": [], "issues": []}
        if protocol is None:
            report["issues"].append("no supported protocol in supplementalSemanticIds or base")
        else:
            decoded = decode_interface(protocol, iface)
            report["datapoints"] = [dp["name"] for dp in decoded.datapoints]
            report["issues"] = decoded.issues
            scheme = _security(iface)
            if scheme:
                report["issues"].append(f"needs {scheme!r} authentication, which connectors do not support")
        report["usable"] = not report["issues"]
        interfaces.append(report)
    return {"usable": any(i["usable"] for i in interfaces), "interfaces": interfaces}
