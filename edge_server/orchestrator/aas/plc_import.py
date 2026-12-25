"""Datapoints from a PLC engineering export, for protocols without tag browsing.

S7 has no browsing, so without the engineering project every address is typed. TIA
Portal can export what is needed; this module reads

* the source of a data block (`.db`/`.scl`: "Generate source from blocks"), whose byte
  offsets follow from the declaration order in blocks with standard (non-optimised) access,
* a PLC tag table (`.xlsx`, or saved as `.csv`/`.sdf`): Name, Data Type, Logical Address,

and, for any protocol, a CSV with one datapoint per row whose columns are the connector's
fields (name, datatype, unit, and the address fields such as register, node_id or symbol).

The result is a connector without a host: a PLC export does not say where the PLC is.
Units are taken from a comment such as `[Nm] tightening torque`.
"""

from __future__ import annotations

import csv
import io
import re

from .bindings import BindingError

MAX_DATAPOINTS = 1000

# S7 type -> (project datatype, size in bytes); None = has a size but no adapter support.
_TYPES = {
    "BOOL": ("bool", 0), "BYTE": ("usint", 1), "USINT": ("usint", 1), "SINT": ("sint", 1), "CHAR": (None, 1),
    "WORD": ("word", 2), "INT": ("int", 2), "UINT": ("uint", 2), "DATE": (None, 2), "S5TIME": (None, 2),
    "WCHAR": (None, 2), "DWORD": ("dword", 4), "DINT": ("dint", 4), "UDINT": ("udint", 4), "REAL": ("real", 4),
    "TIME": (None, 4), "TIME_OF_DAY": (None, 4), "TOD": (None, 4), "LREAL": ("lreal", 8), "LWORD": (None, 8),
    "LINT": (None, 8), "ULINT": (None, 8), "LTIME": (None, 8), "DATE_AND_TIME": (None, 8), "DT": (None, 8),
    "LDT": (None, 8), "LTOD": (None, 8), "DTL": (None, 12),
}
_UNIT = re.compile(r"\[([^\[\]]{1,20})\]")


def _datapoint(name: str, datatype: str, address: dict, comment: str) -> dict:
    unit = _UNIT.search(comment or "")
    out = {"name": name, "datatype": datatype, "unit": unit[1].strip() if unit else "", "address": address}
    text = _UNIT.sub("", comment or "").strip()
    return {**out, "description": text} if text else out


# --- data block source ------------------------------------------------------------------

_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|\(\*.*?\*\)|/\*.*?\*/) | (?P<attributes>\{[^}]*\}) | (?P<quoted>"[^"\n]*")
      | (?P<string>'[^'\n]*') | (?P<number>-?\d[\w.\#+-]*?(?=\.\.|[^\w.\#+-]|$)) | (?P<word>\#?[^\W\d][\w]*)
      | (?P<symbol>:=|\.\.|.)""", re.S | re.X)


class _Source:
    """Token stream of an SCL source. Comments are kept aside, by the line they are on."""

    def __init__(self, text: str):
        self.tokens: list[tuple[str, int]] = []
        self.comments: dict[int, str] = {}
        line = 1
        for m in _TOKEN.finditer(text):
            kind, value = m.lastgroup, m[0]
            if kind == "comment":
                self.comments[line] = value.strip("/(*) \t\r\n")
            elif not value.isspace():
                self.tokens.append((value, line))
            line += value.count("\n")
        self.at = 0

    def peek(self) -> str:
        return self.tokens[self.at][0] if self.at < len(self.tokens) else ""

    def next(self) -> str:
        if self.at >= len(self.tokens):
            raise BindingError("the source ends in the middle of a declaration")
        self.at += 1
        return self.tokens[self.at - 1][0]

    @property
    def line(self) -> int:
        return self.tokens[max(self.at - 1, 0)][1] if self.tokens else 0

    def expect(self, value: str) -> None:
        got = self.next()
        if got.upper() != value:
            raise BindingError(f"line {self.line}: expected {value!r}, found {got!r}")

    def skip_past(self, value: str) -> None:
        while self.next() != value:
            pass


def _parse_type(src: _Source):
    """('elementary', name) | ('string', bytes) | ('struct', members) | ('array', lo-hi list, type) | ('udt', name)"""
    word = src.next()
    upper = word.upper()
    if upper == "ARRAY":
        src.expect("[")
        bounds = []
        while True:
            try:
                low = int(src.next())
                src.expect("..")
                bounds.append((low, int(src.next())))
            except ValueError:
                raise BindingError(f"line {src.line}: array limits must be numbers (constants are not resolved)") from None
            if src.next() == "]":
                break
        src.expect("OF")
        return "array", bounds, _parse_type(src)
    if upper == "STRUCT":
        return "struct", _parse_members(src)
    if upper in ("STRING", "WSTRING"):
        length = 254
        if src.peek() == "[":
            src.next()
            length = int(src.next())
            src.expect("]")
        return "string", length + 2 if upper == "STRING" else 2 * length + 4
    if word.startswith('"'):
        return "udt", word.strip('"')
    if upper not in _TYPES:
        raise BindingError(f"line {src.line}: data type {word!r} is not supported")
    return "elementary", upper


def _parse_members(src: _Source) -> list[tuple[str, tuple, str]]:
    members = []
    while src.peek().upper() != "END_STRUCT":
        name = src.next().strip('"')
        while src.peek().startswith("{"):
            src.next()
        src.expect(":")
        kind = _parse_type(src)
        line = src.line
        if src.peek() == ":=":
            while src.peek() != ";":
                src.next()
        # STRUCT comments are on the line of the keyword; the ';' after END_STRUCT is optional.
        if src.peek() == ";":
            src.next()
        elif kind[0] != "struct":
            raise BindingError(f"line {line}: expected ';' after {name}")
        members.append((name, kind, src.comments.get(line, "") if kind[0] != "struct" else ""))
    src.next()
    return members


class _Layout:
    """Byte offsets of a standard-access block: BOOLs are packed, one-byte types follow
    directly, everything else starts at an even byte, as do structures and arrays."""

    def __init__(self, udts: dict[str, list]):
        self.udts = udts
        self.byte, self.bit = 0, 0
        self.found: list[tuple[str, str, int, int, str]] = []  # name, S7 type, byte, bit, comment
        self.skipped: list[str] = []
        self.depth = 0

    def _to_byte(self, even: bool) -> None:
        if self.bit:
            self.byte, self.bit = self.byte + 1, 0
        if even and self.byte % 2:
            self.byte += 1

    def members(self, members: list, prefix: str) -> None:
        for name, kind, comment in members:
            self.place(f"{prefix}{name}", kind, comment)

    def place(self, name: str, kind: tuple, comment: str) -> None:
        what = kind[0]
        if len(self.found) + len(self.skipped) > MAX_DATAPOINTS:
            raise BindingError(f"the block has more than {MAX_DATAPOINTS} values")
        if what == "elementary":
            datatype, size = _TYPES[kind[1]]
            if kind[1] == "BOOL":
                self.found.append((name, "bool", self.byte, self.bit, comment))
                self.bit += 1
                if self.bit == 8:
                    self.byte, self.bit = self.byte + 1, 0
                return
            self._to_byte(even=size > 1)
            if datatype:
                self.found.append((name, datatype, self.byte, 0, comment))
            else:
                self.skipped.append(f"{name} ({kind[1]})")
            self.byte += size
        elif what == "string":
            self._to_byte(even=True)
            self.skipped.append(f"{name} (string)")
            self.byte += kind[1]
        elif what == "array":
            if len(kind[1]) > 1 and kind[2][0] == "elementary" and _TYPES[kind[2][1]][1] < 2:
                # How the rows of such an array are padded is not certain: do not guess offsets.
                raise BindingError(f"{name}: arrays of {kind[2][1]} with several dimensions are not supported")
            self._to_byte(even=True)
            for index in _indices(kind[1]):
                self.place(f"{name}[{','.join(map(str, index))}]", kind[2], comment)
            self._to_byte(even=True)
        else:
            if what == "udt" and kind[1] not in self.udts:
                raise BindingError(f"{name}: the type \"{kind[1]}\" is not in the file; export the block with its types")
            self.depth += 1
            if self.depth > 16:
                raise BindingError(f"{name}: types are nested too deeply")
            self._to_byte(even=True)
            self.members(self.udts[kind[1]] if what == "udt" else kind[1], f"{name}.")
            self._to_byte(even=True)
            self.depth -= 1


def _indices(bounds: list[tuple[int, int]]):
    total = 1
    for low, high in bounds:
        total *= max(high - low + 1, 0)
    if total > MAX_DATAPOINTS:
        raise BindingError(f"an array has {total} elements (at most {MAX_DATAPOINTS})")
    out = [()]
    for low, high in bounds:
        out = [(*i, n) for i in out for n in range(low, high + 1)]
    return out


def from_db_source(text: str, db_number: int | None = None) -> tuple[list[dict], list[str]]:
    """(datapoints, warnings) from the source of one data block, with its UDTs if it uses any."""
    src = _Source(text)
    udts: dict[str, list] = {}
    block: tuple[str, tuple] | None = None
    number = db_number
    optimised = False
    while src.peek():
        word = src.next().upper()
        if word == "TYPE":
            name = src.next().strip('"')
            while src.peek().upper() != "STRUCT":
                src.next()
            src.next()
            udts[name] = _parse_members(src)
        elif word == "DATA_BLOCK":
            if block:
                raise BindingError("the file has several data blocks; export one at a time")
            name = src.next().strip('"')
            if name.upper() == "DB" and src.peek().isdigit():
                name = f"DB{src.next()}"
            absolute = re.fullmatch(r"DB(\d+)", name, re.I)
            if absolute and number is None:
                number = int(absolute[1])
            while True:
                token = src.next()
                if token.startswith("{"):
                    access = re.search(r"S7_Optimized_Access\s*:=\s*'(\w+)'", token, re.I)
                    optimised = bool(access) and access[1].upper() == "TRUE"
                elif token.upper() == "STRUCT":
                    block = (name, ("struct", _parse_members(src)))
                    break
                elif token.startswith('"'):
                    block = (name, ("udt", token.strip('"')))
                    break
                elif token.upper() == "VAR":
                    raise BindingError("the block declares VAR sections; only STRUCT data blocks have fixed offsets here")
                elif token.upper() in ("BEGIN", "END_DATA_BLOCK"):
                    raise BindingError(f"data block {name} has no variables")
    if not block:
        raise BindingError("no DATA_BLOCK found in the file")
    if optimised:
        raise BindingError(f"data block {block[0]} has optimised access, so its variables have no fixed address. "
                           "Switch off 'Optimized block access' in the block's properties, compile, download and export again")
    if number is None:
        raise BindingError(f"the export does not contain the number of data block {block[0]}: enter the DB number")
    layout = _Layout(udts)
    kind = block[1]
    if kind[0] == "udt" and kind[1] not in udts:
        raise BindingError(f"the type \"{kind[1]}\" is not in the file; export the block with its types")
    layout.members(udts[kind[1]] if kind[0] == "udt" else kind[1], "")
    datapoints = [_datapoint(name, datatype, {"area": "DB", "db_number": number, "start": byte, "bit": bit, "size": 0}, comment)
                  for name, datatype, byte, bit, comment in layout.found]
    warnings = [f"not imported, type not supported: {', '.join(layout.skipped)}"] if layout.skipped else []
    return datapoints, warnings


# --- tag tables ----------------------------------------------------------------------------

_TAG_ADDRESS = re.compile(
    r"^%?(?:DB(?P<db>\d+)\.DB(?P<dbcode>[XBWD])(?P<dbbyte>\d+)|(?P<area>[IEQAM])(?P<code>[XBWD])?(?P<byte>\d+))"
    r"(?:\.(?P<bit>[0-7]))?$", re.I)


def _rows(content: bytes) -> list[list[str]]:
    if content[:2] == b"PK":
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException
        try:
            book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except (InvalidFileException, KeyError, ValueError, OSError) as e:
            raise BindingError(f"not a readable Excel file: {e}") from None
        sheet = next((s for s in book.worksheets if s.title.lower() == "plc tags"), book.worksheets[0])
        return [["" if c is None else str(c).strip() for c in row] for row in sheet.iter_rows(values_only=True)]
    text = decode_text(content)
    first = text.splitlines()[0] if text.strip() else ""
    delimiter = max(";\t,", key=first.count)
    return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def decode_text(content: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        if encoding == "utf-16" and content[:2] not in (b"\xff\xfe", b"\xfe\xff"):
            continue
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("latin-1")


def _table(content: bytes) -> tuple[list[str], list[list[str]]]:
    rows = [r for r in _rows(content) if any(r)]
    if not rows:
        raise BindingError("the file is empty")
    if len(rows) > MAX_DATAPOINTS + 1:
        raise BindingError(f"the file has more than {MAX_DATAPOINTS} rows")
    return [h.lower() for h in rows[0]], rows


def is_tag_table(content: bytes) -> bool:
    header, rows = _table(content)
    return "logical address" in header or (len(rows[0]) > 1 and bool(_TAG_ADDRESS.match(rows[0][1].replace(" ", ""))))


def from_tag_table(content: bytes) -> tuple[list[dict], list[str]]:
    """(datapoints, warnings) from a TIA Portal PLC tag table."""
    header, rows = _table(content)
    if "logical address" in header:
        columns = {k: header.index(v) for k, v in
                   {"name": "name", "type": "data type", "address": "logical address", "comment": "comment"}.items()
                   if v in header}
        rows = rows[1:]
    else:  # .sdf has no header: name, address, type, ..., comment
        columns = {"name": 0, "address": 1, "type": 2}
    missing = [k for k in ("name", "type", "address") if k not in columns]
    if missing:
        raise BindingError(f"the tag table has no column for {', '.join(missing)}")
    datapoints, skipped = [], []
    for row in rows:
        cell = {k: row[i] if i < len(row) else "" for k, i in columns.items()}
        datatype = _TYPES.get(cell["type"].upper(), (None, 0))[0]
        m = _TAG_ADDRESS.match(cell["address"].replace(" ", ""))
        if not datatype or not m or (datatype == "bool") != (m["bit"] is not None):
            skipped.append(f"{cell['name']} ({cell['type']} {cell['address']})")
            continue
        if m["db"]:
            address = {"area": "DB", "db_number": int(m["db"]), "start": int(m["dbbyte"])}
        else:
            area = {"I": "PE", "E": "PE", "Q": "PA", "A": "PA", "M": "MK"}[m["area"].upper()]
            address = {"area": area, "db_number": 0, "start": int(m["byte"])}
        address.update(bit=int(m["bit"] or 0), size=0)
        datapoints.append(_datapoint(cell["name"], datatype, address, cell.get("comment", "")))
    return datapoints, [f"not imported: {', '.join(skipped)}"] if skipped else []


# --- generic CSV -----------------------------------------------------------------------------

_ADDRESS_FIELDS = {
    "modbus-tcp": {"register": int, "register_type": str, "word_order": str},
    "opcua": {"node_id": str},
    "s7": {"area": str, "db_number": int, "start": int, "bit": int, "size": int},
    "ads": {"symbol": str, "index_group": int, "index_offset": int, "length": int},
    "http": {"path": str, "value_path": str},
    "mqtt": {"topic": str, "value_path": str, "qos": int},
}
_KEY_FIELD = {"modbus-tcp": "register", "opcua": "node_id", "s7": "start", "http": "path", "mqtt": "topic"}


def csv_protocol(content: bytes) -> str | None:
    """The protocol whose address columns the CSV has."""
    header = set(_table(content)[0])
    if {"symbol", "index_group"} & header:
        return "ads"
    return next((p for p, key in _KEY_FIELD.items() if key in header), None)


def from_csv(content: bytes, protocol: str) -> tuple[list[dict], list[str]]:
    """(datapoints, warnings) from a CSV whose columns are the connector's field names."""
    if protocol not in _ADDRESS_FIELDS:
        raise BindingError(f"no CSV import for protocol {protocol!r}")
    header, rows = _table(content)
    if "name" not in header:
        raise BindingError("the CSV needs a header row with at least the column 'name'")
    fields = _ADDRESS_FIELDS[protocol]
    known = {"name", "datatype", "unit", "description", "semantic_id"}
    datapoints = []
    for n, row in enumerate(rows[1:], start=2):
        cell = {h: v for h, v in zip(header, row) if v != ""}
        if not cell.get("name"):
            raise BindingError(f"row {n} has no name")
        dp = {k: cell[k] for k in known if k in cell}
        dp.setdefault("unit", "")
        dp["address"] = {}
        for key, cast in fields.items():
            if key in cell:
                try:
                    dp["address"][key] = int(cell[key], 0) if cast is int else cell[key]
                except ValueError:
                    raise BindingError(f"row {n}: {key} must be a whole number, not {cell[key]!r}") from None
        datapoints.append(dp)
    unknown = [h for h in header if h and h not in known and h not in fields]
    return datapoints, [f"columns ignored: {', '.join(unknown)}"] if unknown else []
