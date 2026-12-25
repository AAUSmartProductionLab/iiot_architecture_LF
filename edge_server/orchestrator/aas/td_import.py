"""W3C WoT Thing Description -> AID (the reverse of td_export, IDTA 02017 Annex D).

A device or integrator may ship a Thing Description instead of an AAS. It is rewritten
as the AAS JSON of an AID, so there is one decoder for both (aid_import). One Interface
is made per protocol the Thing's forms use.
"""

from __future__ import annotations

from urllib.parse import urljoin, urlsplit

from . import bindings, ids
from .bindings import BindingError
from .td_export import CONTEXT_PREFIXES

# Namespaces of the W3C bindings (drafts included) -> the prefix the decoders know.
_NAMESPACES = {iri.rstrip("/#"): prefix for prefix, iri in CONTEXT_PREFIXES.items()} | {
    "https://www.w3.org/2026/wot/s7comm": "s7v",
    "https://www.w3.org/2026/wot/ads": "adsv",
    "https://www.w3.org/2011/http": "htv",
}
_READ_OPS = {"readproperty", "observeproperty"}


def _prefixes(context) -> dict[str, str]:
    """Prefix used in this TD -> prefix the decoders know."""
    out = {p: p for p in CONTEXT_PREFIXES}
    for entry in context if isinstance(context, list) else [context]:
        if isinstance(entry, dict):
            for prefix, iri in entry.items():
                known = _NAMESPACES.get(str(iri).rstrip("/#"))
                if known:
                    out[prefix] = known
    return out


def _prop(id_short: str, value) -> dict:
    if isinstance(value, bool):
        return {"modelType": "Property", "idShort": id_short, "valueType": "xs:boolean", "value": str(value).lower()}
    value_type = "xs:int" if isinstance(value, int) else "xs:double" if isinstance(value, float) else "xs:string"
    return {"modelType": "Property", "idShort": id_short, "valueType": value_type, "value": str(value)}


def _smc(id_short: str, value: list) -> dict:
    return {"modelType": "SubmodelElementCollection", "idShort": id_short, "value": value}


def _terms(source: dict, prefixes: dict[str, str]) -> dict:
    """`s7v:dbNumber` -> `s7v_dbNumber`, with the TD's own prefix resolved."""
    out = {}
    for key, value in source.items():
        prefix, _, term = str(key).partition(":")
        if term and prefix in prefixes:
            if isinstance(value, str) and value.partition(":")[0] in prefixes:
                value = value.partition(":")[2]  # adsv:REAL -> REAL
            out[f"{prefixes[prefix]}_{term}"] = value
    return out


def _schema(schema: dict) -> list[dict]:
    out = [_prop(k, schema[k]) for k in ("title", "type", "unit") if isinstance(schema.get(k), str)]
    members = schema.get("properties")
    if isinstance(members, dict) and members:
        out.append(_smc("properties", [
            _smc(ids.id_short(name), [_prop("key", name), *_schema(member)]) for name, member in members.items()]))
    items = schema.get("items")
    if isinstance(items, dict):
        out.append(_smc("items", _schema(items)))
    elif isinstance(items, list):  # one schema per element
        described = [(i, item) for i, item in enumerate(items) if item]
        if len(described) != 1:
            raise BindingError("an array may describe one of its elements; use one property per element")
        out.append(_smc("items", [_prop("key", str(described[0][0])), *_schema(described[0][1])]))
    meaning = schema.get("@type")
    if isinstance(meaning, str) and meaning:
        out.append({"modelType": "ReferenceElement", "idShort": "valueSemantics", "value": {
            "type": "ExternalReference", "keys": [{"type": "GlobalReference", "value": meaning}]}})
    return out


def _target(protocol: str, base: str, form: dict, terms: dict) -> tuple[str, str]:
    """(interface base, href relative to it) of one form."""
    href = str(form.get("href") or "")
    absolute = urlsplit(href).scheme in bindings.SCHEMES
    if protocol == "mqtt":
        # The W3C MQTT binding puts the topic in mqv:topic/mqv:filter and the broker in href.
        url = urlsplit(href if absolute else base)
        topic = terms.pop("mqv_topic", None) or terms.pop("mqv_filter", None)
        if isinstance(topic, list):
            if len(topic) != 1:
                raise BindingError("mqv:filter lists several topics: describe one per property")
            topic = topic[0]
        return f"mqtt://{url.netloc}", str(topic or (url.path.removeprefix("/") if absolute else href))
    if not absolute:
        return base, href
    url = urlsplit(href)
    tail = url.path.removeprefix("/") + (f"?{url.query}" if url.query else "")
    if protocol == "http":
        return f"{url.scheme}://{url.netloc}/", tail
    if protocol == "opcua":
        path, _, query = href.partition("?")
        return path.rstrip("/"), f"/?{query}"
    # s7://host/rack,slot/address and modbus+tcp://host:port/unit/address: the first
    # segment belongs to the endpoint. ads://host/address: all of it is the address.
    if protocol == "ads":
        return f"{url.scheme}://{url.netloc}/", tail
    first, _, rest = tail.partition("/")
    return f"{url.scheme}://{url.netloc}/{first}/", f"./{rest}" if protocol == "s7" else rest


def aid_from_td(td: dict) -> dict:
    """The AID submodel (AAS JSON) with the readable properties of a Thing Description."""
    if not isinstance(td.get("properties"), dict) or not td["properties"]:
        raise BindingError("the Thing Description has no properties")
    prefixes = _prefixes(td.get("@context"))
    base = str(td.get("base") or "")
    endpoint_terms = _terms(td, prefixes)
    interfaces: dict[tuple[str, str], list[dict]] = {}
    problems = []
    for name, prop in td["properties"].items():
        if prop.get("writeOnly"):
            continue
        forms = prop.get("forms") or []
        usable = []
        for form in forms:
            ops = form.get("op") or sorted(_READ_OPS)
            protocol = bindings.SCHEMES.get(urlsplit(urljoin(base, str(form.get("href") or ""))).scheme) \
                or bindings.SCHEMES.get(urlsplit(base).scheme)
            if protocol and _READ_OPS & set([ops] if isinstance(ops, str) else ops):
                usable.append((protocol, form))
        if not usable:
            problems.append(f"{name}: no readable form with a supported protocol")
        seen = set()
        for protocol, form in usable:
            if protocol in seen:
                continue  # e.g. one form to read and one to observe the same value
            seen.add(protocol)
            terms = _terms(form, prefixes)
            iface_base, href = _target(protocol, base, form, terms)
            interfaces.setdefault((protocol, iface_base), []).append(_smc(ids.id_short(name), [
                _prop("key", name), *_schema(prop),
                _smc("forms", [_prop("href", href),
                               *[_prop(k, v) for k, v in terms.items() if isinstance(v, (str, int, float))]]),
            ]))
    if problems:
        raise BindingError("; ".join(problems))

    declared = td.get("securityDefinitions") or {}
    selected = td.get("security") or []
    schemes = [declared.get(s, {}).get("scheme", s) for s in ([selected] if isinstance(selected, str) else selected)]
    security = _smc("securityDefinitions", [_smc(f"{s}_sc", [_prop("scheme", s)]) for s in schemes])
    elements = []
    for i, ((protocol, iface_base), affordances) in enumerate(interfaces.items()):
        elements.append({
            **_smc(f"Interface{ids.id_short(protocol).upper()}{i or ''}", [
                _smc("EndpointMetadata", [_prop("base", iface_base), security,
                                          *[_prop(k, v) for k, v in endpoint_terms.items()
                                            if isinstance(v, (str, int, float))]]),
                _smc("InteractionMetadata", [_smc("properties", affordances)]),
            ]),
            "supplementalSemanticIds": [{"type": "ExternalReference", "keys": [
                {"type": "GlobalReference", "value": bindings.PROTOCOL_IRIS[protocol]}]}],
        })
    return {"modelType": "Submodel", "id": str(td.get("id") or "urn:td"), "idShort": "AssetInterfacesDescription",
            "submodelElements": elements}
