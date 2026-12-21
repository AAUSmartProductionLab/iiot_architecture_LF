"""AID -> connector: provision an adapter from an Asset Interfaces Description.

The orchestrator already generates the AID from a connector (asset_interfaces_builder)
and the ingestor configures storage from the AID's MQTT interface (ingestor/aid_parser).
This closes the loop: given an AID, from this system or written by a machine builder
or integrator, the source interface is decoded back into the connector that the
gateway deploys. The AID is then the single data contract for both ends of the
pipeline, the adapter that reads the asset and the ingestor that stores its data.

Input is the AAS JSON serialisation of the submodel (as BaSyx or the AASX Package
Explorer exports it). Only the interface of a protocol the gateway supports is used;
other interfaces (e.g. MQTT, HTTP) are skipped.
"""

from __future__ import annotations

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


def connector_from_aid(submodel: dict, device_key: str, *, interface: str | None = None,
                       local_topic_prefix: str = "devices") -> dict:
    """Decode one source interface of an AID into a connector (the /provision payload).

    interface: idShort of the Interface SMC to use when the AID has several.
    Raises BindingError with a readable reason when the AID cannot be used.
    """
    candidates = source_interfaces(submodel)
    if interface:
        candidates = [c for c in candidates if c[1].get("idShort") == interface]
    if not candidates:
        raise BindingError("the AID has no interface for a supported protocol (Modbus TCP, OPC UA, S7)")
    if len(candidates) > 1:
        names = ", ".join(c[1].get("idShort", "?") for c in candidates)
        raise BindingError(f"the AID has several source interfaces ({names}); choose one")
    protocol, iface = candidates[0]
    decode = bindings.DECODERS[protocol]
    endpoint = _flat(_child(iface, "EndpointMetadata"))
    base = endpoint.get("base", "")
    properties = _child(_child(iface, "InteractionMetadata"), "properties")

    connection, datapoints, polling = None, [], []
    for aff in _children(properties):
        prop, forms = _flat(aff), _flat(_child(aff, "forms"))
        conn, address, datatype = decode(base, endpoint, forms)
        if connection is None:
            connection = conn
        elif conn != connection:
            raise BindingError("properties of one interface point at different controllers")
        name = str(prop.get("key") or aff.get("idShort"))
        if not datatype:  # OPC UA forms carry no protocol type: use the WoT type
            datatype = {"boolean": "bool", "integer": "int32", "string": "string"}.get(prop.get("type"), "float32")
        datapoints.append({
            "name": name,
            "datatype": datatype,
            "unit": prop.get("unit") or "",
            "local_topic": f"{local_topic_prefix}/{device_key}/{name}",
            "address": address,
        })
        for key in ("s7v_pollingTime", "modv_pollingTime"):
            if forms.get(key):
                polling.append(int(forms[key]))
    if not datapoints:
        raise BindingError("the interface has no properties")

    if protocol == "s7":
        for key in ("controller", "localTsap", "remoteTsap", "pduSize"):
            if endpoint.get(f"s7v_{key}") not in (None, "", "ANY"):
                connection[key] = endpoint[f"s7v_{key}"]
    out = {"device_id": device_key, "protocol": protocol, "connection": connection, "datapoints": datapoints}
    if polling:
        out["interval"] = min(polling) / 1000.0  # one poll loop per adapter: use the fastest
    return out
