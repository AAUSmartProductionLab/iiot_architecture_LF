"""Pure raw-bytes / payload -> value decoding, one section per protocol (no I/O).

Kept separate from the clients so it can be unit-tested without a PLC.

* S7: big-endian, sized by the S7 datatype (REAL = 4 bytes, LREAL = 8, ...).
* Modbus: big-endian 16-bit registers; multi-register types are combined
  most-significant word first unless word_order="little" (a common vendor
  variant, e.g. many energy meters).
* ADS: little-endian IEC 61131-3 types (TwinCAT).
* HTTP and MQTT: a JSON (or plain text) payload, a JSON Pointer that selects the
  value in it, and a cast to the datapoint's datatype.
"""

from __future__ import annotations

import json
import math
import struct

# No protocol libraries at module level: config_model imports this module for
# validation, and the gateway-agent image does not install snap7 & co.

# ---------------------------------------------------------------------------
# S7
# ---------------------------------------------------------------------------

# Accepted S7 datatype names -> canonical name. Aliases keep connectors that were
# provisioned with the older names ("float32", "float", ...) working.
S7_ALIASES = {
    "real": "real", "float": "real", "float32": "real",
    "lreal": "lreal", "float64": "lreal",
    "int": "int", "int16": "int", "short": "int",
    "uint": "uint", "uint16": "uint",
    "dint": "dint", "int32": "dint",
    "udint": "udint", "uint32": "udint",
    "sint": "sint", "int8": "sint",
    "usint": "usint", "uint8": "usint", "byte": "usint",
    "word": "word", "dword": "dword",
    "bool": "bool",
    "bytes": "bytes",
}

# Bytes to read per canonical datatype (None = use the datapoint's `size`).
S7_SIZES = {
    "real": 4, "lreal": 8, "int": 2, "uint": 2, "dint": 4, "udint": 4,
    "sint": 1, "usint": 1, "word": 2, "dword": 4, "bool": 1, "bytes": None,
}


def s7_canonical(datatype: str) -> str:
    key = (datatype or "").strip().lower()
    if key not in S7_ALIASES:
        raise ValueError(f"unsupported S7 datatype {datatype!r}; use one of {sorted(set(S7_ALIASES.values()))}")
    return S7_ALIASES[key]


def s7_read_size(datatype: str, size: int | None = None) -> int:
    """Number of bytes to read for this datatype (`size` only matters for 'bytes')."""
    n = S7_SIZES[s7_canonical(datatype)]
    if n is None:
        if not size or size < 1:
            raise ValueError("S7 datatype 'bytes' needs a size >= 1")
        return int(size)
    return n


def _float32(value: float) -> float:
    """Shortest decimal that round-trips the float32 (12.5 not 12.5000000001)."""
    return float(f"{value:.7g}")


def s7_decode(raw: bytes | bytearray, datatype: str, bit: int = 0):
    """Decode bytes read from an S7 area at the datapoint's start offset."""
    import snap7.util as su  # adapter-only dependency

    dt = s7_canonical(datatype)
    buf = bytearray(raw)
    if dt == "real":
        return _float32(su.get_real(buf, 0))
    if dt == "lreal":
        return su.get_lreal(buf, 0)
    if dt == "int":
        return su.get_int(buf, 0)
    if dt in ("uint", "word"):
        return su.get_uint(buf, 0) if dt == "uint" else su.get_word(buf, 0)
    if dt == "dint":
        return su.get_dint(buf, 0)
    if dt in ("udint", "dword"):
        return su.get_udint(buf, 0) if dt == "udint" else su.get_dword(buf, 0)
    if dt == "sint":
        return su.get_sint(buf, 0)
    if dt == "usint":
        return su.get_usint(buf, 0)
    if dt == "bool":
        if not 0 <= bit <= 7:
            raise ValueError(f"S7 bool bit must be 0-7, got {bit}")
        return bool(su.get_bool(buf, 0, bit))
    if dt == "bytes":
        return buf.hex()
    raise ValueError(f"unhandled S7 datatype {dt}")  # pragma: no cover


# ---------------------------------------------------------------------------
# Modbus
# ---------------------------------------------------------------------------

# datatype -> (registers, struct format for the big-endian byte string)
MODBUS_TYPES = {
    "int16": (1, ">h"),
    "uint16": (1, ">H"),
    "int32": (2, ">i"),
    "uint32": (2, ">I"),
    "float32": (2, ">f"),
    "int64": (4, ">q"),
    "uint64": (4, ">Q"),
    "float64": (4, ">d"),
}
MODBUS_BIT_TYPES = {"bool"}  # coils / discrete inputs


def modbus_register_count(datatype: str) -> int:
    dt = (datatype or "").lower()
    if dt in MODBUS_BIT_TYPES:
        return 1
    if dt not in MODBUS_TYPES:
        raise ValueError(
            f"unsupported Modbus datatype {datatype!r}; use one of "
            f"{sorted(MODBUS_TYPES) + sorted(MODBUS_BIT_TYPES)}"
        )
    return MODBUS_TYPES[dt][0]


def modbus_decode(registers: list[int], datatype: str, word_order: str = "big"):
    """Combine 16-bit registers into a typed value.

    word_order "big" = first register holds the most-significant word (Modbus
    spec / Modicon); "little" = word-swapped, as used by many meters/drives.
    """
    dt = (datatype or "").lower()
    if dt in MODBUS_BIT_TYPES:
        return bool(registers[0])
    count, fmt = MODBUS_TYPES[dt]
    words = list(registers[:count])
    if len(words) != count:
        raise ValueError(f"{datatype} needs {count} registers, got {len(registers)}")
    if word_order == "little":
        words.reverse()
    elif word_order != "big":
        raise ValueError(f"word_order must be 'big' or 'little', got {word_order!r}")
    value = struct.unpack(fmt, struct.pack(f">{count}H", *(w & 0xFFFF for w in words)))[0]
    return _float32(value) if dt == "float32" else value


# ---------------------------------------------------------------------------
# Beckhoff ADS
# ---------------------------------------------------------------------------

# IEC 61131-3 type -> struct format (TwinCAT transfers values little-endian).
ADS_TYPES = {
    "bool": "<?", "byte": "<B", "usint": "<B", "sint": "<b", "word": "<H", "uint": "<H", "int": "<h",
    "dword": "<I", "udint": "<I", "dint": "<i", "lword": "<Q", "ulint": "<Q", "lint": "<q",
    "real": "<f", "lreal": "<d",
}
ADS_STRINGS = {"string": 1, "wstring": 2}  # bytes per character
ADS_ALIASES = {"float32": "real", "float64": "lreal", "int8": "sint", "uint8": "usint", "int16": "int",
               "uint16": "uint", "int32": "dint", "uint32": "udint", "int64": "lint", "uint64": "ulint"}


def ads_canonical(datatype: str) -> str:
    key = (datatype or "").strip().lower()
    key = ADS_ALIASES.get(key, key)
    if key not in ADS_TYPES and key not in ADS_STRINGS:
        raise ValueError(f"unsupported ADS datatype {datatype!r}; use one of {sorted([*ADS_TYPES, *ADS_STRINGS])}")
    return key


def ads_read_size(datatype: str, length: int = 80) -> int:
    """Bytes to read. `length` is the declared length of a STRING/WSTRING (default 80)."""
    dt = ads_canonical(datatype)
    if dt in ADS_STRINGS:
        return (length + 1) * ADS_STRINGS[dt]
    return struct.calcsize(ADS_TYPES[dt])


def ads_decode(raw: bytes, datatype: str):
    dt = ads_canonical(datatype)
    if dt == "string":
        return bytes(raw).split(b"\0", 1)[0].decode("cp1252", "replace")
    if dt == "wstring":
        return bytes(raw).decode("utf-16-le", "replace").split("\0", 1)[0]
    value = struct.unpack(ADS_TYPES[dt], bytes(raw))[0]
    return _float32(value) if dt == "real" else value


# ---------------------------------------------------------------------------
# JSON payloads (HTTP, MQTT)
# ---------------------------------------------------------------------------

JSON_TYPES = {
    "float32": "number", "float64": "number", "number": "number",
    "int8": "integer", "int16": "integer", "int32": "integer", "int64": "integer",
    "uint8": "integer", "uint16": "integer", "uint32": "integer", "uint64": "integer", "integer": "integer",
    "bool": "boolean", "boolean": "boolean", "string": "string",
}


def json_datatype(datatype: str) -> str:
    kind = JSON_TYPES.get((datatype or "").strip().lower())
    if kind is None:
        raise ValueError(f"unsupported datatype {datatype!r} for a JSON payload; use one of {sorted(JSON_TYPES)}")
    return kind


def parse_pointer(pointer: str) -> list[str]:
    """JSON Pointer (RFC 6901) -> reference tokens. "" selects the whole payload."""
    if not pointer:
        return []
    if not pointer.startswith("/"):
        raise ValueError(f"value path must be a JSON Pointer such as /data/temperature, got {pointer!r}")
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def json_select(document, tokens: list[str]):
    """The value a JSON Pointer's tokens select. Raises LookupError when it is not there."""
    node = document
    for i, token in enumerate(tokens):
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise LookupError(f"payload has no value at /{'/'.join(tokens[:i + 1])}")
    return node


def json_cast(value, datatype: str):
    """Selected value -> the datapoint's datatype. Numbers sent as text are accepted."""
    kind = json_datatype(datatype)
    if value is None:
        raise ValueError("value is null")
    if kind == "string":
        return value if isinstance(value, str) else json.dumps(value)
    if isinstance(value, (dict, list)):
        raise ValueError(f"the value path selects {'an object' if isinstance(value, dict) else 'an array'}, not a value")
    if kind == "boolean":
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("true", "on", "1", "yes"):
                return True
            if text in ("false", "off", "0", "no"):
                return False
            raise ValueError(f"{value!r} is not a boolean")
        return bool(value)
    if kind == "integer" and isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass  # "12.0": handled as a number below
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{value!r} is not a finite number")
    if kind == "integer":
        if isinstance(value, int):
            return int(value)
        if not number.is_integer():
            raise ValueError(f"{value!r} is not an integer; use a number datatype")
        return int(number)
    return number


def parse_payload(raw: bytes | str):
    """JSON document, or the text itself for devices that publish plain text such as ON."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
    try:
        return json.loads(text)
    except ValueError:
        return text.strip()
