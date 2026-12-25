"""Extract lineage from a device's Protocol Interface Mapping Configuration (PIMC).

For every published value (a sink of the mapping) this says where it came from and
what the gateway did to it, so each stored series can be traced back to the source
address and its scaling (docs/interface-mapping.md):

    {device, sink (idShort of the MQTT property), sources: ["InterfaceS7/torque_raw"],
     transform: {"scale": 0.01, ...} | None, lua: bool, payload: "value-ts"}
"""

import re

from .aid_parser import _device_from_id


ID_SHORT = "ProtocolInterfaceMappingConfiguration"


def id_short(text: str) -> str:
    """Same rule as the orchestrator's ids.id_short (AASd-002)."""
    s = re.sub(r"[^A-Za-z0-9_]", "_", str(text))
    if s and not s[0].isalpha():
        s = "id_" + s
    return s or "Item"


def _child(sme: dict | None, id_short: str) -> dict | None:
    items = (sme or {}).get("value") or (sme or {}).get("submodelElements") or []
    return next((e for e in items if isinstance(e, dict) and e.get("idShort") == id_short), None)


def _prop(sme: dict | None, id_short: str):
    e = _child(sme, id_short)
    return e.get("value") if e else None


def _keys(ref: dict | None) -> list[str]:
    return [k.get("value", "") for k in ((ref or {}).get("value") or {}).get("keys") or []]


def _number(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f.is_integer() and "." not in str(v) else f


def parse_pimc(submodel: dict) -> list[dict]:
    if not submodel or submodel.get("idShort") != ID_SHORT:
        return []
    device = _device_from_id(submodel.get("id", ""))
    out = []
    for config in (_child(submodel, "MappingConfigurations") or {}).get("value", []):
        sources = []
        for s in (_child(config, "Sources") or {}).get("value", []):
            keys = _keys(_child(s, "Source"))
            if len(keys) > 1:
                sources.append(f"{keys[1]}/{keys[-1]}")
        lua = _child(config, "Transformation") is not None
        for s in (_child(config, "Sinks") or {}).get("value", []):
            keys = _keys(_child(s, "Sink"))
            if not keys:
                continue
            transform = {e["idShort"]: _number(e.get("value"))
                         for e in (_child(s, "ValueTransform") or {}).get("value", [])
                         if e.get("value") not in (None, "")}
            if isinstance(transform.get("ValueMap"), list):
                transform["ValueMap"] = {_prop(e, "SourceValue"): _prop(e, "SinkValue") for e in transform["ValueMap"]}
            out.append({
                "device": device,
                "sink": keys[-1],
                "sources": sources,
                "transform": transform or None,
                "lua": lua,
                "payload": _prop(s, "PayloadFormat") or "value-ts",
            })
    return out
