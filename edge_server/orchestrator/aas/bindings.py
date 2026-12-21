"""Protocol bindings for the Asset Interfaces Description (IDTA 02017).

A binding turns one connector (protocol, connection, datapoints) into the
protocol-specific parts of an AID interface, and back again:

    encode:  connection -> EndpointMetadata terms (base, controller, ...)
             datapoint  -> forms terms (href + prefixed binding terms)
    decode:  EndpointMetadata + forms -> connection, address, datatype

Every term carries the semanticId of its vocabulary IRI, so a consumer can
tell `s7v_byteOffset` from `canv_offset` without knowing the idShort convention.

Bindings
--------
* Modbus TCP (``modv_``): IDTA 02017 section 2.24.2 / W3C WoT Modbus binding.
* OPC UA (``uav_``): IDTA 02017 section 2.24.4 / OPC 10101 WoT binding.
* Siemens S7 (``s7v_``): **not covered by AID 1.2**. The W3C WoT Working Group is
  drafting an S7Comm protocol binding (Editor's Draft in w3c/wot-binding-templates,
  bindings/protocols/s7comm, provisional namespace https://www.w3.org/2026/wot/s7comm),
  but it is not yet in the WoT Binding Registry and has no AAS mapping. This project
  brings S7 into the AID the way IDTA added SNMP and CAN to AID 1.2: a prefixed form
  vocabulary, an ``s7://host:port/rack,slot/`` base and a supplementalSemanticId on the
  Interface. Term names, base and address syntax (``%DB1.DBD20:REAL``) are aligned with
  the W3C draft so an S7 AID maps one-to-one to a Thing Description; the terms' IRIs
  are in an AAS namespace (S7_NS, shaped like IDTA's ``.../AssetInterfacesDescription/1/2/CAN/<term>``)
  until IDTA or W3C publish a stable one. Both are in constants, and the draft's
  interface IRI is accepted on import.

Decoding is strict for S7: explicit terms win over the href
address, a form whose href and terms describe different locations is rejected,
and a DB address without a DB number is rejected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit

# --- vocabularies -------------------------------------------------------------

TD_NS = "https://www.w3.org/2019/wot/td#"
HCTL_NS = "https://www.w3.org/2019/wot/hypermedia#"
MODBUS_NS = "https://www.w3.org/2019/wot/modbus#"
OPCUA_NS = "http://opcfoundation.org/UA/WoT-Binding/"
# This project's S7 binding vocabulary for the AID (version 1.0). Change it here if
# the binding is adopted by IDTA (cf. https://admin-shell.io/idta/AssetInterfacesDescription/1/2/CAN/).
S7_NS = "https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0/"
# Interface IRI of the W3C WoT S7Comm binding draft (provisional) and of earlier AIDs
# of this project; recognised on import.
S7_LEGACY_IRIS = ("https://www.w3.org/2026/wot/s7comm",)

# Interface supplementalSemanticIds (IDTA 02017 Table 3; S7 is this project's).
PROTOCOL_IRIS = {
    "modbus-tcp": "http://www.w3.org/2011/modbus",
    "opcua": "http://opcfoundation.org/UA/WoT-Binding/",
    "s7": S7_NS.rstrip("/"),
    "mqtt": "http://www.w3.org/2011/mqtt",
    "http": "http://www.w3.org/2011/http",
}


@dataclass
class Term:
    """One AID element: idShort, value and the IRI of the vocabulary term."""

    key: str
    value: object
    iri: str | None = None


@dataclass
class Encoded:
    """Protocol-specific parts of one AID interface."""

    base: str
    content_type: str
    endpoint_terms: list[Term] = field(default_factory=list)
    forms: list[list[Term]] = field(default_factory=list)  # one per datapoint, in order
    json_types: list[str] = field(default_factory=list)  # WoT/JSON-schema `type` per datapoint


class BindingError(ValueError):
    """The AID cannot be turned into a valid connector."""


def json_type(datatype: str) -> str:
    """WoT `type` (JSON schema) for a project datatype; the AID `type` must be one of these."""
    d = (datatype or "").lower()
    if d in ("bool", "boolean"):
        return "boolean"
    if d in ("real", "lreal", "float", "float32", "float64", "double", "number"):
        return "number"
    if d in ("bytes", "string"):
        return "string"
    return "integer"


# --- Siemens S7 -----------------------------------------------------------------

# Project area code <-> S7 memory area in Siemens notation (I = inputs/PE, Q = outputs/PA).
_S7_AREA = {"DB": "DB", "MK": "M", "PE": "I", "PA": "Q"}
_S7_AREA_BACK = {v: k for k, v in _S7_AREA.items()} | {"E": "PE", "A": "PA"}

# Canonical project datatype <-> s7v_type value.
_S7_TYPE = {
    "bool": "BOOL", "usint": "USINT", "sint": "SINT", "int": "INT", "uint": "UINT",
    "dint": "DINT", "udint": "UDINT", "real": "REAL", "lreal": "LREAL",
    "word": "WORD", "dword": "DWORD", "bytes": "BYTE",
}
_S7_TYPE_BACK = {v: k for k, v in _S7_TYPE.items()} | {"BYTE": "bytes"}
_S7_SIZE = {"BOOL": 1, "BYTE": 1, "USINT": 1, "SINT": 1, "INT": 2, "UINT": 2, "WORD": 2,
            "DINT": 4, "UDINT": 4, "DWORD": 4, "REAL": 4, "LREAL": 8}

# %DB1.DBD20:REAL | %DB1.DBX0.3:BOOL | %I0.3:BOOL | %MW10:INT | %DB1.DBB100:BYTE(16)
_S7_ADDR = re.compile(
    r"^%(?:DB(?P<db>\d+)\.DB(?P<dbcode>[XBWD])(?P<dbbyte>\d+)"
    r"|(?P<area>[IEQAM])(?P<code>[XBWD])?(?P<byte>\d+))"
    r"(?:\.(?P<bit>[0-7]))?:(?P<type>[A-Z]+)(?:\((?P<len>\d+)\))?$"
)

_S7_DEFAULT_PORT = 102


def _s7_canonical(datatype: str) -> str:
    # Same aliases as the adapter (edge_gateway/.../decoding.py), kept local so the
    # orchestrator does not import gateway code.
    aliases = {"float": "real", "float32": "real", "float64": "lreal", "int16": "int",
               "short": "int", "uint16": "uint", "int32": "dint", "uint32": "udint",
               "int8": "sint", "uint8": "usint", "byte": "usint"}
    d = (datatype or "").strip().lower()
    d = aliases.get(d, d)
    if d not in _S7_TYPE:
        raise BindingError(f"unsupported S7 datatype {datatype!r}")
    return d


def _s7_short_code(s7type: str) -> str:
    if s7type == "BOOL":
        return "X"
    return {2: "W", 4: "D"}.get(_S7_SIZE.get(s7type, 1), "B")


def s7_address(area: str, db_number: int, byte_offset: int, bit: int, s7type: str,
               length: int | None = None) -> str:
    """S7 absolute address (Siemens notation plus type), e.g. ``%DB1.DBD20:REAL`` (not yet percent-encoded)."""
    code = _s7_short_code(s7type)
    s7area = _S7_AREA[area]
    loc = f"DB{db_number}.DB{code}{byte_offset}" if s7area == "DB" else f"{s7area}{code}{byte_offset}"
    if s7type == "BOOL":
        loc += f".{bit}"
    suffix = f"({length})" if length else ""
    return f"%{loc}:{s7type}{suffix}"


def parse_s7_address(text: str) -> dict:
    """Inverse of s7_address: ``%DB1.DBX0.3:BOOL`` -> explicit terms."""
    m = _S7_ADDR.match(text)
    if not m:
        raise BindingError(f"not an S7 address: {text!r}")
    if m["db"] is not None:
        area, byte = "DB", int(m["dbbyte"])
    else:
        area, byte = {"E": "I", "A": "Q"}.get(m["area"], m["area"]), int(m["byte"])
    out = {"area": area, "byteOffset": byte, "type": m["type"]}
    if m["db"] is not None:
        out["dbNumber"] = int(m["db"])
    if m["bit"] is not None:
        out["bitOffset"] = int(m["bit"])
    if m["len"] is not None:
        out["length"] = int(m["len"])
    return out


def _s7_term(name: str, value) -> Term:
    return Term(f"s7v_{name}", value, S7_NS + name)


def encode_s7(connection: dict, datapoints: list[dict], interval: float | None) -> Encoded:
    host = connection.get("host", "")
    port = int(connection.get("port") or _S7_DEFAULT_PORT)
    rack, slot = int(connection.get("rack", 0)), int(connection.get("slot", 1))
    base = f"s7://{host}:{port}/{rack},{slot}/"
    endpoint = [_s7_term("controller", connection.get("controller") or "ANY")]
    for key in ("localTsap", "remoteTsap", "pduSize"):
        if connection.get(key):
            endpoint.append(_s7_term(key, int(connection[key])))

    enc = Encoded(base=base, content_type="application/octet-stream", endpoint_terms=endpoint)
    for dp in datapoints:
        addr = dp.get("address") or {}
        canonical = _s7_canonical(dp.get("datatype", "real"))
        s7type = _S7_TYPE[canonical]
        area = addr.get("area", "DB")
        db = int(addr.get("db_number", 1))
        start, bit = int(addr.get("start", 0)), int(addr.get("bit", 0))
        length = int(addr.get("size") or 0) if canonical == "bytes" else None
        href = "./" + quote(s7_address(area, db, start, bit, s7type, length), safe="./:()")
        terms = [Term("href", href, HCTL_NS + "hasTarget"),
                 Term("contentType", "application/octet-stream", HCTL_NS + "forContentType"),
                 _s7_term("service", "ReadVariable"),
                 _s7_term("type", s7type),
                 _s7_term("area", _S7_AREA[area])]
        if area == "DB":
            terms.append(_s7_term("dbNumber", db))
        terms.append(_s7_term("byteOffset", start))
        if s7type == "BOOL":
            terms.append(_s7_term("bitOffset", bit))
        if length:
            terms.append(_s7_term("length", length))
        if interval:
            terms.append(_s7_term("pollingTime", int(round(interval * 1000))))
        enc.forms.append(terms)
        enc.json_types.append(json_type(canonical))
    return enc


def decode_s7(base: str, endpoint: dict, forms: dict) -> tuple[dict, dict, str]:
    """(connection, address, datatype) for one S7 property affordance."""
    u = urlsplit(base)
    if u.scheme != "s7" or not u.hostname:
        raise BindingError(f"S7 base must be s7://host[:port][/rack,slot]/, got {base!r}")
    rack, slot = 0, 1  # defaults when omitted (S7-300/400 CPU in slot 2 needs slot=2)
    path = u.path.strip("/")
    if path:
        try:
            rack, slot = (int(x) for x in path.split(","))
        except ValueError:
            raise BindingError(f"bad rack,slot in S7 base {base!r}") from None
    connection = {"host": u.hostname, "rack": rack, "slot": slot}
    if u.port and u.port != _S7_DEFAULT_PORT:
        connection["port"] = u.port

    explicit = {k[4:]: v for k, v in forms.items() if k.startswith("s7v_")}
    href = forms.get("href") or ""
    from_href = None
    tail = unquote(href[2:] if href.startswith("./") else href)
    if tail.startswith("%"):
        from_href = parse_s7_address(tail)
    if "area" in explicit:
        terms = explicit
        if from_href:
            for k in ("area", "dbNumber", "byteOffset", "bitOffset"):
                if k in from_href and k in terms and int_or(terms[k]) != int_or(from_href[k]):
                    raise BindingError(f"href {href!r} and s7v_{k}={terms[k]!r} describe different locations")
    elif from_href:
        terms = {**from_href, **explicit}
    else:
        raise BindingError(f"S7 form has neither an address in href nor s7v_area: {forms!r}")

    s7area = terms["area"]
    if s7area not in _S7_AREA_BACK:
        raise BindingError(f"S7 area {s7area!r} not supported (use DB, M, I or Q)")
    if s7area == "DB" and "dbNumber" not in terms:
        raise BindingError("s7v_dbNumber is required when s7v_area is DB")
    if "byteOffset" not in terms:
        raise BindingError("s7v_byteOffset is required")
    s7type = str(terms.get("type", "")).removeprefix("s7v:").upper()
    if s7type not in _S7_TYPE_BACK:
        raise BindingError(f"S7 type {s7type!r} not supported by this adapter")
    if s7type == "BOOL" and "bitOffset" not in terms:
        raise BindingError("s7v_bitOffset is required for BOOL")
    datatype = _S7_TYPE_BACK[s7type]
    length = int_or(terms.get("length")) or 0
    if s7type == "BYTE" and length <= 1:
        datatype = "usint"  # a single BYTE is an unsigned 8-bit value
    address = {"area": _S7_AREA_BACK[s7area], "db_number": int_or(terms.get("dbNumber")) or 0,
               "start": int_or(terms["byteOffset"]), "bit": int_or(terms.get("bitOffset")) or 0,
               "size": length if datatype == "bytes" else 0}
    if address["area"] != "DB":
        address["db_number"] = 0
    return connection, address, datatype


# --- Modbus TCP -----------------------------------------------------------------

_MB_ENTITY = {"holding": "HoldingRegister", "input": "InputRegister", "coil": "Coil", "discrete": "DiscreteInput"}
_MB_FUNCTION = {"holding": "readHoldingRegisters", "input": "readInputRegisters",
                "coil": "readCoil", "discrete": "readDiscreteInput"}
_MB_XS = {"int16": "xs:short", "uint16": "xs:unsignedShort", "int32": "xs:int", "uint32": "xs:unsignedInt",
          "int64": "xs:long", "uint64": "xs:unsignedLong", "float32": "xs:float", "float64": "xs:double",
          "bool": "xs:boolean"}
_MB_REGS = {"int16": 1, "uint16": 1, "int32": 2, "uint32": 2, "float32": 2, "int64": 4, "uint64": 4,
            "float64": 4, "bool": 1}


def _mb_term(name: str, value) -> Term:
    return Term(f"modv_{name}", value, MODBUS_NS + "has" + name[:1].upper() + name[1:])


def encode_modbus(connection: dict, datapoints: list[dict], interval: float | None) -> Encoded:
    base = f"modbus+tcp://{connection.get('host', '')}:{connection.get('port', 502)}/{connection.get('unit_id', 1)}/"
    enc = Encoded(base=base, content_type="application/octet-stream")
    for dp in datapoints:
        a = dp.get("address") or {}
        rtype = a.get("register_type", "holding")
        dt = (dp.get("datatype") or "float32").lower()
        terms = [Term("href", f"{int(a.get('register', 0))}?quantity={_MB_REGS.get(dt, 1)}", HCTL_NS + "hasTarget"),
                 Term("modv_function", _MB_FUNCTION[rtype], MODBUS_NS + "hasFunction"),
                 Term("modv_entity", _MB_ENTITY[rtype], MODBUS_NS + "hasEntity"),
                 Term("modv_zeroBasedAddressing", True, MODBUS_NS + "hasZeroBasedAddressingFlag"),
                 Term("modv_type", _MB_XS.get(dt, "xs:float"), MODBUS_NS + "hasPayloadDataType")]
        if _MB_REGS.get(dt, 1) > 1:
            terms.append(Term("modv_mostSignificantWord", a.get("word_order", "big") == "big",
                              MODBUS_NS + "hasMostSignificantWord"))
        if interval:
            terms.append(_mb_term("pollingTime", int(round(interval * 1000))))
        enc.forms.append(terms)
        enc.json_types.append(json_type(dt))
    return enc


def decode_modbus(base: str, endpoint: dict, forms: dict) -> tuple[dict, dict, str]:
    u = urlsplit(base)
    if u.scheme != "modbus+tcp" or not u.hostname:
        raise BindingError(f"Modbus base must be modbus+tcp://host:port/unitID/, got {base!r}")
    unit = u.path.strip("/")
    connection = {"host": u.hostname, "port": u.port or 502, "unit_id": int(unit) if unit else 1}
    href = urlsplit(forms.get("href", ""))
    try:
        register = int(href.path.lstrip("/"))
    except ValueError:
        raise BindingError(f"Modbus href must be <address>?quantity=<n>, got {forms.get('href')!r}") from None
    if forms.get("modv_zeroBasedAddressing") in (False, "false", "False"):
        register -= 1
    back_entity = {v: k for k, v in _MB_ENTITY.items()}
    back_fn = {v: k for k, v in _MB_FUNCTION.items()}
    rtype = back_entity.get(forms.get("modv_entity")) or back_fn.get(forms.get("modv_function")) or "holding"
    back_xs = {v.lower(): k for k, v in _MB_XS.items()}
    datatype = back_xs.get(str(forms.get("modv_type", "xs:float")).lower().replace("xsd:", "xs:"))
    if datatype is None:
        raise BindingError(f"Modbus type {forms.get('modv_type')!r} not supported by this adapter")
    msw = forms.get("modv_mostSignificantWord", endpoint.get("modv_mostSignificantWord", True))
    word_order = "little" if msw in (False, "false", "False") else "big"
    return connection, {"register": register, "register_type": rtype, "word_order": word_order}, datatype


# --- OPC UA -----------------------------------------------------------------------

def encode_opcua(connection: dict, datapoints: list[dict], interval: float | None) -> Encoded:
    base = connection.get("endpoint_url", "")
    enc = Encoded(base=base, content_type="application/octet-stream")
    for dp in datapoints:
        node_id = (dp.get("address") or {}).get("node_id", "")
        # IDTA 02017 Table 58: /?id=<nodeId>, with '#' and '&' percent-encoded.
        href = "/?id=" + node_id.replace("%", "%25").replace("#", "%23").replace("&", "%26")
        terms = [Term("href", href, HCTL_NS + "hasTarget")]
        if dp.get("browse_path"):
            terms.append(Term("uav_browsePath", dp["browse_path"], OPCUA_NS + "browsePath"))
        enc.forms.append(terms)
        enc.json_types.append(json_type(dp.get("datatype", "")))
    return enc


def decode_opcua(base: str, endpoint: dict, forms: dict) -> tuple[dict, dict, str]:
    if not base.startswith("opc.tcp://"):
        raise BindingError(f"OPC UA base must be opc.tcp://..., got {base!r}")
    href = forms.get("href", "")
    if not href.startswith("/?id="):
        raise BindingError(f"OPC UA href must be /?id=<nodeId>, got {href!r}")
    return {"endpoint_url": base}, {"node_id": unquote(href[len("/?id="):])}, ""


# --- registry -----------------------------------------------------------------------

ENCODERS = {"s7": encode_s7, "modbus-tcp": encode_modbus, "opcua": encode_opcua}
DECODERS = {"s7": decode_s7, "modbus-tcp": decode_modbus, "opcua": decode_opcua}


def protocol_of(supplemental_iris: list[str], base: str = "") -> str | None:
    """Project protocol id for an AID Interface, from its supplementalSemanticIds (or base scheme)."""
    by_iri = {v.rstrip("/#"): k for k, v in PROTOCOL_IRIS.items()}
    by_iri.update({iri: "s7" for iri in S7_LEGACY_IRIS})
    for iri in supplemental_iris:
        p = by_iri.get(iri.rstrip("/#"))
        if p:
            return p
    scheme = urlsplit(base).scheme
    return {"s7": "s7", "modbus+tcp": "modbus-tcp", "opc.tcp": "opcua"}.get(scheme)


def int_or(value):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value
