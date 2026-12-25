"""AID -> W3C WoT Thing Description (IDTA 02017 Annex D mapping).

Served by GET /api/aas/td. Makes the claim that the S7 and ADS extensions map 1:1 to a Thing Description checkable:
every `<prefix>_<term>` form element becomes `<prefix>:<term>` and the prefix is
declared in @context with the binding's namespace, so a WoT consumer (e.g.
node-wot) can read the result. Values are kept as stored; numeric binding terms
are turned back into numbers.
"""

from __future__ import annotations

from . import bindings
from .aid_import import _child, _children, _flat, _semantic_ref

CONTEXT_PREFIXES = {
    "s7v": bindings.S7_NS,
    "adsv": bindings.ADS_NS,
    "modv": bindings.MODBUS_NS,
    "uav": bindings.OPCUA_NS,
    "mqv": "https://www.w3.org/2019/wot/mqtt#",
    "htv": "http://www.w3.org/2011/http#",
}
_NUMERIC = {"s7v:dbNumber", "s7v:byteOffset", "s7v:bitOffset", "s7v:length", "s7v:pollingTime",
            "s7v:timeout", "s7v:pduSize", "s7v:localTsap", "s7v:remoteTsap", "modv:pollingTime",
            "modv:timeout", "adsv:amsPort", "adsv:indexGroup", "adsv:indexOffset", "adsv:length",
            "adsv:pollingTime"}


def _term(key: str) -> str:
    prefix, _, rest = key.partition("_")
    return f"{prefix}:{rest}" if prefix in CONTEXT_PREFIXES and rest else key


def _value(key: str, v):
    if key in _NUMERIC:
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    if isinstance(v, str) and v in ("true", "false"):
        return v == "true"
    return v


def _schema(aff: dict) -> dict:
    p = _flat(aff)
    out = {k: p[k] for k in ("title", "type", "unit") if p.get(k) not in (None, "")}
    number = int if out.get("type") == "integer" else float
    limits = _child(aff, "min_max") or {}
    for term, bound in (("minimum", "min"), ("maximum", "max")):
        if limits.get(bound) not in (None, ""):
            out[term] = number(limits[bound])
    allowed = [e.get("value") for e in _children(_child(aff, "enum"))]
    if allowed:  # the AID stores them as text
        out["enum"] = [number(v) if out.get("type") in ("integer", "number") else
                       str(v).lower() == "true" if out.get("type") == "boolean" else v for v in allowed]
    if _semantic_ref(aff):
        out["@type"] = _semantic_ref(aff)
    nested = _child(aff, "properties")
    if nested:
        out["properties"] = {str(_flat(n).get("key") or n["idShort"]): _schema(n) for n in _children(nested)}
    items = _child(aff, "items")
    if items:
        index = str(_flat(items).get("key") or "")
        # One element of an array: TD 1.1 lists the schemas of the elements in order.
        out["items"] = [{} for _ in range(int(index))] + [_schema(items)] if index.isdigit() else _schema(items)
    return out


def interface_to_td(iface: dict, thing_id: str) -> dict:
    endpoint = _flat(_child(iface, "EndpointMetadata"))
    used = set()
    td = {
        "id": thing_id,
        "title": _flat(iface).get("title") or iface.get("idShort"),
        "securityDefinitions": {"nosec_sc": {"scheme": "nosec"}},
        "security": ["nosec_sc"],
        "base": endpoint.get("base", ""),
        "properties": {},
    }
    for key, v in endpoint.items():
        if key not in ("base", "contentType"):
            td[_term(key)] = _value(_term(key), v)
            used.add(key.partition("_")[0])
    properties = _child(_child(iface, "InteractionMetadata"), "properties")
    for aff in _children(properties):
        p = _flat(aff)
        form = {}
        for key, v in _flat(_child(aff, "forms")).items():
            form[_term(key)] = _value(_term(key), v)
            used.add(key.partition("_")[0])
        form.setdefault("contentType", endpoint.get("contentType", "application/json"))
        form["op"] = ["readproperty", "observeproperty"]
        name = str(p.get("key") or aff["idShort"])
        td["properties"][name] = {**_schema(aff), "readOnly": True,
                                  "observable": p.get("observable", True), "forms": [form]}
    context = {k: v for k, v in CONTEXT_PREFIXES.items() if k in used}
    td = {"@context": ["https://www.w3.org/2022/wot/td/v1.1", context] if context
          else "https://www.w3.org/2022/wot/td/v1.1", **td}
    return td


def aid_to_tds(submodel: dict, thing_id: str) -> dict[str, dict]:
    """One Thing Description per AID Interface, keyed by the Interface idShort."""
    return {i["idShort"]: interface_to_td(i, f"{thing_id}#{i['idShort']}")
            for i in submodel.get("submodelElements", [])}
